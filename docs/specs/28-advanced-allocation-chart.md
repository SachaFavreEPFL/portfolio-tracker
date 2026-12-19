# Étape 28 — Graphique de répartition interactif multi-vues

## 1. Objectif et contexte
Faire évoluer le composant `AllocationChart` de la page **Portefeuille** d'un simple donut statique par action vers un module interactif multi-vues offrant un rendu visuel soigné (« effet whaoh ») tout en restant rapide, léger et simple à utiliser sur desktop comme sur mobile.

L'utilisateur peut désormais :
- Basculer en **1 clic** entre **5 axes d'analyse** : `Actions`, `Secteurs`, `Pays`, `Type` (Action vs ETF) et `Devises`.
- Basculer en **1 clic** entre **2 modes visuels** : **Donut SVG interactif** et **Treemap proportionnelle** (layout *squarified*).
- Explorer le détail d'un groupe sans quitter la page (survol croisé + dépliage inline des positions).

### Hors périmètre
- Aucune nouvelle dépendance frontend (100 % React + TypeScript + SVG + Tailwind + `lucide-react`).
- Aucun bouton/toggle dédié aux liquidités (`cash`) : l'application ne gère pas de solde de trésorerie dans le wallet actuellement (actions et ETF uniquement). Le rendu d'une tranche `Liquidités` reste géré en repli silencieux uniquement si `cash > 0` pour préserver la rétrocompatibilité.
- Pas d'appel API supplémentaire ni d'IA/LLM : l'agrégation est 100 % déterministe côté frontend à partir des données déjà fournies par `GET /api/portfolio`.

---

## 2. Backend (`src/portfolio_tracker/web.py`)

Dans la réponse de `GET /api/portfolio` (construction de `positions_out`, vers la ligne 2888), ajouter deux champs issus de `pos_stock` (`StockData`) :
- `"country": pos_stock.country if pos_stock is not None else None`
- `"native_currency": pos_stock.currency if pos_stock is not None else None`

> **Pourquoi `native_currency` distinct de `currency` ?**
> Conformément à l'étape 26 (`26-advise-targets-and-amounts.md`), le champ `currency` d'une position représente la **devise d'affichage des montants convertis** (`valuation.currency`, ex. `EUR`). L'exposition devise réelle du titre (ex. une action US cotée en `USD`) doit donc être exposée séparément via `native_currency` afin de ne pas casser l'affichage des prix/valorisations.

Aucun changement sur les contrats `StockData`, `PortfolioValuation` ou le schéma Firestore/GCS (`country` et `currency` sont déjà collectés via `yfinance` et stockés dans le catalogue).

---

## 3. Types & module d'agrégation (`frontend/src/`)

### A. Types (`frontend/src/types/api.ts`)
Étendre `PortfolioPositionItem` avec :
```ts
country?: string | null;
native_currency?: string | null;
```

### B. Helper pur (`frontend/src/utils/allocation.ts`)
Module sans dépendance React, facilement testable et réutilisable, contenant :

1. **Dimensions supportées** :
   ```ts
   export type AllocationDimension = 'symbol' | 'sector' | 'country' | 'quote_type' | 'currency';
   export type AllocationViewMode = 'donut' | 'treemap';
   ```

2. **Dictionnaires de traduction française** (avec repli sur la valeur brute `yfinance` si inconnue) :
   - Secteurs standards `yfinance` :
     - `Technology` → `Technologie`
     - `Financial Services` → `Services financiers`
     - `Healthcare` → `Santé`
     - `Consumer Cyclical` → `Consommation cyclique`
     - `Consumer Defensive` → `Consommation défensive`
     - `Industrials` → `Industrie`
     - `Communication Services` → `Communication`
     - `Energy` → `Énergie`
     - `Utilities` → `Services aux collectivités`
     - `Real Estate` → `Immobilier`
     - `Basic Materials` → `Matériaux de base`
   - Pays courants `yfinance` :
     - `United States` → `États-Unis`, `France` → `France`, `Germany` → `Allemagne`, `United Kingdom` → `Royaume-Uni`, `Switzerland` → `Suisse`, `Netherlands` → `Pays-Bas`, `Japan` → `Japon`, `Canada` → `Canada`, `Ireland` → `Irlande`, `Italy` → `Italie`, `Spain` → `Espagne`, `Belgium` → `Belgique`, `Denmark` → `Danemark`, `Sweden` → `Suède`, `China` → `Chine`, `Taiwan` → `Taïwan`, `South Korea` → `Corée du Sud`, `Luxembourg` → `Luxembourg`, etc.

