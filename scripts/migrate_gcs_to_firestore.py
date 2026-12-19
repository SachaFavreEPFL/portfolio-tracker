#!/usr/bin/env python3
"""Script one-shot de migration des données GCS vers Google Cloud Firestore (Native)."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENV_PYTHON = ROOT / ".venv" / "bin" / "python"


def _reexec_in_venv_if_needed() -> None:
    """Relance le script dans le .venv du projet si exécuté avec un autre interpréteur."""
    if VENV_PYTHON.exists() and Path(sys.prefix).resolve() != (ROOT / ".venv").resolve():
        os.execv(str(VENV_PYTHON), [str(VENV_PYTHON), __file__, *sys.argv[1:]])


if __name__ == "__main__":
    _reexec_in_venv_if_needed()

if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from portfolio_tracker.alerts import (  # noqa: E402
    DEFAULT_GCS_ALERTS_PREFIX,
    GCS_ALERTS_PREFIX_ENV_VAR,
    GcsAlertStateStore,
)
from portfolio_tracker.firestore_store import (  # noqa: E402
    FirestoreAlertStateStore,
    FirestoreCatalogStore,
    FirestorePortfolioStore,
    resolve_firestore_database,
    resolve_firestore_project_id,
)
from portfolio_tracker.gcs_catalog import (  # noqa: E402
    DEFAULT_GCS_CATALOG_PREFIX,
    GCS_CATALOG_PREFIX_ENV_VAR,
    GcsCatalogStore,
)
from portfolio_tracker.gcs_store import (  # noqa: E402
    DEFAULT_GCS_OBJECT_NAME,
    GCS_BUCKET_ENV_VAR,
    GCS_OBJECT_ENV_VAR,
    GcsPortfolioStore,
)

DEFAULT_MIGRATION_BUCKET = "portfolio-tracker-x"


@dataclass(frozen=True)
class MigrationSummary:
    """Bilan chiffré de la migration GCS -> Firestore."""

    profiles_migrated: int
    catalog_entries_migrated: int
    alert_states_migrated: int
    dry_run: bool
    profiles_skipped: int = 0
    catalog_entries_skipped: int = 0
    alert_states_skipped: int = 0


def migrate_gcs_to_firestore(
    *,
    gcs_portfolio_store: GcsPortfolioStore,
    gcs_catalog_store: GcsCatalogStore,
    gcs_alert_store: GcsAlertStateStore,
    fs_portfolio_store: FirestorePortfolioStore,
    fs_catalog_store: FirestoreCatalogStore,
    fs_alert_store: FirestoreAlertStateStore,
    dry_run: bool = False,
    overwrite: bool = False,
) -> MigrationSummary:
    """Lit les profils, le catalogue et les états d'alertes depuis GCS puis les écrit dans Firestore."""
    config, _ = gcs_portfolio_store.load_preferences()
    profiles_count = 0
    profiles_skipped = 0
    alert_states_count = 0
    alert_states_skipped = 0

    for profile in config.profiles:
        profile_exists = not overwrite and fs_portfolio_store.get_profile(profile.id) is not None
        if profile_exists:
            profiles_skipped += 1
        else:
            profiles_count += 1
            if not dry_run:
                fs_portfolio_store.save_profile(profile)

        alert_state = gcs_alert_store.load_state(profile.id)
        if alert_state:
            alert_exists = not overwrite and bool(fs_alert_store.load_state(profile.id))
            if alert_exists:
                alert_states_skipped += 1
            else:
                alert_states_count += 1
                if not dry_run:
                    fs_alert_store.save_state(profile.id, alert_state)

    catalog_symbols = sorted(gcs_catalog_store.list_symbols())
    catalog_count = 0
    catalog_skipped = 0
    for symbol in catalog_symbols:
        entry = gcs_catalog_store.get_entry(symbol)
        if entry is None:
            continue
        entry_exists = not overwrite and fs_catalog_store.get_entry(symbol) is not None
        if entry_exists:
            catalog_skipped += 1
            continue
        catalog_count += 1
        if not dry_run:
            fs_catalog_store.save_entry(entry)

    return MigrationSummary(
        profiles_migrated=profiles_count,
        catalog_entries_migrated=catalog_count,
        alert_states_migrated=alert_states_count,
        dry_run=dry_run,
        profiles_skipped=profiles_skipped,
        catalog_entries_skipped=catalog_skipped,
        alert_states_skipped=alert_states_skipped,
    )


