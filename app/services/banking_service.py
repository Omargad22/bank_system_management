"""Core BankingService orchestrating all 20 ACID banking operations and auth."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, TypeVar

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.enums import (
    AccountStatusCode,
    AccountType,
    AuditAction,
    TransactionTypeCode,
)
from app.core.money import (
    CurrencyConverter,
    quantize_interest_rate,
    quantize_money,
)
from app.core.security import hash_pin, verify_pin
from app.database.manager import DatabaseManager
from app.exceptions.banking import (
    AccountNotFoundError,
    AccountStatusError,
    AuthenticationError,
    DuplicateTransactionError,
    TransactionNotFoundError,
    TransactionReversalError,
    RefundError,
    ValidationError,
)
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
from app.models.orm import BankAccountModel, TransactionModel
from app.repositories.account_repository import AccountRepository
from app.repositories.audit_repository import AuditRepository
from app.repositories.base import utc_now
from app.repositories.customer_repository import CustomerRepository
from app.repositories.transaction_repository import (
    TransactionRepository,
    _normalize_date_bound,
)
from app.validators.validation_service import ValidationService
from config.settings import Settings, get_settings

_T = TypeVar("_T")
_LEGACY_ARCHIVE_IDEMPOTENCY_PREFIX = "legacy-archive-row-"
_AUTO_ACCOUNT_MAX_RETRIES = 5


class BankingService:
    """ACID-compliant orchestration layer for all banking operations."""

    def __init__(
        self,
        db_manager: DatabaseManager,
        settings: Settings | None = None,
    ) -> None:
        self.db_manager = db_manager
        self.settings = settings or get_settings()
        self.validator = ValidationService(
            supported_currencies=self.settings.exchange_rates.keys()
        )
        self.converter = CurrencyConverter(self.settings.exchange_rates)

    # ------------------------------------------------------------------
    # Input normalization & shared internal helpers
    # ------------------------------------------------------------------

    def _normalize_account_number(self, account_number: str) -> str:
        if not isinstance(account_number, str) or not account_number.strip():
            raise ValidationError("Account number must be a non-empty string.")
        cleaned = account_number.strip()
        if len(cleaned) > 32:
            raise ValidationError("Account number cannot exceed 32 characters.")
        return cleaned

    def _normalize_idempotency_key(self, idempotency_key: str | None) -> str | None:
        if idempotency_key is None:
            return None
        if not isinstance(idempotency_key, str):
            raise ValidationError("idempotency_key must be a string.")
        cleaned = idempotency_key.strip()
        if len(cleaned) > 128:
            raise ValidationError("idempotency_key cannot exceed 128 characters.")
        return cleaned or None

    def _normalize_uid(self, transaction_uid: str) -> str:
        if not isinstance(transaction_uid, str) or not transaction_uid.strip():
            raise ValidationError("transaction_uid must be a non-empty string.")
        cleaned = transaction_uid.strip()
        if len(cleaned) > 36:
            raise ValidationError("transaction_uid cannot exceed 36 characters.")
        return cleaned

    def _normalize_actor(self, actor: str) -> str:
        if not isinstance(actor, str) or not actor.strip():
            raise ValidationError("actor must be a non-empty string.")
        cleaned = actor.strip()
        if len(cleaned) > 128:
            raise ValidationError("actor cannot exceed 128 characters.")
        return cleaned

    def _normalize_text_or_default(
        self,
        value: str,
        field_name: str,
        default: str,
        max_length: int = 500,
    ) -> str:
        if not isinstance(value, str):
            raise ValidationError(f"{field_name} must be a string.")
        cleaned = value.strip()
        if len(cleaned) > max_length:
            raise ValidationError(
                f"{field_name} cannot exceed {max_length} characters."
            )
        return cleaned or default

    def _normalize_non_negative_interest_rate(self, rate: Any) -> Decimal:
        rate_dec = quantize_interest_rate(rate)
        if rate_dec < Decimal("0.0000"):
            raise ValidationError("Interest rate cannot be negative.")
        return rate_dec

    def _validate_days(self, days: int) -> int:
        if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
            raise ValidationError("days must be a positive integer.")
        return days

    def _hash_valid_pin(self, pin: str) -> str:
        validated_pin = self.validator.validate_pin(pin)
        return hash_pin(validated_pin, iterations=self.settings.pbkdf2_iterations)

    def _fail_auth(self, account_number: str, message: str) -> AuthenticationError:
        exc = AuthenticationError(message, details={"account_number": account_number})
        self._record_audit_outside_rollback(
            entity_type="bank_account",
            entity_id=account_number,
            action=AuditAction.AUTH_FAILURE,
            actor="customer",
            exc=exc,
        )
        return exc

    def _normalize_optional_text(
        self, value: str | None, field_name: str, max_length: int
    ) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValidationError(f"{field_name} must be a string.")
        cleaned = value.strip()
        if len(cleaned) > max_length:
            raise ValidationError(
                f"{field_name} cannot exceed {max_length} characters."
            )
        return cleaned

    def _ensure_idempotency(
        self, txn_repo: TransactionRepository, key: str | None
    ) -> None:
        if key is None:
            return
        existing = txn_repo.get_by_idempotency_key(key)
        if existing is not None:
            raise DuplicateTransactionError(
                f"Duplicate transaction for idempotency key {key!r}.",
                details={
                    "idempotency_key": key,
                    "existing_transaction_uid": existing.transaction_uid,
                },
            )

    def _require_account(
        self,
        acc_repo: AccountRepository,
        account_number: str,
        *,
        for_update: bool = False,
    ) -> BankAccountModel:
        account = (
            acc_repo.get_for_update(account_number)
            if for_update
            else acc_repo.get_by_account_number(account_number)
        )
        if account is None:
            raise AccountNotFoundError(
                f"Account {account_number!r} was not found.",
                details={"account_number": account_number},
            )
        return account

    def _require_transaction(
        self,
        txn_repo: TransactionRepository,
        transaction_uid: str,
        *,
        populate_existing: bool = False,
    ) -> TransactionModel:
        txn = txn_repo.get_by_uid(
            transaction_uid, populate_existing=populate_existing
        )
        if txn is None:
            raise TransactionNotFoundError(
                f"Transaction {transaction_uid!r} was not found.",
                details={"transaction_uid": transaction_uid},
            )
        return txn

    def _check_idempotency_integrity_error(
        self, exc: IntegrityError, idempotency_key: str
    ) -> DuplicateTransactionError | None:
        existing_uid: str | None = None
        try:
            with self.db_manager.session() as check_session:
                existing = TransactionRepository(check_session).get_by_idempotency_key(
                    idempotency_key
                )
                if existing is not None:
                    existing_uid = existing.transaction_uid
        except Exception:
            existing_uid = None

        if existing_uid is not None or "idempotency_key" in str(exc).lower():
            details: dict[str, Any] = {"idempotency_key": idempotency_key}
            if existing_uid is not None:
                details["existing_transaction_uid"] = existing_uid
            return DuplicateTransactionError(
                f"Duplicate transaction for idempotency key {idempotency_key!r}.",
                details=details,
            )
        return None

    def _record_audit_outside_rollback(
        self,
        *,
        entity_type: str,
        entity_id: str,
        action: AuditAction,
        actor: str,
        exc: Exception,
        details: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "error_type": type(exc).__name__,
            "error_code": getattr(exc, "code", None),
            "message": str(exc),
        }
        if details:
            payload.update(details)
        try:
            with self.db_manager.transaction() as audit_session:
                AuditRepository(audit_session).log(
                    entity_type=entity_type,
                    entity_id=entity_id,
                    action=action,
                    actor=actor,
                    status="FAILED",
                    details=payload,
                )
        except Exception:
            # Never mask the original banking/DB error if audit persistence also fails.
            pass

    @staticmethod
    def _is_account_number_collision(exc: IntegrityError) -> bool:
        err_msg = str(exc).lower()
        if "idempotency_key" in err_msg:
            return False
        return (
            "uq_bank_accounts_account_number" in err_msg
            or "bank_accounts.account_number" in err_msg
            or (
                "account_number" in err_msg
                and ("unique" in err_msg or "duplicate" in err_msg)
            )
        )

    @staticmethod
    def _is_legacy_archive_transaction(txn: TransactionModel) -> bool:
        return bool(
            txn.idempotency_key
            and txn.idempotency_key.startswith(_LEGACY_ARCHIVE_IDEMPOTENCY_PREFIX)
        )

    def _run_audited_transaction(
        self,
        *,
        entity_id: str,
        action: AuditAction,
        actor: str,
        fn: Callable[[Session], _T],
        entity_type: str = "bank_account",
        failure_details: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        max_attempts: int = 1,
        retry_on_integrity: Callable[[IntegrityError], bool] | None = None,
    ) -> _T:
        attempts = max(1, max_attempts)
        for attempt in range(1, attempts + 1):
            try:
                with self.db_manager.transaction() as session:
                    return fn(session)
            except IntegrityError as exc:
                translated: Exception = exc
                if idempotency_key is not None:
                    dup_err = self._check_idempotency_integrity_error(
                        exc, idempotency_key
                    )
                    if dup_err is not None:
                        translated = dup_err
                if (
                    translated is exc
                    and attempt < attempts
                    and retry_on_integrity is not None
                    and retry_on_integrity(exc)
                ):
                    continue
                self._record_audit_outside_rollback(
                    entity_type=entity_type,
                    entity_id=entity_id,
                    action=action,
                    actor=actor,
                    exc=translated,
                    details=failure_details,
                )
                if translated is not exc:
                    raise translated from exc
                raise
            except Exception as exc:
                self._record_audit_outside_rollback(
                    entity_type=entity_type,
                    entity_id=entity_id,
                    action=action,
                    actor=actor,
                    exc=exc,
                    details=failure_details,
                )
                raise
        raise RuntimeError("Unreachable transaction retry termination.")

    def _run_read_or_event(
        self,
        *,
        record_event: bool,
        entity_id: str,
        action: AuditAction,
        actor: str,
        fn: Callable[[Session], _T],
        idempotency_key: str | None = None,
    ) -> _T:
        if record_event:
            return self._run_audited_transaction(
                entity_id=entity_id,
                action=action,
                actor=actor,
                fn=fn,
                idempotency_key=idempotency_key,
            )
        with self.db_manager.session() as session:
            return fn(session)

    def _validate_debit_eligibility(
        self,
        session: Session,
        account_model: BankAccountModel,
        amount: Decimal,
        *,
        check_min_balance: bool = True,
        check_daily_limit: bool = True,
        total_debit_for_funds: Decimal | None = None,
    ) -> None:
        self.validator.validate_account_active(account_model)
        funds_amount = (
            total_debit_for_funds if total_debit_for_funds is not None else amount
        )
        self.validator.validate_sufficient_funds(account_model, funds_amount)
        if check_min_balance:
            self.validator.validate_minimum_balance(account_model, funds_amount)
        if check_daily_limit:
            daily_used = TransactionRepository(session).get_daily_debit_total(
                account_model.id
            )
            self.validator.validate_daily_limit(account_model, amount, daily_used)

    def _post_balance_mutation(
        self,
        session: Session,
        account_model: BankAccountModel,
        *,
        delta: Decimal,
        transaction_type: TransactionTypeCode,
        description: str,
        actor: str,
        audit_action: AuditAction = AuditAction.TRANSACTION,
        idempotency_key: str | None = None,
        related_transaction_id: int | None = None,
        counterparty_account_id: int | None = None,
        external_account_ref: str | None = None,
        audit_details: dict[str, Any] | None = None,
    ) -> Transaction:
        balance_before = quantize_money(account_model.balance)
        balance_after = quantize_money(balance_before + delta)
        if delta != Decimal("0.00"):
            AccountRepository(session).update_balance_optimistic(
                account_model, balance_after
            )

        txn_model = TransactionRepository(session).create(
            account_id=account_model.id,
            transaction_type=transaction_type,
            amount=abs(delta),
            currency=account_model.currency,
            balance_before=balance_before,
            balance_after=balance_after,
            idempotency_key=idempotency_key,
            related_transaction_id=related_transaction_id,
            counterparty_account_id=counterparty_account_id,
            external_account_ref=external_account_ref,
            description=description,
        )
        details: dict[str, Any] = {
            "transaction_uid": txn_model.transaction_uid,
            "transaction_type": transaction_type.value,
            "amount": str(abs(delta)),
            "currency": account_model.currency,
            "balance_before": str(balance_before),
            "balance_after": str(balance_after),
        }
        if audit_details:
            details.update(audit_details)

        AuditRepository(session).log(
            entity_type="bank_account",
            entity_id=account_model.account_number,
            action=audit_action,
            actor=actor,
            status="SUCCESS",
            details=details,
        )
        return Transaction.from_orm(txn_model)

    def _record_non_monetary_event(
        self,
        session: Session,
        account_model: BankAccountModel,
        *,
        transaction_type: TransactionTypeCode,
        description: str,
        actor: str,
        audit_action: AuditAction,
        amount: Decimal = Decimal("0.00"),
        currency: str | None = None,
        converted_amount: Decimal | None = None,
        target_currency: str | None = None,
        exchange_rate: Decimal | None = None,
        idempotency_key: str | None = None,
        audit_status: str = "SUCCESS",
        audit_details: dict[str, Any] | None = None,
    ) -> Transaction:
        balance = quantize_money(account_model.balance)
        txn_model = TransactionRepository(session).create(
            account_id=account_model.id,
            transaction_type=transaction_type,
            amount=amount,
            currency=currency or account_model.currency,
            converted_amount=converted_amount,
            target_currency=target_currency,
            exchange_rate=exchange_rate,
            balance_before=balance,
            balance_after=balance,
            idempotency_key=idempotency_key,
            description=description,
        )
        details: dict[str, Any] = {
            "transaction_uid": txn_model.transaction_uid,
            "transaction_type": transaction_type.value,
        }
        if audit_details:
            details.update(audit_details)

        AuditRepository(session).log(
            entity_type="bank_account",
            entity_id=account_model.account_number,
            action=audit_action,
            actor=actor,
            status=audit_status,
            details=details,
        )
        return Transaction.from_orm(txn_model)

    def _update_pair_balances_ordered(
        self,
        acc_repo: AccountRepository,
        updates: list[tuple[BankAccountModel, Decimal]],
    ) -> None:
        for account_model, new_balance in sorted(
            updates, key=lambda pair: pair[0].account_number
        ):
            acc_repo.update_balance_optimistic(account_model, new_balance)

    def _compute_interest_amount(
        self, account_model: BankAccountModel, days: int
    ) -> tuple[Decimal, Decimal, Decimal]:
        principal = quantize_money(account_model.balance)
        annual_rate = quantize_interest_rate(account_model.interest_rate)
        if principal <= Decimal("0.00") or annual_rate <= Decimal("0.0000"):
            return principal, annual_rate, Decimal("0.00")
        interest = quantize_money(
            principal * annual_rate * Decimal(days) / Decimal(365)
        )
        return principal, annual_rate, interest

    # ------------------------------------------------------------------
    # 1-4 & 20 + Auth: Account Lifecycle, Profile Updates & Authentication
    # ------------------------------------------------------------------

    def create_account(
        self,
        full_name: str,
        account_type: AccountType | str,
        initial_deposit: Decimal | int | str | float = Decimal("0.00"),
        currency: str | None = None,
        pin: str | None = None,
        email: str | None = None,
        phone: str | None = None,
        minimum_balance: Decimal | int | str | float | None = None,
        daily_limit: Decimal | int | str | float | None = None,
        overdraft_limit: Decimal | int | str | float | None = None,
        interest_rate: Decimal | int | str | float | None = None,
        activate_immediately: bool = True,
        account_number: str | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[Customer, Account]:
        """Create a new customer profile and bank account with optional initial deposit."""
        cleaned_name = self.validator.validate_customer_name(full_name)
        acct_type = self.validator.validate_account_type(account_type)
        deposit_dec = self.validator.validate_non_negative_amount(
            initial_deposit, field_name="initial_deposit"
        )
        curr = self.validator.validate_currency(
            currency if currency is not None else self.settings.default_currency
        )
        pin_hash = self._hash_valid_pin(pin) if pin is not None else None
        cleaned_email = self._normalize_optional_text(email, "email", 255)
        cleaned_phone = self._normalize_optional_text(phone, "phone", 32)
        min_bal = self.validator.validate_non_negative_amount(
            minimum_balance
            if minimum_balance is not None
            else self.settings.default_min_balance,
            field_name="minimum_balance",
        )
        d_limit = self.validator.validate_non_negative_amount(
            daily_limit
            if daily_limit is not None
            else self.settings.default_daily_limit,
            field_name="daily_limit",
        )
        od_limit = self.validator.validate_non_negative_amount(
            overdraft_limit if overdraft_limit is not None else Decimal("0.00"),
            field_name="overdraft_limit",
        )
        if interest_rate is None:
            resolved_rate = (
                self.settings.savings_annual_interest_rate
                if acct_type == AccountType.SAVINGS
                else self.settings.current_annual_interest_rate
            )
        else:
            resolved_rate = self._normalize_non_negative_interest_rate(interest_rate)

        explicit_num = (
            self._normalize_account_number(account_number)
            if account_number is not None
            else None
        )
        idem_key = self._normalize_idempotency_key(idempotency_key)
        initial_status = (
            AccountStatusCode.ACTIVE
            if activate_immediately
            else AccountStatusCode.PENDING
        )

        def _op(session: Session) -> tuple[Customer, Account]:
            cust_repo = CustomerRepository(session)
            acc_repo = AccountRepository(session)
            txn_repo = TransactionRepository(session)

            self._ensure_idempotency(txn_repo, idem_key)

            if explicit_num is not None:
                if acc_repo.get_by_account_number(explicit_num) is not None:
                    raise ValidationError(
                        f"Account number {explicit_num!r} already exists.",
                        details={"account_number": explicit_num},
                    )
                assigned_num = explicit_num
            else:
                assigned_num = acc_repo.generate_next_account_number()

            customer_model = cust_repo.create(
                full_name=cleaned_name,
                email=cleaned_email,
                phone=cleaned_phone,
            )
            account_model = acc_repo.create(
                account_number=assigned_num,
                customer_id=customer_model.id,
                account_type=acct_type,
                currency=curr,
                balance=deposit_dec,
                minimum_balance=min_bal,
                daily_limit=d_limit,
                overdraft_limit=od_limit,
                interest_rate=resolved_rate,
                status_code=initial_status,
                pin_hash=pin_hash,
            )

            txn_repo.create(
                account_id=account_model.id,
                transaction_type=TransactionTypeCode.ACCOUNT_CREATION,
                amount=Decimal("0.00"),
                currency=curr,
                balance_before=Decimal("0.00"),
                balance_after=Decimal("0.00"),
                idempotency_key=idem_key,
                description=f"Account {assigned_num} created ({acct_type.value}, {initial_status.value})",
            )
            if deposit_dec > Decimal("0.00"):
                txn_repo.create(
                    account_id=account_model.id,
                    transaction_type=TransactionTypeCode.CASH_DEPOSIT,
                    amount=deposit_dec,
                    currency=curr,
                    balance_before=Decimal("0.00"),
                    balance_after=deposit_dec,
                    description="Initial deposit",
                )

            AuditRepository(session).log(
                entity_type="bank_account",
                entity_id=assigned_num,
                action=AuditAction.CREATE,
                actor="system",
                status="SUCCESS",
                details={
                    "customer_code": customer_model.customer_code,
                    "account_type": acct_type.value,
                    "currency": curr,
                    "initial_deposit": str(deposit_dec),
                    "status": initial_status.value,
                },
            )
            return Customer.from_orm(customer_model), Account.from_orm(account_model)

        return self._run_audited_transaction(
            entity_id=explicit_num or "NEW_ACCOUNT",
            action=AuditAction.CREATE,
            actor="system",
            fn=_op,
            idempotency_key=idem_key,
            max_attempts=_AUTO_ACCOUNT_MAX_RETRIES if explicit_num is None else 1,
            retry_on_integrity=(
                self._is_account_number_collision if explicit_num is None else None
            ),
        )

    def _transition_account_status(
        self,
        *,
        account_number: str,
        target_status: AccountStatusCode,
        transaction_type: TransactionTypeCode,
        default_description: str,
        reason: str = "",
        actor: str = "system",
        idempotency_key: str | None = None,
    ) -> Account:
        acct_num = self._normalize_account_number(account_number)
        idem_key = self._normalize_idempotency_key(idempotency_key)
        clean_actor = self._normalize_actor(actor)
        clean_desc = self._normalize_text_or_default(
            reason, "reason", default_description
        )
        raw_reason = "" if not reason.strip() else clean_desc

        def _op(session: Session) -> Account:
            acc_repo = AccountRepository(session)
            txn_repo = TransactionRepository(session)
            self._ensure_idempotency(txn_repo, idem_key)
            account_model = self._require_account(acc_repo, acct_num, for_update=True)
            prev_status = account_model.status_ref.code

            if target_status == AccountStatusCode.CLOSED:
                self.validator.validate_account_closure(account_model)
            else:
                self.validator.validate_status_transition(account_model, target_status)

            updated = acc_repo.update_status(account_model, target_status)
            self._record_non_monetary_event(
                session,
                updated,
                transaction_type=transaction_type,
                description=clean_desc,
                actor=clean_actor,
                audit_action=AuditAction.STATUS_CHANGE,
                idempotency_key=idem_key,
                audit_details={
                    "from_status": prev_status,
                    "to_status": target_status.value,
                    "reason": raw_reason,
                },
            )
            return Account.from_orm(updated)

        return self._run_audited_transaction(
            entity_id=acct_num,
            action=AuditAction.STATUS_CHANGE,
            actor=clean_actor,
            fn=_op,
            idempotency_key=idem_key,
        )

    def close_account(
        self,
        account_number: str,
        reason: str = "",
        actor: str = "system",
        idempotency_key: str | None = None,
    ) -> Account:
        """Close an account after verifying its balance is zero."""
        return self._transition_account_status(
            account_number=account_number,
            target_status=AccountStatusCode.CLOSED,
            transaction_type=TransactionTypeCode.ACCOUNT_CLOSURE,
            default_description="Account closed",
            reason=reason,
            actor=actor,
            idempotency_key=idempotency_key,
        )

    def activate_account(
        self,
        account_number: str,
        actor: str = "system",
        idempotency_key: str | None = None,
    ) -> Account:
        """Activate a PENDING or SUSPENDED account."""
        return self._transition_account_status(
            account_number=account_number,
            target_status=AccountStatusCode.ACTIVE,
            transaction_type=TransactionTypeCode.ACCOUNT_ACTIVATION,
            default_description="Account activated",
            actor=actor,
            idempotency_key=idempotency_key,
        )

    def suspend_account(
        self,
        account_number: str,
        reason: str = "",
        actor: str = "system",
        idempotency_key: str | None = None,
    ) -> Account:
        """Suspend an ACTIVE or PENDING account."""
        return self._transition_account_status(
            account_number=account_number,
            target_status=AccountStatusCode.SUSPENDED,
            transaction_type=TransactionTypeCode.ACCOUNT_SUSPENSION,
            default_description="Account suspended",
            reason=reason,
            actor=actor,
            idempotency_key=idempotency_key,
        )

    def update_account_info(
        self,
        account_number: str,
        full_name: str | None = None,
        email: str | None = None,
        phone: str | None = None,
        pin: str | None = None,
        daily_limit: Decimal | int | str | float | None = None,
        minimum_balance: Decimal | int | str | float | None = None,
        interest_rate: Decimal | int | str | float | None = None,
        account_type: AccountType | str | None = None,
        actor: str = "customer",
        idempotency_key: str | None = None,
    ) -> tuple[Customer, Account]:
        """Update customer profile and/or mutable account settings."""
        acct_num = self._normalize_account_number(account_number)
        idem_key = self._normalize_idempotency_key(idempotency_key)
        clean_actor = self._normalize_actor(actor)

        cleaned_name = (
            self.validator.validate_customer_name(full_name)
            if full_name is not None
            else None
        )
        cleaned_email = self._normalize_optional_text(email, "email", 255)
        cleaned_phone = self._normalize_optional_text(phone, "phone", 32)
        pin_hash = self._hash_valid_pin(pin) if pin is not None else None
        d_limit = (
            self.validator.validate_non_negative_amount(
                daily_limit, field_name="daily_limit"
            )
            if daily_limit is not None
            else None
        )
        min_bal = (
            self.validator.validate_non_negative_amount(
                minimum_balance, field_name="minimum_balance"
            )
            if minimum_balance is not None
            else None
        )
        int_rate = (
            self._normalize_non_negative_interest_rate(interest_rate)
            if interest_rate is not None
            else None
        )
        acct_type = (
            self.validator.validate_account_type(account_type)
            if account_type is not None
            else None
        )

        updated_fields: list[str] = []
        if cleaned_name is not None:
            updated_fields.append("full_name")
        if cleaned_email is not None:
            updated_fields.append("email")
        if cleaned_phone is not None:
            updated_fields.append("phone")
        if pin_hash is not None:
            updated_fields.append("pin")
        if d_limit is not None:
            updated_fields.append("daily_limit")
        if min_bal is not None:
            updated_fields.append("minimum_balance")
        if int_rate is not None:
            updated_fields.append("interest_rate")
        if acct_type is not None:
            updated_fields.append("account_type")

        if not updated_fields:
            raise ValidationError(
                "At least one field must be provided to update account info."
            )

        def _op(session: Session) -> tuple[Customer, Account]:
            acc_repo = AccountRepository(session)
            cust_repo = CustomerRepository(session)
            txn_repo = TransactionRepository(session)
            self._ensure_idempotency(txn_repo, idem_key)

            account_model = self._require_account(acc_repo, acct_num, for_update=True)
            if account_model.status_ref.code == AccountStatusCode.CLOSED.value:
                raise AccountStatusError(
                    f"Closed account {acct_num} cannot be updated.",
                    details={"account_number": acct_num, "status": "CLOSED"},
                )

            customer_model = account_model.customer
            if any(v is not None for v in (cleaned_name, cleaned_email, cleaned_phone)):
                customer_model = cust_repo.update_fields(
                    customer_model,
                    full_name=cleaned_name,
                    email=cleaned_email,
                    phone=cleaned_phone,
                )

            account_updates: dict[str, Any] = {}
            if pin_hash is not None:
                account_updates["pin_hash"] = pin_hash
            if d_limit is not None:
                account_updates["daily_limit"] = d_limit
            if min_bal is not None:
                account_updates["minimum_balance"] = min_bal
            if int_rate is not None:
                account_updates["interest_rate"] = int_rate
            if acct_type is not None:
                account_updates["account_type"] = acct_type
            if account_updates:
                account_model = acc_repo.update_fields(account_model, **account_updates)

            self._record_non_monetary_event(
                session,
                account_model,
                transaction_type=TransactionTypeCode.ACCOUNT_UPDATE,
                description=f"Account updated ({', '.join(updated_fields)})",
                actor=clean_actor,
                audit_action=AuditAction.UPDATE,
                idempotency_key=idem_key,
                audit_details={"updated_fields": updated_fields},
            )
            return Customer.from_orm(customer_model), Account.from_orm(account_model)

        return self._run_audited_transaction(
            entity_id=acct_num,
            action=AuditAction.UPDATE,
            actor=clean_actor,
            fn=_op,
            idempotency_key=idem_key,
        )

    def authenticate_account(self, account_number: str, pin: str) -> Account:
        """Verify an account's configured PIN and record auth success/failure audit logs."""
        acct_num = self._normalize_account_number(account_number)

        with self.db_manager.session() as session:
            account_model = self._require_account(AccountRepository(session), acct_num)
            pin_hash = account_model.pin_hash
            account_dto = Account.from_orm(account_model)

        if not pin_hash:
            raise self._fail_auth(
                acct_num, f"No PIN is configured for account {acct_num}."
            )

        if not isinstance(pin, str) or not pin or not verify_pin(pin, pin_hash):
            raise self._fail_auth(acct_num, "Invalid account number or PIN.")

        with self.db_manager.transaction() as session:
            AuditRepository(session).log(
                entity_type="bank_account",
                entity_id=acct_num,
                action=AuditAction.AUTH_SUCCESS,
                actor="customer",
                status="SUCCESS",
                details={"account_number": acct_num},
            )
        return account_dto

    # ------------------------------------------------------------------
    # 5-8: Cash Deposit, Cash Withdrawal, Internal & Interbank Transfers
    # ------------------------------------------------------------------

    def deposit(
        self,
        account_number: str,
        amount: Decimal | int | str | float,
        description: str = "Cash deposit",
        actor: str = "customer",
        idempotency_key: str | None = None,
    ) -> Transaction:
        """Credit a positive cash deposit onto an active account."""
        acct_num = self._normalize_account_number(account_number)
        amount_dec = self.validator.validate_positive_amount(amount)
        idem_key = self._normalize_idempotency_key(idempotency_key)
        clean_desc = self._normalize_text_or_default(
            description, "description", "Cash deposit"
        )
        clean_actor = self._normalize_actor(actor)

        def _op(session: Session) -> Transaction:
            acc_repo = AccountRepository(session)
            txn_repo = TransactionRepository(session)
            self._ensure_idempotency(txn_repo, idem_key)

            account_model = self._require_account(acc_repo, acct_num, for_update=True)
            self.validator.validate_account_active(account_model)
            return self._post_balance_mutation(
                session,
                account_model,
                delta=amount_dec,
                transaction_type=TransactionTypeCode.CASH_DEPOSIT,
                description=clean_desc,
                actor=clean_actor,
                idempotency_key=idem_key,
            )

        return self._run_audited_transaction(
            entity_id=acct_num,
            action=AuditAction.TRANSACTION,
            actor=clean_actor,
            fn=_op,
            idempotency_key=idem_key,
        )

    def withdraw(
        self,
        account_number: str,
        amount: Decimal | int | str | float,
        description: str = "Cash withdrawal",
        actor: str = "customer",
        idempotency_key: str | None = None,
    ) -> Transaction:
        """Debit a withdrawal after verifying active status, funds, minimum balance, and daily limit."""
        acct_num = self._normalize_account_number(account_number)
        amount_dec = self.validator.validate_positive_amount(amount)
        idem_key = self._normalize_idempotency_key(idempotency_key)
        clean_desc = self._normalize_text_or_default(
            description, "description", "Cash withdrawal"
        )
        clean_actor = self._normalize_actor(actor)

        def _op(session: Session) -> Transaction:
            acc_repo = AccountRepository(session)
            txn_repo = TransactionRepository(session)
            self._ensure_idempotency(txn_repo, idem_key)

            account_model = self._require_account(acc_repo, acct_num, for_update=True)
            self._validate_debit_eligibility(session, account_model, amount_dec)
            return self._post_balance_mutation(
                session,
                account_model,
                delta=-amount_dec,
                transaction_type=TransactionTypeCode.CASH_WITHDRAWAL,
                description=clean_desc,
                actor=clean_actor,
                idempotency_key=idem_key,
            )

        return self._run_audited_transaction(
            entity_id=acct_num,
            action=AuditAction.TRANSACTION,
            actor=clean_actor,
            fn=_op,
            idempotency_key=idem_key,
        )

    def transfer(
        self,
        source_account_number: str,
        target_account_number: str,
        amount: Decimal | int | str | float,
        description: str = "Internal transfer",
        actor: str = "customer",
        idempotency_key: str | None = None,
    ) -> tuple[Transaction, Transaction]:
        """Atomically transfer funds between two internal accounts with optional FX conversion."""
        src_num = self._normalize_account_number(source_account_number)
        tgt_num = self._normalize_account_number(target_account_number)
        if src_num == tgt_num:
            raise ValidationError(
                "Source and destination accounts cannot be the same.",
                details={"account_number": src_num},
            )
        amount_dec = self.validator.validate_positive_amount(amount)
        idem_key = self._normalize_idempotency_key(idempotency_key)
        clean_desc = self._normalize_text_or_default(
            description, "description", "Internal transfer"
        )
        clean_actor = self._normalize_actor(actor)

        def _op(session: Session) -> tuple[Transaction, Transaction]:
            acc_repo = AccountRepository(session)
            txn_repo = TransactionRepository(session)
            self._ensure_idempotency(txn_repo, idem_key)

            locked_accounts = acc_repo.get_many_for_update_ordered([src_num, tgt_num])
            by_number = {acc.account_number: acc for acc in locked_accounts}
            if src_num not in by_number:
                raise AccountNotFoundError(
                    f"Source account {src_num!r} was not found.",
                    details={"account_number": src_num},
                )
            if tgt_num not in by_number:
                raise AccountNotFoundError(
                    f"Target account {tgt_num!r} was not found.",
                    details={"account_number": tgt_num},
                )

            source_acc = by_number[src_num]
            target_acc = by_number[tgt_num]
            self.validator.validate_transfer_accounts(source_acc, target_acc)
            self._validate_debit_eligibility(session, source_acc, amount_dec)

            is_fx = source_acc.currency != target_acc.currency
            if is_fx:
                credit_amount, exchange_rate = self.converter.convert(
                    amount_dec, source_acc.currency, target_acc.currency
                )
                converted_amount: Decimal | None = credit_amount
                target_currency: str | None = target_acc.currency
            else:
                credit_amount = amount_dec
                exchange_rate = None
                converted_amount = None
                target_currency = None

            src_before = quantize_money(source_acc.balance)
            src_after = quantize_money(src_before - amount_dec)
            tgt_before = quantize_money(target_acc.balance)
            tgt_after = quantize_money(tgt_before + credit_amount)

            self._update_pair_balances_ordered(
                acc_repo, [(source_acc, src_after), (target_acc, tgt_after)]
            )

            out_txn = txn_repo.create(
                account_id=source_acc.id,
                counterparty_account_id=target_acc.id,
                transaction_type=TransactionTypeCode.INTERNAL_TRANSFER_OUT,
                amount=amount_dec,
                currency=source_acc.currency,
                converted_amount=converted_amount,
                target_currency=target_currency,
                exchange_rate=exchange_rate,
                balance_before=src_before,
                balance_after=src_after,
                idempotency_key=idem_key,
                description=clean_desc,
            )
            in_txn = txn_repo.create(
                account_id=target_acc.id,
                counterparty_account_id=source_acc.id,
                transaction_type=TransactionTypeCode.INTERNAL_TRANSFER_IN,
                amount=credit_amount,
                currency=target_acc.currency,
                converted_amount=amount_dec if is_fx else None,
                target_currency=source_acc.currency if is_fx else None,
                exchange_rate=exchange_rate,
                balance_before=tgt_before,
                balance_after=tgt_after,
                related_transaction_id=out_txn.id,
                description=clean_desc,
            )
            out_txn.related_transaction_id = in_txn.id
            session.flush()

            AuditRepository(session).log(
                entity_type="bank_account",
                entity_id=src_num,
                action=AuditAction.TRANSACTION,
                actor=clean_actor,
                status="SUCCESS",
                details={
                    "target_account": tgt_num,
                    "debit_amount": str(amount_dec),
                    "source_currency": source_acc.currency,
                    "credit_amount": str(credit_amount),
                    "target_currency": target_acc.currency,
                    "exchange_rate": str(exchange_rate) if exchange_rate is not None else None,
                    "out_transaction_uid": out_txn.transaction_uid,
                    "in_transaction_uid": in_txn.transaction_uid,
                },
            )
            return Transaction.from_orm(out_txn), Transaction.from_orm(in_txn)

        return self._run_audited_transaction(
            entity_id=src_num,
            action=AuditAction.TRANSACTION,
            actor=clean_actor,
            fn=_op,
            failure_details={"target_account": tgt_num, "amount": str(amount_dec)},
            idempotency_key=idem_key,
        )

    def interbank_transfer(
        self,
        source_account_number: str,
        external_bank_code: str,
        external_account_ref: str,
        amount: Decimal | int | str | float,
        description: str = "Interbank transfer",
        actor: str = "customer",
        idempotency_key: str | None = None,
    ) -> tuple[Transaction, Transaction | None]:
        """Atomically execute an external interbank transfer and optional service fee."""
        src_num = self._normalize_account_number(source_account_number)
        bank_code = self._normalize_optional_text(
            external_bank_code, "external_bank_code", 32
        )
        ext_ref = self._normalize_optional_text(
            external_account_ref, "external_account_ref", 90
        )
        if not bank_code:
            raise ValidationError("external_bank_code must be a non-empty string.")
        if not ext_ref:
            raise ValidationError("external_account_ref must be a non-empty string.")

        amount_dec = self.validator.validate_positive_amount(amount)
        fee_dec = quantize_money(self.settings.interbank_transfer_fee)
        if fee_dec < Decimal("0.00"):
            raise ValidationError("Configured interbank_transfer_fee cannot be negative.")
        total_debit = quantize_money(amount_dec + fee_dec)
        idem_key = self._normalize_idempotency_key(idempotency_key)
        combined_ref = f"{bank_code.upper()}:{ext_ref}"
        clean_desc = self._normalize_text_or_default(
            description, "description", "Interbank transfer"
        )
        clean_actor = self._normalize_actor(actor)

        def _op(session: Session) -> tuple[Transaction, Transaction | None]:
            acc_repo = AccountRepository(session)
            txn_repo = TransactionRepository(session)
            self._ensure_idempotency(txn_repo, idem_key)

            account_model = self._require_account(acc_repo, src_num, for_update=True)
            self._validate_debit_eligibility(
                session,
                account_model,
                amount_dec,
                total_debit_for_funds=total_debit,
            )

            bal0 = quantize_money(account_model.balance)
            bal1 = quantize_money(bal0 - amount_dec)
            bal2 = quantize_money(bal1 - fee_dec) if fee_dec > Decimal("0.00") else bal1

            acc_repo.update_balance_optimistic(account_model, bal2)

            principal_txn = txn_repo.create(
                account_id=account_model.id,
                transaction_type=TransactionTypeCode.INTERBANK_TRANSFER,
                amount=amount_dec,
                currency=account_model.currency,
                external_account_ref=combined_ref,
                balance_before=bal0,
                balance_after=bal1,
                idempotency_key=idem_key,
                description=clean_desc,
            )
            fee_txn: TransactionModel | None = None
            if fee_dec > Decimal("0.00"):
                fee_txn = txn_repo.create(
                    account_id=account_model.id,
                    transaction_type=TransactionTypeCode.SERVICE_FEE,
                    amount=fee_dec,
                    currency=account_model.currency,
                    external_account_ref=combined_ref,
                    balance_before=bal1,
                    balance_after=bal2,
                    related_transaction_id=principal_txn.id,
                    description=f"Interbank transfer fee ({bank_code.upper()})",
                )

            AuditRepository(session).log(
                entity_type="bank_account",
                entity_id=src_num,
                action=AuditAction.TRANSACTION,
                actor=clean_actor,
                status="SUCCESS",
                details={
                    "external_account_ref": combined_ref,
                    "amount": str(amount_dec),
                    "fee": str(fee_dec),
                    "principal_transaction_uid": principal_txn.transaction_uid,
                    "fee_transaction_uid": fee_txn.transaction_uid if fee_txn else None,
                },
            )
            return (
                Transaction.from_orm(principal_txn),
                Transaction.from_orm(fee_txn) if fee_txn is not None else None,
            )

        return self._run_audited_transaction(
            entity_id=src_num,
            action=AuditAction.TRANSACTION,
            actor=clean_actor,
            fn=_op,
            failure_details={"external_account_ref": combined_ref, "amount": str(amount_dec)},
            idempotency_key=idem_key,
        )

    # ------------------------------------------------------------------
    # 9-12: Balance Inquiry, History, Statements & Currency Conversion
    # ------------------------------------------------------------------

    def get_balance(
        self,
        account_number: str,
        record_event: bool = False,
        actor: str = "customer",
    ) -> BalanceInquiryResult:
        """Retrieve current and available account balance, optionally recording an event."""
        acct_num = self._normalize_account_number(account_number)
        clean_actor = self._normalize_actor(actor)

        def _op(session: Session) -> BalanceInquiryResult:
            account_model = self._require_account(
                AccountRepository(session), acct_num, for_update=record_event
            )
            domain_acc = Account.from_orm(account_model)
            if record_event:
                self._record_non_monetary_event(
                    session,
                    account_model,
                    transaction_type=TransactionTypeCode.BALANCE_INQUIRY,
                    description="Balance inquiry",
                    actor=clean_actor,
                    audit_action=AuditAction.TRANSACTION,
                )
            return BalanceInquiryResult(
                account_number=domain_acc.account_number,
                customer_id=domain_acc.customer_id,
                account_type=domain_acc.account_type,
                currency=domain_acc.currency,
                balance=domain_acc.balance,
                available_balance=domain_acc.available_balance,
                minimum_balance=domain_acc.minimum_balance,
                overdraft_limit=domain_acc.overdraft_limit,
                status=domain_acc.status,
                as_of=utc_now(),
            )

        return self._run_read_or_event(
            record_event=record_event,
            entity_id=acct_num,
            action=AuditAction.TRANSACTION,
            actor=clean_actor,
            fn=_op,
        )

    def get_transaction_history(
        self,
        account_number: str,
        limit: int = 50,
        offset: int = 0,
        start_date: datetime | date | None = None,
        end_date: datetime | date | None = None,
        transaction_type: TransactionTypeCode | str | None = None,
        record_event: bool = False,
    ) -> list[Transaction]:
        """Return paginated and optionally filtered transaction history for an account."""
        acct_num = self._normalize_account_number(account_number)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValidationError("limit must be a positive integer.")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValidationError("offset must be a non-negative integer.")

        resolved_type: TransactionTypeCode | None = None
        if transaction_type is not None:
            if isinstance(transaction_type, TransactionTypeCode):
                resolved_type = transaction_type
            elif isinstance(transaction_type, str):
                try:
                    resolved_type = TransactionTypeCode(
                        transaction_type.strip().upper()
                    )
                except ValueError as exc:
                    raise ValidationError(
                        f"Unsupported transaction_type: {transaction_type!r}"
                    ) from exc
            else:
                raise ValidationError(
                    f"Unsupported transaction_type: {transaction_type!r}"
                )

        def _op(session: Session) -> list[Transaction]:
            account_model = self._require_account(
                AccountRepository(session), acct_num, for_update=record_event
            )
            rows = TransactionRepository(session).list_for_account(
                account_model.id,
                limit=limit,
                offset=offset,
                start_date=start_date,
                end_date=end_date,
                transaction_type=resolved_type,
            )
            result = [Transaction.from_orm(row) for row in rows]
            if record_event:
                self._record_non_monetary_event(
                    session,
                    account_model,
                    transaction_type=TransactionTypeCode.TRANSACTION_HISTORY,
                    description="Transaction history inquiry",
                    actor="customer",
                    audit_action=AuditAction.TRANSACTION,
                    audit_details={"returned_count": len(result)},
                )
            return result

        return self._run_read_or_event(
            record_event=record_event,
            entity_id=acct_num,
            action=AuditAction.TRANSACTION,
            actor="customer",
            fn=_op,
        )

    def generate_statement(
        self,
        account_number: str,
        start_date: datetime | date | None = None,
        end_date: datetime | date | None = None,
        limit: int = 100,
        record_event: bool = True,
    ) -> AccountStatement:
        """Generate an account statement with reconciled opening/closing balances and totals."""
        acct_num = self._normalize_account_number(account_number)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValidationError("limit must be a positive integer.")

        start_dt = (
            _normalize_date_bound(start_date, end_of_day=False)
            if start_date is not None
            else None
        )
        end_dt = (
            _normalize_date_bound(end_date, end_of_day=True)
            if end_date is not None
            else None
        )
        if start_dt is not None and end_dt is not None and start_dt > end_dt:
            raise ValidationError("start_date cannot be after end_date.")

        def _op(session: Session) -> AccountStatement:
            account_model = self._require_account(
                AccountRepository(session), acct_num, for_update=record_event
            )
            txn_repo = TransactionRepository(session)

            if start_dt is None and end_dt is None:
                recent_desc = txn_repo.list_for_account(
                    account_model.id, limit=limit, ascending=False
                )
                ordered_models = list(reversed(recent_desc))
            else:
                ordered_models = txn_repo.list_for_account(
                    account_model.id,
                    limit=limit,
                    start_date=start_dt,
                    end_date=end_dt,
                    ascending=True,
                )

            domain_txns = [Transaction.from_orm(m) for m in ordered_models]
            total_credits = Decimal("0.00")
            total_debits = Decimal("0.00")

            if domain_txns:
                opening_balance = domain_txns[0].balance_before
                closing_balance = domain_txns[-1].balance_after
                for txn in domain_txns:
                    delta = quantize_money(txn.balance_after - txn.balance_before)
                    if delta > Decimal("0.00"):
                        total_credits = quantize_money(total_credits + delta)
                    elif delta < Decimal("0.00"):
                        total_debits = quantize_money(total_debits + (-delta))
            elif start_dt is not None:
                prior = txn_repo.list_for_account(
                    account_model.id,
                    limit=1,
                    end_date=start_dt - timedelta(microseconds=1),
                    ascending=False,
                )
                carried = (
                    quantize_money(prior[0].balance_after)
                    if prior
                    else Decimal("0.00")
                )
                opening_balance = carried
                closing_balance = carried
            elif end_dt is not None:
                opening_balance = Decimal("0.00")
                closing_balance = Decimal("0.00")
            else:
                opening_balance = quantize_money(account_model.balance)
                closing_balance = opening_balance

            domain_account = Account.from_orm(account_model)
            domain_customer = Customer.from_orm(account_model.customer)

            if record_event:
                self._record_non_monetary_event(
                    session,
                    account_model,
                    transaction_type=TransactionTypeCode.STATEMENT_GENERATION,
                    description="Account statement generated",
                    actor="customer",
                    audit_action=AuditAction.TRANSACTION,
                    audit_details={
                        "transaction_count": len(domain_txns),
                        "opening_balance": str(opening_balance),
                        "closing_balance": str(closing_balance),
                    },
                )

            return AccountStatement(
                account=domain_account,
                customer=domain_customer,
                start_date=start_dt,
                end_date=end_dt,
                opening_balance=opening_balance,
                closing_balance=closing_balance,
                total_credits=total_credits,
                total_debits=total_debits,
                transaction_count=len(domain_txns),
                transactions=domain_txns,
                generated_at=utc_now(),
            )

        return self._run_read_or_event(
            record_event=record_event,
            entity_id=acct_num,
            action=AuditAction.TRANSACTION,
            actor="customer",
            fn=_op,
        )

    def convert_currency(
        self,
        amount: Decimal | int | str | float,
        from_currency: str,
        to_currency: str,
        account_number: str | None = None,
        record_event: bool = False,
        idempotency_key: str | None = None,
    ) -> CurrencyConversionResult:
        """Convert an amount between supported currencies, optionally recording an account event."""
        amount_dec = self.validator.validate_positive_amount(amount)
        idem_key = self._normalize_idempotency_key(idempotency_key)
        converted, rate = self.converter.convert(amount_dec, from_currency, to_currency)
        src_curr = str(from_currency).strip().upper()
        tgt_curr = str(to_currency).strip().upper()

        if account_number is None:
            if record_event:
                raise ValidationError(
                    "account_number is required when record_event is True."
                )
            if idem_key is not None:
                with self.db_manager.session() as session:
                    self._ensure_idempotency(TransactionRepository(session), idem_key)
            return CurrencyConversionResult(
                original_amount=amount_dec,
                from_currency=src_curr,
                converted_amount=converted,
                to_currency=tgt_curr,
                exchange_rate=rate,
                transaction=None,
            )

        acct_num = self._normalize_account_number(account_number)

        def _op(session: Session) -> CurrencyConversionResult:
            self._ensure_idempotency(TransactionRepository(session), idem_key)
            account_model = self._require_account(
                AccountRepository(session), acct_num, for_update=record_event
            )
            txn: Transaction | None = None
            if record_event:
                txn = self._record_non_monetary_event(
                    session,
                    account_model,
                    transaction_type=TransactionTypeCode.CURRENCY_CONVERSION,
                    description=f"Currency conversion {amount_dec} {src_curr} -> {converted} {tgt_curr}",
                    actor="customer",
                    audit_action=AuditAction.TRANSACTION,
                    amount=amount_dec,
                    currency=src_curr,
                    converted_amount=converted,
                    target_currency=tgt_curr,
                    exchange_rate=rate,
                    idempotency_key=idem_key,
                    audit_details={
                        "from_currency": src_curr,
                        "to_currency": tgt_curr,
                        "exchange_rate": str(rate),
                        "converted_amount": str(converted),
                    },
                )
            return CurrencyConversionResult(
                original_amount=amount_dec,
                from_currency=src_curr,
                converted_amount=converted,
                to_currency=tgt_curr,
                exchange_rate=rate,
                transaction=txn,
            )

        return self._run_read_or_event(
            record_event=record_event,
            entity_id=acct_num,
            action=AuditAction.TRANSACTION,
            actor="customer",
            fn=_op,
            idempotency_key=idem_key,
        )

    # ------------------------------------------------------------------
    # 13-17: Interest, Fees, Refunds & Reversals
    # ------------------------------------------------------------------

    def calculate_interest(
        self,
        account_number: str,
        days: int = 30,
        record_event: bool = False,
    ) -> InterestCalculationResult:
        """Calculate accrued simple interest preview over `days` on a 365-day basis."""
        acct_num = self._normalize_account_number(account_number)
        valid_days = self._validate_days(days)

        def _op(session: Session) -> InterestCalculationResult:
            account_model = self._require_account(
                AccountRepository(session), acct_num, for_update=record_event
            )
            principal, annual_rate, interest = self._compute_interest_amount(
                account_model, valid_days
            )
            projected = quantize_money(principal + interest)
            if record_event:
                self._record_non_monetary_event(
                    session,
                    account_model,
                    transaction_type=TransactionTypeCode.INTEREST_CALCULATION,
                    description=f"Interest calculation for {valid_days} days",
                    actor="system",
                    audit_action=AuditAction.VALIDATION_CHECK,
                    amount=interest,
                    audit_details={
                        "days": valid_days,
                        "annual_rate": str(annual_rate),
                        "interest_amount": str(interest),
                    },
                )
            return InterestCalculationResult(
                account_number=account_model.account_number,
                currency=account_model.currency,
                principal=principal,
                annual_rate=annual_rate,
                days=valid_days,
                interest_amount=interest,
                projected_balance=projected,
            )

        return self._run_read_or_event(
            record_event=record_event,
            entity_id=acct_num,
            action=AuditAction.VALIDATION_CHECK,
            actor="system",
            fn=_op,
        )

    def credit_interest(
        self,
        account_number: str,
        days: int = 30,
        actor: str = "system",
        idempotency_key: str | None = None,
    ) -> Transaction:
        """Compute and credit accrued interest to an active account."""
        acct_num = self._normalize_account_number(account_number)
        valid_days = self._validate_days(days)
        idem_key = self._normalize_idempotency_key(idempotency_key)
        clean_actor = self._normalize_actor(actor)

        def _op(session: Session) -> Transaction:
            acc_repo = AccountRepository(session)
            txn_repo = TransactionRepository(session)
            self._ensure_idempotency(txn_repo, idem_key)

            account_model = self._require_account(acc_repo, acct_num, for_update=True)
            self.validator.validate_account_active(account_model)
            _, annual_rate, interest = self._compute_interest_amount(
                account_model, valid_days
            )
            return self._post_balance_mutation(
                session,
                account_model,
                delta=interest,
                transaction_type=TransactionTypeCode.INTEREST_CREDIT,
                description=f"Interest credited for {valid_days} days at {annual_rate}",
                actor=clean_actor,
                idempotency_key=idem_key,
                audit_details={"days": valid_days, "annual_rate": str(annual_rate)},
            )

        return self._run_audited_transaction(
            entity_id=acct_num,
            action=AuditAction.TRANSACTION,
            actor=clean_actor,
            fn=_op,
            idempotency_key=idem_key,
        )

    def deduct_service_fee(
        self,
        account_number: str,
        amount: Decimal | int | str | float,
        reason: str = "Account service fee",
        actor: str = "system",
        idempotency_key: str | None = None,
    ) -> Transaction:
        """Deduct a service fee from an active account with sufficient funds."""
        acct_num = self._normalize_account_number(account_number)
        amount_dec = self.validator.validate_positive_amount(amount)
        idem_key = self._normalize_idempotency_key(idempotency_key)
        clean_reason = self._normalize_text_or_default(
            reason, "reason", "Account service fee"
        )
        clean_actor = self._normalize_actor(actor)

        def _op(session: Session) -> Transaction:
            acc_repo = AccountRepository(session)
            txn_repo = TransactionRepository(session)
            self._ensure_idempotency(txn_repo, idem_key)

            account_model = self._require_account(acc_repo, acct_num, for_update=True)
            self._validate_debit_eligibility(
                session,
                account_model,
                amount_dec,
                check_min_balance=False,
                check_daily_limit=False,
            )
            return self._post_balance_mutation(
                session,
                account_model,
                delta=-amount_dec,
                transaction_type=TransactionTypeCode.SERVICE_FEE,
                description=clean_reason,
                actor=clean_actor,
                idempotency_key=idem_key,
                audit_details={"reason": clean_reason},
            )

        return self._run_audited_transaction(
            entity_id=acct_num,
            action=AuditAction.TRANSACTION,
            actor=clean_actor,
            fn=_op,
            idempotency_key=idem_key,
        )

    def process_refund(
        self,
        original_transaction_uid: str,
        amount: Decimal | int | str | float | None = None,
        reason: str = "Refund",
        actor: str = "system",
        idempotency_key: str | None = None,
    ) -> Transaction:
        """Process a partial or full refund against an eligible completed debit transaction."""
        uid = self._normalize_uid(original_transaction_uid)
        idem_key = self._normalize_idempotency_key(idempotency_key)
        clean_reason = self._normalize_text_or_default(reason, "reason", "Refund")
        clean_actor = self._normalize_actor(actor)

        def _op(session: Session) -> Transaction:
            acc_repo = AccountRepository(session)
            txn_repo = TransactionRepository(session)
            self._ensure_idempotency(txn_repo, idem_key)

            discovered_txn = self._require_transaction(txn_repo, uid)
            if self._is_legacy_archive_transaction(discovered_txn):
                raise RefundError(
                    f"Legacy archive transaction {uid} cannot be refunded against live balances.",
                    details={"transaction_uid": uid},
                )
            account_num = acc_repo.get_account_number_by_id(discovered_txn.account_id)
            if account_num is None:
                raise AccountNotFoundError(
                    f"Account ID {discovered_txn.account_id} was not found."
                )

            account_model = self._require_account(acc_repo, account_num, for_update=True)

            # Re-fetch transaction and refund totals after acquiring the account lock
            orig_txn = self._require_transaction(txn_repo, uid, populate_existing=True)
            already_refunded = txn_repo.get_refunded_total(orig_txn.id)

            if amount is None:
                remaining = quantize_money(orig_txn.amount - already_refunded)
                if remaining <= Decimal("0.00"):
                    raise RefundError(
                        f"Transaction {uid} has already been fully refunded.",
                        details={"transaction_uid": uid},
                    )
                requested = remaining
            else:
                requested = amount

            refund_dec = self.validator.validate_refund(
                orig_txn, requested, already_refunded
            )
            self.validator.validate_account_active(account_model)

            return self._post_balance_mutation(
                session,
                account_model,
                delta=refund_dec,
                transaction_type=TransactionTypeCode.REFUND,
                description=f"{clean_reason} ({orig_txn.reference_code})"[:500],
                actor=clean_actor,
                audit_action=AuditAction.REFUND,
                idempotency_key=idem_key,
                related_transaction_id=orig_txn.id,
                audit_details={
                    "original_transaction_uid": uid,
                    "reason": clean_reason,
                },
            )

        return self._run_audited_transaction(
            entity_id=uid,
            action=AuditAction.REFUND,
            actor=clean_actor,
            fn=_op,
            idempotency_key=idem_key,
        )

    def _resolve_paired_transfer_leg(
        self,
        txn_repo: TransactionRepository,
        orig_txn: TransactionModel,
        *,
        populate_existing: bool = False,
    ) -> TransactionModel | None:
        transfer_types = {
            TransactionTypeCode.INTERNAL_TRANSFER_OUT.value,
            TransactionTypeCode.INTERNAL_TRANSFER_IN.value,
        }
        if orig_txn.related_transaction_id is not None:
            candidate = txn_repo.get_by_id(
                orig_txn.related_transaction_id, populate_existing=populate_existing
            )
            if candidate is not None and candidate.transaction_type_ref.code in transfer_types:
                return candidate
        for rel in txn_repo.list_related_transactions(
            orig_txn.id, populate_existing=populate_existing
        ):
            if rel.transaction_type_ref.code in transfer_types:
                return rel
        return None

    def _reverse_internal_transfer(
        self,
        session: Session,
        acc_repo: AccountRepository,
        txn_repo: TransactionRepository,
        discovered_txn: TransactionModel,
        *,
        uid: str,
        reason: str,
        actor: str,
        idem_key: str | None,
    ) -> list[Transaction]:
        discovered_paired = self._resolve_paired_transfer_leg(txn_repo, discovered_txn)
        if discovered_paired is None:
            raise TransactionReversalError(
                f"Cannot reverse internal transfer {uid} because its paired transfer leg is missing.",
                details={"transaction_uid": uid},
            )
        discovery_legs = [discovered_txn, discovered_paired]

        account_numbers: list[str] = []
        for leg in discovery_legs:
            acct_num = acc_repo.get_account_number_by_id(leg.account_id)
            if acct_num is None:
                raise AccountNotFoundError(
                    f"Account ID {leg.account_id} was not found."
                )
            account_numbers.append(acct_num)

        locked = acc_repo.get_many_for_update_ordered(account_numbers)
        locked_by_id = {acc.id: acc for acc in locked}

        # Re-fetch fresh transaction rows after acquiring ordered account locks
        orig_txn = self._require_transaction(txn_repo, uid, populate_existing=True)
        paired_txn = self._resolve_paired_transfer_leg(
            txn_repo, orig_txn, populate_existing=True
        )
        if paired_txn is None:
            raise TransactionReversalError(
                f"Cannot reverse internal transfer {uid} because its paired transfer leg is missing.",
                details={"transaction_uid": uid},
            )
        legs = [orig_txn, paired_txn]

        leg_accounts: dict[int, BankAccountModel] = {}
        for leg in legs:
            self.validator.validate_reversal(leg)
            if txn_repo.get_refunded_total(leg.id) > Decimal("0.00"):
                raise TransactionReversalError(
                    f"Cannot reverse transfer leg {leg.transaction_uid} because it already has refunds.",
                    details={"transaction_uid": leg.transaction_uid},
                )
            acc_model = locked_by_id.get(leg.account_id)
            if acc_model is None:
                raise AccountNotFoundError(
                    f"Account ID {leg.account_id} was not found."
                )
            self.validator.validate_account_active(acc_model)
            leg_accounts[leg.id] = acc_model

        new_balances: list[tuple[BankAccountModel, Decimal]] = []
        deltas: dict[int, Decimal] = {}
        for leg in legs:
            acc_model = leg_accounts[leg.id]
            leg_type = TransactionTypeCode(leg.transaction_type_ref.code)
            leg_amount = quantize_money(leg.amount)
            if leg_type == TransactionTypeCode.INTERNAL_TRANSFER_IN:
                self.validator.validate_sufficient_funds(acc_model, leg_amount)
                delta = -leg_amount
            else:
                delta = leg_amount
            deltas[leg.id] = delta
            new_balances.append(
                (acc_model, quantize_money(acc_model.balance + delta))
            )

        before_snapshot = {
            leg.id: quantize_money(leg_accounts[leg.id].balance)
            for leg in legs
        }
        self._update_pair_balances_ordered(acc_repo, new_balances)

        reversals: list[Transaction] = []
        for idx, leg in enumerate(legs):
            acc_model = leg_accounts[leg.id]
            delta = deltas[leg.id]
            bal_before = before_snapshot[leg.id]
            bal_after = quantize_money(bal_before + delta)
            ref_code = leg.reference_code
            counterparty_id = leg.counterparty_account_id
            txn_repo.mark_reversed(leg)
            rev_model = txn_repo.create(
                account_id=acc_model.id,
                counterparty_account_id=counterparty_id,
                transaction_type=TransactionTypeCode.TRANSACTION_REVERSAL,
                amount=abs(delta),
                currency=acc_model.currency,
                balance_before=bal_before,
                balance_after=bal_after,
                related_transaction_id=leg.id,
                idempotency_key=idem_key if idx == 0 else None,
                description=f"Reversal of {ref_code}: {reason}"[:500],
            )
            reversals.append(Transaction.from_orm(rev_model))

        AuditRepository(session).log(
            entity_type="bank_account",
            entity_id=leg_accounts[orig_txn.id].account_number,
            action=AuditAction.REVERSAL,
            actor=actor,
            status="SUCCESS",
            details={
                "original_transaction_uid": uid,
                "reversed_legs": [leg.transaction_uid for leg in legs],
                "reason": reason,
            },
        )
        return reversals

    def reverse_transaction(
        self,
        original_transaction_uid: str,
        reason: str = "Reversal",
        actor: str = "system",
        idempotency_key: str | None = None,
    ) -> list[Transaction]:
        """Atomically reverse a completed single-leg or dual-leg internal transfer transaction."""
        uid = self._normalize_uid(original_transaction_uid)
        idem_key = self._normalize_idempotency_key(idempotency_key)
        clean_reason = self._normalize_text_or_default(reason, "reason", "Reversal")
        clean_actor = self._normalize_actor(actor)

        def _op(session: Session) -> list[Transaction]:
            acc_repo = AccountRepository(session)
            txn_repo = TransactionRepository(session)
            self._ensure_idempotency(txn_repo, idem_key)

            discovered_txn = self._require_transaction(txn_repo, uid)
            if self._is_legacy_archive_transaction(discovered_txn):
                raise TransactionReversalError(
                    f"Legacy archive transaction {uid} cannot be reversed against live balances.",
                    details={"transaction_uid": uid},
                )
            discovered_type = TransactionTypeCode(discovered_txn.transaction_type_ref.code)
            if discovered_type in (
                TransactionTypeCode.INTERNAL_TRANSFER_OUT,
                TransactionTypeCode.INTERNAL_TRANSFER_IN,
            ):
                return self._reverse_internal_transfer(
                    session,
                    acc_repo,
                    txn_repo,
                    discovered_txn,
                    uid=uid,
                    reason=clean_reason,
                    actor=clean_actor,
                    idem_key=idem_key,
                )

            account_num = acc_repo.get_account_number_by_id(discovered_txn.account_id)
            if account_num is None:
                raise AccountNotFoundError(
                    f"Account ID {discovered_txn.account_id} was not found."
                )
            account_model = self._require_account(acc_repo, account_num, for_update=True)

            # Re-fetch transaction and refund totals after acquiring account lock
            orig_txn = self._require_transaction(txn_repo, uid, populate_existing=True)
            self.validator.validate_reversal(orig_txn)
            if txn_repo.get_refunded_total(orig_txn.id) > Decimal("0.00"):
                raise TransactionReversalError(
                    f"Cannot reverse transaction {uid} because it already has completed refunds.",
                    details={"transaction_uid": uid},
                )

            self.validator.validate_account_active(account_model)

            orig_type = TransactionTypeCode(orig_txn.transaction_type_ref.code)
            orig_amount = quantize_money(orig_txn.amount)
            is_credit_original = orig_type in (
                TransactionTypeCode.CASH_DEPOSIT,
                TransactionTypeCode.INTEREST_CREDIT,
            )
            if is_credit_original:
                if orig_amount > Decimal("0.00"):
                    self.validator.validate_sufficient_funds(account_model, orig_amount)
                delta = -orig_amount
            else:
                delta = orig_amount

            ref_code = orig_txn.reference_code
            ext_ref = orig_txn.external_account_ref
            orig_id = orig_txn.id
            txn_repo.mark_reversed(orig_txn)
            rev_txn = self._post_balance_mutation(
                session,
                account_model,
                delta=delta,
                transaction_type=TransactionTypeCode.TRANSACTION_REVERSAL,
                description=f"Reversal of {ref_code}: {clean_reason}"[:500],
                actor=clean_actor,
                audit_action=AuditAction.REVERSAL,
                idempotency_key=idem_key,
                related_transaction_id=orig_id,
                external_account_ref=ext_ref,
                audit_details={
                    "original_transaction_uid": uid,
                    "reason": clean_reason,
                },
            )
            return [rev_txn]

        return self._run_audited_transaction(
            entity_id=uid,
            action=AuditAction.REVERSAL,
            actor=clean_actor,
            fn=_op,
            idempotency_key=idem_key,
        )

    # ------------------------------------------------------------------
    # 18-19: Daily Limit & Minimum Balance Validation Checks
    # ------------------------------------------------------------------

    def validate_daily_limit(
        self,
        account_number: str,
        amount: Decimal | int | str | float,
        record_event: bool = False,
    ) -> LimitCheckResult:
        """Check whether `amount` fits within the account's remaining daily debit limit."""
        acct_num = self._normalize_account_number(account_number)
        amount_dec = self.validator.validate_positive_amount(amount)

        def _op(session: Session) -> LimitCheckResult:
            account_model = self._require_account(
                AccountRepository(session), acct_num, for_update=record_event
            )
            daily_used = TransactionRepository(session).get_daily_debit_total(
                account_model.id
            )
            daily_limit = quantize_money(account_model.daily_limit)
            remaining = max(Decimal("0.00"), quantize_money(daily_limit - daily_used))
            within_limit = quantize_money(daily_used + amount_dec) <= daily_limit

            if record_event:
                self._record_non_monetary_event(
                    session,
                    account_model,
                    transaction_type=TransactionTypeCode.DAILY_LIMIT_VALIDATION,
                    description=f"Daily limit validation ({'PASS' if within_limit else 'FAIL'})",
                    actor="system",
                    audit_action=AuditAction.VALIDATION_CHECK,
                    amount=amount_dec,
                    audit_status="SUCCESS" if within_limit else "FAILED",
                    audit_details={
                        "requested_amount": str(amount_dec),
                        "daily_used": str(daily_used),
                        "daily_limit": str(daily_limit),
                        "within_limit": within_limit,
                    },
                )
            return LimitCheckResult(
                account_number=account_model.account_number,
                currency=account_model.currency,
                requested_amount=amount_dec,
                daily_limit=daily_limit,
                daily_used=daily_used,
                remaining_limit=remaining,
                within_limit=within_limit,
            )

        return self._run_read_or_event(
            record_event=record_event,
            entity_id=acct_num,
            action=AuditAction.VALIDATION_CHECK,
            actor="system",
            fn=_op,
        )

    def validate_minimum_balance(
        self,
        account_number: str,
        amount: Decimal | int | str | float,
        record_event: bool = False,
    ) -> BalanceCheckResult:
        """Check whether debiting `amount` preserves the configured minimum balance or overdraft floor."""
        acct_num = self._normalize_account_number(account_number)
        amount_dec = self.validator.validate_positive_amount(amount)

        def _op(session: Session) -> BalanceCheckResult:
            account_model = self._require_account(
                AccountRepository(session), acct_num, for_update=record_event
            )
            current_balance = quantize_money(account_model.balance)
            min_balance = quantize_money(account_model.minimum_balance)
            overdraft = quantize_money(account_model.overdraft_limit)
            projected = quantize_money(current_balance - amount_dec)
            effective_floor = (
                min_balance if min_balance > Decimal("0.00") else -overdraft
            )
            meets = projected >= effective_floor

            if record_event:
                self._record_non_monetary_event(
                    session,
                    account_model,
                    transaction_type=TransactionTypeCode.MINIMUM_BALANCE_VALIDATION,
                    description=f"Minimum balance validation ({'PASS' if meets else 'FAIL'})",
                    actor="system",
                    audit_action=AuditAction.VALIDATION_CHECK,
                    amount=amount_dec,
                    audit_status="SUCCESS" if meets else "FAILED",
                    audit_details={
                        "requested_amount": str(amount_dec),
                        "current_balance": str(current_balance),
                        "projected_balance": str(projected),
                        "minimum_balance": str(min_balance),
                        "meets_minimum_balance": meets,
                    },
                )
            return BalanceCheckResult(
                account_number=account_model.account_number,
                currency=account_model.currency,
                current_balance=current_balance,
                requested_amount=amount_dec,
                projected_balance=projected,
                minimum_balance=min_balance,
                meets_minimum_balance=meets,
            )

        return self._run_read_or_event(
            record_event=record_event,
            entity_id=acct_num,
            action=AuditAction.VALIDATION_CHECK,
            actor="system",
            fn=_op,
        )
