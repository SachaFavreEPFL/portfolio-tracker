# Portfolio Tracker

Assistant de suivi de portefeuille d'actions multi-profils avec analyses IA (Gemini), données de marché (`yfinance`), interface PWA et persistance sur **Google Cloud Firestore (mode Native)**.

## Stockage & Variables d'environnement Firestore

Les fabriques (`create_portfolio_store`, `create_catalog_store`, `create_alert_state_store`) sélectionnent Firestore automatiquement selon la priorité suivante :
1. Si `require_gcs=True` est demandé explicitement : stockage GCS.
2. Si `PORTFOLIO_FIRESTORE_PROJECT` ou `GOOGLE_CLOUD_PROJECT` est défini (ou `require_firestore=True`) : stockage Firestore.
3. Si `PORTFOLIO_GCS_BUCKET` est défini sans projet Firestore explicite : stockage GCS.
4. Sur **Google Cloud Run** (`K_SERVICE` défini, sans chemin JSON local explicite) : stockage Firestore par défaut (aucun repli silencieux vers JSON local).
5. En local sans configuration cloud : stockage JSON local (`preferences.json`, cache local).

| Variable | Description | Défaut |
| --- | --- | --- |
| `PORTFOLIO_FIRESTORE_PROJECT` | Identifiant du projet GCP hébergeant Firestore (prioritaire sur `GOOGLE_CLOUD_PROJECT`) | — |
| `GOOGLE_CLOUD_PROJECT` | Identifiant du projet GCP standard (utilisé si `PORTFOLIO_FIRESTORE_PROJECT` est absent) | ADC |
| `PORTFOLIO_FIRESTORE_DATABASE` | Nom de la base Firestore cible | `(default)` |
| `K_SERVICE` | Définie automatiquement par Cloud Run ; active Firestore par défaut et interdit le repli JSON local | — |
| `PWA_MAX_PROFILES` | Plafond de profils autorisés lors de l'inscription transactionnelle | `5` |

Collections Firestore utilisées :
- `profiles` : profils utilisateurs (`PortfolioProfile`), indexés par `profile.id` (unicité e-mail normalisé et mutations de positions gérées par transactions Firestore).
- `catalog` : fiches titres et analyses (`CatalogEntry`), indexées par symbole normalisé (ex. `AAPL`, `MC.PA`).
- `alert_states` : horodatages de cooldown des alertes passives, indexés par `profile.id`.

Sur Cloud Run, le Service Account runtime doit disposer du rôle IAM `roles/datastore.user`.

## Migration GCS → Firestore (`scripts/migrate_gcs_to_firestore.py`)

Script one-shot permettant de transférer les profils, les états d'alerte et le catalogue depuis un bucket Google Cloud Storage vers Firestore.

Simulation sans écriture (`--dry-run`) :
```zsh
python3 scripts/migrate_gcs_to_firestore.py \
  --bucket portfolio-tracker-x \
  --gcs-object 1.json \
  --project <GCP_PROJECT_ID> \
  --dry-run
```

Exécution réelle :
```zsh
python3 scripts/migrate_gcs_to_firestore.py \
  --bucket portfolio-tracker-x \
  --gcs-object 1.json \
  --project <GCP_PROJECT_ID>
```

Options disponibles :
- `--bucket` : nom du bucket GCS source (défaut : `$PORTFOLIO_GCS_BUCKET` ou `portfolio-tracker-x`).
- `--gcs-object` : objet JSON des profils dans GCS (défaut : `$PORTFOLIO_GCS_OBJECT` ou `preferences.json`).
- `--catalog-prefix` : préfixe GCS du catalogue (défaut : `$PORTFOLIO_GCS_CATALOG_PREFIX` ou `catalog/`).
- `--alerts-prefix` : préfixe GCS des états d'alertes (défaut : `$PORTFOLIO_GCS_ALERTS_PREFIX` ou `alerts/`).
- `--project` : projet GCP cible pour Firestore (sinon `PORTFOLIO_FIRESTORE_PROJECT`, `GOOGLE_CLOUD_PROJECT` ou ADC).
- `--database` : base Firestore cible (défaut : `PORTFOLIO_FIRESTORE_DATABASE` ou `(default)`).
- `--dry-run` : lit et valide les données GCS sans rien écrire dans Firestore.

## Vérification

```zsh
python3 harness/check.py
```

Pour exécuter uniquement les tests unitaires isolés :
```zsh
python3 scripts/run_test.py
```
