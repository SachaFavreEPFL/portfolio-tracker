# Étape 11 — Conseil global d'amélioration du portefeuille (`advise`)

## 1. Objectif et rôle de la fonction
Ajouter une commande Telegram (`advise` / `/advise`) qui analyse le portefeuille dans sa globalité afin de proposer des **actions concrètes pour l'améliorer**, sans se limiter aux titres hors portefeuille (contrairement à `suggest`).

Selon la situation du portefeuille, sa stratégie (`profile.strategy`) et les notes/valorisations récentes, `advise` peut recommander de manière équilibrée :
- **Renforcer** une ligne déjà détenue (`shares > 0`) jugée attractive et sous-pondérée ou présentant un bon couple rendement/risque.
- **Alléger / rééquilibrer** une ligne existante (ex. dépassement de `max_position_pct`, concentration sectorielle excessive, ou dégradation de la thèse / note).
- **Initier (ou activer depuis la watchlist)** une position absente du portefeuille (ou déjà suivie en watchlist avec `shares == 0`) pour combler un manque sectoriel ou géographique.
- **Diversifier** avec un nouveau titre si aucune ligne existante ni watchlist ne couvre un besoin clé.

La commande est strictement **en lecture seule** : elle ne modifie jamais `preferences.json`. L'utilisateur applique ensuite librement les recommandations via `buy`, `sell` ou `watch`.

---

## 2. Différence avec `suggest` et `eval`
| Commande | Périmètre | Rôle |
| --- | --- | --- |
| `eval` | Titre par titre | Note et thèse d'investissement d'une action (avec poids actuel en contexte). |
| `suggest` | Strictement **hors portefeuille & watchlist** | Découvrir 3 nouvelles idées pour diversifier. |
| **`advise`** | **Portefeuille global** (détenu + watchlist + nouvelles idées si besoin) | Diagnostiquer les déséquilibres (concentration, secteurs, pays, qualité des notes) et proposer les meilleures décisions d'amélioration (renforcement, allègement, initiation, diversification). |

---

## 3. Confidentialité & minimisation des données envoyées à Gemini
Mêmes garanties strictes que pour `suggest` : **aucune donnée absolue ou personnelle** n'est transmise à Gemini.
- **Interdit dans le prompt** : nombre d'actions (`shares`), PRU (`avg_cost`), liquidités (`cash`), valeur totale en devise, nom du profil (`name`), `telegram_chat_id`.
- **Autorisé dans le prompt** :
  - Stratégie du profil (`profile.strategy`) et limite `max_position_pct`.
  - Répartition agrégée calculée en Python (poids par secteur, par pays, par devise, nombre de lignes, alertes de dépassement `exceeds_max_weight`).
  - Liste des positions détenues avec leur **poids relatif en `%`**, `sector`, `country`, `currency`, `score`, `verdict` et résumé court issus du catalogue GCS / `StockData`.
  - Liste des titres en **watchlist** (`shares == 0`) avec leurs métadonnées catalogue (`sector`, `country`, `score`, `verdict`).

---

