# Étape 16 — Authentification Google Sign-In, création de compte & API REST (`/api/*`)

## 1. Objectif
Exposer le cœur métier existant via une API REST JSON (`/api/*`) sécurisée par **Google Sign-In (e-mail)** sur le **même service Cloud Run** (`src/portfolio_tracker/web.py`), tout en conservant intégralement le bot Telegram et les jobs Cloud Scheduler en parallèle.

Permettre également à un nouvel utilisateur de **créer son compte** directement depuis l'interface, de façon contrôlée (plafond de profils + code d'invitation optionnel/recommandé) et **sans base de données** (persistance dans `preferences.json` sur GCS).

## 2. Évolution des contrats (`src/portfolio_tracker/contracts.py`)
Mise à jour 100 % rétrocompatible de `PortfolioProfile` :
- **`email: str | None = None`** : normalisé (`strip().lower()`), validé basiquement, et **unique** parmi les profils qui ont un e-mail renseigné (`PreferencesConfig._validate_unique_profiles`).
- **`telegram_chat_id: str | None = None`** : devient optionnel afin qu'un utilisateur créé depuis la PWA puisse exister sans compte Telegram lié (unicité vérifiée uniquement lorsque non `None`).
- **`@model_validator`** sur `PortfolioProfile` : au moins un identifiant de canal (`email` ou `telegram_chat_id`) doit être renseigné.

## 3. Authentification & Création de compte (`Google Sign-In` sans BDD)
Variables d'environnement dédiées :
- `GOOGLE_OAUTH_CLIENT_ID` : identifiant client OAuth2 Web utilisé pour vérifier `aud` sur les jetons Google.
- `PWA_SESSION_SECRET` : secret HMAC-SHA256 pour signer le cookie de session `HttpOnly`.
- `PWA_INVITE_CODE` *(optionnel mais recommandé en prod)* : code d'invitation exigé lors de l'inscription pour empêcher des tiers sur Internet de consommer du quota Gemini.
- `PWA_MAX_PROFILES` *(défaut : `5`)* : plafond maximal de profils dans `preferences.json`.

### Flux d'authentification
1. **`POST /api/auth/google`** (`{ "id_token": "..." }`) :
   - Vérifie la signature et l'audience (`GOOGLE_OAUTH_CLIENT_ID`) via `google.oauth2.id_token.verify_oauth2_token` (en réutilisant `_GOOGLE_OIDC_REQUEST` déjà présent dans `web.py`).
   - Exige `email_verified is True`.
   - Cherche un `PortfolioProfile` dont `profile.email == token_email` :
     - **Profil trouvé** → pose un cookie de session signé (`HttpOnly`, `Secure` hors localhost, `SameSite=Lax`, TTL 7 jours) et retourne `{ "status": "authenticated", "profile": ... }`.
     - **Profil absent** → pose un cookie temporaire d'inscription pré-vérifié (TTL 15 min contenant l'e-mail vérifié) ou retourne `{ "status": "needs_registration", "email": token_email }` sans ouvrir de session applicative.
2. **`POST /api/auth/register`** (`{ "id_token": "...", "name": "...", "strategy": "...", "max_position_pct": 25.0, "base_currency": "EUR", "invite_code": "..." }`) :
   - Re-vérifie `id_token` Google (`email_verified is True`).
   - Vérifie `PWA_INVITE_CODE` (comparaison en temps constant `hmac.compare_digest`) s'il est configuré.
   - Vérifie que `len(config.profiles) < PWA_MAX_PROFILES` et que l'e-mail n'est pas déjà enregistré.
   - Crée un nouveau `PortfolioProfile` (avec `id` slug unique généré côté serveur, `snapshot` vide, `alerts=AlertSettings()`), sauvegarde dans `PortfolioStore` avec retry optimiste GCS (`GcsPreconditionError`), puis ouvre la session (`HttpOnly`).
3. **`POST /api/auth/logout`** : supprime le cookie de session.
4. **`GET /api/me`** : retourne le profil courant (sans exposer d'autres profils).

## 4. Endpoints métier `/api/*`
Toutes les routes ci-dessous exigent un cookie de session valide (HTTP `401` sinon) et résolvent **uniquement** le profil associé à la session :

- **`GET /api/portfolio`** : valorisation déterministe (`valuate_portfolio` depuis le catalogue GCS + fallback `yfinance` uniquement si nécessaire), positions, watchlist et entrées catalogue associées (`verdict`, `score`, `breakdown`, `comment`, `summary`).
- **`POST /api/positions/buy`** / **`POST /api/positions/sell`** / **`POST /api/positions/watch`** / **`DELETE /api/positions/{symbol}`** : mêmes règles métier et gestion de concurrence optimiste GCS que le bot Telegram.
- **`POST /api/eval/{symbol}`** : évaluation d'un titre (priorité catalogue frais, sinon calcul + mise en cache), avec les messages d'erreur sûrs de `format_safe_symbol_error`.
- **`POST /api/suggest`** / **`POST /api/advise`** : réutilise `StockSuggester` / `StockAdvisor` avec le même cooldown IA isolé par profil.
- **`PATCH /api/profile`** & **`PATCH /api/profile/alerts`** : mise à jour de `strategy`, `max_position_pct`, `base_currency`, `telegram_chat_id` (liaison optionnelle), et des paramètres `AlertSettings`.

## 5. Règles de sécurité
- **Isolation stricte** : aucun endpoint `/api/*` n'accepte un `profile_id` fourni par le client ; le profil est toujours déduit du cookie signé.
- **Zéro fuite** : `preferences.json` complet n'est jamais renvoyé au client ; les erreurs Gemini/réseau passent par `format_safe_symbol_error`.
- **Concurrence optimiste** : toutes les mutations (`register`, `positions`, `profile`) passent par la boucle de retry `GcsPreconditionError`.
- **Same-origin** : le front étant servi par FastAPI sur le même domaine Cloud Run, aucun CORS permissif (`*`) n'est ouvert.

## 6. Critères d'acceptation
- Tests unitaires isolés (`tests/test_web_api.py` / `tests/test_contracts.py`) couvrant :
  - Rétrocompatibilité des `preferences.json` sans `email` et profils PWA sans `telegram_chat_id`.
  - Vérification du jeton Google simulé, rejet d'e-mail non vérifié ou non autorisé, cookie `HttpOnly` signé.
  - Création de compte (`register`) : succès, rejet sur code d'invitation invalide, rejet au-delà de `PWA_MAX_PROFILES`, et conflit optimiste GCS.
  - CRUD positions, `eval`, `suggest`, `advise`, `alerts` isolés par utilisateur (impossible d'accéder ou modifier un autre profil).
- `python3 harness/check.py` (`ruff`, `mypy`, `pytest`) entièrement vert.
