# Étape 10 — Alertes passives d'évolution (`alerts`)

## 1. Objectif
Surveiller passivement l'évolution des actions lors du rafraîchissement périodique du catalogue global (`POST /jobs/refresh-catalog`, étape 7) — **sans aucun appel Gemini ni `yfinance` supplémentaire** — et envoyer automatiquement sur Telegram des alertes ciblées et non intrusives aux **possesseurs** (`shares > 0`) et aux ***watchers*** (`shares == 0`).

## 2. Configuration par profil (`src/portfolio_tracker/contracts.py`)
Ajout d'un bloc optionnel `alerts: AlertSettings` sur `PortfolioProfile` (valeurs par défaut activées, 100 % rétrocompatible avec les `preferences.json` existants) :

```python
class AlertSettings(BaseModel):
    """Paramètres d'alertes passives d'un profil."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    enabled: bool = True
    score_delta_threshold: int = Field(default=10, ge=1, le=100)
    price_change_pct_threshold: float = Field(default=8.0, gt=0, le=100)
    near_52w_margin_pct: float = Field(default=5.0, ge=0, le=50)
    cooldown_hours: int = Field(default=72, ge=0)
    notify_overweight: bool = True
```

Et contrats d'alertes immuables :
- **`AlertKind`** (`Literal`) : `"VERDICT_UPGRADE"`, `"VERDICT_DOWNGRADE"`, `"SCORE_SURGE"`, `"SCORE_DROP"`, `"PRICE_SURGE"`, `"PRICE_DROP"`, `"NEAR_52W_LOW"`, `"NEAR_52W_HIGH"`, `"OVERWEIGHT"`.
- **`StockAlert`** (`BaseModel`, `frozen=True`) : `symbol`, `kind: AlertKind`, `title: str`, `detail: str`.
- **`AlertStateStore`** (`Protocol`) : lecture/écriture de l'historique d'envoi par profil (`alerts/state/<profile_id>.json` sur GCS, ou fichier local en dev/tests) pour appliquer le cooldown anti-spam.

## 3. Règles de détection (`src/portfolio_tracker/alerts.py`)
Module métier pur et déterministe (100 % testable sans réseau) qui compare `previous: CatalogEntry | None` et `current: CatalogEntry` :

- Si `previous is None` (première entrée d'un titre dans le catalogue) : **aucune alerte de variation** (`VERDICT_*`, `SCORE_*`, `PRICE_*`) afin d'éviter le bruit à l'initialisation.

### Matrice de ciblage Possesseur (`shares > 0`) vs *Watcher* (`shares == 0`)

| Événement détecté | Condition | Possesseur | *Watcher* |
| --- | --- | :---: | :---: |
| **Passage à `ACHAT`** (`VERDICT_UPGRADE`) | `prev.verdict != "ACHAT"` et `curr.verdict == "ACHAT"` | Oui *(si sous `max_position_pct`)* | **Oui** |
| **Passage à `VENDRE`** (`VERDICT_DOWNGRADE`) | `prev.verdict != "VENDRE"` et `curr.verdict == "VENDRE"` | **Oui** | Non |
| **Forte hausse de note** (`SCORE_SURGE`) | `curr.score - prev.score >= score_delta_threshold` | **Oui** | **Oui** |
| **Forte baisse de note** (`SCORE_DROP`) | `prev.score - curr.score >= score_delta_threshold` | **Oui** | Non |
| **Forte hausse de cours** (`PRICE_SURGE`) | `Δprice % >= +price_change_pct_threshold` | **Oui** | Non |
| **Forte baisse de cours** (`PRICE_DROP`) | `Δprice % <= -price_change_pct_threshold` | **Oui** | **Oui** *(point d'entrée)* |
| **Proche du plus bas 52 sem.** (`NEAR_52W_LOW`) | `price <= fifty_two_week_low * (1 + margin)` | **Oui** | **Oui** |
| **Proche du plus haut 52 sem.** (`NEAR_52W_HIGH`) | `price >= fifty_two_week_high * (1 - margin)` | **Oui** | Non |
| **Surpondération** (`OVERWEIGHT`) | `weight_pct > profile.max_position_pct` (`notify_overweight=True`) | **Oui** | Non |

## 4. Anti-spam & formatage Telegram
- **Cooldown par clé `(symbol, kind)`** :
  - Une alerte déjà envoyée pour ce profil il y a moins de `cooldown_hours` heures est ignorée.
  - Les transitions de verdict (`VERDICT_UPGRADE` / `VERDICT_DOWNGRADE`) ne se déclenchent que lors d'un changement effectif entre `previous` et `current`.
- **Regroupement** :
  - Pour un passage donné de `/jobs/refresh-catalog`, toutes les alertes déclenchées pour un profil sont regroupées dans **un seul message Telegram synthétique** (`🔔 Alertes portefeuille — <Nom>`), découpé automatiquement si > 4096 caractères.
  - Si aucune alerte n'est déclenchée pour un profil, **aucun message n'est envoyé** (silence par défaut).

## 5. Intégration (`web.py` & `telegram_bot.py`)
- **`POST /jobs/refresh-catalog`** (`src/portfolio_tracker/web.py`) :
  1. Avant d'écraser `catalog/<SYMBOL>.json`, conserve l'entrée précédente `previous_entries[symbol]`.
  2. Après mise à jour du catalogue, évalue les règles d'alertes pour chaque profil dont `profile.alerts.enabled` est `True` (en calculant les poids `%` depuis le catalogue pour `OVERWEIGHT`).
  3. Envoie les alertes Telegram et met à jour `AlertStateStore`.
  4. **Résilience** : un échec d'envoi Telegram sur un profil est journalisé en `WARNING` et remonté dans le bilan JSON sans faire échouer le rafraîchissement du catalogue.
- **Commande Telegram `alerts`** (`src/portfolio_tracker/telegram_bot.py`) :
  - `alerts` : affiche si les alertes sont activées et les seuils courants du profil.
  - `alerts on` / `alerts off` : active ou désactive `profile.alerts.enabled` et sauvegarde `preferences.json`.

## 6. Évolutions prévues en V2 (hors périmètre V1)
- Seuils de prix personnalisés par utilisateur via Telegram (ex. `alert NVDA < 110`).
- Job dédié `yfinance`-only plus fréquent (ex. ouverture/clôture boursière, sans appel Gemini) pour des alertes prix plus réactives.

## 7. Critères d'acceptation
- Tests unitaires isolés (`tests/test_alerts.py`, `tests/test_web.py`, `tests/test_telegram_bot.py`) vérifiant :
  - Ciblage exact possesseur vs *watcher* pour chaque `AlertKind` (ex. pas de `VENDRE` ni `OVERWEIGHT` pour un *watcher*).
  - Aucune alerte de variation lorsque `previous is None` (initialisation).
  - Respect du cooldown (`cooldown_hours`) et absence de doublon entre deux runs rapprochés.
  - Regroupement en un seul message Telegram par profil et silence complet lorsqu'aucune règle ne déclenche.
  - Isolation des pannes : un échec Telegram ne fait pas échouer `/jobs/refresh-catalog`.
  - Commandes Telegram `alerts`, `alerts on`, `alerts off` + rétrocompatibilité des `preferences.json` sans clé `alerts`.
- `python3 harness/check.py` (`ruff`, `mypy`, `pytest`) entièrement vert.
