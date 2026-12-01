"""Normalized SQLAlchemy 2.x ORM models for the banking engine."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.enums import TransactionStatus
from app.database.base import Base


def _utc_now() -> datetime:
    """Return a timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


class CustomerModel(Base):
    """Persistent customer profile."""

    __tablename__ = "customers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    customer_code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    full_name: Mapped[str] = mapped_column(String(150), nullable=False)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=sa.true(),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
        onupdate=_utc_now,
    )

    accounts: Mapped[list["BankAccountModel"]] = relationship(
        back_populates="customer",
        cascade="save-update, merge",
        passive_deletes="all",
    )


class AccountStatusModel(Base):
    """Normalized account lifecycle status lookup table."""

    __tablename__ = "account_statuses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    description: Mapped[str] = mapped_column(String(255), nullable=False)

    accounts: Mapped[list["BankAccountModel"]] = relationship(back_populates="status_ref")


class TransactionTypeModel(Base):
    """Normalized transaction and banking operation type lookup table."""

    __tablename__ = "transaction_types"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    description: Mapped[str] = mapped_column(String(255), nullable=False)
    is_monetary: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=sa.true(),
    )

    transactions: Mapped[list["TransactionModel"]] = relationship(
        back_populates="transaction_type_ref"
    )


class BankAccountModel(Base):
    """Persistent bank account record with optimistic locking and DB constraints."""

    __tablename__ = "bank_accounts"
    __table_args__ = (
        CheckConstraint(
            "balance + overdraft_limit >= 0",
            name="balance_within_overdraft",
        ),
        CheckConstraint("minimum_balance >= 0", name="non_negative_min_balance"),
        CheckConstraint("daily_limit >= 0", name="non_negative_daily_limit"),
        CheckConstraint("overdraft_limit >= 0", name="non_negative_overdraft"),
        CheckConstraint("interest_rate >= 0", name="non_negative_interest_rate"),
        CheckConstraint("version >= 1", name="positive_version"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_number: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    customer_id: Mapped[int] = mapped_column(
        ForeignKey("customers.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    account_type: Mapped[str] = mapped_column(String(32), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="EGP")
    balance: Mapped[Decimal] = mapped_column(
        Numeric(18, 2),
        nullable=False,
        default=Decimal("0.00"),
    )
    minimum_balance: Mapped[Decimal] = mapped_column(
        Numeric(18, 2),
        nullable=False,
        default=Decimal("0.00"),
    )
    daily_limit: Mapped[Decimal] = mapped_column(
        Numeric(18, 2),
        nullable=False,
        default=Decimal("50000.00"),
    )
    overdraft_limit: Mapped[Decimal] = mapped_column(
        Numeric(18, 2),
        nullable=False,
        default=Decimal("0.00"),
    )
    interest_rate: Mapped[Decimal] = mapped_column(
        Numeric(6, 4),
        nullable=False,
        default=Decimal("0.0000"),
    )
    status_id: Mapped[int] = mapped_column(
        ForeignKey("account_statuses.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    pin_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    opened_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
    )
    closed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
        onupdate=_utc_now,
    )

    customer: Mapped["CustomerModel"] = relationship(back_populates="accounts")
    status_ref: Mapped["AccountStatusModel"] = relationship(back_populates="accounts")
    transactions: Mapped[list["TransactionModel"]] = relationship(
        back_populates="account",
        foreign_keys="TransactionModel.account_id",
    )


class TransactionModel(Base):
    """Immutable financial ledger and operation log record."""

    __tablename__ = "transactions"
    __table_args__ = (
        CheckConstraint("amount >= 0", name="non_negative_amount"),
        Index("ix_transactions_account_created", "account_id", "created_at"),
        Index(
            "ix_transactions_account_type_created",
            "account_id",
            "transaction_type_id",
            "created_at",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    transaction_uid: Mapped[str] = mapped_column(String(36), unique=True, nullable=False)
    reference_code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(
        String(128),
        unique=True,
        nullable=True,
    )
    account_id: Mapped[int] = mapped_column(
        ForeignKey("bank_accounts.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    counterparty_account_id: Mapped[int | None] = mapped_column(
        ForeignKey("bank_accounts.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    external_account_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    transaction_type_id: Mapped[int] = mapped_column(
        ForeignKey("transaction_types.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    converted_amount: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 2),
        nullable=True,
    )
    target_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    exchange_rate: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 6),
        nullable=True,
    )
    balance_before: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    balance_after: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=TransactionStatus.COMPLETED.value,
    )
    related_transaction_id: Mapped[int | None] = mapped_column(
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    description: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
        index=True,
    )

    account: Mapped["BankAccountModel"] = relationship(
        back_populates="transactions",
        foreign_keys=[account_id],
    )
    counterparty_account: Mapped["BankAccountModel | None"] = relationship(
        foreign_keys=[counterparty_account_id],
    )
    transaction_type_ref: Mapped["TransactionTypeModel"] = relationship(
        back_populates="transactions",
    )
    related_transaction: Mapped["TransactionModel | None"] = relationship(
        remote_side=[id],
    )


class AuditLogModel(Base):
    """Audit trail for all banking operations, auth checks, and failures."""

    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_logs_entity", "entity_type", "entity_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False, default="system")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="SUCCESS")
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
        index=True,
    )
