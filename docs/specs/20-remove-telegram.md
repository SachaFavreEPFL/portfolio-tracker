# Étape 20 — Suppression du bot Telegram

## 1. Objectif
Simplifier l'architecture et la surface de maintenance en retirant intégralement le bot Telegram, l'ensemble des tests et usages étant désormais centralisés sur la PWA.

## 2. Suppression de code & scripts
- **Supprimer** :
  - `src/portfolio_tracker/telegram_bot.py`
  - `scripts/run_bot.py`
  - `tests/test_telegram_bot.py`
- **Nettoyer `src/portfolio_tracker/web.py`** :
  - Supprimer la route `POST /telegram/webhook` et les dépendances `TelegramClient`, `TelegramCommandHandler`, `TELEGRAM_WEBHOOK_SECRET`, `PORTFOLIO_WEBHOOK_BACKGROUND_EVAL`, `processed_update_ids`, `_read_bounded_webhook_body`.
  - Supprimer l'envoi de messages Telegram dans `POST /jobs/monthly-run` et `POST /jobs/refresh-catalog` (les alertes passives peuvent continuer d'être évaluées/stockées en BDD si l'on prévoit leur affichage ultérieur dans la PWA, ou être désactivées proprement).
  - Nettoyer la `navigateFallbackDenylist` de `frontend/vite.config.ts` (retirer `^/telegram/`).
- **Nettoyer `src/portfolio_tracker/contracts.py`** :
  - Retirer `telegram_chat_id` des nouveaux profils PWA (ou le conserver en champ optionnel ignoré lors de la désérialisation le temps de la migration BDD, puis le supprimer une fois les profils Firestore migrés).
  - Exiger `email` comme identifiant obligatoire de `PortfolioProfile`.
- **Nettoyer le Frontend (`frontend/src/`)** :
  - Retirer l'affichage de `telegram_chat_id` dans `LoginOnboardingPage.tsx`, `AdvisorySettingsPage.tsx` et `types/api.ts`.

## 3. Nettoyage Infrastructure (GCP)
- Supprimer les secrets `TELEGRAM_BOT_TOKEN` et `TELEGRAM_WEBHOOK_SECRET` de la configuration Cloud Run (puis de Secret Manager une fois vérifié).
- Optionnel : révoquer le webhook auprès de l'API Telegram (`deleteWebhook`) ou supprimer le bot via `@BotFather`.

## 4. Critères d'acceptation
- Aucune référence résiduelle à `telegram_bot` dans `src/`, `scripts/` ou `tests/`.
- `POST /telegram/webhook` n'existe plus (`404` / fallback SPA ou non routé).
- `python3 harness/check.py` et `cd frontend && npm run build` entièrement verts.