## 4. Contrats et architecture envisagés (`contracts.py` & `evaluator.py`)
- **`AdviseActionType`** : `RENFORCER` | `ALLEGER` | `INITIER` | `DIVERSIFIER` (ou équivalent structuré).
- **`PortfolioAdviceItem`** (modèle Pydantic `frozen=True`) :
  - `action`: type d'action recommandée (`RENFORCER`, `ALLEGER`, `INITIER`, `DIVERSIFIER`).
  - `symbol`: symbole boursier validé via `normalize_symbol`.
  - `name`: nom de l'entreprise.
  - `sector`: secteur concerné.
  - `allocation_pct`: `float | None = None` — part du budget à allouer (uniquement lorsque `advise <MONTANT>` est utilisé ; somme des recommandations d'achat = `100 %`).
  - `rationale`: justification concise en français (reliée au portefeuille actuel : poids, concentration, note/valorisation ou diversification).
- **`PortfolioAdvice`** :
  - `diagnosis`: **une brève phrase** en français (bornée, ex. `240` caractères max) expliquant directement ce qui ne va pas et ce qu'il faut améliorer dans le portefeuille (concentrations excessives, manques sectoriels/géographiques, lignes dégradées ou surpondérées).
  - `recommendations`: liste ordonnée et bornée de recommandations prioritaires (ex. 3 à 5).
  - `budget_amount`: `float | None = None` — montant optionnel saisi par l'utilisateur.
  - `model` et `sources` (`groundingMetadata`).
- **`StockAdvisor(Protocol)`** : interface dédiée (implémentée par `GeminiStockEvaluator.advise_portfolio(...)`).
- **Garde-fous déterministes côté Python** :
  - Vérifier la cohérence entre `action` et l'état réel du portefeuille :
    - `RENFORCER` / `ALLEGER` uniquement pour un symbole déjà détenu (`shares > 0`).
    - `INITIER` pour un symbole en watchlist ou absent du portefeuille (`DIVERSIFIER` si nouveau).
  - **Mode budget (`advise <MONTANT>`)** :
    - Gemini fournit des `allocation_pct` (somme normalisée ou vérifiée à 100 % sur les lignes d'achat/renforcement/initiation ; `ALLEGER` exclu de l'allocation ou non proposé si objectif = déployer du cash).
    - **Calcul déterministe en Python** du montant exact alloué par action (`budget_amount * allocation_pct / 100`) et, si le cours est disponible dans le catalogue/`yfinance`, estimation indicative du nombre d'actions.
  - Rejeter les doublons de symboles et relancer une tentative corrective (`max_validation_retries = 1`) en cas d'incohérence.
  - Valider les éventuels nouveaux tickers via `MarketDataProvider` (sans bloquer si connu du catalogue).

---

## 5. Commande Telegram (`telegram_bot.py` & `web.py`)
- **Usage** : `advise` ou `advise <MONTANT>` (ex. `advise 2000`, tolère `/advise`).
- **Validation** : si le montant est invalide (`<= 0` ou non numérique) ou s'il y a plus d'un argument, retourne `Syntaxe attendue : advise [MONTANT]`.
- **Accusé de réception (`get_ack_message`)** : `⏳ Analyse globale du portefeuille et préparation des conseils en cours...` + `typing` (compatible `PORTFOLIO_WEBHOOK_BACKGROUND_EVAL`).
- **Restitution** :
  1. **En-tête diagnostic** : la brève phrase expliquant ce qu'il faut améliorer / ce qui déséquilibre le portefeuille (ex. *« Trop exposé à la Tech US (37 %) et sans couverture Utilities/Japon, avec une ligne fragilisée (NVDA). »*).
  2. Liste des recommandations avec icône d'action (`➕ RENFORCER`, `➖ ALLÉGER`, `🆕 INITIER / DIVERSIFIER`) et justification.
  3. **Si `<MONTANT>` fourni** : affichage de la répartition par action (pourcentage, montant alloué exact, et estimation indicative du nombre de titres si le cours est connu).
  4. Rappel des commandes associées (`buy <SYMBOL> <QTY>`, `sell <SYMBOL> <QTY>`, `eval <SYMBOL>`).

---

## 6. Arbitrages retenus
1. **Nombre de recommandations** : variable entre **3 et 5** priorités (validé par `PortfolioAdvice` et le parseur Gemini).
2. **Périmètre des actions** : limité à `RENFORCER`, `ALLEGER`, `INITIER` et `DIVERSIFIER` (aucune action `VENDRE` afin d'éviter les sorties totales automatisées).
3. **Comportement avec `<MONTANT>`** : les `allocation_pct` (somme normalisée à `100 %` côté Python) portent **uniquement sur les lignes d'achat** (`RENFORCER`, `INITIER`, `DIVERSIFIER`). Un éventuel `ALLEGER` reste autorisé à titre indicatif, mais hors allocation budgétaire (`0 % (hors budget)`).
4. **Devise du montant** : `<MONTANT>` est interprété dans la devise de référence du portefeuille (**EUR**), avec calcul déterministe des montants alloués et estimation indicative du nombre d'actions côté Python.
5. **Câblage local** : `scripts/run_bot.py` instancie `market_data` (`YFinanceMarketDataProvider`), le transmet à `GeminiStockEvaluator` et câble explicitement `suggester` et `advisor` sur `TelegramCommandHandler`.
