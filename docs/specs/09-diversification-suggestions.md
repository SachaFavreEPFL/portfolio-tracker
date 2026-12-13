# Étape 10 — Propositions de diversification via Gemini (`suggest`)

## 1. Objectif
Ajouter une commande Telegram (`suggest`) qui interroge **Gemini** (avec *Google Search grounding*) pour proposer **3 nouvelles actions** absentes du portefeuille et de la watchlist, dans une logique de **diversification** cohérente avec la stratégie du profil.

La commande est strictement **en lecture seule** : elle ne modifie jamais `preferences.json`. L'utilisateur décide ensuite librement d'ajouter une proposition via `watch <SYMBOL>` ou `buy <SYMBOL> <QTY>`.

## 2. Confidentialité & minimisation des données envoyées à Gemini
Pour protéger la confidentialité patrimoniale, **aucune donnée absolue ou personnelle n'est transmise à Gemini** :
- **Interdit dans le prompt** : nombre d'actions (`shares`), PRU (`avg_cost`), liquidités (`cash`), valeur totale en devise, nom du profil (`name`), `telegram_chat_id`.
- **Autorisé dans le prompt** (strictement suffisant pour diversifier) :
  - La liste des symboles détenus avec leur **poids relatif en `%`** (ex. `NVDA (28.5%)`, `AAPL (19.2%)`), enrichie si disponible depuis le **catalogue GCS** (`CatalogEntry`) / `StockData` avec `sector`, `country`, `currency` et la dernière note globale (`score`), ou la simple liste des symboles si la valorisation/catalogue est indisponible.
  - La liste des symboles déjà suivis en **watchlist** (`shares == 0`) afin de les exclure des propositions (avec `sector` / `country` / `score` si présents dans le catalogue).
  - La stratégie textuelle du profil (`profile.strategy`) et la limite `max_position_pct`.

## 3. Contrats métier (`src/portfolio_tracker/contracts.py` & `market_data.py`)
- **Enrichissement `StockData` (`contracts.py` & `market_data.py`)** :
  - Ajouter `country: str | None = None` sur `StockData` (rétrocompatible avec les entrées déjà en cache JSON / catalogue GCS).
  - Extraire `country=_extract_optional_text(info.get("country"))` depuis `yfinance` dans `market_data.py`.
- Modèles Pydantic immuables (`ConfigDict(frozen=True)`) :

- **`SuggestPositionContext`** (contexte non confidentiel transmis pour chaque titre détenu ou en watchlist) :
  - `symbol: str` — validé via `normalize_symbol`.
  - `weight_pct: float | None = None` — poids relatif dans le portefeuille (`None` pour la watchlist ou si valorisation indisponible).
  - `sector: str | None = None` — secteur issu du catalogue / `StockData`.
  - `country: str | None = None` — pays issu du catalogue / `StockData`.
  - `currency: str | None = None` — devise de cotation.
  - `score: int | None = None` — dernière note globale issue du catalogue GCS (`StockEvaluation.score`), si disponible.
- **`DiversificationIdea`** :
  - `symbol: str` — validé et normalisé via `normalize_symbol` (`SYMBOL_PATTERN`).
  - `name: str` — nom de l'entreprise (chaîne non vide).
  - `sector: str` — secteur / axe de diversification apporté (chaîne non vide).
  - `rationale: str` — explication concise en français (normalisée et bornée à 280 caractères max).
