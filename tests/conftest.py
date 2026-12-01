"""Shared pytest configuration and fixtures."""

from collections.abc import Iterator
from pathlib import Path
import sys

import pytest

from config.settings import Settings, get_settings

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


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
