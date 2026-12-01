"""Unit tests for ValidationService business and input rules."""

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.core.enums import AccountStatusCode, AccountType, TransactionStatus, TransactionTypeCode
from app.exceptions.banking import (
    AccountStatusError,
    InsufficientFundsError,
    LimitExceededError,
    MinimumBalanceError,
    RefundError,
    TransactionReversalError,
    ValidationError,
)
from app.models.domain import Account, Transaction
from app.validators.validation_service import ValidationService


def _account(**overrides) -> Account:
    now = datetime.now(timezone.utc)
    defaults = {
        "id": 1,
        "account_number": "100001",
        "customer_id": 1,
        "account_type": AccountType.SAVINGS,
        "currency": "EGP",
        "balance": Decimal("1000.00"),
        "minimum_balance": Decimal("100.00"),
        "daily_limit": Decimal("5000.00"),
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


def _transaction(**overrides) -> Transaction:
    now = datetime.now(timezone.utc)
    defaults = {
        "id": 10,
        "transaction_uid": "txn-uid-10",
        "reference_code": "TXN-10",
        "idempotency_key": None,
        "account_id": 1,
        "counterparty_account_id": None,
        "external_account_ref": None,
        "transaction_type": TransactionTypeCode.CASH_WITHDRAWAL,
        "amount": Decimal("250.00"),
        "currency": "EGP",
        "converted_amount": None,
        "target_currency": None,
        "exchange_rate": None,
        "balance_before": Decimal("1000.00"),
        "balance_after": Decimal("750.00"),
        "status": TransactionStatus.COMPLETED,
        "related_transaction_id": None,
        "description": "Withdrawal",
        "created_at": now,
    }
    defaults.update(overrides)
    return Transaction(**defaults)


class TestInputValidators:
    def setup_method(self) -> None:
        self.validator = ValidationService(supported_currencies=["USD", "EGP", "EUR", "GBP", "SAR"])

    @pytest.mark.parametrize("bad_amount", [0, Decimal("0.00"), -1, "-0.01", "abc", None, float("nan")])
    def test_validate_positive_amount_rejects_non_positive_or_invalid(self, bad_amount) -> None:
        with pytest.raises(ValidationError):
            self.validator.validate_positive_amount(bad_amount)

    def test_validate_positive_amount_normalizes_to_two_decimal_places(self) -> None:
        assert self.validator.validate_positive_amount("125.456") == Decimal("125.46")

    @pytest.mark.parametrize("bad_currency", ["", "US", "EURO", "XYZ", "123", None])
    def test_validate_currency_rejects_invalid_or_unsupported(self, bad_currency) -> None:
        with pytest.raises(ValidationError):
            self.validator.validate_currency(bad_currency)  # type: ignore[arg-type]

    def test_validate_currency_normalizes_case_and_whitespace(self) -> None:
        assert self.validator.validate_currency(" egp ") == "EGP"

    @pytest.mark.parametrize("bad_name", ["", "   ", "A", "12345", None])
    def test_validate_customer_name_rejects_invalid(self, bad_name) -> None:
        with pytest.raises(ValidationError):
            self.validator.validate_customer_name(bad_name)  # type: ignore[arg-type]

    def test_validate_customer_name_trims_whitespace(self) -> None:
        assert self.validator.validate_customer_name("  Hassan Ali  ") == "Hassan Ali"

    @pytest.mark.parametrize("bad_type", ["", "CHECKING", "INVALID", "S", None])
    def test_validate_account_type_rejects_invalid(self, bad_type) -> None:
        with pytest.raises(ValidationError):
            self.validator.validate_account_type(bad_type)  # type: ignore[arg-type]

    def test_validate_account_type_accepts_case_insensitive_enum_names(self) -> None:
        assert self.validator.validate_account_type("savings") == AccountType.SAVINGS
        assert self.validator.validate_account_type(AccountType.CURRENT) == AccountType.CURRENT

    @pytest.mark.parametrize("bad_pin", ["", "123", "123456789", "abcd", "12 34", "١٢٣٤", None])
    def test_validate_pin_rejects_invalid(self, bad_pin) -> None:
        with pytest.raises(ValidationError):
            self.validator.validate_pin(bad_pin)  # type: ignore[arg-type]

    def test_validate_pin_accepts_four_to_eight_digits(self) -> None:
        assert self.validator.validate_pin("1234") == "1234"
        assert self.validator.validate_pin("12345678") == "12345678"


class TestAccountAndTransactionValidators:
    def setup_method(self) -> None:
        self.validator = ValidationService()

    @pytest.mark.parametrize(
        "status",
        [AccountStatusCode.PENDING, AccountStatusCode.SUSPENDED, AccountStatusCode.CLOSED],
    )
    def test_validate_account_active_rejects_non_active_status(self, status: AccountStatusCode) -> None:
        acc = _account(status=status)
        with pytest.raises(AccountStatusError):
            self.validator.validate_account_active(acc)

    def test_validate_sufficient_funds_checks_balance_plus_overdraft(self) -> None:
        acc = _account(balance=Decimal("500.00"), overdraft_limit=Decimal("200.00"))
        assert self.validator.validate_sufficient_funds(acc, Decimal("700.00")) == Decimal("700.00")
        with pytest.raises(InsufficientFundsError):
            self.validator.validate_sufficient_funds(acc, Decimal("700.01"))

    def test_validate_minimum_balance_rejects_breach_and_allows_overdraft_when_min_zero(self) -> None:
        savings = _account(balance=Decimal("500.00"), minimum_balance=Decimal("200.00"))
        assert self.validator.validate_minimum_balance(savings, Decimal("300.00")) == Decimal("300.00")
        with pytest.raises(MinimumBalanceError):
            self.validator.validate_minimum_balance(savings, Decimal("300.01"))

        current_overdraft = _account(
            account_type=AccountType.CURRENT,
            balance=Decimal("100.00"),
            minimum_balance=Decimal("0.00"),
            overdraft_limit=Decimal("500.00"),
        )
        assert self.validator.validate_minimum_balance(current_overdraft, Decimal("300.00")) == Decimal("300.00")

    def test_validate_daily_limit_checks_cumulative_usage(self) -> None:
        acc = _account(daily_limit=Decimal("5000.00"))
        assert self.validator.validate_daily_limit(acc, Decimal("2000.00"), Decimal("3000.00")) == Decimal("2000.00")
        with pytest.raises(LimitExceededError):
            self.validator.validate_daily_limit(acc, Decimal("2000.01"), Decimal("3000.00"))

    def test_validate_transfer_accounts_rejects_self_transfer_and_inactive_accounts(self) -> None:
        acc1 = _account(id=1, account_number="100001")
        acc2 = _account(id=2, account_number="100002", status=AccountStatusCode.SUSPENDED)
        with pytest.raises(ValidationError):
            self.validator.validate_transfer_accounts(acc1, acc1)
        with pytest.raises(AccountStatusError):
            self.validator.validate_transfer_accounts(acc1, acc2)

    def test_validate_account_closure_rejects_non_zero_balance_and_already_closed(self) -> None:
        non_zero = _account(balance=Decimal("10.00"))
        with pytest.raises(AccountStatusError):
            self.validator.validate_account_closure(non_zero)

        already_closed = _account(balance=Decimal("0.00"), status=AccountStatusCode.CLOSED)
        with pytest.raises(AccountStatusError):
            self.validator.validate_account_closure(already_closed)

        closable = _account(balance=Decimal("0.00"), status=AccountStatusCode.ACTIVE)
        self.validator.validate_account_closure(closable)

    def test_validate_reversal_rejects_already_reversed_and_non_reversible_types(self) -> None:
        reversed_txn = _transaction(status=TransactionStatus.REVERSED)
        with pytest.raises(TransactionReversalError):
            self.validator.validate_reversal(reversed_txn)

        non_reversible = _transaction(transaction_type=TransactionTypeCode.BALANCE_INQUIRY)
        with pytest.raises(TransactionReversalError):
            self.validator.validate_reversal(non_reversible)

        valid_txn = _transaction(transaction_type=TransactionTypeCode.INTERNAL_TRANSFER_OUT)
        self.validator.validate_reversal(valid_txn)

    def test_validate_refund_rejects_over_refund_and_invalid_original_status(self) -> None:
        orig = _transaction(amount=Decimal("200.00"), transaction_type=TransactionTypeCode.SERVICE_FEE)
        assert self.validator.validate_refund(orig, Decimal("120.00"), Decimal("50.00")) == Decimal("120.00")

        with pytest.raises(RefundError):
            self.validator.validate_refund(orig, Decimal("150.01"), Decimal("50.00"))

        deposit_txn = _transaction(transaction_type=TransactionTypeCode.CASH_DEPOSIT)
        with pytest.raises(RefundError):
            self.validator.validate_refund(deposit_txn, Decimal("50.00"), Decimal("0.00"))

        internal_out = _transaction(transaction_type=TransactionTypeCode.INTERNAL_TRANSFER_OUT)
        with pytest.raises(RefundError):
            self.validator.validate_refund(internal_out, Decimal("50.00"), Decimal("0.00"))
