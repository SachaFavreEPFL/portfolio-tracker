# Étape 12 — Rafraîchissement journalier découplé du catalogue (`yfinance` vs Gemini)

## 1. Objectif
Passer `POST /jobs/refresh-catalog` sur un rythme **journalier** tout en **divisant le coût Gemini** et en **augmentant la réactivité** lors de vrais mouvements de marché :
1. **Découpler `yfinance` (gratuit) et Gemini (payant)** : chaque jour, le job récupère les cours frais via `yfinance`, mais n'appelle Gemini (`evaluator.evaluate`) que si un titre a vraiment besoin d'être réévalué.
2. **Règle unique, simple et prévisible** : pas de seuils différenciés par profil ou par taille de ligne ; une seule règle globale s'applique uniformément à tout le catalogue.
3. **Préparation directe pour l'étape 14 ([`13-passive-alerts.md`](13-passive-alerts.md))** :
   - Dès qu'un cours bouge significativement, la réévaluation Gemini est déclenchée **le jour même** (au lieu d'attendre plusieurs jours), ce qui permet aux alertes de variation de notation/verdict (`VERDICT_*`, `SCORE_*`) **et/ou** de cours (`PRICE_*`, `NEAR_52W_*`, `OVERWEIGHT`) de réagir immédiatement.
   - Les jours calmes, aucun appel Gemini n'est émis, mais le `fresh_stock` du jour restera exploitable en mémoire pour les alertes marché (`NEAR_52W_*`, `OVERWEIGHT`) lors de l'étape 14.

