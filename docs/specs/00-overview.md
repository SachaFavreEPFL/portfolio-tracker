# Spécifications — Vue d'ensemble & Feuille de route

## 1. Objectif
Faire évoluer `02-portfolio-tracker` d'un outil CLI mono-utilisateur vers un assistant autonome multi-profils :
- Gestion de **plusieurs personnes** (`preferences.json`) avec stratégies d'investissement et portefeuilles distincts.
- Prise en compte du **snapshot de portefeuille** (actions + quantités) et de sa **répartition réelle** dans les évaluations Gemini.
- Interaction bidirectionnelle via **Bot Telegram** (consultation, mise à jour d'achats/ventes, réception des bilans).
- Exécution autonome mensuelle sur **Google Cloud Run** + **Cloud Scheduler**, avec persistance sur **Google Cloud Firestore** (migré depuis GCS).

## 2. Ordre d'implémentation (étapes)

| Étape | Périmètre | Spec détaillée |
| --- | --- | --- |
| **1. Infra GCP (fait)** | Compte GCP, facturation, activation GCS / Cloud Run / Cloud Scheduler | — |
| **2. Socle métier & multi-profils** | Contrats `UserProfile` / `PortfolioSnapshot`, calcul de répartition, injection dans Gemini, `JsonPortfolioStore` | [`01-domain-and-profiles.md`](01-domain-and-profiles.md) |
| **3. Stockage GCS** | `GcsPortfolioStore` derrière le même `Protocol` + gestion de concurrence (`if_generation_match`) | [`02-gcs-storage.md`](02-gcs-storage.md) |
| **4. Bot Telegram (local)** | Commandes `display`, `buy`, `sell`, `eval`, `help` (compatible JSON local & GCS) + envoi des bilans en mode *polling* | [`03-telegram-bot.md`](03-telegram-bot.md) |
| **5. Déploiement Cloud Run** | Endpoint FastAPI (Webhook Telegram + Job mensuel), `Dockerfile`, Cloud Scheduler | [`04-cloud-run-deploy.md`](04-cloud-run-deploy.md) |
| **6. Nettoyage Apple Numbers** | Suppression de `numbers_portfolio.py`, `numbers-parser` et des options CLI associées (remplacés par GCS + historique Telegram) | [`05-cleanup-numbers.md`](05-cleanup-numbers.md) |
| **7. Catalogue global GCS** | Catalogue global synchronisé (`catalog/<SYMBOL>.json`) rafraîchi par job périodique (`POST /jobs/refresh-catalog`), validation `yfinance` avant ajout, purge des titres retirés et restitution rapide sur `eval` | [`06-gcs-shared-cache.md`](06-gcs-shared-cache.md) |
| **8. Qualité des analyses & suppression du Top 5** | Suppression du Top 5, scoring décomposé en 4 sous-scores (`0-25`, 50 % fondamentaux/valo + 50 % actualité/risques), `StockData` enrichi, `temperature: 0.2` et fiche détaillée sur `eval <SYMBOL>` | [`07-scoring-and-priorities-fix.md`](07-scoring-and-priorities-fix.md) |
| **9. Gestion de la watchlist** | Ajout des commandes Telegram `watch` / `remove` et conservation en watchlist (`shares=0`) lors d'une vente totale (`sell`) | [`08-watchlist-commands.md`](08-watchlist-commands.md) |
| **10. Propositions de diversification** | Commande Telegram `suggest` interrogeant Gemini (sans quantités ni montants) pour proposer 3 nouvelles actions hors portefeuille/watchlist | [`09-diversification-suggestions.md`](09-diversification-suggestions.md) |
| **11. Conseil global (`advise`)** | *(Brouillon)* Commande Telegram `advise` analysant le portefeuille global (renforcement, allègement, initiation, diversification) | [`10-portfolio-advise.md`](10-portfolio-advise.md) |
| **12. Rafraîchissement journalier découplé** | Job journalier `yfinance` + réévaluation Gemini conditionnelle (TTL 7 jours ou variation ≥ ±5 %) pour diviser les coûts tout en gardant la réactivité | [`11-smart-catalog-refresh.md`](11-smart-catalog-refresh.md) |
| **13. Nettoyage `seval`** | *(Basse priorité)* Suppression de la commande temporaire `seval` devenue obsolète avec le job catalogue | [`12-cleanup-seval.md`](12-cleanup-seval.md) |
| **14. Alertes passives** | Détection déterministe (verdict, score, prix, 52 sem., exposition) lors de `/jobs/refresh-catalog`, ciblage possesseurs/watchers, cooldown anti-spam et `alerts on/off` | [`13-passive-alerts.md`](13-passive-alerts.md) |
| **15. Messages d'erreur explicites et sûrs** | Granularité des erreurs Gemini/réseau (`503` surcharge, timeout FR, réseau, réponse invalide) dans `format_safe_symbol_error` sans fuite de secret | [`14-error-messages.md`](14-error-messages.md) |
| **16. Auth Google Sign-In, inscription & API REST** | Authentification par e-mail Google Sign-In, création de compte contrôlée, cookie `HttpOnly` et endpoints `/api/*` sur le même service Cloud Run | [`15-pwa-auth-and-api.md`](15-pwa-auth-and-api.md) |
| **17. Interface PWA & Cloud Run mono-service** | Frontend React/Vite/TypeScript installable (PWA), Service Worker et `Dockerfile` multi-stage servi par FastAPI | [`16-pwa-frontend.md`](16-pwa-frontend.md) |
| **18. Migration BDD Firestore (Priorité 1)** | Remplacement de GCS (`preferences.json` + catalogue + états d'alerte) par Google Cloud Firestore (Free Tier, isolation par document) | [`17-firestore-database.md`](17-firestore-database.md) |
| **19. Persistance navigation & Achat direct (Priorité 2)** | *(À venir)* Conservation de `suggest`/`advise` entre onglets, bouton d'achat direct vers `Actions & Eval` et correctifs d'état | [`18-pwa-navigation-and-state.md`](18-pwa-navigation-and-state.md) |
| **20. Recherche `yfinance` & UI mobile (Priorité 3)** | *(À venir)* Bouton *Rechercher* (`yfinance` seul) distinct de *Analyser* (Gemini), correction du décalage barre inférieure mobile et sources repliées par défaut | [`19-stock-search-and-mobile-ui.md`](19-stock-search-and-mobile-ui.md) |
| **21. Suppression du bot Telegram (Priorité 4)** | *(À venir)* Retrait complet de `telegram_bot.py`, du webhook et des champs Telegram dans le backend et la PWA | [`20-remove-telegram.md`](20-remove-telegram.md) |
| **22. Télémétrie appels `yfinance` & Gemini** | *(À venir)* Journalisation dans Firestore des appels externes (acteur utilisateur/job, symboles, statut, erreurs, latence) avec TTL | [`21-api-usage-tracking.md`](21-api-usage-tracking.md) |
| **23. Autocomplétion symboles & noms** | *(À venir)* Index statique léger (S&P 500, CAC 40, DAX, ETF) + catalogue Firestore filtré en local pour suggestions instantanées | [`22-symbol-autocomplete-search.md`](22-symbol-autocomplete-search.md) |
| **24. Refonte alertes DCA & Cherry Picking** | *(À venir)* Simplification à 2 signaux actionnables (`REBALANCE`, `WATCH`) affichés directement dans la PWA | [`23-alerts-refonte-dca.md`](23-alerts-refonte-dca.md) |
| **25. Prise en compte des ETF** | *(À venir)* Détection `EQUITY`/`ETF`, paramètre `include_etfs` (défaut `True`) et adaptation des prompts Gemini (`eval`, `suggest`, `advise`) | [`24-etf-support.md`](24-etf-support.md) |
| **26. Nettoyage infra GCP (env, secrets & GCS)** | *(À faire après #21)* Suppression des variables d'env, secrets Secret Manager (`TELEGRAM_*`) et accès/bucket GCS obsolètes | [`25-cleanup-gcp-env-and-secrets.md`](25-cleanup-gcp-env-and-secrets.md) |
| **27. Cibles `%` et montants indicatifs sur `advise`** | Ajout de `target_weight_pct`, calcul serveur d'un montant indicatif arrondi (`estimated_amount_delta`, sans nombre d'actions ni exécution 1-clic) et correctif devise sur `GET /api/portfolio` | [`26-advise-targets-and-amounts.md`](26-advise-targets-and-amounts.md) |

## 3. Principes d'architecture conservés
- **Contrats séparés** : tous les modèles Pydantic (`frozen=True`) et `Protocol` restent dans `src/portfolio_tracker/contracts.py`.
- **Calcul déterministe en Python, analyse qualitative par Gemini** : les valorisations et pourcentages de répartition sont calculés en Python avant d'être injectés dans le prompt.
- **Découplage stockage & transport** :
  - `PortfolioStore` permet de passer de JSON local (tests / dev) à Firestore (prod) sans modifier le code métier.
  - Les handlers Telegram sont découplés du transport (*polling* en local, *webhook* sur Cloud Run).
- **Vérification continue** : chaque étape doit passer `python3 harness/check.py` (`ruff`, `mypy`, `pytest` isolés sans réseau).
