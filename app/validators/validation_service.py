"""Business and input validation service for banking operations."""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from app.core.enums import (
    AccountStatusCode,
    AccountType,
    TransactionStatus,
    TransactionTypeCode,
)
from app.core.money import quantize_money, to_decimal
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

if TYPE_CHECKING:
    from app.models.orm import BankAccountModel, TransactionModel

_DEFAULT_SUPPORTED_CURRENCIES: frozenset[str] = frozenset(
    {"USD", "EGP", "EUR", "GBP", "SAR"}
)

_REVERSIBLE_TRANSACTION_TYPES: frozenset[TransactionTypeCode] = frozenset(
    {
        TransactionTypeCode.CASH_DEPOSIT,
        TransactionTypeCode.CASH_WITHDRAWAL,
        TransactionTypeCode.INTERNAL_TRANSFER_OUT,
        TransactionTypeCode.INTERNAL_TRANSFER_IN,
        TransactionTypeCode.INTERBANK_TRANSFER,
        TransactionTypeCode.SERVICE_FEE,
        TransactionTypeCode.INTEREST_CREDIT,
    }
)

_REFUNDABLE_TRANSACTION_TYPES: frozenset[TransactionTypeCode] = frozenset(
    {
        TransactionTypeCode.CASH_WITHDRAWAL,
        TransactionTypeCode.INTERNAL_TRANSFER_OUT,
        TransactionTypeCode.INTERBANK_TRANSFER,
        TransactionTypeCode.SERVICE_FEE,
    }
)


def _extract_account_status(account: Account | BankAccountModel) -> AccountStatusCode:
    if isinstance(account, Account):
        return account.status
    if account.status_ref is not None:
        return AccountStatusCode(account.status_ref.code)
    raise ValidationError(
        f"Cannot resolve status for account {account.account_number}."
    )


def _extract_transaction_meta(
    txn: Transaction | TransactionModel,
) -> tuple[TransactionStatus, TransactionTypeCode]:
    if isinstance(txn, Transaction):
        return txn.status, txn.transaction_type
    if txn.transaction_type_ref is None:
        raise ValidationError(
            f"Cannot resolve transaction type for transaction {txn.transaction_uid}."
        )
    return (
        TransactionStatus(txn.status),
        TransactionTypeCode(txn.transaction_type_ref.code),
    )


