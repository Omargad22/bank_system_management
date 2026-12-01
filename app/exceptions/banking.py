"""Domain and infrastructure exception hierarchy for the banking engine."""

from typing import Any


class BankingError(Exception):
    """Base exception for all banking engine errors."""

    default_code: str = "BANKING_ERROR"

    def __init__(
        self,
        message: str,
        code: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.message = message
        self.code = code or self.default_code
        self.details = details or {}
        super().__init__(message)


class ValidationError(BankingError):
    """Raised when input data fails validation rules."""

    default_code = "VALIDATION_ERROR"


class AccountNotFoundError(BankingError):
    """Raised when a requested bank account cannot be found."""

    default_code = "ACCOUNT_NOT_FOUND"


class CustomerNotFoundError(BankingError):
    """Raised when a requested customer cannot be found."""

    default_code = "CUSTOMER_NOT_FOUND"


class TransactionNotFoundError(BankingError):
    """Raised when a requested transaction cannot be found."""

    default_code = "TRANSACTION_NOT_FOUND"


class InsufficientFundsError(BankingError):
    """Raised when an account lacks sufficient balance/overdraft for a debit."""

    default_code = "INSUFFICIENT_FUNDS"


class AccountStatusError(BankingError):
    """Raised when an account's status prohibits the requested operation."""

    default_code = "ACCOUNT_STATUS_ERROR"


class DuplicateTransactionError(BankingError):
    """Raised when an idempotency key or unique transaction conflicts."""

    default_code = "DUPLICATE_TRANSACTION"


class LimitExceededError(BankingError):
    """Raised when a transaction exceeds configured daily or transaction limits."""

    default_code = "LIMIT_EXCEEDED"


class MinimumBalanceError(BankingError):
    """Raised when a debit would breach an account's minimum balance requirement."""

    default_code = "MINIMUM_BALANCE_VIOLATION"


class CurrencyConversionError(BankingError):
    """Raised when currency conversion fails due to unsupported currency or invalid input."""

    default_code = "CURRENCY_CONVERSION_ERROR"


class ConcurrencyError(BankingError):
    """Raised when optimistic locking or concurrent modification conflict occurs."""

    default_code = "CONCURRENCY_CONFLICT"


class DatabaseOperationError(BankingError):
    """Raised when an unexpected database persistence or lock error occurs."""

    default_code = "DATABASE_OPERATION_ERROR"


class AuthenticationError(BankingError):
    """Raised when PIN or credential verification fails."""

    default_code = "AUTHENTICATION_ERROR"


class TransactionReversalError(BankingError):
    """Raised when a transaction cannot be reversed."""

    default_code = "TRANSACTION_REVERSAL_ERROR"


class RefundError(BankingError):
    """Raised when a refund request is invalid or exceeds refundable amount."""

    default_code = "REFUND_ERROR"
