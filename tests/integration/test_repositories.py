"""Integration tests for SQLAlchemy repositories and optimistic concurrency."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text
from sqlalchemy.dialects import postgresql

from app.core.enums import AccountStatusCode, AccountType, AuditAction, TransactionStatus, TransactionTypeCode
from app.database.manager import DatabaseManager
from app.exceptions.banking import ConcurrencyError, ValidationError
from app.repositories.account_repository import AccountRepository
from app.repositories.audit_repository import AuditRepository
from app.repositories.customer_repository import CustomerRepository
from app.repositories.transaction_repository import TransactionRepository


def _create_customer_and_account(
    db_manager: DatabaseManager,
    account_number: str = "100001",
    balance: Decimal = Decimal("1000.00"),
) -> tuple[int, int]:
    with db_manager.transaction() as session:
        cust_repo = CustomerRepository(session)
        acc_repo = AccountRepository(session)
        customer = cust_repo.create(full_name="Alice Tester", email="alice@example.com")
        account = acc_repo.create(
            account_number=account_number,
            customer_id=customer.id,
            account_type=AccountType.SAVINGS,
            currency="EGP",
            balance=balance,
            minimum_balance=Decimal("0.00"),
            daily_limit=Decimal("50000.00"),
            overdraft_limit=Decimal("0.00"),
            interest_rate=Decimal("0.0850"),
            status_code=AccountStatusCode.ACTIVE,
        )
        return customer.id, account.id


def test_customer_and_account_crud_and_number_generation(db_manager: DatabaseManager) -> None:
    with db_manager.transaction() as session:
        cust_repo = CustomerRepository(session)
        acc_repo = AccountRepository(session)

        customer = cust_repo.create(
            full_name="Omar Hassan",
            email="omar@example.com",
            phone="+201234567890",
        )
        assert customer.id is not None
        assert customer.customer_code.startswith("CUST-")

        next_num = acc_repo.generate_next_account_number()
        assert next_num == "100001"

        account = acc_repo.create(
            account_number=next_num,
            customer_id=customer.id,
            account_type=AccountType.SAVINGS,
            currency="EGP",
            balance=Decimal("2500.00"),
            minimum_balance=Decimal("100.00"),
            daily_limit=Decimal("25000.00"),
            overdraft_limit=Decimal("0.00"),
            interest_rate=Decimal("0.0850"),
            status_code=AccountStatusCode.ACTIVE,
        )
        assert account.version == 1
        assert acc_repo.generate_next_account_number() == "100002"

        acc_repo.update_fields(account, daily_limit=Decimal("30000.00"))
        assert account.daily_limit == Decimal("30000.00")
        assert account.version == 2

        acc_repo.update_status(account, AccountStatusCode.SUSPENDED)
        assert account.status_ref.code == AccountStatusCode.SUSPENDED.value


def test_generate_next_account_number_ignores_non_ascii_and_handles_varying_lengths(
    db_manager: DatabaseManager,
) -> None:
    _create_customer_and_account(db_manager, account_number="²³")
    _create_customer_and_account(db_manager, account_number="١٢٣")
    _create_customer_and_account(db_manager, account_number="ACC-9999999")
    _create_customer_and_account(db_manager, account_number="00000005")
    _create_customer_and_account(db_manager, account_number="999999")

    with db_manager.session() as session:
        assert AccountRepository(session).generate_next_account_number() == "1000000"


def test_get_many_for_update_ordered_returns_sorted_accounts(db_manager: DatabaseManager) -> None:
    _create_customer_and_account(db_manager, account_number="200002")
    _create_customer_and_account(db_manager, account_number="100001")

    with db_manager.transaction() as session:
        acc_repo = AccountRepository(session)
        locked = acc_repo.get_many_for_update_ordered(["200002", "100001", "200002"])
        assert [a.account_number for a in locked] == ["100001", "200002"]


def test_update_balance_optimistic_increments_version_and_raises_on_conflict(
    db_manager: DatabaseManager,
) -> None:
    _create_customer_and_account(db_manager, account_number="100050", balance=Decimal("1000.00"))

    with db_manager.transaction() as session:
        acc_repo = AccountRepository(session)
        acc = acc_repo.get_by_account_number("100050")
        assert acc is not None
        assert acc.version == 1

        updated = acc_repo.update_balance_optimistic(acc, Decimal("1250.00"))
        assert updated.balance == Decimal("1250.00")
        assert updated.version == 2

        # Simulate another concurrent writer bumping the version in DB behind this ORM instance
        session.execute(
            text("UPDATE bank_accounts SET version = version + 1 WHERE id = :id"),
            {"id": acc.id},
        )

        with pytest.raises(ConcurrencyError):
            acc_repo.update_balance_optimistic(acc, Decimal("1500.00"))


def test_transaction_repository_pagination_idempotency_daily_debits_refunds_and_reversal(
    db_manager: DatabaseManager,
) -> None:
    _, acc_id = _create_customer_and_account(db_manager, account_number="100099", balance=Decimal("5000.00"))
    today = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
    yesterday = today - timedelta(days=1)

    with db_manager.transaction() as session:
        txn_repo = TransactionRepository(session)

        t1 = txn_repo.create(
            account_id=acc_id,
            transaction_type=TransactionTypeCode.CASH_WITHDRAWAL,
            amount=Decimal("200.00"),
            currency="EGP",
            balance_before=Decimal("5000.00"),
            balance_after=Decimal("4800.00"),
            idempotency_key="idem-w1",
            description="Yesterday withdrawal",
            created_at=yesterday,
        )
        t2 = txn_repo.create(
            account_id=acc_id,
            transaction_type=TransactionTypeCode.CASH_WITHDRAWAL,
            amount=Decimal("300.10"),
            currency="EGP",
            balance_before=Decimal("4800.00"),
            balance_after=Decimal("4499.90"),
            idempotency_key="idem-w2",
            description="Today withdrawal",
            created_at=today,
        )
        t3 = txn_repo.create(
            account_id=acc_id,
            transaction_type=TransactionTypeCode.INTERNAL_TRANSFER_OUT,
            amount=Decimal("700.20"),
            currency="EGP",
            balance_before=Decimal("4499.90"),
            balance_after=Decimal("3799.70"),
            idempotency_key="idem-t3",
            description="Today transfer out",
            created_at=today + timedelta(minutes=5),
        )
        t4_reversed = txn_repo.create(
            account_id=acc_id,
            transaction_type=TransactionTypeCode.CASH_WITHDRAWAL,
            amount=Decimal("400.00"),
            currency="EGP",
            balance_before=Decimal("3800.00"),
            balance_after=Decimal("3400.00"),
            status=TransactionStatus.COMPLETED,
            created_at=today + timedelta(minutes=10),
        )
        txn_repo.mark_reversed(t4_reversed)

        # Refund against t3
        txn_repo.create(
            account_id=acc_id,
            transaction_type=TransactionTypeCode.REFUND,
            amount=Decimal("150.00"),
            currency="EGP",
            balance_before=Decimal("3800.00"),
            balance_after=Decimal("3950.00"),
            related_transaction_id=t3.id,
            created_at=today + timedelta(minutes=15),
        )

        # Idempotency & UID lookup
        found_idem = txn_repo.get_by_idempotency_key("idem-w2")
        assert found_idem is not None
        assert found_idem.id == t2.id
        assert txn_repo.get_by_uid(t1.transaction_uid) is not None

        # Daily debit total for today: t2 (300.10) + t3 (700.20) = 1000.30 (excludes yesterday t1 & reversed t4)
        daily_total = txn_repo.get_daily_debit_total(acc_id, on_date=date(2026, 12, 1))
        assert daily_total == Decimal("1000.30")

        # Refunded total for t3
        assert txn_repo.get_refunded_total(t3.id) == Decimal("150.00")

        # Pagination & filtering
        page1 = txn_repo.list_for_account(acc_id, limit=2, offset=0)
        page2 = txn_repo.list_for_account(acc_id, limit=2, offset=2)
        assert len(page1) == 2
        assert len(page2) == 2

        withdrawals_today = txn_repo.list_for_account(
            acc_id,
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 1),
            transaction_type=TransactionTypeCode.CASH_WITHDRAWAL,
        )
        assert len(withdrawals_today) == 2


def test_audit_repository_logs_and_retrieves_entries(db_manager: DatabaseManager) -> None:
    with db_manager.transaction() as session:
        audit_repo = AuditRepository(session)
        audit_repo.log(
            entity_type="bank_account",
            entity_id="100001",
            action=AuditAction.CREATE,
            actor="system",
            status="SUCCESS",
            details={"currency": "EGP", "initial_deposit": "1000.00"},
        )
        audit_repo.log(
            entity_type="bank_account",
            entity_id="100001",
            action=AuditAction.TRANSACTION,
            actor="customer",
            status="SUCCESS",
            details="Deposited 500.00",
        )

        entries = audit_repo.list_for_entity("bank_account", "100001")
        assert len(entries) == 2
        assert entries[0].action == AuditAction.TRANSACTION.value
        assert entries[1].action == AuditAction.CREATE.value


def test_account_for_update_queries_compile_safely_for_postgresql() -> None:
    pg_dialect = postgresql.dialect()
    compiled_statements: list[str] = []

    mock_session = MagicMock()
    mock_session.get_bind.return_value = MagicMock(dialect=pg_dialect)

    def _capture_scalar(stmt):
        compiled_statements.append(str(stmt.compile(dialect=pg_dialect)))
        return None

    def _capture_scalars(stmt):
        compiled_statements.append(str(stmt.compile(dialect=pg_dialect)))
        result = MagicMock()
        result.all.return_value = []
        return result

    mock_session.scalar.side_effect = _capture_scalar
    mock_session.scalars.side_effect = _capture_scalars

    repo = AccountRepository(mock_session)
    assert repo.is_sqlite is False

    repo.get_for_update("100001")
    repo.get_many_for_update_ordered(["100002", "100001"])

    assert len(compiled_statements) == 2
    for sql in compiled_statements:
        assert "FOR UPDATE OF bank_accounts" in sql
        assert "LEFT OUTER JOIN" not in sql


def test_account_repository_rejects_invalid_interest_rates_with_validation_error(
    db_manager: DatabaseManager,
) -> None:
    with db_manager.transaction() as session:
        cust_repo = CustomerRepository(session)
        acc_repo = AccountRepository(session)
        customer = cust_repo.create(full_name="Rate Tester")

        for bad_rate in (None, "abc", float("nan"), True):
            with pytest.raises(ValidationError):
                acc_repo.create(
                    account_number="100777",
                    customer_id=customer.id,
                    account_type=AccountType.SAVINGS,
                    currency="EGP",
                    balance=Decimal("0.00"),
                    minimum_balance=Decimal("0.00"),
                    daily_limit=Decimal("50000.00"),
                    overdraft_limit=Decimal("0.00"),
                    interest_rate=bad_rate,  # type: ignore[arg-type]
                    status_code=AccountStatusCode.ACTIVE,
                )

        account = acc_repo.create(
            account_number="100778",
            customer_id=customer.id,
            account_type=AccountType.SAVINGS,
            currency="EGP",
            balance=Decimal("0.00"),
            minimum_balance=Decimal("0.00"),
            daily_limit=Decimal("50000.00"),
            overdraft_limit=Decimal("0.00"),
            interest_rate=Decimal("0.0850"),
            status_code=AccountStatusCode.ACTIVE,
        )
        for bad_rate in ("not-a-rate", float("inf"), False):
            with pytest.raises(ValidationError):
                acc_repo.update_fields(account, interest_rate=bad_rate)
