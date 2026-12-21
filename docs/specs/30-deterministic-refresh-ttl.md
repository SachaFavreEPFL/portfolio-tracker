# Plan d'implémentation — Rafraîchissement IA déterministe et TTL par type d'actif

## Objectif

Réduire les appels Gemini (et les recherches Google Search associées) sans dégrader la qualité ni la réactivité face aux événements majeurs (ex. choc soudain sur une action ou publication de résultats).

Le mécanisme actuel dans `src/portfolio_tracker/web.py` (`should_refresh_gemini`) :
1. applique un TTL unique de 7 jours aux actions **et** aux ETF ;
2. compare le cours du jour à `existing.stock.price`, qui est **écrasé** à chaque mise à jour marché (`merge_catalog_market_data`), ce qui masque les dérives progressives sur plusieurs jours ;
3. n'intègre ni les variations de fondamentaux (`forward_pe`, `revenue_growth`, `earnings_growth`) ni le passage d'une date de résultats (`earnings_date`).

Ce plan met en œuvre :
- un **TTL différencié** : **60 jours** par défaut pour les ETF (`quote_type == "ETF"`), **15 jours** pour les actions ;
- un **snapshot immuable `evaluation_baseline`** sur `CatalogEntry`, figé à chaque évaluation Gemini et préservé lors des mises à jour marché ;
- l'extraction best-effort de **`earnings_date`** depuis `ticker.info` (`yfinance`, zéro appel réseau supplémentaire) ;
- l'extension rétrocompatible de **`should_refresh_gemini`** avec les motifs : `missing`, `ttl_expired`, `earnings_passed`, `price_delta`, `forward_pe_delta`, `growth_delta`, `fresh`.

---

## Points d'attention

> [!IMPORTANT]
> **Rétrocompatibilité des entrées existantes (fail-open sans surcoût)** : les entrées déjà stockées dans Firestore/GCS n'ont pas de `evaluation_baseline` (`None`). Aucune migration ni réévaluation forcée n'est requise : `should_refresh_gemini` se replie automatiquement sur `existing.stock` et le TTL. Le `evaluation_baseline` est renseigné progressivement à chaque nouvelle évaluation Gemini.

> [!NOTE]
> **Zéro appel réseau `yfinance` supplémentaire** : `earnings_date` est extrait depuis les clés déjà présentes dans `ticker.info` (`earningsTimestamp` / `earningsTimestampStart`). Si elles sont absentes ou invalides, le champ reste `None` sans bloquer la collecte marché.

> [!NOTE]
> **Hors périmètre** : aucun second modèle IA vérificateur (*gatekeeper* LLM à J+7), aucune modification des prompts Gemini ni des appels `google_search`.

---

## Architecture et flux de décision

```mermaid
flowchart TD
    A["should_refresh_gemini(existing, fresh_stock, now)"] --> B{"existing is None ou<br/>evaluation is None ?"}
    B -- Oui --> R1["(True, 'missing')"]
    B -- Non --> C{"age >= TTL ?<br/>(60j ETF / 15j Action)"}
    C -- Oui --> R2["(True, 'ttl_expired')"]
    C -- Non --> D["baseline = existing.evaluation_baseline<br/>ou existing.stock"]
    D --> E{"Action ET<br/>eval_ts < earnings_date <= now ?"}
    E -- Oui --> R3["(True, 'earnings_passed')"]
    E -- Non --> F{"Action ou ETF ET<br/>|Δ price| >= 5.0 % ?"}
    F -- Oui --> R4["(True, 'price_delta')"]
    F -- Non --> G{"Action ET<br/>|Δ forward_pe| >= 15.0 % ?"}
    G -- Oui --> R5["(True, 'forward_pe_delta')"]
    G -- Non --> H{"Action ET<br/>|Δ rev/eps growth| >= 5.0 pts ?"}
    H -- Oui --> R6["(True, 'growth_delta')"]
    H -- Non --> R7["(False, 'fresh')"]
```

---

## Modifications proposées

### 1. Contrats de données

#### [MODIFY] [contracts.py](file:///Users/sachamac/Documents/Dev/Antigravity/Sandbox/02-portfolio-tracker/src/portfolio_tracker/contracts.py)

1. Ajouter sur `StockData` :
   ```python
   earnings_date: datetime | None = None
   ```
2. Ajouter le modèle immuable `EvaluationBaseline` juste avant `CatalogEntry` :
   ```python
   class EvaluationBaseline(BaseModel):
       """Instantané des métriques marché au moment de la dernière évaluation IA."""

       model_config = ConfigDict(frozen=True, allow_inf_nan=False)

       price: float | None = None
       forward_pe: float | None = None
       revenue_growth: float | None = None
       earnings_growth: float | None = None
       earnings_date: datetime | None = None

       @classmethod
       def from_stock(cls, stock: StockData) -> Self:
           """Construit un snapshot figé depuis les données marché évaluées."""
           return cls(
               price=stock.price,
               forward_pe=stock.forward_pe,
               revenue_growth=stock.revenue_growth,
               earnings_growth=stock.earnings_growth,
               earnings_date=stock.earnings_date,
           )
   ```
