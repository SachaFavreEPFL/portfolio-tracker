# Spécifications — Vue d'ensemble & Feuille de route

## 1. Objectif
Faire évoluer `02-portfolio-tracker` d'un outil CLI mono-utilisateur vers un assistant autonome multi-profils :
- Gestion de **plusieurs personnes** (`preferences.json`) avec stratégies d'investissement et portefeuilles distincts.
- Prise en compte du **snapshot de portefeuille** (actions + quantités) et de sa **répartition réelle** dans les évaluations Gemini.
- Interaction bidirectionnelle via **Bot Telegram** (consultation, mise à jour d'achats/ventes, réception des bilans).
- Exécution autonome mensuelle sur **Google Cloud Run** + **Cloud Scheduler**, avec persistance sur **Google Cloud Storage (GCS)**.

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
| **8. Calibration scoring & Top 5** | Règle de rééquilibrage cible (`min(100/N, max_position_pct)`) avec repli propre pour le Top 5 priorités (`compute_target_weight_pct`, `select_buy_priorities`) et règles de calibration Gemini (CapEx IA/FCF, `PER fwd` atypiques, cohérence `ACHAT`) | [`07-scoring-and-priorities-fix.md`](07-scoring-and-priorities-fix.md) |
| **9. Gestion de la watchlist** | Ajout des commandes Telegram `watch` / `remove` et conservation en watchlist (`shares=0`) lors d'une vente totale (`sell`) | [`08-watchlist-commands.md`](08-watchlist-commands.md) |
| **10. Propositions de diversification** | Commande Telegram `suggest` interrogeant Gemini (sans quantités ni montants) pour proposer 3 nouvelles actions hors portefeuille/watchlist | [`09-diversification-suggestions.md`](09-diversification-suggestions.md) |
| **11. Alertes passives** | Détection déterministe (verdict, score, prix, 52 sem., exposition) lors de `/jobs/refresh-catalog`, ciblage possesseurs/watchers, cooldown anti-spam et `alerts on/off` | [`10-passive-alerts.md`](10-passive-alerts.md) |

## 3. Principes d'architecture conservés
- **Contrats séparés** : tous les modèles Pydantic (`frozen=True`) et `Protocol` restent dans `src/portfolio_tracker/contracts.py`.
- **Calcul déterministe en Python, analyse qualitative par Gemini** : les valorisations et pourcentages de répartition sont calculés en Python avant d'être injectés dans le prompt.
- **Découplage stockage & transport** :
  - `PortfolioStore` permet de passer de JSON local (tests / dev) à GCS (prod) sans modifier le code métier.
  - Les handlers Telegram sont découplés du transport (*polling* en local, *webhook* sur Cloud Run).
- **Vérification continue** : chaque étape doit passer `python3 harness/check.py` (`ruff`, `mypy`, `pytest` isolés sans réseau).
