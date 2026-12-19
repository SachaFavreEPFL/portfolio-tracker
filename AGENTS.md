# AGENTS.md — Portfolio Tracker

## Objectif du projet
Application de suivi de portefeuille d'actions (Python / FastAPI / PWA) développée de façon incrémentale, avec support CLI et déploiement Cloud Run.

## Architecture
- `src/portfolio_tracker/` : code métier et service web (aucune dépendance vers `harness/` ou `scripts/`).
  - `contracts.py` : modèles Pydantic immuables (`ConfigDict(frozen=True)`) et `Protocol` d'interface.
  - `market_data.py` : fournisseur `yfinance` avec cache JSON local (TTL 24h, écriture atomique).
  - `evaluator.py` : évaluation d'actions et recommandations via l'API Gemini.
  - `_evaluation.py` : helpers internes partagés pour l'évaluation contextuelle et le formatage d'erreurs.
  - `_http.py` : utilitaires HTTP JSON (retry/backoff) et lecture `.env` partagés.
  - `portfolio_math.py` : calculs de valorisation et d'allocation de portefeuille.
  - `alerts.py` : évaluation passive d'alertes d'évolution, anti-spam et stockage d'état par profil.
  - `json_store.py` : stockage local atomique de `preferences.json`.
  - `gcs_store.py` : stockage des profils/préférences sur Google Cloud Storage (repli Firestore/local).
  - `gcs_catalog.py` : catalogue de valeurs et données de marché sur GCS.
  - `firestore_store.py` : stockage Google Cloud Firestore (mode Native) pour profils, catalogue et alertes.
  - `web.py` : service web FastAPI pour Cloud Run (API PWA et jobs Cloud Scheduler).
  - `data/` : données statiques embarquées (ex. `ticker_index.json` pour l'autocomplétion).
- `frontend/` : PWA React / TypeScript / Vite / Tailwind CSS.
- `tests/` : tests unitaires isolés (`pytest`, mocks, `tmp_path`, aucun appel réseau réel).
- `scripts/` : lanceurs et utilitaires (`run.py`, `run_test.py`, `build_ticker_index.py`, `migrate_gcs_to_firestore.py`).
- `harness/` : boucle de vérification déterministe (`check.py` : `ruff`, `mypy`, `pytest`).
- `.agents/skills/` : rôles d'agents utilisables directement depuis le chat (`coder`, `test`, `doc`, `audit`, `verifier`, `orchestrator`).

## Mode `/swarm` (multi-agents parallèle)
- **Quand l'utiliser** : uniquement pour les tâches qui se découpent en couloirs (*lanes*) indépendants (plusieurs modules, code + tests + doc). Pour une correction simple sur 1 fichier, préférer le mode direct.
- **Coordinator** : la conversation principale planifie et répartit les *lanes* sans éditer le code directement.
- **Workers (`coder`, `test`, `doc`)** : chaque worker suit sa skill `.agents/skills/<role>/SKILL.md` et ne modifie que les fichiers de sa *lane* (utiliser `workspace: "share"` si des éditions risquent de se chevaucher).
- **Vérification indépendante (`verifier`)** : un worker `@verifier` (`.agents/skills/verifier/SKILL.md`) lit les diffs et exécute `python3 harness/check.py` avant de rendre `PASS` ou `REJECT`.

## Conventions
- Python `>=3.12`, annotations de types complètes (`str | None`, `list[str]`, etc.).
- Séparer les contrats (`Protocol` / modèles Pydantic) des implémentations concrètes.
- Commentaires en français uniquement pour expliquer le *pourquoi* (pas de paraphrases inutiles).
- Ne jamais commiter de clés API ni de fichiers générés (`cache/`, `.venv/`, `*.egg-info/`).

## Vérification obligatoire
Avant de conclure une modification, exécuter :
```zsh
python3 harness/check.py
```
(ou `python3 scripts/run_test.py` pour lancer uniquement les tests unitaires).
