# Étape 3 — Persistance sur Google Cloud Storage (GCS)

## 1. Objectif
Remplacer le stockage disque local par **Google Cloud Storage (GCS)** pour permettre à Cloud Run (stateless) de conserver `preferences.json` et les snapshots de portefeuille de façon durable, sécurisée et sans coût fixe.

## 2. Organisation du bucket
Un seul bucket privé (ex. `portfolio-tracker-data-<project_id>`) contenant un **fichier unique** :
- `preferences.json` : configuration multi-profils (`PreferencesConfig`) incluant le `PortfolioSnapshot` de chaque personne.

### Configuration recommandée du bucket
- **Accès** : *Uniform bucket-level access*, aucun accès public.
- **Versioning** : activé, avec règle de cycle de vie (*Lifecycle*) conservant les **10 dernières versions** non courantes (filet de sécurité en cas d'erreur humaine ou de bug).
- **Région** : US (`us-central1` / `us-east1`) pour rester dans le *Always Free Tier* (5 Gio, 5 000 écritures/mois), ou Europe (`europe-west9` / `europe-west1`) pour un coût négligeable (< 0,01 €/mois).

## 3. Implémentation (`src/portfolio_tracker/gcs_store.py`)
Implémente le `Protocol` `PortfolioStore` défini à l'étape 2 avec `google-cloud-storage` :

- **`load_preferences()`** :
  - Lit `preferences.json`.
  - Si l'objet n'existe pas (`NotFound`), retourne `(PreferencesConfig(profiles=[]), 0)`.
  - Sinon valide avec `PreferencesConfig.model_validate_json(...)` et retourne `(config, int(blob.generation))`.
- **`save_preferences(config, *, version_token)`** :
  - Utilise la précondition optimiste `if_generation_match=version_token` (avec `0` pour création initiale).
  - En cas de conflit (`PreconditionFailed`, HTTP 412) lors d'un achat/vente concurrent : relire `preferences.json` à jour ou remonter une erreur explicite sans écraser silencieusement.

## 4. Authentification & Configuration
- **Production (Cloud Run)** : aucune clé JSON à stocker ; attribuer le rôle IAM **`roles/storage.objectUser`** au Service Account du service Cloud Run.
- **Développement local** : utiliser `gcloud auth application-default login` (ADC) + variables d'environnement `PORTFOLIO_GCS_BUCKET` et `PORTFOLIO_GCS_OBJECT` (optionnelle, défaut `"preferences.json"`, ex. `"sacha.json"`).
- Sélection automatique du store au démarrage : si `PORTFOLIO_GCS_BUCKET` est défini -> `GcsPortfolioStore`, sinon -> `JsonPortfolioStore`.

## 5. Critères d'acceptation
- Tests unitaires isolés avec mock du client GCS vérifiant : lecture, création (`if_generation_match=0`), mise à jour avec génération, et gestion du conflit `412 PreconditionFailed`.
- Test manuel réussi depuis le Mac vers le bucket réel (`--display`, `/buy`, `/sell`).
