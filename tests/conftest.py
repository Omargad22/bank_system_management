"""Shared pytest configuration and fixtures."""

from collections.abc import Iterator
from pathlib import Path
import sys

import pytest
from sqlalchemy.orm import Session

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.database.manager import DatabaseManager  # noqa: E402
from config.settings import Settings, get_settings  # noqa: E402


@pytest.fixture(autouse=True)
def _clear_settings_cache() -> Iterator[None]:
    """Ensure cached settings do not leak across isolated test cases."""
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def default_settings(tmp_path: Path) -> Settings:
    """Return deterministic default settings isolated from local .env files."""
    return get_settings(env_file=str(tmp_path / ".env.missing"))


@pytest.fixture
def temp_db_url(tmp_path: Path) -> str:
    """Return an isolated file-backed SQLite URL for a single test."""
    return f"sqlite:///{(tmp_path / 'test_bank.db').as_posix()}"


@pytest.fixture
def db_manager(temp_db_url: str) -> Iterator[DatabaseManager]:
    """Provide an initialized DatabaseManager with tables and reference data."""
    manager = DatabaseManager(temp_db_url)
    manager.create_tables()
    manager.seed_reference_data()
    try:
        yield manager
    finally:
        manager.dispose()


@pytest.fixture
def db_session(db_manager: DatabaseManager) -> Iterator[Session]:
    """Provide an isolated SQLAlchemy Session bound to the test DatabaseManager."""
    with db_manager.session() as session:
        yield session
