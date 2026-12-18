# Étape 17 — Migration vers Google Cloud Firestore (BDD)

## 1. Objectif & Choix technologique
Remplacer le stockage par fichiers JSON sur Google Cloud Storage (`preferences.json`, `catalog/*.json`, `alert_states.json`) par une **vraie base de données managée** : **Google Cloud Firestore (en mode Native)** — la base de données de Firebase/GCP.

### Pourquoi Cloud Firestore ?
- **Coût gratuit (Free Tier permanent GCP)** : 50 000 lectures/jour, 20 000 écritures/jour, 20 000 suppressions/jour et 1 Go de stockage gratuits — largement suffisant pour 1 à 5 utilisateurs, contrairement à Cloud SQL (facturé en continu même à vide).
- **Zéro gestion de serveur & IAM natif** : le conteneur Cloud Run s'authentifie via son Service Account (`roles/datastore.user`), sans mot de passe ni connecteur VPC.
- **Isolation atomique par document** : chaque profil, chaque titre du catalogue et chaque état d'alerte possède son propre document. Plus de réécriture complète d'un unique `preferences.json` ni de conflits inter-utilisateurs.

## 2. Modèle de données Firestore

### Collection `profiles` (ID du document = `profile.id`)
Contient les données de `PortfolioProfile` :
- `id: string`
- `name: string`
- `email: string` (normalisé en minuscules)
- `strategy: string`
- `max_position_pct: number`
- `base_currency: string | null`
- `alerts: map` (`AlertSettings`)
- `snapshot: map` (`updated_at`, `cash`, `positions[]`)

### Collection `catalog` (ID du document = `symbol` normalisé, ex. `AAPL`, `MC.PA`)
Contient les données de `CatalogEntry` :
- `symbol: string`
- `stock: map` (`StockData`)
- `evaluation: map | null` (`StockEvaluation`, optionnel tant qu'aucune analyse IA n'a été lancée)
- `updated_at: timestamp`
- `market_updated_at: timestamp` *(distingue la fraîcheur du cours `yfinance` de celle de l'analyse Gemini)*

### Collection `alert_states` (ID du document = `profile.id`)
Contient l'état de cooldown des alertes passives du profil (`AlertState`).

## 3. Architecture & Contrats (`src/portfolio_tracker/`)
- Conserver les `Protocol` existants (`PortfolioStore`, `StockCatalogStore`, `AlertStateStore`) et `JsonPortfolioStore` pour les tests unitaires isolés et le mode local.
- Créer `src/portfolio_tracker/firestore_store.py` implémentant :
  - `FirestorePortfolioStore` : lecture/écriture ciblée par `profile_id`, transaction Firestore pour la création de compte (`register` avec vérification d'unicité `email` et plafond `PWA_MAX_PROFILES`) et les mutations de positions (`buy`, `sell`, `watch`, `remove`).
  - `FirestoreCatalogStore` : `get_entry(symbol)`, `save_entry(entry)`, `list_entries()`, `delete_entry(symbol)`.
  - `FirestoreAlertStateStore` : `load_state(profile_id)` / `save_state(profile_id, state)`.
- Mettre à jour les fabriques (`create_portfolio_store`, `create_catalog_store`, `create_alert_state_store`) :
  - Sur Cloud Run (`K_SERVICE` défini) ou si `PORTFOLIO_FIRESTORE_PROJECT` / `GOOGLE_CLOUD_PROJECT` est configuré, utiliser Firestore par défaut (refus de repli silencieux vers JSON local sur Cloud Run).
- Remplacer `google-cloud-storage` par `google-cloud-firestore` dans `pyproject.toml` et `requirements.lock` après migration, puis supprimer `gcs_store.py`, `gcs_catalog.py` et leurs tests dédiés.

## 4. Plan de migration depuis GCS
1. Activer l'API Firestore (`firestore.googleapis.com`) et créer la base `(default)` en mode **Native** dans la région `europe-west9` (ou multi-région `eur3`).
2. Accorder `roles/datastore.user` au Service Account runtime de Cloud Run.
3. Exécuter un script one-shot (`scripts/migrate_gcs_to_firestore.py`, supprimable ensuite) lisant `1.json` et le catalogue depuis `portfolio-tracker-x` et les insérant dans Firestore.
4. Déployer la nouvelle version et vérifier les profils/positions en PWA avant de retirer les anciennes variables `PORTFOLIO_GCS_*`.

## 5. Critères d'acceptation
- Tests unitaires isolés (`tests/test_firestore_store.py`) avec client Firestore mocké couvrant CRUD profils, unicité e-mail, plafond `PWA_MAX_PROFILES`, transactions et catalogue.
- `python3 harness/check.py` entièrement vert sans appel réseau réel.