class ValidationService:
    """Centralized input, account state, limit, and ledger validation rules."""

    def __init__(self, supported_currencies: Iterable[str] | None = None) -> None:
        if supported_currencies is None:
            self.supported_currencies = _DEFAULT_SUPPORTED_CURRENCIES
        else:
            normalized = frozenset(
                str(code).strip().upper()
                for code in supported_currencies
                if str(code).strip()
            )
            if not normalized:
                raise ValidationError("Supported currencies set cannot be empty.")
            self.supported_currencies = normalized

    def validate_positive_amount(
        self, amount: Any, field_name: str = "amount"
    ) -> Decimal:
        """Normalize `amount` to 2dp Decimal and require it to be strictly positive."""
        amount_dec = to_decimal(amount)
        if amount_dec <= Decimal("0.00"):
            raise ValidationError(f"{field_name} must be greater than zero.")
        return amount_dec

    def validate_non_negative_amount(
        self, amount: Any, field_name: str = "amount"
    ) -> Decimal:
        """Normalize `amount` to 2dp Decimal and require it to be >= 0.00."""
        amount_dec = to_decimal(amount)
        if amount_dec < Decimal("0.00"):
            raise ValidationError(f"{field_name} cannot be negative.")
        return amount_dec

    def validate_currency(self, currency: str) -> str:
        """Validate and normalize a 3-letter ISO currency code."""
        if not isinstance(currency, str):
            raise ValidationError(f"Invalid currency code: {currency!r}")
        code = currency.strip().upper()
        if len(code) != 3 or not code.isascii() or not code.isalpha():
            raise ValidationError(f"Currency must be a 3-letter code: {currency!r}")
        if code not in self.supported_currencies:
            raise ValidationError(f"Unsupported currency: {code!r}")
        return code

    def validate_customer_name(self, full_name: str) -> str:
        """Validate and normalize a customer full name."""
        if not isinstance(full_name, str):
            raise ValidationError("Customer full name must be a string.")
        cleaned = full_name.strip()
        if len(cleaned) < 2 or len(cleaned) > 150:
            raise ValidationError(
                "Customer full name must be between 2 and 150 characters."
            )
        if not any(ch.isalpha() for ch in cleaned):
            raise ValidationError(
                "Customer full name must contain at least one alphabetic character."
            )
        return cleaned

    def validate_account_type(self, account_type: AccountType | str) -> AccountType:
        """Validate and normalize an account type."""
        if isinstance(account_type, AccountType):
            return account_type
        if not isinstance(account_type, str):
            raise ValidationError(f"Invalid account type: {account_type!r}")
        normalized = account_type.strip().upper()
        try:
            return AccountType(normalized)
        except ValueError as exc:
            raise ValidationError(
                f"Unsupported account type: {account_type!r}. Must be SAVINGS or CURRENT."
            ) from exc

    def validate_pin(self, pin: str) -> str:
        """Validate that a PIN is a 4-to-8 digit numeric string."""
        if (
            not isinstance(pin, str)
            or not pin.isascii()
            or not pin.isdigit()
            or not (4 <= len(pin) <= 8)
        ):
            raise ValidationError("PIN must be a numeric string of 4 to 8 digits.")
        return pin

    def validate_account_active(self, account: Account | BankAccountModel) -> None:
        """Ensure the account is in ACTIVE status."""
        status = _extract_account_status(account)
        if status != AccountStatusCode.ACTIVE:
            raise AccountStatusError(
                f"Account {account.account_number} is {status.value} and cannot perform this operation.",
                details={"account_number": account.account_number, "status": status.value},
            )

    def validate_sufficient_funds(
        self, account: Account | BankAccountModel, amount: Any
    ) -> Decimal:
        """Ensure account balance + overdraft_limit covers `amount`."""
        amount_dec = self.validate_positive_amount(amount)
        balance = quantize_money(account.balance)
        overdraft = quantize_money(account.overdraft_limit)
        available = quantize_money(balance + overdraft)
        if available < amount_dec:
            raise InsufficientFundsError(
                f"Insufficient funds on account {account.account_number}: available {available}, requested {amount_dec}.",
                details={
                    "account_number": account.account_number,
                    "available_balance": str(available),
                    "requested_amount": str(amount_dec),
                },
            )
        return amount_dec

    def validate_minimum_balance(
        self, account: Account | BankAccountModel, amount: Any
    ) -> Decimal:
        """Ensure debiting `amount` does not violate configured minimum balance or overdraft floor."""
        amount_dec = self.validate_positive_amount(amount)
        balance = quantize_money(account.balance)
        min_balance = quantize_money(account.minimum_balance)
        overdraft = quantize_money(account.overdraft_limit)
        projected = quantize_money(balance - amount_dec)

        effective_floor = (
            min_balance if min_balance > Decimal("0.00") else -overdraft
        )
        if projected < effective_floor:
            raise MinimumBalanceError(
                f"Operation would breach minimum balance ({effective_floor}) on account {account.account_number}.",
                details={
                    "account_number": account.account_number,
                    "projected_balance": str(projected),
                    "minimum_balance": str(min_balance),
                },
            )
        return amount_dec

    def validate_daily_limit(
        self,
        account: Account | BankAccountModel,
        amount: Any,
        daily_used: Any = Decimal("0.00"),
    ) -> Decimal:
        """Ensure `daily_used + amount` does not exceed the account's daily limit."""
        amount_dec = self.validate_positive_amount(amount)
        used_dec = self.validate_non_negative_amount(daily_used, field_name="daily_used")
        limit_dec = quantize_money(account.daily_limit)
        if quantize_money(used_dec + amount_dec) > limit_dec:
            raise LimitExceededError(
                f"Daily transaction limit exceeded on account {account.account_number}: used {used_dec} + requested {amount_dec} > limit {limit_dec}.",
                details={
                    "account_number": account.account_number,
                    "daily_used": str(used_dec),
                    "requested_amount": str(amount_dec),
                    "daily_limit": str(limit_dec),
                },
            )
        return amount_dec

    def validate_transfer_accounts(
        self,
        source_account: Account | BankAccountModel,
        target_account: Account | BankAccountModel,
    ) -> None:
        """Ensure source and target accounts are distinct and both ACTIVE."""
        if source_account.account_number == target_account.account_number:
            raise ValidationError(
                "Source and destination accounts cannot be the same.",
                details={"account_number": source_account.account_number},
            )
        self.validate_account_active(source_account)
        self.validate_account_active(target_account)

    def validate_account_closure(self, account: Account | BankAccountModel) -> None:
        """Ensure an account is not already closed and has a zero balance before closing."""
        status = _extract_account_status(account)
        if status == AccountStatusCode.CLOSED:
            raise AccountStatusError(
                f"Account {account.account_number} is already CLOSED.",
                details={"account_number": account.account_number},
            )
        balance = quantize_money(account.balance)
        if balance != Decimal("0.00"):
            raise AccountStatusError(
                f"Cannot close account {account.account_number} with non-zero balance {balance}.",
                details={
                    "account_number": account.account_number,
                    "balance": str(balance),
                },
            )

    def validate_status_transition(
        self,
        account: Account | BankAccountModel,
        target_status: AccountStatusCode,
    ) -> None:
        """Validate lifecycle status transitions for activation and suspension."""
        current = _extract_account_status(account)
        if current == AccountStatusCode.CLOSED:
            raise AccountStatusError(
                f"Closed account {account.account_number} cannot transition to {target_status.value}.",
                details={"account_number": account.account_number, "status": current.value},
            )
        if current == target_status:
            raise AccountStatusError(
                f"Account {account.account_number} is already {target_status.value}.",
                details={"account_number": account.account_number, "status": current.value},
            )

    def validate_reversal(self, transaction: Transaction | TransactionModel) -> None:
        """Ensure a transaction is COMPLETED and of a reversible monetary type."""
        status, txn_type = _extract_transaction_meta(transaction)
        if status == TransactionStatus.REVERSED:
            raise TransactionReversalError(
                f"Transaction {transaction.transaction_uid} has already been reversed.",
                details={"transaction_uid": transaction.transaction_uid},
            )
        if status != TransactionStatus.COMPLETED:
            raise TransactionReversalError(
                f"Only COMPLETED transactions can be reversed (status={status.value}).",
                details={
                    "transaction_uid": transaction.transaction_uid,
                    "status": status.value,
                },
            )
        if txn_type not in _REVERSIBLE_TRANSACTION_TYPES:
            raise TransactionReversalError(
                f"Transaction type {txn_type.value} cannot be reversed.",
                details={
                    "transaction_uid": transaction.transaction_uid,
                    "transaction_type": txn_type.value,
                },
            )

    def validate_refund(
        self,
        original_transaction: Transaction | TransactionModel,
        refund_amount: Any,
        already_refunded: Any = Decimal("0.00"),
    ) -> Decimal:
        """Validate eligibility and remaining refundable balance for a refund."""
        status, txn_type = _extract_transaction_meta(original_transaction)
        if status != TransactionStatus.COMPLETED:
            raise RefundError(
                f"Cannot refund transaction {original_transaction.transaction_uid} with status {status.value}.",
                details={
                    "transaction_uid": original_transaction.transaction_uid,
                    "status": status.value,
                },
            )
        if txn_type not in _REFUNDABLE_TRANSACTION_TYPES:
            raise RefundError(
                f"Transaction type {txn_type.value} is not eligible for refund.",
                details={
                    "transaction_uid": original_transaction.transaction_uid,
                    "transaction_type": txn_type.value,
                },
            )

        refund_dec = self.validate_positive_amount(
            refund_amount, field_name="refund_amount"
        )
        already_dec = self.validate_non_negative_amount(
            already_refunded, field_name="already_refunded"
        )
        orig_amount = quantize_money(original_transaction.amount)
        if quantize_money(already_dec + refund_dec) > orig_amount:
            raise RefundError(
                f"Refund amount {refund_dec} plus already refunded {already_dec} exceeds original amount {orig_amount}.",
                details={
                    "transaction_uid": original_transaction.transaction_uid,
                    "original_amount": str(orig_amount),
                    "already_refunded": str(already_dec),
                    "requested_refund": str(refund_dec),
                },
            )
        return refund_dec
