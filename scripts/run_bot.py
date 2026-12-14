#!/usr/bin/env python3
"""Lanceur local du bot Telegram en mode polling (getUpdates)."""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

ROOT = Path(__file__).resolve().parents[1]
VENV_PYTHON = ROOT / ".venv" / "bin" / "python"


def _reexec_in_venv_if_needed() -> None:
    """Relance le script dans le .venv du projet si exécuté avec un autre interpréteur."""
    if VENV_PYTHON.exists() and Path(sys.prefix).resolve() != (ROOT / ".venv").resolve():
        os.execv(str(VENV_PYTHON), [str(VENV_PYTHON), __file__, *sys.argv[1:]])


if __name__ == "__main__":
    # Ré-exécute dans le .venv avant d'importer portfolio_tracker.
    _reexec_in_venv_if_needed()

if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from portfolio_tracker.contracts import (  # noqa: E402
    PortfolioStore,
    StockAdvisor,
    StockCatalogStore,
    StockSuggester,
)
from portfolio_tracker.evaluator import EvaluationError, GeminiStockEvaluator  # noqa: E402
from portfolio_tracker.gcs_catalog import create_catalog_store  # noqa: E402
from portfolio_tracker.gcs_store import create_portfolio_store  # noqa: E402
from portfolio_tracker.market_data import YFinanceMarketDataProvider  # noqa: E402
from portfolio_tracker.telegram_bot import (  # noqa: E402
    DEFAULT_POLLING_TIMEOUT_SECONDS,
    TelegramClient,
    TelegramCommandHandler,
    TelegramError,
    extract_chat_id,
)

logger = logging.getLogger("portfolio_tracker.run_bot")


class _CliStreamHandler(logging.StreamHandler[TextIO]):
    """Handler stderr dédié à la CLI qui suit dynamiquement sys.stderr sans doublon."""

    def flush(self) -> None:
        self.stream = sys.stderr
        if self.stream and not getattr(self.stream, "closed", False):
            super().flush()

    def emit(self, record: logging.LogRecord) -> None:
        self.stream = sys.stderr
        super().emit(record)


def _configure_logging(*, verbose: bool = False) -> None:
    """Configure les journaux de portfolio_tracker sur stderr de façon idempotente."""
    pkg_logger = logging.getLogger("portfolio_tracker")
    pkg_logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    if not any(isinstance(h, _CliStreamHandler) for h in pkg_logger.handlers):
        handler = _CliStreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("[%(levelname)s] %(name)s: %(message)s"))
        pkg_logger.addHandler(handler)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Démarre le bot Telegram Portfolio Tracker en mode polling local."
    )
    parser.add_argument(
        "--json-path",
        type=Path,
        default=None,
        help="Chemin optionnel vers preferences.json (stockage local).",
    )
    parser.add_argument(
        "--bucket",
        default=None,
        help="Nom du bucket GCS à utiliser pour preferences.json (optionnel).",
    )
    parser.add_argument(
        "--object-name",
        default=None,
        help="Nom de l'objet dans le bucket GCS (défaut : preferences.json).",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Chemin optionnel vers un fichier .env (TELEGRAM_BOT_TOKEN, GEMINI_API_KEY).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_POLLING_TIMEOUT_SECONDS,
        help=f"Timeout du long-polling Telegram en secondes (défaut : {DEFAULT_POLLING_TIMEOUT_SECONDS}).",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Active les journaux détaillés sur stderr.",
    )
    return parser


def run_polling_loop(
    client: TelegramClient,
    handler: TelegramCommandHandler,
    *,
    poll_timeout: int = DEFAULT_POLLING_TIMEOUT_SECONDS,
    error_backoff_seconds: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Exécute la boucle polling getUpdates -> handle_update -> send_message."""
    offset: int | None = None
    while True:
        try:
            updates = client.get_updates(offset=offset, timeout=poll_timeout)
        except TelegramError as exc:
            logger.warning("Erreur lors de getUpdates : %s", exc)
            sleep(error_backoff_seconds)
            continue

        for update in updates:
            update_id = update.get("update_id")
            if isinstance(update_id, int) and not isinstance(update_id, bool):
                offset = update_id + 1

            chat_id = extract_chat_id(update)
            ack_message = handler.get_ack_message(update)
            if ack_message is not None and chat_id is not None:
                try:
                    client.send_message(chat_id, ack_message)
                except TelegramError as exc:
                    logger.warning(
                        "Échec d'envoi de l'accusé Telegram vers le chat %s : %s",
                        chat_id,
                        exc,
                    )
                if hasattr(client, "send_chat_action"):
                    try:
                        client.send_chat_action(chat_id, "typing")
                    except TelegramError as exc:
                        logger.debug(
                            "Échec d'envoi de sendChatAction vers le chat %s : %s",
                            chat_id,
                            exc,
                        )

            reply = handler.handle_update(update)
            if reply is None or chat_id is None:
                continue

            try:
                client.send_message(chat_id, reply)
            except TelegramError as exc:
                logger.warning("Échec d'envoi Telegram vers le chat %s : %s", chat_id, exc)


def create_command_handler(
    store: PortfolioStore,
    *,
    env_path: Path | None = None,
    catalog_store: StockCatalogStore | None = None,
) -> TelegramCommandHandler:
    """Construit le routeur Telegram avec fournisseur marché, catalogue et évaluateur Gemini (mode dégradé si absent)."""
    market_data = YFinanceMarketDataProvider()
    resolved_catalog = catalog_store if catalog_store is not None else create_catalog_store()
    evaluator: GeminiStockEvaluator | None = None
    try:
        evaluator = GeminiStockEvaluator(env_path=env_path, market_data=market_data)
    except EvaluationError as exc:
        logger.warning(
            "Évaluateur Gemini non configuré au démarrage (commandes IA désactivées) : %s",
            exc,
        )
    suggester: StockSuggester | None = (
        evaluator
        if evaluator is not None and callable(getattr(evaluator, "suggest_diversification", None))
        else None
    )
    advisor: StockAdvisor | None = (
        evaluator
        if evaluator is not None and callable(getattr(evaluator, "advise_portfolio", None))
        else None
    )
    return TelegramCommandHandler(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        suggester=suggester,
        advisor=advisor,
        catalog_store=resolved_catalog,
    )


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    _configure_logging(verbose=args.verbose)

    try:
        store = create_portfolio_store(
            bucket_name=args.bucket,
            object_name=args.object_name,
            json_path=args.json_path,
        )
        catalog_store = create_catalog_store(bucket_name=args.bucket)
        client = TelegramClient(env_path=args.env_file)
    except Exception as exc:
        print(f"[ERREUR] Initialisation du bot impossible : {exc}", file=sys.stderr)
        return 1

    handler = create_command_handler(
        store,
        env_path=args.env_file,
        catalog_store=catalog_store,
    )

    print(
        "Bot Telegram démarré en mode polling (Ctrl+C pour arrêter)...",
        file=sys.stderr,
    )
    try:
        run_polling_loop(client, handler, poll_timeout=args.timeout)
    except KeyboardInterrupt:
        print("\n[ARRÊT] Bot Telegram arrêté proprement.", file=sys.stderr)
        return 130

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
