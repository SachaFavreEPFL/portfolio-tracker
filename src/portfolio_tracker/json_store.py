import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from portfolio_tracker.contracts import PortfolioStore, PreferencesConfig

PREFERENCES_PATH_ENV_VAR = "PORTFOLIO_PREFERENCES_PATH"


class JsonStoreError(Exception):
    """Erreur de lecture, d'écriture ou de validation du stockage JSON local."""


class StorePreconditionError(Exception):
    """Erreur levée lors d'un conflit de concurrence optimiste sur un store."""


def _resolve_default_preferences_path() -> Path:
    """Résout le chemin de preferences.json depuis l'env, la racine du dépôt ou le CWD."""
    env_override = os.environ.get(PREFERENCES_PATH_ENV_VAR, "").strip()
    if env_override:
        return Path(env_override).expanduser()

    repo_root = Path(__file__).resolve().parents[2]
    if (repo_root / "pyproject.toml").is_file():
        return repo_root / "data" / "preferences.json"
    return Path.cwd() / "data" / "preferences.json"


def _reject_non_finite_json_constant(value: str) -> Any:
    """Rejette NaN/Infinity dans preferences.json."""
    raise ValueError(f"Constante JSON non finie refusée : {value}")


class JsonPortfolioStore(PortfolioStore):
    """Stockage JSON local atomique de la configuration multi-profils."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path if path is not None else _resolve_default_preferences_path()
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path

    def load_preferences(self) -> tuple[PreferencesConfig, str | int | None]:
        with self._lock:
            if not self._path.exists():
                return PreferencesConfig(profiles=[]), None

            try:
                raw = self._path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise JsonStoreError(
                    f"Impossible de lire le fichier de préférences {self._path} : {exc}"
                ) from exc

            try:
                payload = json.loads(raw, parse_constant=_reject_non_finite_json_constant)
            except (json.JSONDecodeError, ValueError) as exc:
                raise JsonStoreError(
                    f"Contenu JSON invalide dans {self._path} : {exc}"
                ) from exc

            try:
                config = PreferencesConfig.model_validate(payload)
            except ValidationError as exc:
                raise JsonStoreError(
                    f"Configuration invalide dans {self._path} : {exc}"
                ) from exc

            return config, None

    def save_preferences(
        self,
        config: PreferencesConfig,
        *,
        version_token: str | int | None = None,
    ) -> None:
        _ = version_token
        try:
            payload = (
                json.dumps(
                    config.model_dump(mode="json"),
                    indent=2,
                    ensure_ascii=False,
                    allow_nan=False,
                )
                + "\n"
            )
        except (TypeError, ValueError) as exc:
            raise JsonStoreError(
                f"Impossible de sérialiser la configuration en JSON : {exc}"
            ) from exc

        with self._lock:
            tmp_path: str | None = None
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                # Écriture dans un fichier temporaire du même dossier puis remplacement atomique.
                fd, tmp_path = tempfile.mkstemp(
                    dir=self._path.parent,
                    prefix=f".{self._path.name}.",
                    suffix=".tmp",
                )
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                os.replace(tmp_path, self._path)
                tmp_path = None
            except OSError as exc:
                raise JsonStoreError(
                    f"Impossible d'enregistrer le fichier de préférences {self._path} : {exc}"
                ) from exc
            finally:
                if tmp_path is not None and os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
