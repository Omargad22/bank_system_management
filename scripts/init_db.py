"""Database initialization script supporting Alembic migrations and reference seeding."""

from __future__ import annotations

import argparse
from pathlib import Path

from alembic import command
from alembic.config import Config

from app.database.manager import DatabaseManager
from config.settings import get_settings

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ALEMBIC_INI = PROJECT_ROOT / "alembic.ini"


def initialize_database(
    database_url: str | None = None,
    use_alembic: bool = True,
) -> DatabaseManager:
    """Initialize schema via Alembic (or create_all) and seed reference lookup rows."""
    resolved_url = database_url or get_settings().database_url
    manager = DatabaseManager(resolved_url)

    if use_alembic and not manager.is_memory_sqlite:
        alembic_cfg = Config(str(DEFAULT_ALEMBIC_INI))
        alembic_cfg.set_main_option("sqlalchemy.url", resolved_url.replace("%", "%%"))
        command.upgrade(alembic_cfg, "head")
    else:
        manager.create_tables()

    manager.seed_reference_data()
    return manager


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for initializing the banking database."""
    parser = argparse.ArgumentParser(description="Initialize banking engine database schema.")
    parser.add_argument(
        "--database-url",
        default=None,
        help="Target database URL (defaults to Settings.database_url).",
    )
    parser.add_argument(
        "--no-alembic",
        action="store_true",
        help="Create tables directly from ORM metadata instead of running Alembic.",
    )
    args = parser.parse_args(argv)

    manager = initialize_database(
        database_url=args.database_url,
        use_alembic=not args.no_alembic,
    )
    manager.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
