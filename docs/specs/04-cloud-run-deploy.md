# Étape 5 — Déploiement autonome sur Google Cloud Run

## 1. Objectif
Héberger `02-portfolio-tracker` sur **Google Cloud Run** pour :
1. Exécuter automatiquement l'analyse mensuelle de tous les profils via **Cloud Scheduler** et envoyer les bilans sur Telegram.
2. Recevoir les commandes Telegram (`display`, `buy`, `sell`, `eval`, `help`) 24h/24 en mode **Webhook HTTPS** avec mise à l'échelle à zéro (*scale-to-zero*).

## 2. Service Web (`src/portfolio_tracker/web.py`)
Application **FastAPI** légère exposant 3 routes :

- **`GET /health`** : retourne `{"status": "ok"}` (sonde de santé Cloud Run).
- **`POST /telegram/webhook`** :
  - Vérifie l'en-tête `X-Telegram-Bot-Api-Secret-Token` en temps constant contre `TELEGRAM_WEBHOOK_SECRET` **avant toute lecture du corps HTTP** (sinon `403`), puis applique un plafond de taille (`1 Mo`, sinon `413`).
  - Déduplique les `update_id` déjà traités afin d'éviter les doubles exécutions (`buy`/`sell`, coûts Gemini) lors des retries automatiques Telegram.
  - Passe le payload JSON à `TelegramCommandHandler.handle_update(...)` et envoie la réponse au `chat_id` concerné.
  - **Mode d'exécution (`PORTFOLIO_WEBHOOK_BACKGROUND_EVAL`)** :
    - `false` par défaut : exécution synchrone dans le cycle de vie de la requête HTTP afin de garantir la fin du traitement avant que Cloud Run ne réduise le CPU (*scale-to-zero* / *CPU throttling* activé par défaut).
    - `true` : envoi immédiat d'un accusé de réception puis délégation des commandes longues (`eval`) en `BackgroundTasks`. **À n'activer que si Cloud Run est déployé avec `--no-cpu-throttling`**, sinon les tâches d'arrière-plan risquent d'être interrompues dès la réponse HTTP renvoyée.
