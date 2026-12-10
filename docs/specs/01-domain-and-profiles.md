# Étape 2 — Domaine métier, Multi-profils & Snapshot portefeuille

## 1. Objectif
Introduire les modèles de profils utilisateurs (`preferences.json`), de snapshot de portefeuille (`PortfolioSnapshot`), le calcul déterministe de répartition, et l'adaptation de `GeminiStockEvaluator` pour tenir compte de l'exposition réelle et de la stratégie de chaque personne.

## 2. Nouveaux contrats (`src/portfolio_tracker/contracts.py`)

### `PortfolioPosition` (BaseModel, `frozen=True`)
- `symbol: str` (normalisé en majuscules, non vide)
- `shares: float` (`Field(gt=0)` ; supporte les fractions d'actions)
- `avg_cost: float | None = None` (`Field(gt=0)` si renseigné)

### `PortfolioSnapshot` (BaseModel, `frozen=True`)
- `updated_at: datetime` (UTC)
- `positions: list[PortfolioPosition]` (sans doublon de `symbol`)
- `cash: float = 0.0` (`Field(ge=0)`)

### `AllocationLine` & `PortfolioValuation` (BaseModel, `frozen=True`)
Calculés de façon **100 % déterministe** en Python à partir de `PortfolioSnapshot` + `MarketDataProvider` :
- `AllocationLine(symbol, shares, price, market_value, weight_pct)`
- `PortfolioValuation(profile_id, total_equity_value, cash, total_value, lines)`

### `PortfolioProfile` & `PreferencesConfig` (BaseModel, `frozen=True`)
Représentation du fichier unique `preferences.json` :
- `id: str` (identifiant unique, ex. `"sacha"`)
- `name: str`
- `telegram_chat_id: str` (utilisé pour le routage et le contrôle d'accès)
- `strategy: str` (description libre de la stratégie d'investissement)
- `max_position_pct: float = 25.0` (`Field(gt=0, le=100)`)
- `watchlist: list[str]` (symboles suivis en plus des positions détenues)
- `snapshot: PortfolioSnapshot` (embarqué directement dans le profil)

### `PortfolioStore` (`Protocol`)
Interface unique pour local (JSON) et prod (GCS) sur le fichier `preferences.json` :
- `load_preferences() -> tuple[PreferencesConfig, str | int | None]` *(retourne la config complète et un jeton de version optionnel pour GCS)*
- `save_preferences(config: PreferencesConfig, *, version_token: str | int | None = None) -> None`

## 3. Règles métier

### Calcul de répartition (`portfolio_math.py`)
- Pour chaque position du snapshot, récupérer le cours via `MarketDataProvider.get(symbol)`.
- Calculer `market_value = shares * price`, puis `total_value = sum(market_value) + cash`.
- Calculer `weight_pct = (market_value / total_value) * 100` (si `total_value > 0`).
- Signaler les lignes dépassant `profile.max_position_pct`.

### Évaluation contextualisée (`evaluator.py`)
- Ajouter une méthode ou un paramètre optionnel `portfolio_context` (poids actuel du symbole dans le portefeuille, stratégie du profil, `max_position_pct`).
- Rétrocompatibilité conservée : `evaluate(stock)` sans contexte continue de fonctionner comme aujourd'hui.

### Stockage local (`JsonPortfolioStore`)
- Lecture/écriture atomique (`tempfile.mkstemp` + `os.replace`) dans `data/` (ignoré par `.gitignore`).
- Si un snapshot n'existe pas encore pour un profil, retourner un `PortfolioSnapshot` vide (0 position, `cash=0.0`).

## 4. Critères d'acceptation
- Tous les modèles rejettent les quantités négatives, doublons de symboles et `chat_id` vides.
- Les calculs de poids somment à 100 % (actions + cash) et gèrent le cas `total_value == 0`.
- `python3 harness/check.py` passe sans appel réseau réel.
