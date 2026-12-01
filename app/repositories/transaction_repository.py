"""Transaction repository for ledger persistence, queries, and daily aggregations."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, select, update
from sqlalchemy.orm import joinedload

from app.core.enums import TransactionStatus, TransactionTypeCode
from app.core.money import quantize_money, quantize_rate
from app.core.security import generate_reference, generate_uid
from app.exceptions.banking import DatabaseOperationError, TransactionReversalError
from app.models.orm import TransactionModel, TransactionTypeModel
from app.repositories.base import BaseRepository, utc_now

_DAILY_DEBIT_TYPE_CODES: tuple[str, ...] = (
    TransactionTypeCode.CASH_WITHDRAWAL.value,
    TransactionTypeCode.INTERNAL_TRANSFER_OUT.value,
    TransactionTypeCode.INTERBANK_TRANSFER.value,
)


def _normalize_date_bound(value: datetime | date, *, end_of_day: bool = False) -> datetime:
    """Convert a date or naive/aware datetime into a UTC-aware datetime bound."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    boundary_time = time.max if end_of_day else time.min
    return datetime.combine(value, boundary_time, tzinfo=timezone.utc)


class TransactionRepository(BaseRepository):
    """Data-access operations for TransactionModel records."""

    def _get_type_row(self, txn_type: TransactionTypeCode | str) -> TransactionTypeModel:
        """Resolve a TransactionTypeModel lookup row by code."""
        code = (
            txn_type.value
            if isinstance(txn_type, TransactionTypeCode)
            else str(txn_type).strip().upper()
        )
        row = self.session.scalar(
            select(TransactionTypeModel).where(TransactionTypeModel.code == code)
        )
        if row is None:
            raise DatabaseOperationError(
                f"Reference transaction type {code!r} is missing from transaction_types.",
                details={"transaction_type": code},
            )
        return row

    def create(
        self,
        *,
        account_id: int,
        transaction_type: TransactionTypeCode | str,
        amount: Decimal,
        currency: str,
        balance_before: Decimal,
        balance_after: Decimal,
        transaction_uid: str | None = None,
        reference_code: str | None = None,
        idempotency_key: str | None = None,
        counterparty_account_id: int | None = None,
        external_account_ref: str | None = None,
        converted_amount: Decimal | None = None,
        target_currency: str | None = None,
        exchange_rate: Decimal | None = None,
        status: TransactionStatus | str = TransactionStatus.COMPLETED,
        related_transaction_id: int | None = None,
        description: str | None = None,
        created_at: datetime | None = None,
    ) -> TransactionModel:
        """Insert and flush a new ledger transaction record."""
        type_row = self._get_type_row(transaction_type)
        status_str = (
            status.value
            if isinstance(status, TransactionStatus)
            else TransactionStatus(str(status).strip().upper()).value
        )
        timestamp = created_at or utc_now()
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)

        txn = TransactionModel(
            transaction_uid=transaction_uid or generate_uid(),
            reference_code=reference_code or generate_reference(),
            idempotency_key=idempotency_key,
            account_id=account_id,
            counterparty_account_id=counterparty_account_id,
            external_account_ref=external_account_ref,
            transaction_type_id=type_row.id,
            amount=quantize_money(amount),
            currency=currency.strip().upper(),
            converted_amount=(
                quantize_money(converted_amount)
                if converted_amount is not None
                else None
            ),
            target_currency=(
                target_currency.strip().upper() if target_currency is not None else None
            ),
            exchange_rate=(
                quantize_rate(exchange_rate) if exchange_rate is not None else None
            ),
            balance_before=quantize_money(balance_before),
            balance_after=quantize_money(balance_after),
            status=status_str,
            related_transaction_id=related_transaction_id,
            description=description,
            created_at=timestamp,
        )
        txn.transaction_type_ref = type_row
        self.session.add(txn)
        self.session.flush()
        self.session.refresh(txn)
        return txn

    def get_by_id(
        self, transaction_id: int, *, populate_existing: bool = False
    ) -> TransactionModel | None:
        """Fetch a transaction by primary key ID."""
        stmt = (
            select(TransactionModel)
            .options(joinedload(TransactionModel.transaction_type_ref))
            .where(TransactionModel.id == transaction_id)
        )
        if populate_existing:
            stmt = stmt.execution_options(populate_existing=True)
        return self.session.scalar(stmt)

    def get_by_uid(
        self, transaction_uid: str, *, populate_existing: bool = False
    ) -> TransactionModel | None:
        """Fetch a transaction by its globally unique transaction_uid."""
        stmt = (
            select(TransactionModel)
            .options(joinedload(TransactionModel.transaction_type_ref))
            .where(TransactionModel.transaction_uid == transaction_uid.strip())
        )
        if populate_existing:
            stmt = stmt.execution_options(populate_existing=True)
        return self.session.scalar(stmt)

    def get_by_idempotency_key(self, idempotency_key: str) -> TransactionModel | None:
        """Fetch a transaction by its unique idempotency_key."""
        stmt = (
            select(TransactionModel)
            .options(joinedload(TransactionModel.transaction_type_ref))
            .where(TransactionModel.idempotency_key == idempotency_key)
        )
        return self.session.scalar(stmt)

    def list_for_account(
        self,
        account_id: int,
        *,
        limit: int = 50,
        offset: int = 0,
        start_date: datetime | date | None = None,
        end_date: datetime | date | None = None,
        transaction_type: TransactionTypeCode | str | None = None,
        ascending: bool = False,
    ) -> list[TransactionModel]:
        """Return paginated, optionally filtered transactions for an account."""
        stmt = (
            select(TransactionModel)
            .options(joinedload(TransactionModel.transaction_type_ref))
            .where(TransactionModel.account_id == account_id)
        )
        if start_date is not None:
            stmt = stmt.where(
                TransactionModel.created_at
                >= _normalize_date_bound(start_date, end_of_day=False)
            )
        if end_date is not None:
            stmt = stmt.where(
                TransactionModel.created_at
                <= _normalize_date_bound(end_date, end_of_day=True)
            )
        if transaction_type is not None:
            type_code = (
                transaction_type.value
                if isinstance(transaction_type, TransactionTypeCode)
                else str(transaction_type).strip().upper()
            )
            stmt = stmt.join(TransactionModel.transaction_type_ref).where(
                TransactionTypeModel.code == type_code
            )

        if ascending:
            stmt = stmt.order_by(
                TransactionModel.created_at.asc(),
                TransactionModel.id.asc(),
            )
        else:
            stmt = stmt.order_by(
                TransactionModel.created_at.desc(),
                TransactionModel.id.desc(),
            )

        stmt = stmt.offset(max(0, offset)).limit(max(1, limit))
        return list(self.session.scalars(stmt).all())

    def list_related_transactions(
        self, transaction_id: int, *, populate_existing: bool = False
    ) -> list[TransactionModel]:
        """Fetch transactions whose related_transaction_id references `transaction_id`."""
        stmt = (
            select(TransactionModel)
            .options(joinedload(TransactionModel.transaction_type_ref))
            .where(TransactionModel.related_transaction_id == transaction_id)
            .order_by(TransactionModel.id.asc())
        )
        if populate_existing:
            stmt = stmt.execution_options(populate_existing=True)
        return list(self.session.scalars(stmt).all())

    def get_daily_debit_total(
        self,
        account_id: int,
        on_date: date | datetime | None = None,
    ) -> Decimal:
        """Sum completed daily-limit-bearing debits for `account_id` on `on_date` (UTC)."""
        if on_date is None:
            target_date = utc_now().date()
        elif isinstance(on_date, datetime):
            target_date = on_date.astimezone(timezone.utc).date() if on_date.tzinfo else on_date.date()
        else:
            target_date = on_date

        day_start = datetime.combine(target_date, time.min, tzinfo=timezone.utc)
        day_end = day_start + timedelta(days=1)

        stmt = (
            select(func.coalesce(func.sum(TransactionModel.amount), Decimal("0.00")))
            .select_from(TransactionModel)
            .join(TransactionModel.transaction_type_ref)
            .where(
                TransactionModel.account_id == account_id,
                TransactionModel.status == TransactionStatus.COMPLETED.value,
                TransactionTypeModel.code.in_(_DAILY_DEBIT_TYPE_CODES),
                TransactionModel.created_at >= day_start,
                TransactionModel.created_at < day_end,
            )
        )
        total = self.session.scalar(stmt)
        return quantize_money(total if total is not None else Decimal("0.00"))

    def get_refunded_total(self, original_transaction_id: int) -> Decimal:
        """Sum completed refund amounts linked to `original_transaction_id`."""
        stmt = (
            select(func.coalesce(func.sum(TransactionModel.amount), Decimal("0.00")))
            .select_from(TransactionModel)
            .join(TransactionModel.transaction_type_ref)
            .where(
                TransactionModel.related_transaction_id == original_transaction_id,
                TransactionTypeModel.code == TransactionTypeCode.REFUND.value,
                TransactionModel.status == TransactionStatus.COMPLETED.value,
            )
        )
        total = self.session.scalar(stmt)
        return quantize_money(total if total is not None else Decimal("0.00"))

    def mark_reversed(self, txn_model: TransactionModel) -> TransactionModel:
        """Atomically mark a COMPLETED transaction record as REVERSED."""
        stmt = (
            update(TransactionModel)
            .where(
                TransactionModel.id == txn_model.id,
                TransactionModel.status == TransactionStatus.COMPLETED.value,
            )
            .values(status=TransactionStatus.REVERSED.value)
            .execution_options(synchronize_session=False)
        )
        result = self.session.execute(stmt)
        if result.rowcount != 1:
            raise TransactionReversalError(
                f"Transaction {txn_model.transaction_uid} is not in COMPLETED status and cannot be reversed.",
                details={"transaction_uid": txn_model.transaction_uid},
            )
        self.session.expire(txn_model)
        self.session.refresh(txn_model)
        return txn_model