3. Ajouter sur `CatalogEntry` :
   ```python
   evaluation_baseline: EvaluationBaseline | None = None
   ```
4. Mettre à jour `merge_catalog_market_data(...)` pour préserver `existing.evaluation_baseline` lors des mises à jour marché (uniquement si `existing is not None and existing_eval is not None`, sinon `None`).

---

### 2. Extraction marché (`yfinance`)

#### [MODIFY] [market_data.py](file:///Users/sachamac/Documents/Dev/Antigravity/Sandbox/02-portfolio-tracker/src/portfolio_tracker/market_data.py)

1. Ajouter un helper interne `_extract_earnings_date(info: Mapping[str, Any]) -> datetime | None` :
   - Vérifie `info.get("earningsTimestamp")`, puis `info.get("earningsTimestampStart")`.
   - Rejette les booléens, chaînes non convertibles, valeurs non finies, `<= 0` ou provoquant `OverflowError` / `OSError` / `ValueError`.
   - Convertit le timestamp Unix (secondes) en `datetime` UTC (`datetime.fromtimestamp(ts, tz=UTC)`).
   - Retourne `None` en cas d'absence ou de valeur invalide (best-effort strict).
2. Passer `earnings_date=_extract_earnings_date(info)` dans la construction de `StockData(...)`.

---

### 3. Persistance catalogue (Firestore & GCS)

#### [MODIFY] [firestore_store.py](file:///Users/sachamac/Documents/Dev/Antigravity/Sandbox/02-portfolio-tracker/src/portfolio_tracker/firestore_store.py)

- Dans `merge_catalog_evaluation(...)` (réutilisé à la fois par `FirestoreCatalogStore.update_evaluation` et `GcsCatalogStore.update_evaluation`) :
  - Toujours figer `evaluation_baseline=EvaluationBaseline.from_stock(normalized_stock)` (même si une écriture marché concurrente plus récente est conservée dans `selected_stock`).

> [!NOTE]
> `normalized_stock` représente les données réellement transmises à Gemini lors de l'évaluation, donc c'est bien lui (et non `selected_stock`) qui doit alimenter `evaluation_baseline`.

#### [MODIFY] [gcs_catalog.py](file:///Users/sachamac/Documents/Dev/Antigravity/Sandbox/02-portfolio-tracker/src/portfolio_tracker/gcs_catalog.py)

- Étendre la signature de `is_catalog_entry_fresh(...)` de façon rétrocompatible :
  ```python
  def is_catalog_entry_fresh(
      entry: CatalogEntry,
      *,
      now: datetime,
      max_age: timedelta,
      etf_max_age: timedelta | None = None,
  ) -> bool:
  ```
  - Valide `etf_max_age > timedelta(0)` si fourni.
  - Utilise `etf_max_age` lorsque `etf_max_age is not None and entry.stock.quote_type == "ETF"`, sinon `max_age`.

---

### 4. Configuration, logique de rafraîchissement et points d'appel

#### [MODIFY] [web.py](file:///Users/sachamac/Documents/Dev/Antigravity/Sandbox/02-portfolio-tracker/src/portfolio_tracker/web.py)

1. Ajouter les constantes et variables d'environnement :
   | Variable d'environnement | Constante | Défaut | Validation |
   | :--- | :--- | :--- | :--- |
   | `PORTFOLIO_CATALOG_MAX_AGE_DAYS` | `CATALOG_GEMINI_MAX_AGE_DAYS` | `15` | Entier `> 0` (existant) |
   | `PORTFOLIO_CATALOG_ETF_MAX_AGE_DAYS` | `CATALOG_GEMINI_ETF_MAX_AGE_DAYS` | `60` | Entier `> 0` |
   | `PORTFOLIO_CATALOG_PRICE_DELTA_PCT` | `CATALOG_GEMINI_PRICE_DELTA_PCT` | `5.0` | Nombre fini `>= 0` (existant) |
   | `PORTFOLIO_CATALOG_FORWARD_PE_DELTA_PCT` | `CATALOG_GEMINI_FORWARD_PE_DELTA_PCT` | `15.0` | Nombre fini `>= 0` |
   | `PORTFOLIO_CATALOG_GROWTH_DELTA_PTS` | `CATALOG_GEMINI_GROWTH_DELTA_PTS` | `5.0` | Nombre fini `>= 0` |
2. Ajouter les résolveurs correspondants (en factorisant la validation avec les helpers existants si pertinent pour éviter la duplication) :
   - `resolve_catalog_gemini_etf_max_age_days`
   - `resolve_catalog_gemini_forward_pe_delta_pct`
   - `resolve_catalog_gemini_growth_delta_pts`
