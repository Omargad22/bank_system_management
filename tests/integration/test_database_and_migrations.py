"""Integration tests for ORM schema, DatabaseManager, constraints, and Alembic migrations."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import threading

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.core.enums import AccountStatusCode, AccountType, AuditAction, TransactionStatus, TransactionTypeCode
from app.core.security import generate_reference, generate_uid
from app.database.base import Base
from app.database.manager import DatabaseManager
from app.exceptions.banking import DatabaseOperationError
from app.models.orm import (
    AccountStatusModel,
    AuditLogModel,
    BankAccountModel,
    CustomerModel,
    TransactionModel,
    TransactionTypeModel,
)
from scripts.init_db import initialize_database, main as init_db_main

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
ALEMBIC_INI = ROOT_DIR / "alembic.ini"


def _sqlite_url(db_path: Path) -> str:
    return f"sqlite:///{db_path.as_posix()}"


def test_alembic_upgrade_creates_all_tables_indexes_and_foreign_keys(tmp_path: Path) -> None:
    db_path = tmp_path / "alembic_fresh.db"
    db_url = _sqlite_url(db_path)

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")

    manager = DatabaseManager(db_url)
    try:
        inspector = inspect(manager.engine)
        table_names = set(inspector.get_table_names())
        expected_tables = {
            "customers",
            "account_statuses",
            "transaction_types",
            "bank_accounts",
            "transactions",
            "audit_logs",
            "alembic_version",
        }
        assert expected_tables.issubset(table_names)

        bank_account_fks = {fk["referred_table"] for fk in inspector.get_foreign_keys("bank_accounts")}
        assert bank_account_fks == {"customers", "account_statuses"}

        transaction_fks = {fk["referred_table"] for fk in inspector.get_foreign_keys("transactions")}
        assert transaction_fks == {"bank_accounts", "transaction_types", "transactions"}

        txn_indexes = {idx["name"] for idx in inspector.get_indexes("transactions")}
        assert "ix_transactions_account_created" in txn_indexes
        assert "ix_transactions_account_type_created" in txn_indexes
        assert "ix_transactions_counterparty_account_id" in txn_indexes
        assert "ix_transactions_related_transaction_id" in txn_indexes

        audit_indexes = {idx["name"] for idx in inspector.get_indexes("audit_logs")}
        assert "ix_audit_logs_entity" in audit_indexes

        # Verify downgrade and re-upgrade cleanly
        command.downgrade(cfg, "base")
        inspector_after_down = inspect(manager.engine)
        assert "bank_accounts" not in set(inspector_after_down.get_table_names())
        command.upgrade(cfg, "head")
        inspector_after_reup = inspect(manager.engine)
        assert "bank_accounts" in set(inspector_after_reup.get_table_names())
    finally:
        manager.dispose()


def test_seed_reference_data_is_idempotent(tmp_path: Path) -> None:
    manager = DatabaseManager(_sqlite_url(tmp_path / "seed.db"))
    try:
        manager.create_tables()
        manager.seed_reference_data()
        manager.seed_reference_data()

        with manager.session() as session:
            statuses = session.scalars(select(AccountStatusModel)).all()
            txn_types = session.scalars(select(TransactionTypeModel)).all()

        assert {s.code for s in statuses} == {code.value for code in AccountStatusCode}
        assert len(statuses) == 4
        assert {t.code for t in txn_types} == {code.value for code in TransactionTypeCode}
        assert len(txn_types) == 21
    finally:
        manager.dispose()


def test_sqlite_pragmas_and_foreign_key_enforcement(tmp_path: Path) -> None:
    manager = DatabaseManager(_sqlite_url(tmp_path / "fk_test.db"))
    try:
        manager.create_tables()
        manager.seed_reference_data()

        with manager.session() as session:
            fk_enabled = session.execute(text("PRAGMA foreign_keys")).scalar_one()
            journal_mode = session.execute(text("PRAGMA journal_mode")).scalar_one()
            assert fk_enabled == 1
            assert str(journal_mode).lower() == "wal"

            active_status = session.scalar(
                select(AccountStatusModel).where(AccountStatusModel.code == AccountStatusCode.ACTIVE.value)
            )
            assert active_status is not None

        with pytest.raises(IntegrityError):
            with manager.transaction() as session:
                session.add(
                    BankAccountModel(
                        account_number="99990001",
                        customer_id=999999,  # nonexistent customer
                        account_type=AccountType.SAVINGS.value,
                        currency="EGP",
                        balance=Decimal("100.00"),
                        minimum_balance=Decimal("0.00"),
                        daily_limit=Decimal("50000.00"),
                        overdraft_limit=Decimal("0.00"),
                        interest_rate=Decimal("0.0850"),
                        status_id=active_status.id,
                    )
                )
    finally:
        manager.dispose()


def test_check_constraints_reject_negative_balance_without_overdraft_and_negative_amount(
    tmp_path: Path,
) -> None:
    manager = DatabaseManager(_sqlite_url(tmp_path / "ck_test.db"))
    try:
        manager.create_tables()
        manager.seed_reference_data()

        with manager.transaction() as session:
            customer = CustomerModel(
                customer_code="CUST-CK-001",
                full_name="Test Customer",
            )
            session.add(customer)
            session.flush()
            active_status = session.scalar(
                select(AccountStatusModel).where(AccountStatusModel.code == AccountStatusCode.ACTIVE.value)
            )
            assert active_status is not None
            customer_id = customer.id
            status_id = active_status.id

        # Negative balance with overdraft_limit == 0 must fail check constraint
        with pytest.raises(IntegrityError):
            with manager.transaction() as session:
                session.add(
                    BankAccountModel(
                        account_number="10000001",
                        customer_id=customer_id,
                        account_type=AccountType.SAVINGS.value,
                        currency="EGP",
                        balance=Decimal("-1.00"),
                        minimum_balance=Decimal("0.00"),
                        daily_limit=Decimal("50000.00"),
                        overdraft_limit=Decimal("0.00"),
                        interest_rate=Decimal("0.0850"),
                        status_id=status_id,
                    )
                )

        # Create valid account, then check negative transaction amount is rejected
        with manager.transaction() as session:
            account = BankAccountModel(
                account_number="10000002",
                customer_id=customer_id,
                account_type=AccountType.CURRENT.value,
                currency="EGP",
                balance=Decimal("500.00"),
                minimum_balance=Decimal("0.00"),
                daily_limit=Decimal("50000.00"),
                overdraft_limit=Decimal("100.00"),
                interest_rate=Decimal("0.0000"),
                status_id=status_id,
            )
            session.add(account)
            session.flush()
            txn_type = session.scalar(
                select(TransactionTypeModel).where(
                    TransactionTypeModel.code == TransactionTypeCode.CASH_DEPOSIT.value
                )
            )
            assert txn_type is not None
            account_id = account.id
            txn_type_id = txn_type.id

        with pytest.raises(IntegrityError):
            with manager.transaction() as session:
                session.add(
                    TransactionModel(
                        transaction_uid=generate_uid(),
                        reference_code=generate_reference(),
                        account_id=account_id,
                        transaction_type_id=txn_type_id,
                        amount=Decimal("-10.00"),
                        currency="EGP",
                        balance_before=Decimal("500.00"),
                        balance_after=Decimal("490.00"),
                        status=TransactionStatus.COMPLETED.value,
                    )
                )
    finally:
        manager.dispose()


def test_transaction_commits_on_success_and_rolls_back_on_exception(tmp_path: Path) -> None:
    manager = DatabaseManager(_sqlite_url(tmp_path / "acid.db"))
    try:
        manager.create_tables()
        manager.seed_reference_data()

        with manager.transaction() as session:
            customer = CustomerModel(
                customer_code="CUST-ACID-1",
                full_name="Acid Tester",
                email="acid@example.com",
            )
            session.add(customer)

        with manager.session() as session:
            saved = session.scalar(
                select(CustomerModel).where(CustomerModel.customer_code == "CUST-ACID-1")
            )
            assert saved is not None
            assert saved.full_name == "Acid Tester"
            assert saved.created_at.tzinfo is not None or isinstance(saved.created_at, datetime)

        with pytest.raises(RuntimeError, match="simulated failure"):
            with manager.transaction() as session:
                session.add(
                    CustomerModel(
                        customer_code="CUST-ACID-ROLLBACK",
                        full_name="Should Rollback",
                    )
                )
                session.add(
                    AuditLogModel(
                        entity_type="customer",
                        entity_id="CUST-ACID-ROLLBACK",
                        action=AuditAction.CREATE.value,
                        actor="test",
                        status="SUCCESS",
                        details="should be rolled back",
                        created_at=datetime.now(timezone.utc),
                    )
                )
                session.flush()
                raise RuntimeError("simulated failure")

        with manager.session() as session:
            rolled_back_customer = session.scalar(
                select(CustomerModel).where(CustomerModel.customer_code == "CUST-ACID-ROLLBACK")
            )
            rolled_back_audit = session.scalar(
                select(AuditLogModel).where(AuditLogModel.entity_id == "CUST-ACID-ROLLBACK")
            )
            assert rolled_back_customer is None
            assert rolled_back_audit is None
    finally:
        manager.dispose()


def test_initialize_database_via_alembic_and_in_memory_sqlite(tmp_path: Path) -> None:
    file_url = _sqlite_url(tmp_path / "init_alembic.db")
    manager = initialize_database(database_url=file_url, use_alembic=True)
    try:
        with manager.session() as session:
            assert len(session.scalars(select(AccountStatusModel)).all()) == 4
            assert len(session.scalars(select(TransactionTypeModel)).all()) == 21
    finally:
        manager.dispose()

    mem_manager = DatabaseManager("sqlite:///:memory:")
    try:
        mem_manager.create_tables()
        mem_manager.seed_reference_data()
        with mem_manager.session() as session:
            assert len(session.scalars(select(AccountStatusModel)).all()) == 4
    finally:
        mem_manager.dispose()


def test_sqlite_concurrent_transactions_serialize_cleanly(tmp_path: Path) -> None:
    manager = DatabaseManager(_sqlite_url(tmp_path / "concurrent.db"))
    try:
        manager.create_tables()
        manager.seed_reference_data()

        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                with manager.transaction() as session:
                    session.add(
                        CustomerModel(
                            customer_code=f"CUST-T-{idx}",
                            full_name=f"Thread User {idx}",
                        )
                    )
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        with manager.session() as session:
            count = len(session.scalars(select(CustomerModel)).all())
            assert count == 12
    finally:
        manager.dispose()


def test_alembic_schema_matches_orm_metadata(tmp_path: Path) -> None:
    db_url = _sqlite_url(tmp_path / "parity.db")
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")

    manager = DatabaseManager(db_url)
    try:
        with manager.engine.connect() as conn:
            mc = MigrationContext.configure(conn)
            diffs = compare_metadata(mc, Base.metadata)
            assert diffs == []
    finally:
        manager.dispose()


def test_conftest_db_fixtures_and_init_db_cli(
    db_manager: DatabaseManager,
    db_session: Session,
    tmp_path: Path,
) -> None:
    statuses = db_session.scalars(select(AccountStatusModel)).all()
    assert len(statuses) == 4
    assert db_manager.is_sqlite is True

    cli_db_url = _sqlite_url(tmp_path / "cli_init.db")
    exit_code = init_db_main(["--database-url", cli_db_url, "--no-alembic"])
    assert exit_code == 0

    cli_mgr = DatabaseManager(cli_db_url)
    try:
        with cli_mgr.session() as session:
            assert len(session.scalars(select(TransactionTypeModel)).all()) == 21
    finally:
        cli_mgr.dispose()


def test_sqlite_lock_retry_recovers_and_raises_on_exhaustion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = DatabaseManager(_sqlite_url(tmp_path / "retry.db"))
    try:
        manager.create_tables()
        monkeypatch.setattr("app.database.manager.time.sleep", lambda _s: None)

        class _FakeConn:
            def __init__(self, fail_count: int) -> None:
                self.calls = 0
                self.fail_count = fail_count

            def exec_driver_sql(self, _sql: str) -> None:
                self.calls += 1
                if self.calls <= self.fail_count:
                    raise OperationalError("BEGIN IMMEDIATE", {}, Exception("database is locked"))

        class _FakeSession:
            def __init__(self, fail_count: int) -> None:
                self._conn = _FakeConn(fail_count)
                self.rollbacks = 0

            def connection(self) -> _FakeConn:
                return self._conn

            def rollback(self) -> None:
                self.rollbacks += 1

        recoverable = _FakeSession(fail_count=2)
        manager._begin_sqlite_immediate(recoverable, max_attempts=4)  # type: ignore[arg-type]
        assert recoverable._conn.calls == 3
        assert recoverable.rollbacks == 2

        exhausted = _FakeSession(fail_count=5)
        with pytest.raises(DatabaseOperationError):
            manager._begin_sqlite_immediate(exhausted, max_attempts=3)  # type: ignore[arg-type]
        assert exhausted._conn.calls == 3
    finally:
        manager.dispose()


def test_deleting_customer_with_existing_account_is_restricted(
    db_manager: DatabaseManager,
) -> None:
    with db_manager.transaction() as session:
        status = session.scalar(
            select(AccountStatusModel).where(
                AccountStatusModel.code == AccountStatusCode.ACTIVE.value
            )
        )
        assert status is not None
        customer = CustomerModel(
            customer_code="CUST-RESTRICT-1",
            full_name="Protected Customer",
        )
        session.add(customer)
        session.flush()
        account = BankAccountModel(
            account_number="77770001",
            customer_id=customer.id,
            account_type=AccountType.SAVINGS.value,
            currency="EGP",
            balance=Decimal("250.00"),
            minimum_balance=Decimal("0.00"),
            daily_limit=Decimal("50000.00"),
            overdraft_limit=Decimal("0.00"),
            interest_rate=Decimal("0.0850"),
            status_id=status.id,
        )
        session.add(account)
        customer_id = customer.id

    with pytest.raises(IntegrityError):
        with db_manager.transaction() as session:
            loaded_customer = session.get(CustomerModel, customer_id)
            assert loaded_customer is not None
            # Access relationship to verify ORM does not issue cascade delete
            assert len(loaded_customer.accounts) == 1
            session.delete(loaded_customer)

    with db_manager.session() as session:
        assert session.get(CustomerModel, customer_id) is not None
        assert session.scalar(
            select(BankAccountModel).where(BankAccountModel.account_number == "77770001")
        ) is not None


def test_transaction_releases_lock_if_session_factory_raises(
    db_manager: DatabaseManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _broken_factory() -> Session:
        raise RuntimeError("session creation failed")

    monkeypatch.setattr(db_manager, "_session_factory", _broken_factory)

    with pytest.raises(RuntimeError, match="session creation failed"):
        with db_manager.transaction():
            pass  # pragma: no cover

    acquired_from_other_thread = False

    def _probe_lock() -> None:
        nonlocal acquired_from_other_thread
        if db_manager._sqlite_write_lock.acquire(timeout=1.0):
            acquired_from_other_thread = True
            db_manager._sqlite_write_lock.release()

    probe = threading.Thread(target=_probe_lock)
    probe.start()
    probe.join()
    assert acquired_from_other_thread is True


def test_alembic_and_init_db_handle_percent_encoded_urls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from config.settings import get_settings

    # 1. scripts/init_db.initialize_database with a URL containing %40
    db_path_init = tmp_path / "init%40db.db"
    url_init = _sqlite_url(db_path_init)
    mgr = initialize_database(database_url=url_init, use_alembic=True)
    try:
        with mgr.session() as session:
            assert len(session.scalars(select(AccountStatusModel)).all()) == 4
    finally:
        mgr.dispose()

    # 2. migrations/env.py resolving DATABASE_URL containing %40 via Settings
    db_path_env = tmp_path / "env%40db.db"
    url_env = _sqlite_url(db_path_env)
    monkeypatch.setenv("DATABASE_URL", url_env)
    get_settings.cache_clear()
    try:
        cfg = Config(str(ALEMBIC_INI))
        command.upgrade(cfg, "head")
        env_mgr = DatabaseManager(url_env)
        try:
            inspector = inspect(env_mgr.engine)
            assert "bank_accounts" in set(inspector.get_table_names())
        finally:
            env_mgr.dispose()
    finally:
        get_settings.cache_clear()
