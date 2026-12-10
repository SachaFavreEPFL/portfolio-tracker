# Étape 5 — Déploiement autonome sur Google Cloud Run

## 1. Objectif
Héberger `02-portfolio-tracker` sur **Google Cloud Run** pour :
1. Exécuter automatiquement l'analyse mensuelle de tous les profils via **Cloud Scheduler** et envoyer les bilans sur Telegram.
2. Recevoir les commandes Telegram (`/display`, `/buy`, `/sell`) 24h/24 en mode **Webhook HTTPS** avec mise à l'échelle à zéro (*scale-to-zero*).

## 2. Service Web (`src/portfolio_tracker/web.py`)
Application **FastAPI** légère exposant 3 routes :

- **`GET /health`** : retourne `{"status": "ok"}` (sonde de santé).
- **`POST /telegram/webhook`** :
  - Vérifie l'en-tête `X-Telegram-Bot-Api-Secret-Token` contre `TELEGRAM_WEBHOOK_SECRET` (sinon `403`).
  - Passe le payload JSON à `TelegramCommandHandler.handle_update(...)`.
  - Envoie la réponse au `chat_id` concerné et retourne `200 OK` (toujours rapidement pour éviter les retries Telegram).
- **`POST /jobs/monthly-run`** :
  - Route déclenchée par **Cloud Scheduler** (authentifiée par OIDC / IAM Cloud Run — refuser tout appel non authentifié en prod).
  - Charge `preferences.json` depuis GCS, puis pour chaque profil :
    1. Récupère les cours (`yfinance`) et calcule la répartition (`portfolio_math.py`) à partir de `profile.snapshot`.
    2. Évalue les titres de la watchlist + positions via `GeminiStockEvaluator`.
    3. Envoie le bilan personnalisé au `telegram_chat_id` du profil.

## 3. Conteneurisation & Déploiement
- **`Dockerfile`** : base `python:3.11-slim`, installation du package en mode non-editable, lancement `uvicorn portfolio_tracker.web:app --host 0.0.0.0 --port ${PORT:-8080}`.
- **Secrets (Google Secret Manager ou variables d'environnement Cloud Run)** :
  - `GEMINI_API_KEY`
  - `TELEGRAM_BOT_TOKEN`
  - `TELEGRAM_WEBHOOK_SECRET`
  - `PORTFOLIO_GCS_BUCKET`
- **Cloud Run** :
  - `--no-allow-unauthenticated` si seul Scheduler + passerelle, **OU** `--allow-unauthenticated` pour `/telegram/webhook` (protégé par `TELEGRAM_WEBHOOK_SECRET`) et vérification stricte du token OIDC sur `/jobs/monthly-run`.
  - `min-instances=0`, `max-instances=1` (largement suffisant et évite tout dépassement de coût).

## 4. Cloud Scheduler (Cron mensuel)
- Fréquence : ex. `0 9 1 * *` (le 1er de chaque mois à 09h00, fuseau `Europe/Paris`).
- Cible : `POST https://<cloud-run-url>/jobs/monthly-run` avec jeton **OIDC** du Service Account dédié.
- Activation du webhook Telegram une fois déployé :
  `setWebhook` vers `https://<cloud-run-url>/telegram/webhook` avec `secret_token`.

## 5. Critères d'acceptation
- Tests FastAPI (`TestClient`) vérifiant : rejet `403` si `X-Telegram-Bot-Api-Secret-Token` invalide, traitement `/display` / `/buy` / `/sell`, exécution complète de `/jobs/monthly-run` avec mocks GCS/Gemini/Telegram.
- `python3 harness/check.py` vert avant déploiement.
