# Spécification 33 — Visibilité des analyses et recherches IA en cours

## 1. Objectif

Aujourd'hui, lorsqu'une analyse IA est en cours, l'interface désactive simplement le bouton (`disabled:opacity-50`) avec un court texte (`Analyse IA…`, `Génération…`, `Analyse…`). Cet état visuel figé et gris donne à l'utilisateur l'impression que l'application est bloquée ou que le clic n'a pas été pris en compte.

Cette spécification définit un **système unifié de progression IA** (indicateur local riche + bandeau global persistant lors d'un changement d'onglet) couvrant toutes les actions IA de la PWA :
1. Évaluation d'action (`StockDetailPage.tsx` — `POST /api/eval/{symbol}`).
2. Idées de diversification (`AdvisorySettingsPage.tsx` — `POST /api/suggest`).
3. Diagnostic & plan d'action (`AdvisorySettingsPage.tsx` — `POST /api/advise`).

---

## 2. Principes UX

- **Jamais un simple bouton gris inerte** : tant qu'une opération IA tourne, une carte/bandeau dédié et vivant montre clairement que le système travaille.
- **Feedback temps réel** :
  - Icône animée (spinner / sparkle pulsant).
  - Barre de progression indéterminée fluide (animation CSS respectant `prefers-reduced-motion`).
  - **Chronomètre écoulé** (`0s`, `1s`, … `14s`) mis à jour chaque seconde à partir du timestamp `startedAt`.
  - **Étape contextuelle évolutive** (informative, pas une fausse barre en pourcentage) qui rassure l'utilisateur pendant les quelques secondes/dizaines de secondes d'attente.
- **Continuité inter-onglets** :
  - L'état de progression de toutes les opérations IA est porté par `App.tsx`.
  - Si l'utilisateur quitte l'onglet où l'analyse a été lancée, un **bandeau global discret** reste visible en haut du contenu principal et permet de revenir en un clic sur l'onglet/symbole concerné.
- **Accessibilité** : `role="status"` et `aria-live="polite"` sur le bandeau/carte de progression (sans annoncer chaque seconde de façon agressive : annonce à l'ouverture et aux changements d'étape uniquement).

---

## 3. Architecture Frontend

### 3.1 État global dans `frontend/src/App.tsx`
- Conserver les états existants `suggestInFlightSince` / `adviseInFlightSince` (et `suggestInProgressRemote` / `adviseInProgressRemote`).
- **Remonter l'évaluation d'action (`eval`) dans `App.tsx`** :
  - État `evalJob: { symbol: string; startedAt: number } | null` (ou par symbole si besoin — un seul appel à la fois suffit, cohérent avec le cooldown serveur).
  - Fonction `handleEvalSymbol(symbol: string)` gérant l'appel `api.evaluateSymbol(cleaned)`, le résultat mis en cache/état transmis à `StockDetailPage`, l'erreur, et le rafraîchissement du portefeuille et du quota.
  - Changer d'onglet ne doit plus démonter ni perdre la requête `POST /api/eval/{symbol}` en cours.
  - Changer de titre sélectionné dans `StockDetailPage` ne fait pas disparaître l'indicateur global si l'analyse sur le précédent titre tourne encore.

### 3.2 Composant local `AiProgressCard` (`frontend/src/components/AiProgressCard.tsx`)
Composant réutilisable affiché **juste sous ou à la place de la zone d'action** dans `StockDetailPage.tsx` et `AdvisorySettingsPage.tsx` :
- **Props** :
  - `title: string` (ex. `"Analyse IA de AAPL en cours"`, `"Génération de 3 idées de diversification"`, `"Diagnostic de portefeuille en cours"`)
  - `startedAt: number | null` (timestamp ms pour le chrono écoulé)
  - `steps: readonly string[]` (étapes contextuelles affichées selon le temps écoulé)
  - `hint?: string` (ex. `"Vous pouvez changer d'onglet : la recherche continue en arrière-plan."`)