3. **Règles de regroupement par dimension** :
   - `symbol` (`Actions`) : 1 tranche par position (`label = symbol`, `sublabel = name`). Conserve le drapeau de surpondération (`exceeds_max_weight || weight_pct > maxPositionPct`).
   - `sector` (`Secteurs`) :
     - Si `quote_type === 'ETF'` et `sector` absent → groupe `ETF / Diversifié`.
     - Si `sector` absent (non-ETF) → groupe `Non renseigné`.
     - Sinon → libellé secteur traduit en français.
   - `country` (`Pays`) :
     - Si `quote_type === 'ETF'` et `country` absent → groupe `ETF / Diversifié`.
     - Si `country` absent (non-ETF) → groupe `Non renseigné`.
     - Sinon → libellé pays traduit en français.
   - `quote_type` (`Type`) :
     - `ETF` → `ETF`
     - `EQUITY` (ou défaut si renseigné) → `Actions`
     - Sinon → `Non renseigné`.
   - `currency` (`Devises`) :
     - Utilise `native_currency ?? currency`, normalisé en majuscules (ex. `EUR`, `USD`, `GBP`).
     - Si absent → `Non renseigné`.

4. **Structure de sortie (`AllocationGroup`)** :
   ```ts
   export interface AllocationGroup {
     key: string;
     label: string;
     sublabel?: string;
     market_value: number;
     weight_pct: number;
     color: string;
     isOverweight: boolean;
     isFallback?: boolean; // ETF / Diversifié ou Non renseigné (couleur neutre)
     members: AllocationMemberPosition[];
   }
   ```
   - Tri décroissant par `weight_pct`.
   - Palette harmonisée avec le thème clair/sombre existant (Indigo, Blue, Emerald, Violet, Cyan, Amber, Pink, Teal, Rose, Sky) ; rouge `#EF4444` réservé aux positions surpondérées sur la vue `Actions` ; gris ardoise neutre pour `Non renseigné` / `Liquidités`.
   - Recalcul cohérent des pourcentages sur la somme des actifs affichés (`totalEquityValue + (cash > 0 ? cash : 0)`).

5. **Algorithme Treemap (*squarified layout*)** :
   - Fonction pure `computeTreemapRects(groups, width, height)` retournant pour chaque groupe `{ x, y, width, height }`.
   - Garantit des rectangles équilibrés (pas de bandes filiformes illisibles) et une gestion propre du cas vide (`totalValue <= 0`).

---

## 4. Composant UI (`frontend/src/components/AllocationChart.tsx`)

### A. En-tête et contrôles rapides
- **Titre** : `Répartition du portefeuille` + badge discret `Plafond pos. XX %` (affiché sur la vue `Actions`).
- **Switch visuel (à droite)** : segmented toggle compact avec icônes `PieChart` (Donut) et `LayoutGrid` (Treemap).
- **Barre de switch d'axe (en dessous)** : segmented pills en 1 clic (`Actions`, `Secteurs`, `Pays`, `Type`, `Devises`), `overflow-x-auto` sans scrollbar disgracieuse sur mobile.

### B. Mode Donut SVG interactif
- Arcs SVG séparés par un fin espacement (`gap`) pour une lecture nette.
- Transitions fluides (`transition-all duration-300 ease-out`) sur le tracé et les états de survol.
- **Survol / focus** :
  - L'arc actif s'épaissit légèrement (`strokeWidth` augmenté) avec un léger effet de profondeur/glow.
  - Les autres arcs passent en opacité réduite (`opacity-45`) pour focaliser l'attention.
