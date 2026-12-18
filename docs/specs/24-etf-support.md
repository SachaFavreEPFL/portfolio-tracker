# Étape 24 — Prise en compte des ETF (Évaluation, Suggestions & Conseils)

## 1. Objectif
Intégrer pleinement les **ETF** dans l'application (en cœur de portefeuille aux côtés du *cherry picking* sur actions individuelles), tant dans l'analyse fondamentale que dans les suggestions (`suggest`) et plans d'action (`advise`).

## 2. Contrats & Profil utilisateur (`contracts.py` + Frontend)
- **`PortfolioProfile`** :
  - Ajouter `include_etfs: bool = True` (précoché par défaut à l'inscription et modifiable dans *Conseils & Alertes*).
- **`StockData`** :
  - Ajouter `quote_type: Literal["EQUITY", "ETF"] | None = None` (renseigné automatiquement par `YFinanceMarketDataProvider` depuis `info.get("quoteType")`, avec repli `None` pour les anciens documents).
- **Frontend** :
  - Case à cocher / interrupteur *"Inclure des propositions d'ETF (diversification)"* dans le formulaire d'inscription (`LoginOnboardingPage.tsx`, précoché) et dans les réglages du profil (`AdvisorySettingsPage.tsx`).
  - Badge discret `ETF` sur les lignes concernées dans *Portefeuille* et *Actions & Eval*.

## 3. Adaptation de Gemini (`src/portfolio_tracker/evaluator.py`)
- **`evaluate(stock)`** :
  - Si `stock.quote_type == "ETF"`, adapter le prompt d'évaluation afin de noter l'ETF sur des critères pertinents (indice suivi, diversification géographique/sectorielle, frais/TER, encours/liquidité, risques macro) plutôt que sur des métriques d'entreprise individuelle (PER, Free Cash Flow).
  - Conserver le même contrat de sortie `StockEvaluation` (score 0–100, 4 sous-scores 0–25, verdict, synthèse, forces, risques).
- **`suggest_diversification(...)`** :
  - Recevoir `include_etfs: bool` et le `quote_type` des positions détenues/suivies.
  - Si `include_etfs=True` : autoriser le mix **actions + ETF** et encourager au moins 1 ETF pertinent pour combler les trous de diversification (géographique, sectorielle ou cœur de portefeuille).
  - Si `include_etfs=False` : proposer exclusivement des actions individuelles (`EQUITY`).
- **`advise_portfolio(...)`** :
  - Recevoir `include_etfs: bool` et le `quote_type` des positions.
  - Intégrer les ETF existants dans le diagnostic global (ex. approche *Core-Satellite* : cœur ETF + satellites actions) et proposer des actions `INITIER` / `RENFORCER` / `DIVERSIFIER` sur des ETF si `include_etfs=True`.

## 4. Critères d'acceptation
- `YFinanceMarketDataProvider` détecte correctement `EQUITY` vs `ETF` sur `quoteType`.
- `include_etfs` vaut `True` par défaut à l'inscription et est modifiable via `PATCH /api/profile`.
- Les prompts Gemini d'évaluation, `suggest` et `advise` s'adaptent explicitement au `quote_type` et à `include_etfs`.
- `python3 harness/check.py` et `npm run build` verts.
