# Étape 6 — Nettoyage du code Apple Numbers

## 1. Objectif
Supprimer la couche historique liée aux fichiers Apple Numbers (`.numbers`), devenue inutile avec le stockage des portefeuilles sur **GCS** et l'archivage naturel des bilans dans la conversation **Telegram**. Ce nettoyage allège également l'image Docker Cloud Run.

## 2. Éléments à supprimer
- **`src/portfolio_tracker/numbers_portfolio.py`** et **`tests/test_numbers_portfolio.py`**.
- **`src/portfolio_tracker/contracts.py`** & **`__init__.py`** : retirer `PortfolioRow`, `PortfolioRowResult`, `PortfolioUpdateResult` (et les exports associés).
- **`scripts/run.py`** & **`tests/test_run_script.py`** : retirer les options `--numbers-file`, `--output`, `--sheet`, `--table` ainsi que `_run_numbers_mode` et ses tests.
- **`pyproject.toml`** : retirer la dépendance `numbers-parser>=4.23.0`.

## 3. Critères d'acceptation
- Aucune référence restante à `numbers_parser` ou `numbers_portfolio` dans `src/`, `scripts/`, `tests/`.
- `python3 harness/check.py` (`ruff`, `mypy`, `pytest`) passe intégralement.
