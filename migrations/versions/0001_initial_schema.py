"""Initial normalized banking schema.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-01 00:00:00

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0001_initial_schema"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create normalized banking tables, constraints, and indexes."""
    op.create_table(
        "customers",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("customer_code", sa.String(length=64), nullable=False),
        sa.Column("full_name", sa.String(length=150), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=True),
        sa.Column("phone", sa.String(length=32), nullable=True),
        sa.Column(
            "is_active",
            sa.Boolean(),
            server_default=sa.true(),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_customers"),
        sa.UniqueConstraint("customer_code", name="uq_customers_customer_code"),
    )
    op.create_index("ix_customers_email", "customers", ["email"], unique=False)

    op.create_table(
        "account_statuses",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("description", sa.String(length=255), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_account_statuses"),
        sa.UniqueConstraint("code", name="uq_account_statuses_code"),
    )

    op.create_table(
        "transaction_types",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("code", sa.String(length=64), nullable=False),
        sa.Column("description", sa.String(length=255), nullable=False),
        sa.Column(
            "is_monetary",
            sa.Boolean(),
            server_default=sa.true(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_transaction_types"),
        sa.UniqueConstraint("code", name="uq_transaction_types_code"),
    )

    op.create_table(
        "bank_accounts",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("account_number", sa.String(length=32), nullable=False),
        sa.Column("customer_id", sa.Integer(), nullable=False),
        sa.Column("account_type", sa.String(length=32), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("balance", sa.Numeric(precision=18, scale=2), nullable=False),
        sa.Column("minimum_balance", sa.Numeric(precision=18, scale=2), nullable=False),
        sa.Column("daily_limit", sa.Numeric(precision=18, scale=2), nullable=False),
        sa.Column("overdraft_limit", sa.Numeric(precision=18, scale=2), nullable=False),
        sa.Column("interest_rate", sa.Numeric(precision=6, scale=4), nullable=False),
        sa.Column("status_id", sa.Integer(), nullable=False),
        sa.Column("pin_hash", sa.String(length=255), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "balance + overdraft_limit >= 0",
            name="ck_bank_accounts_balance_within_overdraft",
        ),
        sa.CheckConstraint(
            "minimum_balance >= 0",
            name="ck_bank_accounts_non_negative_min_balance",
        ),
        sa.CheckConstraint(
            "daily_limit >= 0",
            name="ck_bank_accounts_non_negative_daily_limit",
        ),
        sa.CheckConstraint(
            "overdraft_limit >= 0",
            name="ck_bank_accounts_non_negative_overdraft",
        ),
        sa.CheckConstraint(
            "interest_rate >= 0",
            name="ck_bank_accounts_non_negative_interest_rate",
        ),
        sa.CheckConstraint(
            "version >= 1",
            name="ck_bank_accounts_positive_version",
        ),
        sa.ForeignKeyConstraint(
            ["customer_id"],
            ["customers.id"],
            name="fk_bank_accounts_customer_id_customers",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["status_id"],
            ["account_statuses.id"],
            name="fk_bank_accounts_status_id_account_statuses",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_bank_accounts"),
        sa.UniqueConstraint("account_number", name="uq_bank_accounts_account_number"),
    )
    op.create_index("ix_bank_accounts_customer_id", "bank_accounts", ["customer_id"], unique=False)
    op.create_index("ix_bank_accounts_status_id", "bank_accounts", ["status_id"], unique=False)

    op.create_table(
        "transactions",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("transaction_uid", sa.String(length=36), nullable=False),
        sa.Column("reference_code", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("counterparty_account_id", sa.Integer(), nullable=True),
        sa.Column("external_account_ref", sa.String(length=128), nullable=True),
        sa.Column("transaction_type_id", sa.Integer(), nullable=False),
        sa.Column("amount", sa.Numeric(precision=18, scale=2), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("converted_amount", sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column("target_currency", sa.String(length=3), nullable=True),
        sa.Column("exchange_rate", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column("balance_before", sa.Numeric(precision=18, scale=2), nullable=False),
        sa.Column("balance_after", sa.Numeric(precision=18, scale=2), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("related_transaction_id", sa.Integer(), nullable=True),
        sa.Column("description", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "amount >= 0",
            name="ck_transactions_non_negative_amount",
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["bank_accounts.id"],
            name="fk_transactions_account_id_bank_accounts",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["counterparty_account_id"],
            ["bank_accounts.id"],
            name="fk_transactions_counterparty_account_id_bank_accounts",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["related_transaction_id"],
            ["transactions.id"],
            name="fk_transactions_related_transaction_id_transactions",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["transaction_type_id"],
            ["transaction_types.id"],
            name="fk_transactions_transaction_type_id_transaction_types",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_transactions"),
        sa.UniqueConstraint("idempotency_key", name="uq_transactions_idempotency_key"),
        sa.UniqueConstraint("reference_code", name="uq_transactions_reference_code"),
        sa.UniqueConstraint("transaction_uid", name="uq_transactions_transaction_uid"),
    )
    op.create_index("ix_transactions_account_id", "transactions", ["account_id"], unique=False)
    op.create_index(
        "ix_transactions_counterparty_account_id",
        "transactions",
        ["counterparty_account_id"],
        unique=False,
    )
    op.create_index(
        "ix_transactions_related_transaction_id",
        "transactions",
        ["related_transaction_id"],
        unique=False,
    )
    op.create_index(
        "ix_transactions_transaction_type_id",
        "transactions",
        ["transaction_type_id"],
        unique=False,
    )
    op.create_index("ix_transactions_created_at", "transactions", ["created_at"], unique=False)
    op.create_index(
        "ix_transactions_account_created",
        "transactions",
        ["account_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_transactions_account_type_created",
        "transactions",
        ["account_id", "transaction_type_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("entity_type", sa.String(length=64), nullable=False),
        sa.Column("entity_id", sa.String(length=64), nullable=False),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("details", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_audit_logs"),
    )
    op.create_index("ix_audit_logs_created_at", "audit_logs", ["created_at"], unique=False)
    op.create_index(
        "ix_audit_logs_entity",
        "audit_logs",
        ["entity_type", "entity_id"],
        unique=False,
    )


def downgrade() -> None:
    """Drop normalized banking tables in reverse dependency order."""
    op.drop_index("ix_audit_logs_entity", table_name="audit_logs")
    op.drop_index("ix_audit_logs_created_at", table_name="audit_logs")
    op.drop_table("audit_logs")

    op.drop_index("ix_transactions_account_type_created", table_name="transactions")
    op.drop_index("ix_transactions_account_created", table_name="transactions")
    op.drop_index("ix_transactions_created_at", table_name="transactions")
    op.drop_index("ix_transactions_transaction_type_id", table_name="transactions")
    op.drop_index("ix_transactions_related_transaction_id", table_name="transactions")
    op.drop_index("ix_transactions_counterparty_account_id", table_name="transactions")
    op.drop_index("ix_transactions_account_id", table_name="transactions")
    op.drop_table("transactions")

    op.drop_index("ix_bank_accounts_status_id", table_name="bank_accounts")
    op.drop_index("ix_bank_accounts_customer_id", table_name="bank_accounts")
    op.drop_table("bank_accounts")

    op.drop_table("transaction_types")
    op.drop_table("account_statuses")

    op.drop_index("ix_customers_email", table_name="customers")
    op.drop_table("customers")
