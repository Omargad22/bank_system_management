"""Domain models and result DTOs for the banking engine."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from app.core.enums import (
    AccountStatusCode,
    AccountType,
    TransactionStatus,
    TransactionTypeCode,
)
from app.core.money import quantize_money, quantize_rate, to_decimal
from app.exceptions.banking import ValidationError
from app.models.orm import BankAccountModel, CustomerModel, TransactionModel

_INTEREST_RATE_QUANT = Decimal("0.0001")


def _quantize_interest_rate(value: Any) -> Decimal:
    """Normalize an annual interest rate to 4 decimal places."""
    if value is None or isinstance(value, bool):
        raise ValidationError(f"Invalid interest rate: {value!r}")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, (int, float)):
        dec = Decimal(str(value))
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValidationError("Interest rate cannot be blank.")
        try:
            dec = Decimal(stripped)
        except InvalidOperation as exc:
            raise ValidationError(f"Invalid interest rate: {value!r}") from exc
    else:
        raise ValidationError(f"Unsupported interest rate type: {type(value).__name__}")

    if not dec.is_finite():
        raise ValidationError(f"Non-finite interest rate is not allowed: {value!r}")
    return dec.quantize(_INTEREST_RATE_QUANT, rounding=ROUND_HALF_UP)


@dataclass(slots=True)
class Customer:
    """Domain representation of a bank customer."""

    id: int
    customer_code: str
    full_name: str
    email: str | None
    phone: str | None
    is_active: bool
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_orm(cls, model: CustomerModel) -> Customer:
        """Create a Customer domain instance from a CustomerModel ORM row."""
        return cls(
            id=model.id,
            customer_code=model.customer_code,
            full_name=model.full_name,
            email=model.email,
            phone=model.phone,
            is_active=bool(model.is_active),
            created_at=model.created_at,
            updated_at=model.updated_at,
        )


@dataclass(slots=True)
class Account:
    """Domain representation of a bank account with Decimal financial precision."""

    id: int
    account_number: str
    customer_id: int
    account_type: AccountType
    currency: str
    balance: Decimal
    minimum_balance: Decimal
    daily_limit: Decimal
    overdraft_limit: Decimal
    interest_rate: Decimal
    status: AccountStatusCode
    version: int
    opened_at: datetime
    closed_at: datetime | None
    updated_at: datetime

    def __post_init__(self) -> None:
        self.account_type = AccountType(str(self.account_type).strip().upper())
        self.currency = str(self.currency).strip().upper()
        self.balance = quantize_money(self.balance)
        self.minimum_balance = quantize_money(self.minimum_balance)
        self.daily_limit = quantize_money(self.daily_limit)
        self.overdraft_limit = quantize_money(self.overdraft_limit)
        self.interest_rate = _quantize_interest_rate(self.interest_rate)
        self.status = AccountStatusCode(str(self.status).strip().upper())

    @property
    def available_balance(self) -> Decimal:
        """Return total spendable balance including configured overdraft limit."""
        return quantize_money(self.balance + self.overdraft_limit)

    def can_debit(self, amount: Any) -> bool:
        """Return True if the account is active and can be debited by `amount`."""
        if self.status != AccountStatusCode.ACTIVE:
            return False
        try:
            amount_dec = to_decimal(amount)
        except ValidationError:
            return False
        if amount_dec <= Decimal("0.00"):
            return False

        projected = quantize_money(self.balance - amount_dec)
        if projected < -self.overdraft_limit:
            return False
        if self.minimum_balance > Decimal("0.00") and projected < self.minimum_balance:
            return False
        return True

    @classmethod
    def from_orm(
        cls,
        model: BankAccountModel,
        status: AccountStatusCode | str | None = None,
    ) -> Account:
        """Create an Account domain instance from a BankAccountModel ORM row."""
        resolved_status: AccountStatusCode | str
        if status is not None:
            resolved_status = status
        elif model.status_ref is not None:
            resolved_status = model.status_ref.code
        else:
            raise ValueError("BankAccountModel must have status_ref loaded or status provided.")

        return cls(
            id=model.id,
            account_number=model.account_number,
            customer_id=model.customer_id,
            account_type=AccountType(model.account_type),
            currency=model.currency,
            balance=quantize_money(model.balance),
            minimum_balance=quantize_money(model.minimum_balance),
            daily_limit=quantize_money(model.daily_limit),
            overdraft_limit=quantize_money(model.overdraft_limit),
            interest_rate=_quantize_interest_rate(model.interest_rate),
            status=AccountStatusCode(str(resolved_status)),
            version=model.version,
            opened_at=model.opened_at,
            closed_at=model.closed_at,
            updated_at=model.updated_at,
        )


@dataclass(slots=True)
class Transaction:
    """Domain representation of a recorded ledger transaction."""

    id: int
    transaction_uid: str
    reference_code: str
    idempotency_key: str | None
    account_id: int
    counterparty_account_id: int | None
    external_account_ref: str | None
    transaction_type: TransactionTypeCode
    amount: Decimal
    currency: str
    converted_amount: Decimal | None
    target_currency: str | None
    exchange_rate: Decimal | None
    balance_before: Decimal
    balance_after: Decimal
    status: TransactionStatus
    related_transaction_id: int | None
    description: str | None
    created_at: datetime

    def __post_init__(self) -> None:
        self.transaction_type = TransactionTypeCode(
            str(self.transaction_type).strip().upper()
        )
        self.amount = quantize_money(self.amount)
        self.currency = str(self.currency).strip().upper()
        if self.converted_amount is not None:
            self.converted_amount = quantize_money(self.converted_amount)
        if self.target_currency is not None:
            self.target_currency = str(self.target_currency).strip().upper()
        if self.exchange_rate is not None:
            self.exchange_rate = quantize_rate(self.exchange_rate)
        self.balance_before = quantize_money(self.balance_before)
        self.balance_after = quantize_money(self.balance_after)
        self.status = TransactionStatus(str(self.status).strip().upper())

    @classmethod
    def from_orm(
        cls,
        model: TransactionModel,
        transaction_type: TransactionTypeCode | str | None = None,
    ) -> Transaction:
        """Create a Transaction domain instance from a TransactionModel ORM row."""
        resolved_type: TransactionTypeCode | str
        if transaction_type is not None:
            resolved_type = transaction_type
        elif model.transaction_type_ref is not None:
            resolved_type = model.transaction_type_ref.code
        else:
            raise ValueError(
                "TransactionModel must have transaction_type_ref loaded or transaction_type provided."
            )

        return cls(
            id=model.id,
            transaction_uid=model.transaction_uid,
            reference_code=model.reference_code,
            idempotency_key=model.idempotency_key,
            account_id=model.account_id,
            counterparty_account_id=model.counterparty_account_id,
            external_account_ref=model.external_account_ref,
            transaction_type=TransactionTypeCode(str(resolved_type)),
            amount=quantize_money(model.amount),
            currency=model.currency,
            converted_amount=(
                quantize_money(model.converted_amount)
                if model.converted_amount is not None
                else None
            ),
            target_currency=model.target_currency,
            exchange_rate=(
                quantize_rate(model.exchange_rate)
                if model.exchange_rate is not None
                else None
            ),
            balance_before=quantize_money(model.balance_before),
            balance_after=quantize_money(model.balance_after),
            status=TransactionStatus(model.status),
            related_transaction_id=model.related_transaction_id,
            description=model.description,
            created_at=model.created_at,
        )


@dataclass(slots=True)
class BalanceInquiryResult:
    """Result DTO for balance inquiry operations."""

    account_number: str
    customer_id: int
    account_type: AccountType
    currency: str
    balance: Decimal
    available_balance: Decimal
    minimum_balance: Decimal
    overdraft_limit: Decimal
    status: AccountStatusCode
    as_of: datetime


@dataclass(slots=True)
class AccountStatement:
    """Result DTO for account statement generation."""

    account: Account
    customer: Customer
    start_date: datetime | None
    end_date: datetime | None
    opening_balance: Decimal
    closing_balance: Decimal
    total_credits: Decimal
    total_debits: Decimal
    transaction_count: int
    transactions: list[Transaction]
    generated_at: datetime


@dataclass(slots=True)
class InterestCalculationResult:
    """Result DTO for interest calculation previews."""

    account_number: str
    currency: str
    principal: Decimal
    annual_rate: Decimal
    days: int
    interest_amount: Decimal
    projected_balance: Decimal


@dataclass(slots=True)
class LimitCheckResult:
    """Result DTO for daily transaction limit validation."""

    account_number: str
    currency: str
    requested_amount: Decimal
    daily_limit: Decimal
    daily_used: Decimal
    remaining_limit: Decimal
    within_limit: bool


@dataclass(slots=True)
class BalanceCheckResult:
    """Result DTO for minimum balance validation."""

    account_number: str
    currency: str
    current_balance: Decimal
    requested_amount: Decimal
    projected_balance: Decimal
    minimum_balance: Decimal
    meets_minimum_balance: bool


@dataclass(slots=True)
class CurrencyConversionResult:
    """Result DTO for currency conversion operations."""

    original_amount: Decimal
    from_currency: str
    converted_amount: Decimal
    to_currency: str
    exchange_rate: Decimal
    transaction: Transaction | None = None
