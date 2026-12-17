# Étape 17 — Interface PWA & Packaging Cloud Run mono-service

## 1. Objectif
Fournir une interface web installable (**PWA**) propre, rapide et adaptée au mobile comme au desktop, servie directement par le service FastAPI existant sur Cloud Run (**1 seul service**, même origine, zéro configuration CORS).

## 2. Charte graphique & Ergonomie
- **Direction visuelle** : FinTech sobre et éditoriale (aérée, hiérarchie nette, adaptée mobile-first et desktop).
- **Thème** : mode sombre par défaut (`#0B0F17` fond, `#131A26` cartes avec bordure `1px solid rgba(255,255,255,0.08)`, texte `#F8FAFC` / `#94A3B8`), avec prise en charge adaptative clair/sombre.
- **Palette sémantique** :
  - Accent principal (boutons, onglet actif) : Indigo / Bleu sobre (`#6366F1` / `#3B82F6`).
  - `ACHAT` / positif : Émeraude (`#10B981`).
  - `CONSERVER` / neutre : Ambre doux (`#F59E0B`).
  - `VENDRE` / alerte / surpondération : Corail (`#EF4444`).
- **Typographie** : `Inter` (ou `Plus Jakarta Sans`) avec `font-variant-numeric: tabular-nums` obligatoire sur tous les montants, cours, poids `%` et scores `/100` pour un alignement propre des colonnes.
- **Navigation** : barre d'onglets fixe en bas sur mobile (*Portefeuille*, *Actions & Eval*, *Conseils & Alertes*, *Profil / Connexion*) basculant en barre horizontale ou latérale sur desktop.

## 3. Stack frontend (`frontend/`)
- **Langage & outils** : **TypeScript** + **React** + **Vite** + **Tailwind CSS**.
- **PWA** : plugin `vite-plugin-pwa` générant automatiquement :
  - `manifest.json` (`name: "Portfolio Tracker"`, `display: "standalone"`, icônes 192×192 et 512×512).
  - Service Worker en mode `generateSW` :
    - Met en cache la **coquille applicative** (HTML/JS/CSS/icônes) pour un affichage instantané même lors d'un *cold start* Cloud Run (`min-instances = 0`).
    - **Exclusion stricte de `/api/*`, `/telegram/*` et `/jobs/*`** du cache Service Worker (`NetworkOnly`) afin de ne jamais servir de données financières périmées ou inter-sessions.

## 4. Écrans du MVP
1. **Connexion & Onboarding** :
   - Bouton **Google Sign-In** (Google Identity Services).
   - Si l'e-mail n'est pas encore associé à un profil : formulaire de création de compte (nom, stratégie d'investissement, exposition max `%`, devise de référence, code d'invitation).
2. **Portefeuille (Accueil)** :
   - Valeur totale, liquidités, répartition graphique (camembert / barres par position) avec mise en évidence des positions > `max_position_pct`.
   - Liste des positions détenues et de la watchlist avec cours, poids `%`, verdict (`ACHAT` / `CONSERVER` / `VENDRE`) et score `/100`.
3. **Fiche Action & Opérations** :
   - Détail d'une action (`eval`) : 4 sous-scores (`fundamentals`, `valuation`, `catalysts_news`, `risks_news`), synthèse, forces, risques et sources.
   - Formulaire rapide Acheter (`buy`), Vendre (`sell`), Suivre (`watch`) / Retirer (`remove`).
4. **Conseils & Réglages** :
   - Génération à la demande de `suggest` (3 idées de diversification) et `advise` (diagnostic + plan d'action avec budget optionnel).
   - Activation/désactivation et réglage des **alertes passives** (`AlertSettings`), plus édition de la stratégie et liaison optionnelle d'un `telegram_chat_id`.

## 5. Intégration FastAPI & Dockerfile mono-service
- **FastAPI (`src/portfolio_tracker/web.py`)** :
  - Si le dossier de build statique (`PORTFOLIO_FRONTEND_DIR` ou `frontend/dist`) existe, monte les assets (`/assets`) via `StaticFiles` et sert `index.html` sur `/` et les routes SPA inconnues (sans jamais intercepter `/api/*`, `/telegram/*`, `/jobs/*`, `/health`).
  - En tests ou lorsque le build front est absent, FastAPI continue de démarrer normalement sans erreur.
- **`Dockerfile` multi-stage** :
  - Stage 1 (`node:22-alpine`) : `npm ci && npm run build` dans `frontend/`.
  - Stage 2 (image Python actuelle) : copie `frontend/dist` dans l'image finale Cloud Run.

## 6. Critères d'acceptation
- Build frontend (`npm run build` + `tsc --noEmit`) sans erreur ni avertissement bloquant.
- Manifest PWA valide et Service Worker configuré en `NetworkOnly` pour `/api/*`.
- Tests backend (`tests/test_web.py`) vérifiant le fallback SPA de `index.html` sans casser `/api/*`, `/health`, `/telegram/webhook` ni `/jobs/*`.
- `python3 harness/check.py` entièrement vert.
