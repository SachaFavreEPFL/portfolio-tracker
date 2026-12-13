# Étape 8 — Qualité des analyses Gemini et suppression du Top 5 priorités

## 1. Objectif
Recentrer le bilan Telegram à **100 % sur la qualité, la stabilité et la lisibilité des analyses Gemini**, en conservant un équilibre strict **50 % fondamentaux/valorisation + 50 % actualité récente/risques** :
1. **Suppression de la section « Top 5 priorités »** *(fait)* : élimine les biais mécaniques des formules score × poids.
2. **Scoring décomposé en 4 sous-scores explicites (`0-25` chacun)** : supprime le score « boîte noire » sujet aux écarts subjectifs de 20 points entre pairs, tout en calculant le score total de façon déterministe en Python.
3. **Enrichissement léger de `StockData` (`yfinance`)** : fournit le contexte sectoriel et cash-flow de base sans remplacer la lecture de l'actualité Google Search, qui reste prioritaire en cas d'inflexion.
4. **Stabilité et vérifiabilité** : `temperature: 0.2`, alerte log si `sources` (grounding web) est vide, et fiche détaillée sur `eval <SYMBOL>`.

---

## 2. Suppression du Top 5 priorités (`src/portfolio_tracker/telegram_bot.py`) *(fait)*
- La section `🏆 Top 5 priorités` et les helpers associés (`compute_target_weight_pct`, `select_buy_priorities`) sont retirés de `format_portfolio_report`.
- Le bilan complet affiche uniquement :
  1. La répartition du portefeuille (`format_portfolio_display`) avec alertes d'exposition `⚠️`.
  2. La liste `🧠 Analyses Gemini :` triée par score décroissant puis symbole alphabétique.
  3. L'éventuelle section `⚠️ Symboles en erreur :`.

---

## 3. Contrats métier rétrocompatibles (`src/portfolio_tracker/contracts.py`)

### 3.1 Enrichissement léger de `StockData`
Ajout de 5 champs optionnels (tous `= None` par défaut pour préserver 100 % de rétrocompatibilité avec le cache local et les objets `catalog/<SYMBOL>.json` déjà sur GCS) :
- `sector: str | None = None`
- `free_cash_flow: float | None = None`
- `operating_cash_flow: float | None = None`
- `return_on_equity: float | None = None`
- `earnings_growth: float | None = None`

### 3.2 Décomposition du score (`EvaluationBreakdown`)
Nouveau modèle Pydantic immuable (`ConfigDict(frozen=True)`) :
```python
class EvaluationBreakdown(BaseModel):
    """Décomposition explicite du score en 4 piliers de 0 à 25."""

    model_config = ConfigDict(frozen=True)

    fundamentals: int = Field(ge=0, le=25)
    valuation: int = Field(ge=0, le=25)
    catalysts_news: int = Field(ge=0, le=25)
    risks_news: int = Field(ge=0, le=25)
```
- Ajout d'un champ optionnel `breakdown: EvaluationBreakdown | None = None` sur `StockEvaluation` (optionnel pour relire sans casser les anciennes `CatalogEntry` GCS jusqu'au prochain refresh).
- Rejeter les booléens (`isinstance(v, bool)`) sur les 4 champs de `EvaluationBreakdown`, comme sur `StockEvaluation.score`.
- Si `breakdown is not None`, un `model_validator(mode="after")` vérifie que `self.score == breakdown.fundamentals + breakdown.valuation + breakdown.catalysts_news + breakdown.risks_news`.

---

## 4. Données marché (`src/portfolio_tracker/market_data.py`)
Dans `YFinanceMarketDataProvider._extract_stock_data` (ou équivalent), extraire de `ticker.info` de manière défensive (`None` si absent/invalide/non fini) :
- `sector` (`info.get("sector")`, chaîne non vide nettoyée)
- `free_cash_flow` (`info.get("freeCashflow")`)
- `operating_cash_flow` (`info.get("operatingCashflow")`)
- `return_on_equity` (`info.get("returnOnEquity")`)
- `earnings_growth` (`info.get("earningsGrowth")`)

---

## 5. Évaluation Gemini (`src/portfolio_tracker/evaluator.py`)

### 5.1 Schéma JSON et calcul déterministe du score
- Ajouter `breakdown` (objet requis avec `fundamentals`, `valuation`, `catalysts_news`, `risks_news`, chacun `INTEGER` `0..25`) dans `_EVALUATION_RESPONSE_SCHEMA`.
- Côté Python, après décodage JSON :
  - Valider les 4 sous-scores (`0..25`, non booléens).
  - Calculer `computed_score = fundamentals + valuation + catalysts_news + risks_news` et l'utiliser comme score de référence (ou rejeter en retry si le `score` renvoyé par Gemini diverge de `computed_score`, afin d'éviter toute contradiction entre `verdict`, `score` et `breakdown`).
  - Vérifier la cohérence stricte avec `expected_verdict_for_score(computed_score)`.

