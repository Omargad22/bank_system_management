"""Unit tests for domain models and result DTOs."""

from datetime import datetime, timezone
from decimal import Decimal
import subprocess
import sys

import pytest

from app.core.enums import AccountStatusCode, AccountType, TransactionStatus, TransactionTypeCode
from app.exceptions.banking import ValidationError
from app.models.domain import (
    Account,
    AccountStatement,
    BalanceCheckResult,
    BalanceInquiryResult,
    CurrencyConversionResult,
    Customer,
    InterestCalculationResult,
    LimitCheckResult,
    Transaction,
)
from app.models.orm import (
    AccountStatusModel,
    BankAccountModel,
    CustomerModel,
    TransactionModel,
    TransactionTypeModel,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _make_account(**overrides) -> Account:
    now = _now()
    defaults = {
        "id": 1,
        "account_number": "100001",
        "customer_id": 1,
        "account_type": AccountType.SAVINGS,
        "currency": "egp",
        "balance": Decimal("1000.00"),
        "minimum_balance": Decimal("100.00"),
        "daily_limit": Decimal("50000.00"),
        "overdraft_limit": Decimal("0.00"),
        "interest_rate": Decimal("0.0850"),
        "status": AccountStatusCode.ACTIVE,
        "version": 1,
        "opened_at": now,
        "closed_at": None,
        "updated_at": now,
    }
    defaults.update(overrides)
    return Account(**defaults)


class TestCustomerDomainModel:
    def test_customer_construction_and_from_orm(self) -> None:
        now = _now()
        orm = CustomerModel(
            id=7,
            customer_code="CUST-0007",
            full_name="Omar Hassan",
            email="omar@example.com",
            phone="+20100000000",
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        customer = Customer.from_orm(orm)
        assert customer.id == 7
        assert customer.customer_code == "CUST-0007"
        assert customer.full_name == "Omar Hassan"
        assert customer.email == "omar@example.com"
        assert customer.phone == "+20100000000"
        assert customer.is_active is True
        assert customer.created_at == now
        assert customer.updated_at == now


class TestAccountDomainModel:
    def test_available_balance_includes_overdraft_and_quantizes(self) -> None:
        acc = _make_account(
            balance=Decimal("1000.5"),
            overdraft_limit=Decimal("250.25"),
            minimum_balance=Decimal("0"),
        )
        assert acc.currency == "EGP"
        assert acc.balance == Decimal("1000.50")
        assert acc.available_balance == Decimal("1250.75")

    def test_can_debit_respects_status_funds_minimum_balance_and_overdraft(self) -> None:
        savings = _make_account(
            balance=Decimal("1000.00"),
            minimum_balance=Decimal("200.00"),
            overdraft_limit=Decimal("0.00"),
            status=AccountStatusCode.ACTIVE,
        )
        assert savings.can_debit(Decimal("800.00")) is True
        assert savings.can_debit(Decimal("800.01")) is False
        assert savings.can_debit(Decimal("0.00")) is False
        assert savings.can_debit(Decimal("-10.00")) is False

        suspended = _make_account(
            balance=Decimal("1000.00"),
            minimum_balance=Decimal("0.00"),
            status=AccountStatusCode.SUSPENDED,
        )
        assert suspended.can_debit(Decimal("100.00")) is False

        current = _make_account(
            account_type=AccountType.CURRENT,
            balance=Decimal("100.00"),
            minimum_balance=Decimal("0.00"),
            overdraft_limit=Decimal("500.00"),
            status=AccountStatusCode.ACTIVE,
        )
        assert current.available_balance == Decimal("600.00")
        assert current.can_debit(Decimal("600.00")) is True
        assert current.can_debit(Decimal("600.01")) is False

    def test_account_from_orm(self) -> None:
        now = _now()
        status_ref = AccountStatusModel(id=2, code="ACTIVE", description="Active")
        orm = BankAccountModel(
            id=11,
            account_number="100011",
            customer_id=3,
            account_type="CURRENT",
            currency="USD",
            balance=Decimal("2500.00"),
            minimum_balance=Decimal("0.00"),
            daily_limit=Decimal("10000.00"),
            overdraft_limit=Decimal("500.00"),
            interest_rate=Decimal("0.0000"),
            status_id=2,
            version=4,
            opened_at=now,
            closed_at=None,
            updated_at=now,
        )
        orm.status_ref = status_ref

        account = Account.from_orm(orm)
        assert account.id == 11
        assert account.account_type == AccountType.CURRENT
        assert account.status == AccountStatusCode.ACTIVE
        assert account.available_balance == Decimal("3000.00")
        assert account.version == 4


class TestTransactionDomainModelAndDTOs:
    def test_transaction_construction_and_from_orm(self) -> None:
        now = _now()
        type_ref = TransactionTypeModel(
            id=5,
            code="CASH_DEPOSIT",
            description="Cash Deposit",
            is_monetary=True,
        )
        orm = TransactionModel(
            id=99,
            transaction_uid="uid-99",
            reference_code="TXN-99",
            idempotency_key="idem-99",
            account_id=1,
            counterparty_account_id=None,
            external_account_ref=None,
            transaction_type_id=5,
            amount=Decimal("500.00"),
            currency="EGP",
            converted_amount=None,
            target_currency=None,
            exchange_rate=None,
            balance_before=Decimal("100.00"),
            balance_after=Decimal("600.00"),
            status=TransactionStatus.COMPLETED.value,
            related_transaction_id=None,
            description="Initial deposit",
            created_at=now,
        )
        orm.transaction_type_ref = type_ref

        txn = Transaction.from_orm(orm)
        assert txn.id == 99
        assert txn.transaction_type == TransactionTypeCode.CASH_DEPOSIT
        assert txn.amount == Decimal("500.00")
        assert txn.status == TransactionStatus.COMPLETED
        assert txn.balance_before == Decimal("100.00")
        assert txn.balance_after == Decimal("600.00")

    def test_result_dtos_instantiate_cleanly(self) -> None:
        now = _now()
        acc = _make_account()
        cust = Customer(
            id=1,
            customer_code="CUST-1",
            full_name="Test User",
            email=None,
            phone=None,
            is_active=True,
            created_at=now,
            updated_at=now,
        )

        bal = BalanceInquiryResult(
            account_number=acc.account_number,
            customer_id=acc.customer_id,
            account_type=acc.account_type,
            currency=acc.currency,
            balance=acc.balance,
            available_balance=acc.available_balance,
            minimum_balance=acc.minimum_balance,
            overdraft_limit=acc.overdraft_limit,
            status=acc.status,
            as_of=now,
        )
        stmt = AccountStatement(
            account=acc,
            customer=cust,
            start_date=None,
            end_date=None,
            opening_balance=Decimal("0.00"),
            closing_balance=Decimal("1000.00"),
            total_credits=Decimal("1000.00"),
            total_debits=Decimal("0.00"),
            transaction_count=0,
            transactions=[],
            generated_at=now,
        )
        interest = InterestCalculationResult(
            account_number=acc.account_number,
            currency="EGP",
            principal=Decimal("1000.00"),
            annual_rate=Decimal("0.0850"),
            days=30,
            interest_amount=Decimal("6.99"),
            projected_balance=Decimal("1006.99"),
        )
        limit_res = LimitCheckResult(
            account_number=acc.account_number,
            currency="EGP",
            requested_amount=Decimal("500.00"),
            daily_limit=Decimal("50000.00"),
            daily_used=Decimal("1000.00"),
            remaining_limit=Decimal("49000.00"),
            within_limit=True,
        )
        min_bal_res = BalanceCheckResult(
            account_number=acc.account_number,
            currency="EGP",
            current_balance=Decimal("1000.00"),
            requested_amount=Decimal("200.00"),
            projected_balance=Decimal("800.00"),
            minimum_balance=Decimal("100.00"),
            meets_minimum_balance=True,
        )
        conv_res = CurrencyConversionResult(
            original_amount=Decimal("100.00"),
            from_currency="USD",
            converted_amount=Decimal("4950.00"),
            to_currency="EGP",
            exchange_rate=Decimal("49.500000"),
            transaction=None,
        )

        assert bal.available_balance == Decimal("1000.00")
        assert stmt.closing_balance == Decimal("1000.00")
        assert interest.interest_amount == Decimal("6.99")
        assert limit_res.within_limit is True
        assert min_bal_res.meets_minimum_balance is True
        assert conv_res.converted_amount == Decimal("4950.00")

    def test_account_rejects_invalid_interest_rate_with_validation_error(self) -> None:
        for bad_rate in (None, "bad", float("nan"), True):
            with pytest.raises(ValidationError):
                _make_account(interest_rate=bad_rate)

    def test_fresh_process_import_order_has_no_circular_import(self) -> None:
        cmd = [
            sys.executable,
            "-c",
            (
                "from app.models.orm import BankAccountModel; "
                "from app.models import Account; "
                "from app.validators.validation_service import ValidationService"
            ),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
        assert result.returncode == 0, result.stderr
