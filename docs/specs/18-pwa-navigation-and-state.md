# Étape 18 — Persistance de navigation PWA & Achat direct depuis les conseils

## 1. Objectif
Corriger la perte d'état lors des changements d'onglets dans la PWA et fluidifier le passage d'une recommandation IA (`suggest` / `advise`) à l'achat d'une action.

## 2. Problèmes constatés
1. **Perte des résultats `suggest` et `advise`** : `suggestions`, `advice` et `budgetInput` sont stockés en état local dans `AdvisorySettingsPage.tsx`. Dès que l'utilisateur clique sur *Portefeuille* ou *Actions & Eval*, le composant est démonté et les analyses IA sont perdues.
2. **Parcours d'achat indirect** : depuis une carte `suggest` ou `advise`, cliquer ouvre l'analyse mais ne propose pas d'action directe pour acheter le titre.
3. **Refetch inutile** : dans `App.tsx`, `useEffect` dépend de l'objet `profile` complet au lieu de `profile?.id`, ce qui déclenche un rechargement `GET /api/portfolio` à chaque sauvegarde de profil ou d'alerte.

## 3. Spécifications Frontend (`frontend/src/`)

### Conservation d'état globale (`App.tsx`)
- Remonter dans `App.tsx` (ou dans un contexte dédié) :
  - `suggestions: DiversificationSuggestions | null`
  - `advice: PortfolioAdvice | null`
  - `adviseBudgetInput: string`
- Optionnellement synchroniser ces résultats dans `sessionStorage` (clé préfixée par `profile.id`) pour survivre à un rafraîchissement accidentel de l'onglet, et **tout réinitialiser à la déconnexion (`handleLoggedOut`)**.
- Corriger le `useEffect` de chargement du portefeuille dans `App.tsx` pour dépendre de `profile?.id` (et non de la référence complète `profile`).

### Bouton d'achat direct sur `suggest` et `advise` (`AdvisorySettingsPage.tsx` → `StockDetailPage.tsx`)
- Sur chaque carte d'idée (`suggest`) et chaque recommandation (`advise`, notamment `RENFORCER`, `INITIER`, `DIVERSIFIER`), proposer :
  - Clic sur le titre / la carte : ouvre la fiche dans `Actions & Eval` (comportement actuel).
  - Bouton explicite **"Acheter"** (avec `e.stopPropagation()`) :
    - Sélectionne le symbole (`symbol`),
    - Bascule vers l'onglet `stock` (*Actions & Eval*) avec un flag d'intention `intent: 'buy'`,
    - Dans `StockDetailPage.tsx`, pré-remplit le symbole, place le focus sur le champ **Quantité** de la section *Opérations rapides* et fait défiler jusqu'à cette section (sans lancer automatiquement de coût Gemini).

### Correctifs mineurs associés
- Encadrer `api.logout()` dans `AdvisorySettingsPage.tsx` avec `try/catch` afin d'éviter un rejet de promesse non géré hors-ligne.

## 4. Critères d'acceptation
- Lancer `suggest` ou `advise`, naviguer vers *Portefeuille* puis revenir sur *Conseils & Alertes* : les résultats sont toujours affichés.
- Cliquer sur **Acheter** depuis une recommandation ouvre *Actions & Eval* sur le bon symbole avec le champ quantité focalisé.
- Sauvegarder les alertes ou le profil ne déclenche plus de `GET /api/portfolio` superflu.
- `cd frontend && npm run build` sans erreur TypeScript ni Vite.
