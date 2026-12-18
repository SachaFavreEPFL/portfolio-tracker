# Étape 19 — Recherche d'action découplée (`yfinance` vs Gemini) & Correctifs UI mobile

## 1. Objectif
Séparer la **recherche rapide de cours/données marché (`yfinance`)** de l'**analyse IA complète (Gemini)**, et corriger les problèmes d'affichage sur mobile dans l'onglet *Actions & Eval*.

## 2. Backend — Endpoint de recherche marché sans Gemini (`src/portfolio_tracker/web.py`)
- Ajouter un endpoint authentifié **`POST /api/stocks/{symbol}/search`** (ou `GET /api/stocks/{symbol}` avec mise à jour marché) :
  1. Valide et normalise `symbol` via `normalize_symbol`.
  2. Appelle `_get_market_data().get(normalized)` pour récupérer les données marché à jour (`StockData` : nom, cours, devise, secteur, PER, capitalisation, plus haut/bas 52 sem., etc.).
  3. Met à jour l'entrée dans le catalogue (`market_updated_at = now`, `stock = fresh_stock`) tout en **conservant intacte l'éventuelle `evaluation` existante** (aucun appel Gemini, aucune consommation du cooldown IA).
  4. Retourne `{ symbol, stock, market_updated_at, evaluation, evaluation_updated_at }` (`evaluation` vaut `null` si le titre n'a jamais été analysé par Gemini).
- **`POST /api/eval/{symbol}`** :
  - Continue de mettre à jour les données `yfinance` et de lancer/rafraîchir l'analyse Gemini (avec cooldown IA et mise en cache catalogue), avec une option éventuelle `?force=true` ou réévaluation si l'entrée catalogue est expirée.

## 3. Frontend (`frontend/src/pages/StockDetailPage.tsx` & `Navigation.tsx`)

### Bouton « Rechercher » puis bouton « Analyser »
- La barre de recherche principale utilise le bouton **"Rechercher"** :
  - Appelle `api.searchStock(symbol)` (rapide, gratuit en quota Gemini).
  - Affiche immédiatement la fiche marché du titre (symbole, nom, cours, devise, secteur, boutons d'opérations rapides Acheter / Vendre / Suivre / Retirer).
  - Si une évaluation catalogue existe déjà, l'affiche avec sa date.
- Un bouton dédié **"Analyser (IA)"** (ou **"Mettre à jour l'analyse IA"** si une évaluation existe déjà) est affiché sur la fiche et appelle `POST /api/eval/{symbol}`.

### Correction du bug d'écartement de la barre de navigation inférieure sur mobile
- Garantir qu'aucun contenu de `StockDetailPage` (tableaux, longs noms, badges, URLs) ne déborde horizontalement du viewport :
  - Ajouter `overflow-x-hidden` sur le conteneur `<main>` dans `App.tsx` et `min-w-0` sur les conteneurs flex/grid de `StockDetailPage.tsx` et `Navigation.tsx`.
  - Verrouiller la barre de navigation inférieure mobile (`fixed bottom-0 left-0 right-0 w-full max-w-full`).

### Sources IA repliées par défaut
- Dans `StockDetailPage.tsx`, remplacer l'affichage permanent de la liste des sources par un bloc dépliable (état `showSources` à `false` par défaut) :
  - Bouton sobre : `Sources (N)` avec icône chevron.
  - La liste des liens cliquables ne se déploie que lorsque l'utilisateur clique dessus (avec `break-all` / `truncate` pour éviter tout débordement mobile).

## 4. Critères d'acceptation
- Cliquer sur **Rechercher** met à jour les données `yfinance` sans appeler Gemini ni déclencher le cooldown 429.
- Cliquer sur **Analyser (IA)** lance l'évaluation Gemini et met à jour les données.
- Sur viewport mobile (ex. 375px), la barre inférieure reste parfaitement alignée et stable lors d'une recherche ou de l'ouverture des sources.
- Les sources sont masquées par défaut et s'affichent au clic.
- `python3 harness/check.py` et `npm run build` verts.
