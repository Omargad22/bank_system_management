"""Database engine, session lifecycle, reference seeding, and ACID transaction manager."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import random
import threading
import time
from typing import Any

from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.enums import AccountStatusCode, TransactionTypeCode
from app.database.base import Base
from app.exceptions.banking import DatabaseOperationError

_ACCOUNT_STATUS_DESCRIPTIONS: dict[AccountStatusCode, str] = {
    AccountStatusCode.PENDING: "Account created and awaiting activation",
    AccountStatusCode.ACTIVE: "Account active and eligible for transactions",
    AccountStatusCode.SUSPENDED: "Account temporarily suspended from transactions",
    AccountStatusCode.CLOSED: "Account permanently closed",
}

_NON_MONETARY_TRANSACTION_TYPES: frozenset[TransactionTypeCode] = frozenset(
    {
        TransactionTypeCode.ACCOUNT_CREATION,
        TransactionTypeCode.ACCOUNT_CLOSURE,
        TransactionTypeCode.ACCOUNT_ACTIVATION,
        TransactionTypeCode.ACCOUNT_SUSPENSION,
        TransactionTypeCode.BALANCE_INQUIRY,
        TransactionTypeCode.TRANSACTION_HISTORY,
        TransactionTypeCode.STATEMENT_GENERATION,
        TransactionTypeCode.CURRENCY_CONVERSION,
        TransactionTypeCode.INTEREST_CALCULATION,
        TransactionTypeCode.DAILY_LIMIT_VALIDATION,
        TransactionTypeCode.MINIMUM_BALANCE_VALIDATION,
        TransactionTypeCode.ACCOUNT_UPDATE,
    }
)


def _is_sqlite_lock_error(exc: OperationalError) -> bool:
    """Return True if an OperationalError represents a transient SQLite lock/busy condition."""
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


class DatabaseManager:
    """Manages SQLAlchemy engines, sessions, ACID transactions, and SQLite concurrency."""

    def __init__(
        self,
        database_url: str,
        echo: bool = False,
        pool_size: int = 10,
        max_overflow: int = 20,
    ) -> None:
        self.database_url = database_url
        parsed_url = make_url(database_url)
        self.is_sqlite = parsed_url.get_backend_name() == "sqlite"
        self.is_memory_sqlite = self.is_sqlite and (
            parsed_url.database in (None, "", ":memory:") or ":memory:" in database_url
        )
        self._sqlite_write_lock = threading.RLock()

        engine_kwargs: dict[str, Any] = {"echo": echo, "future": True}
        if self.is_memory_sqlite:
            engine_kwargs["poolclass"] = StaticPool
            engine_kwargs["connect_args"] = {"check_same_thread": False}
        elif self.is_sqlite:
            engine_kwargs["connect_args"] = {"check_same_thread": False, "timeout": 15.0}
            engine_kwargs["pool_size"] = pool_size
            engine_kwargs["max_overflow"] = max_overflow
            engine_kwargs["pool_pre_ping"] = True
        else:
            engine_kwargs["pool_size"] = pool_size
            engine_kwargs["max_overflow"] = max_overflow
            engine_kwargs["pool_pre_ping"] = True

        self._engine: Engine = create_engine(database_url, **engine_kwargs)
        if self.is_sqlite:
            self._register_sqlite_pragmas()

        self._session_factory = sessionmaker(
            bind=self._engine,
            autoflush=False,
            expire_on_commit=False,
            class_=Session,
        )

    def _register_sqlite_pragmas(self) -> None:
        """Configure SQLite connections for FK integrity, WAL mode, and lock resilience."""
        is_memory = self.is_memory_sqlite

        @event.listens_for(self._engine, "connect")
        def _on_sqlite_connect(dbapi_connection: Any, _connection_record: Any) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=10000")
                if not is_memory:
                    cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
            finally:
                cursor.close()

    @property
    def engine(self) -> Engine:
        """Return the underlying SQLAlchemy Engine."""
        return self._engine

    def create_tables(self) -> None:
        """Create all database tables defined on Base.metadata."""
        import app.models.orm  # noqa: F401 - ensure all ORM tables are registered

        Base.metadata.create_all(bind=self._engine)

    def seed_reference_data(self) -> None:
        """Idempotently populate account_statuses and transaction_types lookup tables."""
        from app.models.orm import AccountStatusModel, TransactionTypeModel

        with self.transaction() as session:
            existing_statuses = set(session.scalars(select(AccountStatusModel.code)).all())
            for status_code in AccountStatusCode:
                if status_code.value not in existing_statuses:
                    session.add(
                        AccountStatusModel(
                            code=status_code.value,
                            description=_ACCOUNT_STATUS_DESCRIPTIONS[status_code],
                        )
                    )

            existing_types = set(session.scalars(select(TransactionTypeModel.code)).all())
            for txn_type in TransactionTypeCode:
                if txn_type.value not in existing_types:
                    description = txn_type.value.replace("_", " ").title()
                    session.add(
                        TransactionTypeModel(
                            code=txn_type.value,
                            description=description,
                            is_monetary=txn_type not in _NON_MONETARY_TRANSACTION_TYPES,
                        )
                    )

    @contextmanager
    def session(self) -> Iterator[Session]:
        """Provide a managed read/query SQLAlchemy Session."""
        session = self._session_factory()
        try:
            yield session
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _begin_sqlite_immediate(self, session: Session, max_attempts: int = 6) -> None:
        """Acquire a SQLite RESERVED write lock via BEGIN IMMEDIATE with bounded jitter retry."""
        last_error: OperationalError | None = None
        for attempt in range(max_attempts):
            try:
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                return
            except OperationalError as exc:
                if not _is_sqlite_lock_error(exc):
                    raise
                last_error = exc
                session.rollback()
                if attempt < max_attempts - 1:
                    delay = 0.005 * (2**attempt) + random.uniform(0.0, 0.01)
                    time.sleep(delay)
        raise DatabaseOperationError(
            "Database remained locked after retries while starting transaction",
            details={"database_url": self.database_url},
        ) from last_error

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        """Provide an ACID transactional Session with SQLite write serialization."""
        acquired = False
        if self.is_sqlite:
            self._sqlite_write_lock.acquire()
            acquired = True

        session: Session | None = None
        try:
            session = self._session_factory()
            if self.is_sqlite:
                self._begin_sqlite_immediate(session)
            yield session
            session.commit()
        except Exception:
            if session is not None:
                session.rollback()
            raise
        finally:
            if session is not None:
                session.close()
            if acquired:
                self._sqlite_write_lock.release()

    def dispose(self) -> None:
        """Dispose of the SQLAlchemy engine and connection pool."""
        self._engine.dispose()
