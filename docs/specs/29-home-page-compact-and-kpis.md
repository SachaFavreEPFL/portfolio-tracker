# Étape 29 — Refonte compacte de la page d'accueil et des KPIs

## 1. Objectif et contexte
Améliorer la lisibilité et la compacité de la page d'accueil (**Portefeuille**) lorsqu'un portefeuille contient une vingtaine de positions (ou plus), sans perte d'information ni d'interactivité.

Actuellement, avec ~20 positions :
- La liste de légende dans `AllocationChart` s'étire verticalement sur toute la hauteur des 22 lignes, créant un grand espace vide sous le donut.
- La section `Positions détenues` affiche l'intégralité des lignes avec un espacement généreux, ce qui allonge fortement le défilement de la page.
- La 3e carte KPI (`Liquidités`) affiche `0,00` en permanence puisque l'application ne gère pas de solde de trésorerie.

### Hors périmètre
- Aucune modification backend ni d'appel API supplémentaire : tout est calculé côté frontend à partir de `GET /api/portfolio`.
- Aucune nouvelle dépendance frontend (React + TypeScript + Tailwind + `lucide-react`).
- Pas de suppression de la rétrocompatibilité `cash` : si `portfolio.cash > 0` sur un profil historique, il reste pris en compte dans `Valeur totale` avec une mention discrète en sous-texte.

---

## 2. Cartes KPI en haut (`frontend/src/pages/PortfolioPage.tsx`)

Remplacer les 3 cartes actuelles (`Valeur totale`, `Actions investies`, `Liquidités`) par :

| Carte | Libellé | Valeur principale | Sous-texte |
|---|---|---|---|
| 1 | `Valeur totale` | `formatMoney(portfolio.total_value, currency)` | `X position(s)` (et `· dont Y en liquidités` uniquement si `portfolio.cash > 0`) |
| 2 | `Actions (hors ETF)` | Somme de `market_value ?? 0` des positions où `quote_type !== 'ETF'` | `XX,X % du total · X ligne(s)` |
| 3 | `ETF` | Somme de `market_value ?? 0` des positions où `quote_type === 'ETF'` | `XX,X % du total · X ligne(s)` |

### Règles de calcul et cas limites
- Les positions avec `quote_type === 'EQUITY'` ou `quote_type == null` sont comptabilisées dans **Actions (hors ETF)** afin que `Actions (hors ETF) + ETF === total_equity_value`.
- Le pourcentage `% du total` est calculé sur `portfolio.total_value` (avec `0,0 %` si `total_value <= 0`).
- Lorsqu'aucun ETF n'est détenu, la carte **ETF** reste affichée avec `0,00 <devise>` et `0,0 % du total · 0 ligne`.
- Accord singulier/pluriel : `position` / `positions`, `ligne` / `lignes`.
- Pendant le chargement (`!portfolio`), les montants affichent `—` et le sous-texte est masqué (ou `—`).

---

## 3. Bloc « Répartition du portefeuille » (`frontend/src/components/AllocationChart.tsx`)

Limiter la hauteur de la liste de légende afin qu'elle ne fasse plus exploser la hauteur de la page, tout en gardant un accès complet en 1 clic.

### Comportement attendu
- **Mode limité par défaut (`showAllGroups = false`)** :
  - En mode **Donut** (`md:` et plus) : hauteur maximale de la liste de légende alignée sur la hauteur du donut (ex. `md:max-h-[240px]` ou `max-h-[260px]` sur mobile) avec `overflow-y-auto` et scrollbar discrète.
  - En mode **Treemap** : même limite de hauteur (`max-h-[240px]`) avec `overflow-y-auto` et scrollbar discrète.
  - Légère indication visuelle de scroll (ex. `pr-1` pour ne pas coller les montants à la scrollbar, ou dégradé discret en bas quand la liste dépasse).
