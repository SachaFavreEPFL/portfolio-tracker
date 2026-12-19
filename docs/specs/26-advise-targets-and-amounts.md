# Étape 27 — Cibles en `%` et montants indicatifs arrondis sur `advise`

## 1. Objectif et contexte
Suite au retour à l'état `ba6825f`, cette étape fait évoluer `POST /api/advise` pour rendre les recommandations immédiatement lisibles et actionnables **sans automatisation risquée** :
- En **mode sans budget**, chaque recommandation porte une cible en pourcentage du portefeuille (`target_weight_pct`).
- Côté serveur, chaque recommandation est enrichie d'un **montant indicatif arrondi** dans la devise de référence du portefeuille (ex. `Cible 5,5 % · ≈ -500 €`).
- **Hors périmètre explicite (volontairement exclus)** :
  - Aucun calcul ni affichage de nombre d'actions.
  - Aucune exécution en 1 clic côté UI.
  - Aucun endpoint `execute-all` côté API.

L'utilisateur calcule lui-même le nombre exact d'actions chez son courtier en tenant compte du cours réel, du taux de change effectif, des frais et de la fiscalité.

Cette étape corrige également un défaut d'affichage de devise dans `GET /api/portfolio`.

---

## 2. Confidentialité & minimisation des données envoyées à Gemini
Les garanties de confidentialité définies dans [`10-portfolio-advise.md`](10-portfolio-advise.md) restent strictement inchangées :
- **Interdit dans le prompt LLM** : valeur totale du portefeuille, valorisation d'une ligne en devise, montants absolus (`budget_amount`, deltas en devise), nombre d'actions (`shares`), PRU (`avg_cost`), liquidités (`cash`), identité du profil.
- **Autorisé dans le prompt LLM** : poids relatifs en `%`, stratégie (`profile.strategy`), limite `max_position_pct`, secteur/pays/devise, scores/verdicts et résumés du catalogue.
- Tout calcul de **montant indicatif (`estimated_amount_delta`)** est exécuté **strictement côté serveur Python**, après réception de la réponse Gemini.

---

## 3. Contrats métier et schéma LLM

### A. `src/portfolio_tracker/contracts.py`
Sur `PortfolioAdviceItem` (`frozen=True`, `allow_inf_nan=False`) :
- Ajout de `target_weight_pct: float | None = Field(default=None, ge=0.0, le=100.0)` avec validateur rejetant les booléens (`_reject_bool_number`), sur le même modèle que `allocation_pct`.

### B. `src/portfolio_tracker/evaluator.py`
- Ajout du champ `target_weight_pct` (`NUMBER`, nullable) dans `_ADVISE_RESPONSE_SCHEMA`.
- Adaptation des instructions système/utilisateur en **mode sans budget** pour exiger un `target_weight_pct` cohérent avec l'action :
  - `ALLEGER` : `0 < target_weight_pct < poids_actuel`.
  - `VENDRE` (si supporté / proposé) : `target_weight_pct == 0.0`.
  - `RENFORCER` : `target_weight_pct > poids_actuel`.
  - `INITIER` / `DIVERSIFIER` : `target_weight_pct > 0`.
- Validation déterministe dans le parseur de réponse :
  - `target_weight_pct` est requis en mode sans budget et vérifié par rapport au poids actuel lorsqu'il est connu.

---

## 4. Enrichissement serveur dans `POST /api/advise`

### A. Champs ajoutés sur chaque item de `recommendations`
En complément des champs existants de `PortfolioAdviceItem` (dont `target_weight_pct` et `allocation_pct`) :
- `estimated_amount_delta: float | None` — montant indicatif **signé** et **arrondi** dans la devise du portefeuille.
- `currency: str | None` — devise de référence issue de `valuation.currency` (ou repli sur `profile.base_currency`).

### B. Règles de calcul par cas
Soient `total_value` la valeur totale valorisée du portefeuille et `current_value` la valeur actuelle de la ligne (0 pour un titre non détenu).