- **`POST /jobs/monthly-run`** :
  - Authentification applicative vérifiée côté serveur (sinon `403`) :
    - **Mode recommandé (OIDC Google)** : validation cryptographique du jeton `Authorization: Bearer <jwt>` émis par Cloud Scheduler (`MONTHLY_JOB_OIDC_AUDIENCE` + `MONTHLY_JOB_OIDC_EMAIL`, émetteur Google et `email_verified=true`), sans stocker de secret statique en clair dans les en-têtes Cloud Scheduler.
    - **Mode secret partagé (`X-Job-Secret`)** : comparaison en temps constant contre `MONTHLY_JOB_SECRET` (utilisable seul ou en défense en profondeur en complément d'OIDC).
  - Charge `preferences.json` depuis GCS (`PORTFOLIO_GCS_BUCKET`, **obligatoire sur Cloud Run** : le repli silencieux vers le stockage local éphémère est refusé dès que `K_SERVICE` est présent), puis pour chaque profil :
    1. Récupère les cours (`yfinance`) et calcule la répartition (`portfolio_math.py`) à partir de `profile.snapshot`.
    2. Évalue les titres de la watchlist + positions via `GeminiStockEvaluator` (avec court-circuit immédiat en cas d'erreur d'authentification Gemini `401`/`403`).
    3. Envoie le bilan personnalisé (incluant les éventuelles erreurs par symbole) au `telegram_chat_id` du profil.
  - Renvoie **HTTP `409`** si une exécution mensuelle est déjà en cours (protection anti-réentrance contre les retries simultanés).
  - Renvoie **HTTP `500`** si tous les profils ont échoué (`profiles_total > 0` et `profiles_succeeded == 0`) afin que Cloud Scheduler détecte l'échec et puisse relancer ou alerter.
  - Les détails techniques des exceptions sont journalisés côté serveur (Cloud Logging, format JSON structuré dès que `K_SERVICE` est défini) et sanitisés dans la réponse JSON HTTP.
- **Documentation OpenAPI (`/docs`, `/redoc`, `/openapi.json`)** :
  - Désactivée par défaut en production (`PORTFOLIO_ENABLE_DOCS` absent ou `false`) : ces routes renvoient `404`.
  - Réactivable explicitement en environnement de développement avec `PORTFOLIO_ENABLE_DOCS=true`.

## 3. Conteneurisation (`Dockerfile`)
- Base figée `python:3.12.9-slim-bookworm` et dépendances runtime verrouillées dans `requirements.lock` (`pip install --no-cache-dir -r requirements.lock` puis `--no-deps .`).
- **Exécution non-privilégiée en lecture seule** : le processus tourne sous `appuser`, tandis que `/app` et `site-packages` restent détenus par `root:root` (lecture seule pour `appuser`, sources de build supprimées après installation).
- **Durcissement supply-chain recommandé en production stricte** :
  - Figer l'image de base par empreinte (`FROM python:3.12.9-slim-bookworm@sha256:...`, digest consultable via `docker buildx imagetools inspect python:3.12.9-slim-bookworm`).
  - Générer les empreintes SHA-256 dans `requirements.lock` (ex. `pip-compile --generate-hashes`) et installer avec `pip install --no-cache-dir --require-hashes -r requirements.lock`.
- **Cache marché éphémère** : `ENV PORTFOLIO_TRACKER_CACHE_PATH=/tmp/stocks_cache.json` afin d'écrire le cache local dans `/tmp` (système de fichiers inscriptible en mémoire sur Cloud Run, compatible avec l'utilisateur non-root).
- **Arrêt gracieux (`SIGTERM`)** : lancement via :
  ```dockerfile
  CMD ["sh", "-c", "exec uvicorn portfolio_tracker.web:app --host 0.0.0.0 --port ${PORT:-8080}"]
  ```
  L'instruction `exec` remplace le processus shell (PID 1) par `uvicorn` afin que Cloud Run propage directement le signal `SIGTERM` au serveur ASGI lors des mises en veille ou redéploiements.

## 4. Secrets et Variables d'environnement

### Secrets (Google Secret Manager)
À stocker dans **Secret Manager** et injecter dans Cloud Run via `--set-secrets` (ne jamais les commiter ni les passer en clair dans les scripts versionnés) :

| Secret | Rôle |
| --- | --- |
| `GEMINI_API_KEY` | Clé API Gemini pour `GeminiStockEvaluator`. |
| `TELEGRAM_BOT_TOKEN` | Jeton du bot Telegram pour l'envoi des réponses et bilans. |
| `TELEGRAM_WEBHOOK_SECRET` | Secret attendu dans l'en-tête `X-Telegram-Bot-Api-Secret-Token` sur `POST /telegram/webhook`. |
| `MONTHLY_JOB_SECRET` | *(Optionnel si OIDC activé)* Secret attendu dans l'en-tête `X-Job-Secret` sur `POST /jobs/monthly-run`. |

### Variables d'environnement Cloud Run
À configurer via `--set-env-vars` :