- **Centre dynamique du donut** :
  - État repos : `Total` + montant total formaté + nombre de positions (ou groupes).
  - État survol/sélection : nom du groupe/titre, pourcentage en grand (`tabular-nums`), montant formaté et nombre de positions incluses.

### C. Mode Treemap interactive
- SVG/HTML responsive à hauteur fixe confortable (~220–260 px).
- Blocs arrondis avec espacement fin, couleur du groupe et contraste de texte lisible.
- Affichage adaptatif selon la taille du bloc :
  - Grand bloc : libellé + pourcentage + montant.
  - Bloc moyen : libellé + pourcentage.
  - Petit bloc : libellé court ou info-bulle au survol.
- Survol croisé synchronisé avec la légende / liste des barres.

### D. Légende interactive & dépliage inline
- Chaque ligne affiche : pastille couleur, libellé, nombre de positions (dans les vues groupées), alerte `Surpondéré` (uniquement vue `Actions`), pourcentage, montant et barre de progression horizontale.
- **Survol croisé** : survoler une ligne met en valeur l'arc/bloc correspondant (et inversement).
- **Action au clic** :
  - Vue `Actions` : appel direct à `onSelectSymbol(symbol)` pour ouvrir la fiche du titre.
  - Vues groupées (`Secteurs`, `Pays`, `Type`, `Devises`) : déplie/replie inline la liste des positions membres (triées par poids décroissant), chaque position étant cliquable pour ouvrir sa fiche (`onSelectSymbol`).
- **Réinitialisation propre** : changer de dimension ferme automatiquement le groupe déplié et réinitialise le focus.

### E. Branchement dans `PortfolioPage.tsx`
Mettre à jour les props passées à `<AllocationChart />` dans [PortfolioPage.tsx](file:///Users/sachamac/Documents/Dev/Antigravity/Sandbox/02-portfolio-tracker/frontend/src/pages/PortfolioPage.tsx) pour transmettre `name`, `quote_type`, `sector`, `country`, `currency` et `native_currency` de chaque position.

---

## 5. Plan d'implémentation

1. **Backend** :
   - Ajouter `country` et `native_currency` dans `positions_out` de `GET /api/portfolio` (`src/portfolio_tracker/web.py`).
   - Ajouter/ajuster le test unitaire correspondant dans `tests/` (ex. `tests/test_web.py`).
2. **Frontend — données & algorithmes** :
   - Mettre à jour `PortfolioPositionItem` dans `frontend/src/types/api.ts`.
   - Créer `frontend/src/utils/allocation.ts` (traductions, regroupements, gestion ETF/manquants, layout *squarified treemap*).
3. **Frontend — UI** :
   - Refondre `frontend/src/components/AllocationChart.tsx` (pills 5 axes, toggle Donut/Treemap, animations, centre dynamique, survol croisé, dépliage inline).
   - Mettre à jour l'appel dans `frontend/src/pages/PortfolioPage.tsx`.
4. **Vérification** :
   - `python3 harness/check.py` (ruff, mypy, pytest).
   - `npm run build` dans `frontend/` (`tsc --noEmit && vite build`).
   - Vérification visuelle rapide (mode sombre + mode clair + mobile) : switch des 5 axes, bascule Donut ↔ Treemap, survol croisé, clic sur un groupe puis clic sur une fiche titre.

---

## 6. Critères d'acceptation
- `GET /api/portfolio` retourne `country` et `native_currency` sur chaque position sans modifier `currency` (qui reste la devise de valorisation).
- L'utilisateur peut basculer en 1 clic entre `Actions`, `Secteurs`, `Pays`, `Type` et `Devises`.
- L'utilisateur peut basculer en 1 clic entre le Donut SVG interactif et la Treemap proportionnelle.
- Dans `Secteurs` et `Pays`, les ETF sans donnée sont regroupés sous `ETF / Diversifié` et les titres sans donnée sous `Non renseigné`.
- Les secteurs et pays courants de `yfinance` sont affichés en français.
- Cliquer sur une position en vue `Actions` ouvre sa fiche ; cliquer sur un groupe dans les autres vues déplie ses positions inline.
- `python3 harness/check.py` et `npm run build` passent sans erreur.