## 2. Configuration globale (`src/portfolio_tracker/web.py` / env)
Aucune modification de `CatalogEntry` ni de `PortfolioProfile` :
- `CatalogEntry.updated_at` reste exclusivement la date de la dernière évaluation Gemini.
- `CatalogEntry.stock` reste le snapshot de données marché au moment de cette évaluation Gemini (et sert donc directement de cours de référence pour mesurer l'écart de prix).

Paramètres globaux (constantes avec surcharge optionnelle par variables d'environnement) :
- `CATALOG_GEMINI_MAX_AGE_DAYS = 7` (env `PORTFOLIO_CATALOG_MAX_AGE_DAYS`, défaut `7` jours) : durée maximale avant réévaluation Gemini systématique.
- `CATALOG_GEMINI_PRICE_DELTA_PCT = 5.0` (env `PORTFOLIO_CATALOG_PRICE_DELTA_PCT`, défaut `5.0` %) : variation absolue de cours depuis la dernière évaluation Gemini déclenchant une réévaluation anticipée.

## 3. Règle de décision (`should_refresh_gemini`)
Fonction pure et déterministe (100 % testable unitairement) prenant `(existing: CatalogEntry | None, fresh_stock: StockData, now: datetime, max_age_days: int, price_delta_pct: float) -> tuple[bool, str]` :

1. **`existing is None`** → `(True, "missing")` *(nouveau titre dans le catalogue)*.
2. **`now - existing.updated_at >= timedelta(days=max_age_days)`** → `(True, "ttl_expired")` *(évaluation vieille d'au moins 7 jours)*.
3. **Variation de cours ≥ seuil** :
   - Si `existing.stock.price > 0` et `abs(fresh_stock.price - existing.stock.price) / existing.stock.price * 100 >= price_delta_pct` → `(True, "price_delta")`.
4. **Sinon** → `(False, "fresh")` *(0 appel Gemini)*.

## 4. Intégration dans `POST /jobs/refresh-catalog` (`src/portfolio_tracker/web.py`)
Pour chaque `symbol` dans `sorted(active_symbols)` :
1. Lit `existing = catalog_store.get_entry(symbol)` avant mise à jour.
2. Appelle `fresh_stock = market_data.get(symbol, force_refresh=True)` (validation `yfinance` inchangée : si erreur, aucun appel Gemini ni écriture).
3. Évalue `needs_gemini, reason = should_refresh_gemini(existing, fresh_stock, now=now, ...)`.
4. **Si `needs_gemini` est `True`** :
   - Appelle `evaluation = evaluator.evaluate(fresh_stock)` (avec `google_search` grounding conservé).
   - Sauvegarde `current_entry = CatalogEntry(symbol=symbol, stock=fresh_stock, evaluation=evaluation, updated_at=now)` dans `catalog_store`.
   - *(Préparation étape 14)* : ce `current_entry` avec `previous=existing` servira d'entrée au moteur d'alertes (notation/verdict **et** cours).
5. **Si `needs_gemini` est `False`** :
   - **0 appel Gemini**, **0 écriture dans `catalog_store`** (`existing.updated_at` et `existing.evaluation` restent intacts).
   - Construit en mémoire `daily_view = CatalogEntry(symbol=symbol, stock=fresh_stock, evaluation=existing.evaluation, updated_at=existing.updated_at)` pour la valorisation du bilan et, à l'étape 14, pour les règles purement marché (`NEAR_52W_LOW`, `NEAR_52W_HIGH`, `OVERWEIGHT`).
6. **Bilan JSON enrichi** :
   - Conserve les compteurs existants et ajoute la visibilité sur les économies réalisées : `gemini_updated` (détail `missing`, `ttl_expired`, `price_delta`), `gemini_skipped` (`fresh`), `deleted`, `errors`.
   - Note : un run où `active_symbols` est non vide et tous les symboles sont `fresh` (`gemini_skipped == active_count`, `errors == []`) renvoie bien **HTTP `200`** (ne pas traiter `updated == 0` comme une erreur HTTP `500` si les titres étaient simplement à jour).

## 5. Articulation avec l'étape 14 ([`13-passive-alerts.md`](13-passive-alerts.md))
- **Alertes de notation/verdict (`VERDICT_UPGRADE`, `VERDICT_DOWNGRADE`, `SCORE_SURGE`, `SCORE_DROP`)** : se déclenchent dès qu'une réévaluation Gemini a eu lieu (au bout de 7 jours ou dès que le cours bouge de ±5 %).
- **Alertes de variation de cours (`PRICE_SURGE`, `PRICE_DROP`, défaut 8 %)** : comme 8 % > 5 %, toute variation de ≥ 8 % déclenche automatiquement la réévaluation Gemini le jour même ; `previous.stock.price` (cours de la dernière analyse Gemini) et `current.stock.price` (cours du jour) produisent donc à la fois l'alerte prix **et** une note/verdict fraîchement recalculée.
- **Alertes de niveaux (`NEAR_52W_LOW`, `NEAR_52W_HIGH`, `OVERWEIGHT`)** : évaluées chaque jour avec `fresh_stock` même sans appel Gemini.
- **Planification Cloud Scheduler** : passage du cron `/jobs/refresh-catalog` à un rythme **journalier** (ex. `0 6 * * *` ou après clôture US `0 23 * * 1-5`, fuseau `Europe/Paris`).

## 6. Critères d'acceptation
- Tests unitaires isolés (`tests/test_web.py` et module de décision) vérifiant :
  - `should_refresh_gemini` sur les 4 cas : `existing is None`, âge ≥ 7 jours, `|Δprix| >= 5 %` (à la hausse et à la baisse), et titre calme (`< 7 jours` et `< 5 %`).
  - Sur un titre calme, **0 appel `evaluator.evaluate`** et `catalog_store.save_entry` non appelé (l'`updated_at` d'origine est préservé).
  - Un run où tous les titres sont `fresh` (`gemini_skipped > 0`, `gemini_updated == 0`, `errors == []`) retourne HTTP `200`.
  - En cas de déclenchement sur écart de prix (`>= 5 %`), Gemini est appelé et `CatalogEntry` est mis à jour avec `fresh_stock` et la nouvelle évaluation.
- `python3 harness/check.py` (`ruff`, `mypy`, `pytest`) entièrement vert.
