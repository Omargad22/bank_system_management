"""Base repository utilities shared across data-access classes."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session


def utc_now() -> datetime:
    """Return a timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


class BaseRepository:
    """Base class for SQLAlchemy session-bound repositories."""

    def __init__(self, session: Session) -> None:
        self.session = session

    @property
    def is_sqlite(self) -> bool:
        """Return True when the active session is bound to a SQLite dialect."""
        bind = self.session.get_bind()
        return bind is not None and bind.dialect.name == "sqlite"
