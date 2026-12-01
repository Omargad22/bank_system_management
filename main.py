"""Primary application entrypoint for the Bank System Management Engine."""

from __future__ import annotations

import argparse
from pathlib import Path

from app.cli.interface import BankingCLI
from app.database.manager import DatabaseManager
from app.services.banking_service import BankingService
from config.settings import get_settings
from scripts.migrate_legacy_data import migrate_legacy_files

PROJECT_ROOT = Path(__file__).resolve().parent


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for main.py."""
    parser = argparse.ArgumentParser(
        description="Bank System Management Engine (ACID SQL-backed CLI)."
    )
    parser.add_argument(
        "--init-db",
        action="store_true",
        help="Create database tables, seed reference data, and exit.",
    )
    parser.add_argument(
        "--migrate-legacy",
        action="store_true",
        help="Import legacy data.txt and archive.txt idempotently and exit.",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="Override database URL (defaults to Settings.database_url).",
    )
    parser.add_argument(
        "--data-path",
        type=Path,
        default=PROJECT_ROOT / "data.txt",
        help="Path to legacy data.txt file for --migrate-legacy.",
    )
    parser.add_argument(
        "--archive-path",
        type=Path,
        default=PROJECT_ROOT / "archive.txt",
        help="Path to legacy archive.txt file for --migrate-legacy.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Application entrypoint supporting DB setup, legacy migration, and interactive CLI."""
    parser = build_parser()
    args = parser.parse_args(argv)

    settings = get_settings()
    resolved_url = args.database_url or settings.database_url
    db_manager = DatabaseManager(resolved_url)

    try:
        db_manager.create_tables()
        db_manager.seed_reference_data()
        service = BankingService(db_manager, settings)

        if args.init_db and not args.migrate_legacy:
            print(f"Database initialized at {resolved_url}")
            return 0

        if args.migrate_legacy:
            summary = migrate_legacy_files(
                service=service,
                db_manager=db_manager,
                data_path=args.data_path,
                archive_path=args.archive_path,
            )
            print(
                "Legacy migration completed: "
                f"accounts_created={summary.accounts_created}, "
                f"accounts_skipped={summary.accounts_skipped}, "
                f"archive_accounts_created={summary.archive_accounts_created}, "
                f"transactions_imported={summary.transactions_imported}, "
                f"transactions_skipped={summary.transactions_skipped}"
            )
            return 0

        cli = BankingCLI(service)
        cli.run()
        return 0
    finally:
        db_manager.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