- **`DiversificationSuggestions`** :
  - `ideas: list[DiversificationIdea]` — exactement **3** propositions distinctes (validation d'unicité des symboles et `len == 3`).
  - `model: str` — modèle Gemini utilisé.
  - `sources: list[str] = Field(default_factory=list)` — sources web issues de `groundingMetadata`.
- **`StockSuggester(Protocol)`** :
  ```python
  class StockSuggester(Protocol):
      def suggest_diversification(
          self,
          *,
          held_positions: Sequence[SuggestPositionContext],
          watchlist_positions: Sequence[SuggestPositionContext],
          strategy: str,
          max_position_pct: float,
      ) -> DiversificationSuggestions: ...
  ```

## 4. Implémentation Gemini (`src/portfolio_tracker/evaluator.py`)
Réutilise la couche HTTP sécurisée (`http_post_json`), la résolution de clé/modèle (`resolve_gemini_api_key`, `resolve_gemini_model`), `_extract_candidate_text` et `_extract_grounding_sources` :

- **Sortie structurée** : `responseMimeType: "application/json"` + `responseSchema` imposant un objet `{"ideas": [{"symbol", "name", "sector", "rationale"}]}` (3 éléments) + `tools: [{"google_search": {}}]`.
- **Garde-fous déterministes côté Python** :
  1. Construit l'ensemble `excluded_symbols` = symboles détenus $\cup$ symboles en watchlist (normalisés en majuscules).
  2. Vérifie que chaque symbole proposé est syntaxiquement valide (`normalize_symbol`), unique parmi les 3, et **absent de `excluded_symbols`**.
  3. En cas de JSON invalide, nombre d'idées $\neq 3$, doublon ou symbole déjà présent dans `excluded_symbols`, relance une tentative corrective (`max_validation_retries = 1`) en précisant l'erreur à Gemini.
  4. *(Optionnel recommandé)* Vérification rapide d'existence des tickers proposés via `MarketDataProvider` (en utilisant le cache 24h) pour signaler ou filtrer un ticker Yahoo Finance introuvable/halluciné.
- **Sécurité** : mêmes règles de masquage de `GEMINI_API_KEY` et court-circuit `is_gemini_auth_error` que `GeminiStockEvaluator`.

## 5. Commande Telegram `suggest` (`src/portfolio_tracker/telegram_bot.py` & `web.py`)
- **Usage** : `suggest` (aucun argument ; tolère `/suggest`).
- **Validation** : si des arguments sont fournis, retourne `Syntaxe attendue : suggest`.
- **Accusé de réception (`get_ack_message`)** :
  - Retourne `⏳ Recherche de 3 idées de diversification en cours...` et déclenche `sendChatAction("typing")` (compatible avec `PORTFOLIO_WEBHOOK_BACKGROUND_EVAL` sur Cloud Run).
- **Comportement** :
  1. Vérifie que `suggester` est configuré (sinon message clair invitant à vérifier `GEMINI_API_KEY`).
  2. Sépare les positions détenues (`shares > 0`) et la watchlist (`shares == 0`).
  3. Enrichit les positions détenues et la watchlist avec les entrées disponibles dans le **catalogue GCS** (`sector`, `country`, `currency`, `score`). Si des positions sont détenues, calcule les poids `%` en s'appuyant d'abord sur les cours `StockData` déjà présents dans le catalogue GCS (étape 7), avec repli sur `market_data` si un titre manque ; en cas d'erreur marché, **dégradation gracieuse** vers `weight_pct=None` sans bloquer la commande.
  4. Appelle `suggester.suggest_diversification(...)` sans transmettre aucune quantité ni montant.
  5. Formate et renvoie un message Telegram lisible listant les 3 idées :
     - Symbole, nom, secteur et justification.
     - Rappel en pied de message : `Pour suivre : watch <SYMBOL> | Pour acheter : buy <SYMBOL> <QTY>`.
- **`help`** : ajoute `• suggest — Proposer 3 nouvelles actions pour diversifier le portefeuille`.

## 6. Critères d'acceptation
- Tests unitaires isolés (`tests/test_contracts.py`, `tests/test_market_data.py`, `tests/test_evaluator.py`, `tests/test_telegram_bot.py`, `tests/test_web.py`) vérifiant :
  - **`StockData.country`** : extraction depuis `yfinance` (`info.get("country")`) et rétrocompatibilité (`None` par défaut si absent du JSON).
  - **Confidentialité** : le prompt envoyé à Gemini ne contient jamais `shares`, `avg_cost`, `cash`, `name` du profil ni `telegram_chat_id` (uniquement symboles, poids `%`, métadonnées catalogue `sector`/`country`/`currency`/`score`, stratégie et `max_position_pct`).
  - **Exclusion stricte** : toute proposition déjà dans le portefeuille ou la watchlist est rejetée et déclenche le retry de validation.
  - **Robustesse** : gestion d'un portefeuille vide (propositions basées sur `strategy`), dégradation gracieuse si `yfinance` échoue sur les poids, erreurs Gemini sanitisées (`401`/`403`/`429`/timeout).
  - **Lecture seule** : `suggest` n'appelle jamais `store.save_preferences(...)`.
  - **Webhook Cloud Run** : accusé de réception immédiat + `typing` et compatibilité `PORTFOLIO_WEBHOOK_BACKGROUND_EVAL`.
- `python3 harness/check.py` (`ruff`, `mypy`, `pytest`) entièrement vert.