- **Bouton « Tout afficher » / « Réduire »** :
  - Affiché sous la liste uniquement lorsque le nombre de groupes dépasse un seuil (ex. `groups.length > 5`, ou lorsque le contenu dépasse la hauteur plafonnée).
  - Permet de déplier l'intégralité de la liste (`showAllGroups = true`, sans `max-h` ni scroll interne) et de revenir à la vue compacte.
  - Réinitialisation propre de `showAllGroups` ou conservation cohérente lors d'un changement d'axe (`Actions`, `Secteurs`, `Pays`, `Type`, `Devises`).

---

## 4. Section « Positions détenues » (`frontend/src/pages/PortfolioPage.tsx`)

Rendre la liste beaucoup plus dense et exploitable avec 20+ lignes.

### A. Lignes compactes
- Réduire le padding vertical des lignes (ex. `px-4 py-2.5` au lieu de `px-5 py-3.5`).
- Conserver toutes les informations clés sur une mise en page resserrée :
  - Gauche : `symbol`, badge `ETF` (si `quote_type === 'ETF'`), `name` tronqué, badge surpondération (`> X%`), et sous-ligne concise (`shares · Cours · PRU`).
  - Droite : valorisation + poids `%` en `tabular-nums`, puis `VerdictBadge`.

### B. Barre de contrôle compacte dans l'en-tête
- **Filtre rapide** (pills compactes) :
  - `Tout` (défaut)
  - `Actions` (`quote_type !== 'ETF'`)
  - `ETF` (`quote_type === 'ETF'`)
- **Tri rapide** (select compact ou boutons discrets) :
  - `Poids` décroissant (défaut — aligné avec `AllocationChart`)
  - `Valeur` décroissante
  - `Nom` (ordre alphabétique sur `symbol`)
- Si le filtre actif ne retourne aucun résultat (ex. filtre `ETF` sans ETF détenu), afficher un message vide clair.

### C. Limite d'affichage par défaut
- Limiter l'affichage par défaut à **8 lignes** (`POSITIONS_INITIAL_LIMIT = 8`).
- Si la liste filtrée contient plus de 8 lignes, afficher un bouton centré en bas de section :
  - replié : `Afficher les X autres`
  - déplié : `Réduire`
- Changer le filtre ou le tri conserve un comportement prévisible (les 8 premières positions correspondant au filtre/tri sont affichées).

---

## 5. Section « Watchlist » (`frontend/src/pages/PortfolioPage.tsx`)

Appliquer le même principe de compacité que `Positions détenues` :
- Lignes compactes (`px-4 py-2.5`).
- Limite d'affichage par défaut à **5 lignes** (`WATCHLIST_INITIAL_LIMIT = 5`).
- Bouton en bas de section si `watchlist.length > 5` :
  - replié : `Afficher les X autres`
  - déplié : `Réduire`

---

## 6. Critères d'acceptation et vérification
- Avec un portefeuille de ~20+ positions (mix actions et ETF) :
  - Les 3 KPIs affichent **Valeur totale**, **Actions (hors ETF)** et **ETF** avec des montants et pourcentages cohérents (`Actions + ETF === total_equity_value`).
  - La carte `Liquidités` n'est plus affichée ; si `cash > 0`, une mention discrète apparaît dans le sous-texte de **Valeur totale**.
  - Dans **Répartition du portefeuille**, la liste est plafonnée en hauteur (scroll interne discret) et alignée avec le donut, avec un bouton **Tout afficher / Réduire**.
  - Dans **Positions détenues**, les lignes sont compactes, filtrables (`Tout / Actions / ETF`), triables (`Poids / Valeur / Nom`) et limitées à 8 par défaut avec **Afficher les X autres / Réduire**.
  - Dans **Watchlist**, les lignes sont compactes et limitées à 5 par défaut avec **Afficher les X autres / Réduire**.
- Vérifications techniques :
  - Build TypeScript/Vite frontend OK (`npm run build` dans `frontend/`).
  - `python3 harness/check.py` vert.