3. Étendre `should_refresh_gemini(...)` :
   ```python
   def should_refresh_gemini(
       existing: CatalogEntry | None,
       fresh_stock: StockData,
       now: datetime,
       max_age_days: int = CATALOG_GEMINI_MAX_AGE_DAYS,
       etf_max_age_days: int = CATALOG_GEMINI_ETF_MAX_AGE_DAYS,
       price_delta_pct: float = CATALOG_GEMINI_PRICE_DELTA_PCT,
       forward_pe_delta_pct: float = CATALOG_GEMINI_FORWARD_PE_DELTA_PCT,
       growth_delta_pts: float = CATALOG_GEMINI_GROWTH_DELTA_PTS,
   ) -> tuple[bool, str]:
   ```
   Ordre exact des vérifications :
   1. `"missing"` si `existing is None or existing.evaluation is None`.
   2. `"ttl_expired"` selon `effective_type = fresh_stock.quote_type or existing.stock.quote_type` (`etf_max_age_days` pour `"ETF"`, `max_age_days` sinon).
   3. `baseline = existing.evaluation_baseline or EvaluationBaseline.from_stock(existing.stock)`.
   4. `"earnings_passed"` (si `effective_type != "ETF"`) : `earnings_dt = baseline.earnings_date or fresh_stock.earnings_date` ; déclenche si `_to_utc(eval_timestamp) < _to_utc(earnings_dt) <= _to_utc(now)`.
   5. `"price_delta"` (actions **et** ETF) : `baseline.price` et `fresh_stock.price` finis, `baseline.price > 0`, écart relatif `>= price_delta_pct`.
   6. `"forward_pe_delta"` (si `effective_type != "ETF"`) : `baseline.forward_pe` et `fresh_stock.forward_pe` finis et `> 0`, écart relatif `>= forward_pe_delta_pct`.
   7. `"growth_delta"` (si `effective_type != "ETF"`) : pour `("revenue_growth", "earnings_growth")`, valeurs finies, `abs(fresh_val - base_val) * 100.0 >= growth_delta_pts`.
   8. `"fresh"` sinon.
4. Dans le job de rafraîchissement catalogue (`web.py` autour de la ligne 1665 et 1819) : résoudre et transmettre `etf_max_age_days`, `forward_pe_delta_pct`, `growth_delta_pts` à `should_refresh_gemini`.
5. Renseigner `evaluation_baseline=EvaluationBaseline.from_stock(...)` sur les 5 sites de construction directe de `CatalogEntry` après évaluation Gemini dans `web.py` :
   - ligne ~1610 (fallback `save_entry` évaluation initiale)
   - ligne ~1882 (job `refresh-catalog`)
   - ligne ~2111 (job `monthly-run`)
   - ligne ~3195 (import portefeuille)
   - ligne ~3948 (endpoint `/api/eval/{symbol}`)

---

### 5. Tests unitaires isolés

#### [MODIFY] `tests/test_market_data.py`
- Extraction `earnings_date` depuis `earningsTimestamp` et repli vers `earningsTimestampStart`.
- Valeurs invalides / absentes (`None`, `bool`, chaîne invalide, timestamp `<= 0` ou hors plage) → `None` sans erreur.

#### [MODIFY] `tests/test_gcs_catalog.py` et `tests/test_firestore_store.py`
- `merge_catalog_market_data` préserve `evaluation_baseline` lors d'une mise à jour marché.
- `merge_catalog_evaluation` fige `evaluation_baseline` depuis le `stock` évalué même si une donnée marché concurrente plus récente est conservée dans `entry.stock`.
- `is_catalog_entry_fresh` respecte `etf_max_age` pour les ETF et `max_age` pour les actions.

#### [MODIFY] `tests/test_web.py` (et/ou `tests/test_web_api.py`)
- TTL différencié : ETF frais à J+45 (`fresh`), expiré à J+60 (`ttl_expired`) ; action fraîche à J+10 (`fresh`), expirée à J+15 (`ttl_expired`).
- Détection de dérive progressive via `evaluation_baseline` (ex. cours passé de 100 → 103 en base puis 103 → 105.5 en fresh → `price_delta` déclenché).
- Repli fail-open sans `evaluation_baseline` (anciennes entrées) : utilise `existing.stock`.
- `earnings_passed` : déclenche si `eval_timestamp < earnings_date <= now`, ignore si futur ou antérieur à `eval_timestamp`, ignore pour un ETF.
- `forward_pe_delta` : déclenche à `>= 15 %`, ignore si `<= 0` ou `None`, ignore pour un ETF.
- `growth_delta` : déclenche à `>= 5.0` pts sur `revenue_growth` ou `earnings_growth`, ignore si `None`, ignore pour un ETF.
- Validation des nouveaux résolveurs d'environnement (valeurs valides, négatives, booléennes, non numériques).

---

## Plan de vérification

### Tests et contrôles automatisés
Exécuter la boucle de vérification complète du dépôt :
```zsh
python3 harness/check.py
```
qui enchaîne `ruff`, `mypy` et `pytest`.

Pour des itérations rapides pendant le développement :
```zsh
python3 scripts/run_test.py
```

### Vérification manuelle
- Inspecter le diff final pour vérifier qu'aucune logique de `update_evaluation` ou de `should_refresh_gemini` ne régresse sur les entrées catalogue existantes sans `evaluation_baseline`.
- Après déploiement, vérifier dans les logs du job de rafraîchissement catalogue les motifs retournés (`ttl_expired`, `earnings_passed`, `price_delta`, `forward_pe_delta`, `growth_delta`, `fresh`).