| Mode | Action | Formule `delta_value` | Signe attendu |
| --- | --- | --- | --- |
| Sans budget | `ALLEGER` | `total_value * (target_weight_pct / 100) - current_value` | Négatif (`< 0`) |
| Sans budget | `VENDRE` (ou `target_weight_pct == 0.0`) | `-current_value` | Négatif (`< 0`) |
| Sans budget | `RENFORCER` | `total_value * (target_weight_pct / 100) - current_value` | Positif (`> 0`) |
| Sans budget | `INITIER` / `DIVERSIFIER` | `total_value * (target_weight_pct / 100)` (`current_value = 0`) | Positif (`> 0`) |
| Avec budget | `RENFORCER` / `INITIER` / `DIVERSIFIER` (`allocation_pct`) | `budget_amount * (allocation_pct / 100)` | Positif (`> 0`) |
| Avec budget | `VENDRE` | `-current_value` (si valorisation connue) | Négatif (`< 0`) |

**Garde-fous de cohérence** :
- Si la valorisation (`total_value` / `current_value`) ou le paramètre requis (`target_weight_pct` / `allocation_pct` / `budget_amount`) est indisponible, `estimated_amount_delta` vaut `None`.
- Si le signe calculé contredit l'action (ex. `ALLEGER` donnant `>= 0` ou achat donnant `<= 0`), `estimated_amount_delta` vaut `None`.

### C. Arrondi lisible (éviter la fausse précision)
- Si `abs(delta_value) >= 100` : arrondi à la dizaine (`round(delta_value / 10) * 10`).
- Sinon : arrondi à l'unité (`round(delta_value)`).
- Si le résultat arrondi vaut `0` : retourner `None`.

---

## 5. Correctif d'affichage devise dans `GET /api/portfolio`
Dans `GET /api/portfolio` (`src/portfolio_tracker/web.py`), lorsque les montants `line.price` et `line.market_value` sont déjà convertis dans la devise de référence du portefeuille (`line is not None` et `valuation is not None and valuation.currency is not None`), le champ `"currency"` retourné pour la position doit être **`valuation.currency`** (au lieu de `pos_stock.currency`).

Cela évite d'afficher un montant en EUR avec le symbole USD (ou inversement) sur les titres cotés dans une autre devise.

---

## 6. Affichage PWA (`frontend/`)
Dans `frontend/src/types/api.ts` et `frontend/src/pages/AdvisorySettingsPage.tsx` :
- Typer optionnellement `target_weight_pct?: number | null`, `estimated_amount_delta?: number | null` et `currency?: string | null` sur `PortfolioAdviceItem`.
- Afficher à côté du badge d'action une indication sobre formatée via `Intl.NumberFormat('fr-FR', { style: 'currency', currency, maximumFractionDigits: 0 })` (avec repli sûr si `currency` est absent) :
  - Mode sans budget : `Cible 5,5 % · ≈ -500 €` (ou `≈ +500 €`).
  - Mode budget : `30 % du budget · ≈ +600 €`.
  - Cas `VENDRE` / `target_weight_pct === 0` : `Cible 0 % · tout vendre (≈ -X €)`.
  - Si `estimated_amount_delta` est `null`/`undefined` : n'afficher que la cible en `%` (ou rien si absente).
- Conserver uniquement la navigation au clic vers `StockDetailPage` (aucun bouton d'exécution 1-clic, aucun `Tout exécuter`, aucun nombre d'actions).

---

## 7. Critères de validation
- `PortfolioAdviceItem` accepte `target_weight_pct` dans `[0, 100]` et rejette les booléens et valeurs hors bornes.
- Aucun montant absolu ni nombre d'actions n'apparaît dans les prompts envoyés à Gemini.
- `POST /api/advise` retourne `target_weight_pct`, `estimated_amount_delta` (arrondi et signé selon le cas) et `currency`, sans endpoint `execute-all` ni champ de nombre d'actions.
- `GET /api/portfolio` expose `valuation.currency` pour toute ligne valorisée et convertie dans la devise de référence.
- La PWA affiche proprement les cibles `%` et montants indicatifs arrondis et compile sans erreur (`npm run build`).
- `python3 harness/check.py` passe (`ruff`, `mypy`, `pytest`).
