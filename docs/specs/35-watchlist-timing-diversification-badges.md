# Spécification 35 — Badges Watchlist « Qualité / Timing / Diversification »

## 1. Objectif

Transformer la watchlist d'une simple liste passive en un outil de repérage **sans aucun appel IA ni coût réseau supplémentaire**, en combinant les données déjà présentes dans `CatalogEntry` et la composition actuelle du portefeuille.

---

## 2. Règles de calcul (déterministes & pures)

Module dédié : `frontend/src/utils/watchlistSignals.ts` (fonctions pures faciles à tester).

### 2.1 Badge « Point d'entrée »
Affiché sur une ligne **en watchlist** uniquement si **toutes** les conditions suivantes sont réunies :
1. **Qualité IA** : `evaluation?.score !== undefined && evaluation.score >= 70`.
2. **Données de prix valides** : `price > 0` (fini), et au moins un repère 52 semaines valide (`fifty_two_week_low` / `fifty_two_week_high`).
3. **Timing attractif** (au moins une des deux conditions) :
   - **Proche du plus bas annuel** : si `high_52w > low_52w` et `low_52w >= 0`,
     $$\text{range\_pos} = \frac{\text{price} - \text{low\_52w}}{\text{high\_52w} - \text{low\_52w}} \le 0{,}30$$
   - **Repli significatif depuis le plus haut annuel** : si `high_52w > 0`,
     $$\frac{\text{price} - \text{high\_52w}}{\text{high\_52w}} \le -0{,}15$$

Info-bulle (`title` accessible) : indique le détail chiffré (ex. *« Score 78 · -18 % sous le plus haut 52 sem. »*).

### 2.2 Badge « Diversifie »
Affiché sur une ligne **en watchlist** si :
1. Le titre possède un `sector` non vide (comparé après `trim().toLowerCase()`).
2. Aucune position **détenue** (`shares > 0`) du portefeuille ne possède ce secteur.
- Ne pas afficher sur les lignes sans secteur renseigné (ex. certains ETF ou fonds).

---

## 3. Intégration UI (`frontend/src/pages/PortfolioPage.tsx`)

- Calculer les secteurs détenus une seule fois (`useMemo`) depuis `portfolio.lines`.
- Sur chaque ligne de la watchlist :
  - Afficher le badge **« Point d'entrée »** (teinte émeraude sobre) lorsque applicable.
  - Afficher le badge **« Diversifie »** (teinte indigo sobre) lorsque applicable.
  - Les deux badges peuvent coexister sur une même ligne.
- Garder une densité visuelle compacte sur mobile (ne pas casser l'alignement existant des colonnes).

---

## 4. Non-objectifs

- Pas de modification backend ni de nouveaux champs dans `contracts.py` (`evaluation.score`, `price`, `fifty_two_week_low`, `fifty_two_week_high` et `sector` existent déjà).
- Pas de notification push sur ces badges (visuels uniquement dans la watchlist).
- Pas d'appel Gemini ni `yfinance` supplémentaire.
