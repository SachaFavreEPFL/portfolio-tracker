# Étape 7 — Catalogue global d'actions sur GCS & rafraîchissement périodique

## 1. Objectif
Remplacer le calcul à la volée systématique de `eval` par un **catalogue global d'actions partagé sur Google Cloud Storage (GCS)**, alimenté périodiquement par un job dédié :
1. **Réponse `eval` quasi instantanée sur Telegram** : lecture directe des résultats précalculés dans le bucket + calcul déterministe en Python de la répartition et du *Top 5 priorités* propre à chaque profil (supprime le risque de timeout webhook Telegram de 60s).
2. **Mutualisation complète & zéro concurrence Gemini** : chaque symbole suivi par un ou plusieurs utilisateurs n'est évalué qu'**une seule fois** (évaluation intrinsèque de l'action), quel que soit le nombre de profils qui le détiennent.
3. **Catalogue strictement propre** :
   - **Validation `yfinance` obligatoire avant écriture** : une action n'est ajoutée dans le bucket GCS **que si `yfinance` renvoie un `StockData` valide** (aucune pollution par des tickers inexistants ou mal orthographiés, et aucun appel Gemini inutile).
   - **Synchronisation exacte avec les profils** : dès qu'une action n'apparaît plus dans aucun portefeuille ni aucune watchlist, elle est **supprimée du bucket**.

## 2. Séparation des responsabilités
- **Précalculé dans le catalogue (partagé entre tous les profils)** :
  - `StockData` (`yfinance`) : cours, devise, métriques financières.
  - `StockEvaluation` (Gemini **intrinsèque**, sans contexte personnel) : `verdict`, `score/100`, `comment`, `summary`, `strengths`, `risks`, `sources`.
- **Calculé à la volée en Python à la restitution (propre à chaque profil)** :
  - Valorisation du portefeuille, poids `%` de chaque ligne, alertes `⚠️` au-dessus de `max_position_pct` et classement **Top 5 priorités (note × marge d'exposition)**.
  - Aucune donnée personnelle ou patrimoniale (`shares`, `cash`, `name`, `telegram_chat_id`, `strategy`) n'est jamais stockée dans le catalogue.

## 3. Contrats & Stockage (`contracts.py` & `gcs_catalog.py`)

### Modèle & `Protocol` (`src/portfolio_tracker/contracts.py`)
```python
class CatalogEntry(BaseModel):
    """Entrée précalculée du catalogue global pour un symbole validé."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    symbol: str
    stock: StockData
    evaluation: StockEvaluation
    updated_at: datetime


class StockCatalogStore(Protocol):
    """Contrat de lecture/écriture/purge du catalogue global d'actions."""

    def get_entry(self, symbol: str) -> CatalogEntry | None: ...

    def save_entry(self, entry: CatalogEntry) -> None: ...

    def delete_entry(self, symbol: str) -> None: ...

    def list_symbols(self) -> set[str]: ...
```

### Implémentations
- **`JsonCatalogStore`** (dev local & tests unitaires isolés sans réseau) : un fichier `<SYMBOL>.json` par titre dans un dossier local (écriture atomique `mkstemp` + `os.replace`).
- **`GcsCatalogStore`** (`src/portfolio_tracker/gcs_catalog.py`) :
  - Utilise le même bucket privé `PORTFOLIO_GCS_BUCKET` (aucune nouvelle permission IAM : `roles/storage.objectUser` est déjà accordé).
  - Un objet par symbole : `catalog/<SYMBOL>.json` (préfixe configurable via `PORTFOLIO_GCS_CATALOG_PREFIX`, défaut `catalog`).
  - Avantages du stockage par symbole : aucune contention d'écriture entre deux titres différents, lecture directe O(1) et suppression unitaire propre (`blob.delete()`, sans jamais toucher à `preferences.json`).
  - Sélection automatique via `create_catalog_store()` (GCS si `PORTFOLIO_GCS_BUCKET` est défini, sinon local).

## 4. Job périodique de rafraîchissement (`POST /jobs/refresh-catalog`)
Nouvel endpoint dans `src/portfolio_tracker/web.py`, planifié par **Cloud Scheduler** (ex. quotidiennement ou tous les 3 jours : `0 6 */3 * *`, fuseau `Europe/Paris`) :

- **Sécurité & concurrence** :
  - Authentification stricte avec **isolation d'audience OIDC dédiée** : `/jobs/refresh-catalog` exige exclusivement `CATALOG_REFRESH_OIDC_AUDIENCE` (`https://<cloud-run-url>/jobs/refresh-catalog`) + `MONTHLY_JOB_OIDC_EMAIL` (et/ou `X-Job-Secret`, sinon `403`). Aucun repli vers `MONTHLY_JOB_OIDC_AUDIENCE` : un jeton OIDC émis pour `/jobs/monthly-run` ne peut jamais déclencher `/jobs/refresh-catalog`, et l'endpoint reste *fail-closed* (`403`) si `CATALOG_REFRESH_OIDC_AUDIENCE` est absent.
  - Verrou anti-réentrance dédié (`409 Conflict` si un rafraîchissement est déjà en cours).
- **Algorithme** :
  1. Charge `preferences.json` via `PortfolioStore` et calcule `active_symbols` = union dédupliquée de tous les symboles présents dans `profile.snapshot.positions` (`shares >= 0`) de **tous les profils**.
  2. **Purge des orphelins** : calcule `obsolete = catalog_store.list_symbols() - active_symbols` et supprime chaque objet obsolète via `catalog_store.delete_entry(symbol)`.
  3. **Rafraîchissement des actifs** : pour chaque `symbol` dans `sorted(active_symbols)` :
     - Récupère `stock = market_data.get(symbol, force_refresh=True)`.
     - **Garde-fou anti-pollution** : si `yfinance` lève `StockNotFoundError` ou `MarketDataError`, **n'appelle pas Gemini et n'écrit rien dans le bucket** (journalise l'erreur et passe au symbole suivant).
     - Appelle `evaluation = evaluator.evaluate(stock)` (évaluation intrinsèque, sans `portfolio_context`). Court-circuit immédiat en cas d'erreur d'authentification Gemini (`is_gemini_auth_error`).
     - Enregistre `CatalogEntry(symbol=symbol, stock=stock, evaluation=evaluation, updated_at=now)` dans le catalogue GCS.
  4. Renvoie un bilan JSON sanitisé (`active_count`, `updated`, `deleted`, `errors`) ; renvoie HTTP `500` si `active_symbols` est non vide et qu'aucun symbole n'a pu être mis à jour.

## 5. Comportement de `eval`, `remove` et `/jobs/monthly-run`

### Commande `eval` / `eval <SYMBOL>` (`telegram_bot.py`)
- **Cas nominal (tous les symboles présents dans le catalogue)** :
  - Restitution directe depuis `StockCatalogStore` : **0 appel Gemini**, **0 appel `yfinance`** sur les actions (seul un éventuel taux de change FX multi-devises peut solliciter `market_data`).
  - Réponse quasi instantanée (pas besoin d'accusé `⏳ Évaluation en cours...` si tous les symboles ciblés sont déjà dans le catalogue).
- **Cas cache-miss (nouvelle action ajoutée via `buy`/`watch` ou `eval <NOUVEAU_SYM>`)** :
  1. Interroge `market_data.get(symbol)` : **si `yfinance` ne renvoie rien (`StockNotFoundError` / `MarketDataError`), retourne une erreur claire à l'utilisateur sans appeler Gemini et sans rien écrire dans le bucket**.
  2. Si `yfinance` renvoie un `StockData` valide : évalue le titre via `evaluator.evaluate(stock)` (intrinsèque) et **enregistre immédiatement la `CatalogEntry` dans le bucket GCS** (`catalog_store.save_entry(...)`).
  3. Lors des cycles suivants de `/jobs/refresh-catalog` :
     - Si le symbole appartient à au moins un profil (portefeuille ou watchlist), il est automatiquement rafraîchi.
     - S'il s'agissait d'un `eval <SYM>` ponctuel hors de tous les portefeuilles/watchlists, il sera automatiquement purgé au prochain passage du job.

### Commande temporaire `seval [SYMBOL]` (comparaison / tests A/B)
- Conserve **à l'identique** le comportement historique de `eval` (avant l'étape 7) sous le nom temporaire `seval` afin de pouvoir comparer facilement les deux modes en conditions réelles :
  - **`seval`** (sans argument) : évalue en direct l'ensemble des titres du profil (toutes les positions détenues + la watchlist).
  - **`seval <SYMBOL>`** : évalue en direct un titre précis avec le contexte du profil.
  - Appelle directement `market_data` (`yfinance`) puis `evaluator.evaluate(stock, portfolio_context=...)` avec la stratégie et le poids du profil.
  - **Ne lit pas et n'écrit pas** dans le catalogue GCS (`StockCatalogStore`).
  - Conserve l'accusé de réception immédiat (`⏳ Évaluation en cours...` + `typing`) dans `get_ack_message` (et la compatibilité `PORTFOLIO_WEBHOOK_BACKGROUND_EVAL`).
  - Mentionnée dans `help` comme commande temporaire de test (`• seval [SYMBOL] — Évaluation directe en temps réel avec contexte profil (temporaire)`), destinée à être retirée une fois le mode catalogue validé.

### Synchronisation lors d'un `remove <SYMBOL>` *(étape 8)*
- Lorsqu'un utilisateur retire un titre de sa watchlist (`remove <SYMBOL>`), le handler peut vérifier si le symbole n'est plus référencé par aucun autre profil dans `preferences.json` et appeler `catalog_store.delete_entry(symbol)` en *best-effort* (la purge du job `refresh-catalog` servant de filet de sécurité garanti).

### Job mensuel (`/jobs/monthly-run`)
- Utilise le catalogue précalculé pour chaque profil (avec fallback à la volée pour tout symbole manquant), ce qui évite de recalculer plusieurs fois les mêmes titres entre profils et réduit drastiquement la durée d'exécution mensuelle.

## 6. Critères d'acceptation
- Tests unitaires isolés (`tests/test_gcs_catalog.py`, `tests/test_telegram_bot.py`, `tests/test_web.py`) vérifiant :
  - **Zéro pollution du bucket** : un symbole inexistant (`StockNotFoundError`) ou en erreur `yfinance` n'est jamais écrit dans le catalogue et ne déclenche aucun appel Gemini (ni via `eval`, ni via `/jobs/refresh-catalog`).
  - **Purge exacte** : un symbole retiré de tous les portefeuilles/watchlists est supprimé du bucket par `/jobs/refresh-catalog` ; un symbole retiré chez Alice mais encore présent chez Bob est conservé.
  - **Restitution rapide** : `eval` sur des symboles présents dans le catalogue effectue **0 appel Gemini** et calcule correctement la répartition + Top 5 priorités propre au profil.
  - **Alimentation à la volée** : `eval` sur un nouveau symbole valide (`yfinance` OK) appelle Gemini, met à jour le catalogue GCS et renvoie le rapport ; un second `eval` lit directement le catalogue.
  - **Mode temporaire `seval [SYMBOL]`** : exécute l'évaluation directe avec `portfolio_context` sans lire ni modifier le catalogue GCS, et renvoie l'accusé de réception dans `get_ack_message`.
  - **Sécurité** : `/jobs/refresh-catalog` rejette les requêtes non authentifiées (`403`), bloque la réentrance (`409`) et sanitise les erreurs.
- `python3 harness/check.py` (`ruff`, `mypy`, `pytest`) entièrement vert.