### 5.2 Calibration du prompt (`_build_evaluation_prompt`)
Conserver les règles d'arbitrage existantes et structurer la notation autour des 4 piliers (50 % fondamentaux/valorisation, 50 % actualité/risques) :
1. **`fundamentals` (0-25)** : qualité du modèle économique, moat, marges, solidité du bilan (contextualisés par `sector`).
2. **`valuation` (0-25)** : attractivité du `PER fwd` rapporté au secteur et aux perspectives actuelles.
3. **`catalysts_news` (0-25)** : **actualité positive & dynamique récente** issue de Google Search (derniers résultats trimestriels, guidance, carnet de commandes, lancements produits/IA/M&A).
4. **`risks_news` (0-25)** : **maîtrise des risques récents & structurels** issus de Google Search (25 = risques très faibles, 0 = risque critique non résolu : gouvernance, contrôle interne, antitrust, géopolitique, pression FCF/CapEx, exécution).
- Rappeler explicitement que les chiffres `yfinance` peuvent avoir du retard et que **l'actualité récente prime en cas d'inflexion**.
- Conserver les 3 garde-fous : distinction CapEx d'infrastructure volontaire vs détérioration structurelle du FCF (barème homogène entre pairs), signalement des `PER fwd` atypiques (`< 10x` sur valeur de croissance) dans `risks`, et exigence d'asymétrie positive pour `ACHAT` opportuniste (`70-74`).

### 5.3 Stabilité & vérification du grounding
- Ajouter `"temperature": 0.2` dans `generationConfig` (configurable via paramètre optionnel `temperature: float = 0.2` sur `GeminiStockEvaluator`, borné `0.0 <= temperature <= 2.0`).
- Si `sources` extrait de `groundingMetadata` est vide, journaliser un `logger.warning("Aucune source Google Search retournée par Gemini pour %s.", stock.symbol)`.

---

## 6. Fiche détaillée sur `eval <SYMBOL>` (`src/portfolio_tracker/telegram_bot.py`)
- **`eval` (portefeuille complet)** : reste compact (**1 ligne par action** dans `🧠 Analyses Gemini :`, inchangé).
- **`eval <SYMBOL>` (un seul titre explicitement demandé)** : enrichir l'affichage de l'analyse avec :
  - La ligne habituelle `{emoji} {symbol} — {verdict} ({score}/100) : {comment}`
  - Si `evaluation.breakdown is not None` : une ligne lisible des 4 sous-scores, ex. :
    `📊 Détail : Fondamentaux {f}/25 | Valorisation {v}/25 | Actualité {c}/25 | Risques {r}/25`
  - `📝 Synthèse : {evaluation.summary}`
  - `✅ Points forts :` (puces `• ...` si non vide)
  - `⚠️ Risques :` (puces `• ...` si non vide)
  - Si `not evaluation.sources` : une note discrète `ℹ️ Aucune source web récente citée.`

---

## 7. Critères d'acceptation
- **`tests/test_portfolio_domain.py` / `tests/test_market_data.py`** :
  - Rétrocompatibilité de `StockData` et `StockEvaluation` (désérialisation JSON sans les nouveaux champs).
  - Validation `EvaluationBreakdown` (bornes `0..25`, rejet des booléens, cohérence `score == somme(breakdown)`).
  - Extraction défensive des 5 nouveaux champs `yfinance` (`sector`, `free_cash_flow`, `operating_cash_flow`, `return_on_equity`, `earnings_growth`).
- **`tests/test_evaluator.py`** :
  - Vérification de `temperature: 0.2` et du schéma `breakdown` dans le payload Gemini.
  - Vérification du calcul/validation du score depuis `breakdown` (y compris retry en cas de somme incohérente ou hors bornes).
  - Vérification du `WARNING` journalisé lorsque `groundingMetadata` ne retourne aucune source.
  - Vérification des consignes 4 piliers et priorité à l'actualité dans `_build_evaluation_prompt`.
- **`tests/test_telegram_bot.py`** :
  - `eval` global reste compact (pas de fiche détaillée ni de Top 5).
  - `eval <SYMBOL>` affiche les 4 sous-scores (si présents), `summary`, `strengths`, `risks`, et la mention d'absence de sources si `sources == []`, tout en restant rétrocompatible si `breakdown is None`.
- `python3 harness/check.py` (`ruff`, `mypy`, `pytest`) entièrement vert.