def _build_parser() -> argparse.ArgumentParser:
    """Construit le parseur CLI pour la migration GCS -> Firestore."""
    parser = argparse.ArgumentParser(
        description="Migre les profils, le catalogue et les alertes depuis GCS vers Firestore."
    )
    parser.add_argument(
        "--bucket",
        default=os.environ.get(GCS_BUCKET_ENV_VAR, "").strip() or DEFAULT_MIGRATION_BUCKET,
        help=f"Nom du bucket GCS source (défaut : ${GCS_BUCKET_ENV_VAR} ou {DEFAULT_MIGRATION_BUCKET}).",
    )
    parser.add_argument(
        "--gcs-object",
        default=os.environ.get(GCS_OBJECT_ENV_VAR, "").strip() or DEFAULT_GCS_OBJECT_NAME,
        help=f"Objet JSON des profils dans GCS (ex. 1.json ou {DEFAULT_GCS_OBJECT_NAME}).",
    )
    parser.add_argument(
        "--catalog-prefix",
        default=os.environ.get(GCS_CATALOG_PREFIX_ENV_VAR, "").strip()
        or DEFAULT_GCS_CATALOG_PREFIX,
        help=f"Préfixe GCS du catalogue (défaut : {DEFAULT_GCS_CATALOG_PREFIX}).",
    )
    parser.add_argument(
        "--alerts-prefix",
        default=os.environ.get(GCS_ALERTS_PREFIX_ENV_VAR, "").strip() or DEFAULT_GCS_ALERTS_PREFIX,
        help=f"Préfixe GCS des états d'alertes (défaut : {DEFAULT_GCS_ALERTS_PREFIX}).",
    )
    parser.add_argument(
        "--project",
        default=None,
        help="Projet GCP cible pour Firestore (sinon PORTFOLIO_FIRESTORE_PROJECT / GOOGLE_CLOUD_PROJECT / ADC).",
    )
    parser.add_argument(
        "--database",
        default=None,
        help="Base Firestore cible (défaut : (default) ou PORTFOLIO_FIRESTORE_DATABASE).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Lit et valide les données GCS sans rien écrire dans Firestore.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Écrase les documents Firestore déjà existants (par défaut ils sont ignorés).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Point d'entrée CLI : exécute la migration et affiche le bilan."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    project_id = resolve_firestore_project_id(args.project)
    database = resolve_firestore_database(args.database)

    gcs_portfolio_store = GcsPortfolioStore(
        bucket_name=args.bucket,
        object_name=args.gcs_object,
    )
    gcs_catalog_store = GcsCatalogStore(
        bucket_name=args.bucket,
        prefix=args.catalog_prefix,
    )
    gcs_alert_store = GcsAlertStateStore(
        bucket_name=args.bucket,
        prefix=args.alerts_prefix,
    )

    fs_portfolio_store = FirestorePortfolioStore(
        project_id=project_id,
        database=database,
    )
    fs_catalog_store = FirestoreCatalogStore(
        project_id=project_id,
        database=database,
    )
    fs_alert_store = FirestoreAlertStateStore(
        project_id=project_id,
        database=database,
    )

    summary = migrate_gcs_to_firestore(
        gcs_portfolio_store=gcs_portfolio_store,
        gcs_catalog_store=gcs_catalog_store,
        gcs_alert_store=gcs_alert_store,
        fs_portfolio_store=fs_portfolio_store,
        fs_catalog_store=fs_catalog_store,
        fs_alert_store=fs_alert_store,
        dry_run=bool(args.dry_run),
        overwrite=bool(args.overwrite),
    )

    mode = "DRY-RUN" if summary.dry_run else "MIGRATION TERMINÉE"
    skipped_suffix = ""
    if (
        summary.profiles_skipped
        or summary.catalog_entries_skipped
        or summary.alert_states_skipped
    ):
        skipped_suffix = (
            f" | ignorés (déjà présents) : "
            f"{summary.profiles_skipped} profil(s), "
            f"{summary.catalog_entries_skipped} titre(s) catalogue, "
            f"{summary.alert_states_skipped} état(s) d'alerte"
        )
    print(
        f"[{mode}] gs://{args.bucket}/{args.gcs_object} -> Firestore "
        f"(projet={project_id or 'ADC'}) : "
        f"{summary.profiles_migrated} profil(s), "
        f"{summary.catalog_entries_migrated} titre(s) catalogue, "
        f"{summary.alert_states_migrated} état(s) d'alerte{skipped_suffix}."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