| Variable | Défaut | Rôle |
| --- | --- | --- |
| `PORTFOLIO_GCS_BUCKET` | *(obligatoire sur Cloud Run)* | Nom du bucket GCS hébergeant `preferences.json`. |
| `PORTFOLIO_GCS_OBJECT` | `preferences.json` | Nom de l'objet JSON dans le bucket GCS. |
| `MONTHLY_JOB_OIDC_AUDIENCE` | *(recommandé en prod)* | Audience OIDC attendue pour les jetons Cloud Scheduler sur `/jobs/monthly-run` (`https://<cloud-run-url>/jobs/monthly-run`). |
| `CATALOG_REFRESH_OIDC_AUDIENCE` | *(recommandé en prod)* | Audience OIDC dédiée et isolée pour `/jobs/refresh-catalog` (`https://<cloud-run-url>/jobs/refresh-catalog`). Aucun repli vers `MONTHLY_JOB_OIDC_AUDIENCE` (*fail-closed* `403` si absente avec OIDC activé). |
| `MONTHLY_JOB_OIDC_EMAIL` | *(recommandé en prod)* | Email du Service Account Cloud Scheduler autorisé à déclencher `/jobs/monthly-run` et `/jobs/refresh-catalog`. |
| `GEMINI_MODEL` | `gemini-4-hydrogen` (`DEFAULT_GEMINI_MODEL`) | Modèle Gemini résolu automatiquement par `GeminiStockEvaluator` (repli sur le modèle par défaut si absent ou vide). |
| `PORTFOLIO_TRACKER_CACHE_PATH` | `/tmp/stocks_cache.json` *(via `Dockerfile`)* | Chemin du cache JSON local des données `yfinance`. |
| `PORTFOLIO_ENABLE_DOCS` | `false` | Active `/docs`, `/redoc` et `/openapi.json` uniquement si défini à `true`. |
| `PORTFOLIO_LOG_LEVEL` | `INFO` | Niveau de journalisation du package `portfolio_tracker` (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`). |
| `PORTFOLIO_WEBHOOK_BACKGROUND_EVAL` | `false` | Exécution synchrone par défaut (compatible *scale-to-zero* / *CPU throttling*). Passer à `true` avec `--no-cpu-throttling` pour les portefeuilles multi-titres risquant de dépasser le timeout webhook Telegram (~60s). |

## 5. Déploiement Cloud Run & Cloud Scheduler

### Service Account runtime dédié (moindre privilège)
Ne pas utiliser le compte de service Compute Engine par défaut (`roles/editor`). Créer un Service Account dédié au conteneur Cloud Run et ne lui accorder que les droits strictement nécessaires :

```zsh
gcloud iam service-accounts create portfolio-tracker-runtime \
  --display-name "Portfolio Tracker Cloud Run Runtime"

# Accès lecture/écriture limité au seul bucket GCS des préférences
gcloud storage buckets add-iam-policy-binding "gs://<votre-bucket>" \
  --member "serviceAccount:portfolio-tracker-runtime@<gcp-project-id>.iam.gserviceaccount.com" \
  --role "roles/storage.objectUser"

# Accès limité aux seuls secrets nécessaires au service
for SECRET in GEMINI_API_KEY TELEGRAM_BOT_TOKEN TELEGRAM_WEBHOOK_SECRET; do
  gcloud secrets add-iam-policy-binding "${SECRET}" \
    --member "serviceAccount:portfolio-tracker-runtime@<gcp-project-id>.iam.gserviceaccount.com" \
    --role "roles/secretmanager.secretAccessor"
done

# Écriture des journaux structurés dans Cloud Logging
gcloud projects add-iam-policy-binding "<gcp-project-id>" \
  --member "serviceAccount:portfolio-tracker-runtime@<gcp-project-id>.iam.gserviceaccount.com" \
  --role "roles/logging.logWriter"
```

### Déploiement du service Cloud Run
- `min-instances=0`, `max-instances=1` (suffisant pour un usage mono-utilisateur et limite les coûts).
- `--service-account` pointe impérativement vers le Service Account dédié créé ci-dessus.
- `--allow-unauthenticated` est requis si le service reçoit directement le webhook Telegram (protégé par `TELEGRAM_WEBHOOK_SECRET`), tout en protégeant `/jobs/monthly-run` et `/jobs/refresh-catalog` par OIDC Google avec audiences isolées (`MONTHLY_JOB_OIDC_AUDIENCE` et `CATALOG_REFRESH_OIDC_AUDIENCE` + `MONTHLY_JOB_OIDC_EMAIL`) et/ou `MONTHLY_JOB_SECRET`.
  - Si vous séparez le job mensuel sur un service privé dédié, déployez-le avec `--no-allow-unauthenticated` et accordez `roles/run.invoker` au Service Account de Cloud Scheduler.

```zsh
gcloud run deploy portfolio-tracker \
  --source . \
  --region europe-west1 \
  --service-account "portfolio-tracker-runtime@<gcp-project-id>.iam.gserviceaccount.com" \
  --allow-unauthenticated \
  --min-instances 0 \
  --max-instances 1 \
  --timeout 900 \
  --set-env-vars "PORTFOLIO_GCS_BUCKET=<votre-bucket>,GEMINI_MODEL=gemini-4-hydrogen,PORTFOLIO_ENABLE_DOCS=false,PORTFOLIO_WEBHOOK_BACKGROUND_EVAL=false,MONTHLY_JOB_OIDC_AUDIENCE=https://<cloud-run-url>/jobs/monthly-run,CATALOG_REFRESH_OIDC_AUDIENCE=https://<cloud-run-url>/jobs/refresh-catalog,MONTHLY_JOB_OIDC_EMAIL=<scheduler-sa>@<gcp-project-id>.iam.gserviceaccount.com" \
  --set-secrets "GEMINI_API_KEY=GEMINI_API_KEY:latest,TELEGRAM_BOT_TOKEN=TELEGRAM_BOT_TOKEN:latest,TELEGRAM_WEBHOOK_SECRET=TELEGRAM_WEBHOOK_SECRET:latest"
```

> Pour activer `PORTFOLIO_WEBHOOK_BACKGROUND_EVAL=true`, ajouter explicitement `--no-cpu-throttling` à la commande `gcloud run deploy`.

### Cloud Scheduler (Cron mensuel)
- Fréquence : `0 9 1 * *` (le 1er de chaque mois à 09h00, fuseau `Europe/Paris`).
- Cible : `POST https://<cloud-run-url>/jobs/monthly-run`
- Authentification : jeton **OIDC** émis pour le Service Account dédié (`MONTHLY_JOB_OIDC_EMAIL`), vérifié cryptographiquement par `web.py` (aucun secret statique en clair dans les en-têtes Scheduler).

```zsh
gcloud scheduler jobs create http portfolio-monthly-run \
  --location europe-west1 \
  --schedule "0 9 1 * *" \
  --time-zone "Europe/Paris" \
  --http-method POST \
  --attempt-deadline 900s \
  --max-retry-attempts 0 \
  --uri "https://<cloud-run-url>/jobs/monthly-run" \
  --oidc-service-account-email "<scheduler-sa>@<gcp-project-id>.iam.gserviceaccount.com" \
  --oidc-token-audience "https://<cloud-run-url>/jobs/monthly-run"
```

### Activation du webhook Telegram
Une fois le service déployé, enregistrer l'URL du webhook avec le même secret que `TELEGRAM_WEBHOOK_SECRET` :

```zsh
curl -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/setWebhook" \
  -H "Content-Type: application/json" \
  -d "{\"url\": \"https://<cloud-run-url>/telegram/webhook\", \"secret_token\": \"${TELEGRAM_WEBHOOK_SECRET}\"}"
```

## 6. Critères d'acceptation
- Tests FastAPI (`TestClient`) vérifiant :
  - Rejet `403` si `X-Telegram-Bot-Api-Secret-Token` absent ou invalide sur `POST /telegram/webhook`.
  - Rejet `403` si `X-Job-Secret` absent ou invalide sur `POST /jobs/monthly-run`.
  - Retour `404` sur `/docs`, `/redoc` et `/openapi.json` par défaut (`PORTFOLIO_ENABLE_DOCS=false`), et disponibilité lorsque `PORTFOLIO_ENABLE_DOCS=true`.
  - Exécution synchrone par défaut sur `POST /telegram/webhook` (`PORTFOLIO_WEBHOOK_BACKGROUND_EVAL=false`) et délégation arrière-plan uniquement lorsque `PORTFOLIO_WEBHOOK_BACKGROUND_EVAL=true`.
  - Traitement `display` / `buy` / `sell` / `eval` et exécution complète de `/jobs/monthly-run` avec mocks GCS/Gemini/Telegram (sans exposition des exceptions brutes dans la réponse HTTP).
- `python3 harness/check.py` vert avant déploiement.