- **Rendu** :
  - Surface mise en valeur aux couleurs de la marque (`bg-[#6366F1]/[0.07] border border-[#6366F1]/25`).
  - Icône `Sparkles` + indicateur animé (pas de gris terne).
  - Barre horizontale indéterminée (`animate-ai-progress` en CSS, désactivée sous `prefers-reduced-motion`).
  - Chrono discret (`tabular-nums`, ex. `8 s`) + libellé de l'étape courante.
- **Étapes contextuelles suggérées** :
  - *Évaluation d'action* :
    - `0–4 s` : « Récupération des données financières… »
    - `4–12 s` : « Analyse des fondamentaux et de la valorisation… »
    - `> 12 s` : « Recherche d'actualités et rédaction du verdict… »
  - *Idées de diversification* :
    - `0–5 s` : « Analyse de la répartition actuelle du portefeuille… »
    - `5–15 s` : « Recherche de titres complémentaires… »
    - `> 15 s` : « Finalisation des 3 recommandations… »
  - *Diagnostic & plan d'action* :
    - `0–5 s` : « Synthèse des positions et scores… »
    - `5–15 s` : « Élaboration des arbitrages et cibles… »
    - `> 15 s` : « Finalisation du plan d'action… »

### 3.3 Composant global `ActiveAiBanner` (`frontend/src/components/ActiveAiBanner.tsx`)
Affiché en haut du `<main>` dans `App.tsx` **uniquement lorsqu'une analyse est en cours ET que l'utilisateur n'est pas déjà sur l'onglet/vue qui affiche sa carte locale** :
- Exemple :
  - Analyse `AAPL` en cours alors que l'utilisateur consulte `Portefeuille` → bandeau compact cliquable : *« Analyse IA de AAPL en cours · 11 s — Voir »* (clic → onglet `Actions` + sélection `AAPL`).
  - `suggest` ou `advise` en cours alors que l'utilisateur consulte `Portefeuille` ou `Profil` → bandeau compact cliquable : *« Diagnostic IA en cours · 18 s — Voir »* (clic → onglet `Conseils`).
- Plusieurs opérations simultanées (ex. `eval` + `advise`) : afficher des chips compactes ou la liste verticale dans le même bandeau.

---

## 4. Comportement des boutons d'action

- Le bouton d'action reste **clairement non disponible au double-clic** (`disabled`), mais :
  - Son style ne tombe plus dans un gris fade illisible (ex. utiliser un état actif indigo atténué ou masquer/remplacer temporairement le bouton par l'état compact `En cours…` couplé à l'`AiProgressCard` bien visible juste en dessous).
- Les boutons `Acheter / Vendre / Suivre / Retirer` dans `StockDetailPage.tsx` ne sont pas affectés par une analyse IA en cours.

---

## 5. Animation CSS (`frontend/src/index.css`)

Ajouter une keyframe légère et GPU-friendly (`transform: translateX(...)`) pour la barre de progression indéterminée :
- Classe `.ai-progress-bar`.
- Respecter `@media (prefers-reduced-motion: reduce)` en affichant une barre statique douce à la place.

---

## 6. Périmètre & non-objectifs

- **Aucun changement backend requis** pour cette fonctionnalité (les endpoints existants et le polling advisory sont suffisants).
- Pas de faux pourcentage artificiel (barre indéterminée + chrono réel uniquement).
- Pas de modal bloquante plein écran : l'utilisateur garde une navigation fluide dans toute l'application.

---

## 7. Vérification manuelle attendue

1. Lancer une analyse IA sur un titre depuis `Actions & Eval` :
   - La carte `AiProgressCard` apparaît immédiatement avec barre animée, étape et chrono qui s'incrémente.
   - Naviguer vers `Portefeuille` : le bandeau `ActiveAiBanner` apparaît en haut et permet de revenir sur le titre en cours.
   - À la fin de la requête, la carte et le bandeau disparaissent et le résultat est affiché.
2. Lancer **Générer 3 idées** et **Lancer le diagnostic** depuis `Conseils` :
   - Même comportement local (`AiProgressCard`) et global (`ActiveAiBanner`) si changement d'onglet.
   - Vérifier la prise en charge du mode clair et du mode sombre ainsi que l'affichage mobile.
3. Lancer `python3 harness/check.py` et `npm run build` dans `frontend/`.
