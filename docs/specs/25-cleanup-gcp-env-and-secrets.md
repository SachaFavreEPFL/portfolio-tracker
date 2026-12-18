# Étape 26 — Nettoyage des variables d'environnement, secrets et ressources GCS/Telegram

## 1. Objectif
Supprimer les variables d'environnement Cloud Run, les secrets Secret Manager et les accès/ressources GCS devenus inutiles une fois que :
- **Firestore** est validé en production ([`17-firestore-database.md`](17-firestore-database.md)) ;
- **Telegram** est entièrement retiré du code et déployé ([`20-remove-telegram.md`](20-remove-telegram.md)).

> [!WARNING]
> Ne pas exécuter ce nettoyage avant le déploiement effectif de `20-remove-telegram.md` et la validation complète de Firestore en production.

---

## 2. Check-list Cloud Run (`portfolio-tracker`, `europe-west9`)

### A. Retirer les variables d'environnement et secrets attachés au service
```zsh
gcloud run services update portfolio-tracker \
  --region europe-west9 \
  --remove-env-vars="PORTFOLIO_GCS_BUCKET,PORTFOLIO_GCS_OBJECT,PORTFOLIO_WEBHOOK_BACKGROUND_EVAL" \
  --remove-secrets="TELEGRAM_BOT_TOKEN,TELEGRAM_WEBHOOK_SECRET"
```
*(Si `MONTHLY_JOB_SECRET` ou `PORTFOLIO_GCS_CATALOG_PREFIX` / `PORTFOLIO_GCS_ALERTS_PREFIX` étaient définis, les ajouter également. Conserver `CATALOG_REFRESH_OIDC_AUDIENCE` et `MONTHLY_JOB_OIDC_EMAIL` si Cloud Scheduler continue d'appeler `/jobs/refresh-catalog`.)*

### B. Désactiver le webhook côté Telegram (optionnel)
Avant de supprimer le jeton :
```zsh
curl -s "https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/deleteWebhook"
```

### C. Supprimer les secrets devenus inutiles dans Google Secret Manager
```zsh
gcloud secrets delete TELEGRAM_BOT_TOKEN --project=gen-lang-client-0423255552
gcloud secrets delete TELEGRAM_WEBHOOK_SECRET --project=gen-lang-client-0423255552
```
*(Conserver impérativement : `GEMINI_API_KEY`, `PWA_SESSION_SECRET`, `PWA_INVITE_CODE`.)*

---

## 3. Nettoyage GCS (après période de rétention / backup)

1. **Retirer l'accès IAM du Service Account runtime sur l'ancien bucket** :
   ```zsh
   gcloud storage buckets remove-iam-policy-binding gs://portfolio-tracker-x \
     --member="serviceAccount:portfolio-tracker@gen-lang-client-0423255552.iam.gserviceaccount.com" \
     --role="roles/storage.objectUser"
   ```
2. **Archiver ou supprimer le bucket** (uniquement quand vous êtes certain de ne plus avoir besoin de `1.json`) :
   ```zsh
   # Sauvegarde locale préalable recommandée
   gcloud storage cp -r gs://portfolio-tracker-x ./backup-gcs-portfolio-tracker

   # Suppression définitive (irréversible)
   gcloud storage rm -r gs://portfolio-tracker-x
   ```

---

## 4. Reset de la BDD Firestore (repartir à zéro et tester l'onboarding)
Pour supprimer les documents et champs hérités de la migration GCS (ex. `telegram_chat_id`, anciens profils/portefeuilles, anciens états d'alertes) et tester la création de compte (`POST /api/auth/register`) sur une base vierge :

> [!CAUTION]
> Action irréversible : réaliser un export préalable si nécessaire (`gcloud firestore export gs://<backup-bucket>`).

Les collections utilisées par l'application (`src/portfolio_tracker/firestore_store.py`) sont :
- `profiles` (`DEFAULT_PROFILES_COLLECTION`) : profils utilisateurs, identifiants PWA et portefeuilles ;
- `alert_states` (`DEFAULT_ALERT_STATES_COLLECTION`) : historique/états des alertes passives par profil ;
- `catalog` (`DEFAULT_CATALOG_COLLECTION`) : cache partagé des fiches marché (`yfinance`) et évaluations IA (Gemini).

### Option A — Reset utilisateurs uniquement (recommandé)
Supprime `profiles` et `alert_states` tout en conservant `catalog` pour ne pas perdre le cache des analyses Gemini déjà générées :
```zsh
gcloud firestore bulk-delete \
  --project=gen-lang-client-0423255552 \
  --collection-ids=profiles,alert_states
```

### Option B — Reset complet (toutes collections)
Supprime également `catalog` pour repartir d'une base Firestore 100 % vide :
```zsh
gcloud firestore bulk-delete \
  --project=gen-lang-client-0423255552 \
  --collection-ids=profiles,alert_states,catalog
```

*(Alternative via la console GCP : Firestore Studio → supprimer les collections concernées.)*

---

## 5. Critères de validation
- `gcloud run services describe portfolio-tracker --region europe-west9` ne liste plus aucune variable/secret `GCS` ou `TELEGRAM`.
- Après reset Firestore, la création d'un nouveau compte depuis la PWA (avec `PWA_INVITE_CODE`) crée un document `profiles` propre (avec `email`, sans `telegram_chat_id`).
- `GET /health`, l'authentification PWA (`/api/*`) et le job `/jobs/refresh-catalog` fonctionnent sans erreur dans Cloud Logging.
