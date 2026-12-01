"""Account repository with deterministic lock ordering and optimistic concurrency."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from sqlalchemy import func, not_, select, update
from sqlalchemy.orm import joinedload, selectinload

from app.core.enums import AccountStatusCode, AccountType
from app.core.money import quantize_interest_rate, quantize_money
from app.exceptions.banking import ConcurrencyError, DatabaseOperationError, ValidationError
from app.models.orm import AccountStatusModel, BankAccountModel
from app.repositories.base import BaseRepository, utc_now

_DEFAULT_ACCOUNT_NUMBER_FLOOR = 100000


class AccountRepository(BaseRepository):
    """Data-access operations for BankAccountModel records."""

    def _get_status_row(self, status_code: AccountStatusCode | str) -> AccountStatusModel:
        """Resolve an AccountStatusModel lookup row by code."""
        code = (
            status_code.value
            if isinstance(status_code, AccountStatusCode)
            else str(status_code).strip().upper()
        )
        row = self.session.scalar(
            select(AccountStatusModel).where(AccountStatusModel.code == code)
        )
        if row is None:
            raise DatabaseOperationError(
                f"Reference account status {code!r} is missing from account_statuses.",
                details={"status_code": code},
            )
        return row

    def create(
        self,
        *,
        account_number: str,
        customer_id: int,
        account_type: AccountType | str,
        currency: str,
        balance: Decimal,
        minimum_balance: Decimal,
        daily_limit: Decimal,
        overdraft_limit: Decimal,
        interest_rate: Decimal,
        status_code: AccountStatusCode | str = AccountStatusCode.ACTIVE,
        pin_hash: str | None = None,
    ) -> BankAccountModel:
        """Create and flush a new bank account record."""
        status_row = self._get_status_row(status_code)
        type_str = (
            account_type.value
            if isinstance(account_type, AccountType)
            else AccountType(str(account_type).strip().upper()).value
        )
        now = utc_now()
        closed_at = now if status_row.code == AccountStatusCode.CLOSED.value else None

        account = BankAccountModel(
            account_number=account_number.strip(),
            customer_id=customer_id,
            account_type=type_str,
            currency=currency.strip().upper(),
            balance=quantize_money(balance),
            minimum_balance=quantize_money(minimum_balance),
            daily_limit=quantize_money(daily_limit),
            overdraft_limit=quantize_money(overdraft_limit),
            interest_rate=quantize_interest_rate(interest_rate),
            status_id=status_row.id,
            pin_hash=pin_hash,
            version=1,
            opened_at=now,
            closed_at=closed_at,
            updated_at=now,
        )
        account.status_ref = status_row
        self.session.add(account)
        self.session.flush()
        self.session.refresh(account)
        return account

    def get_by_account_number(self, account_number: str) -> BankAccountModel | None:
        """Fetch an account by its unique account_number."""
        stmt = (
            select(BankAccountModel)
            .options(
                joinedload(BankAccountModel.status_ref),
                joinedload(BankAccountModel.customer),
            )
            .where(BankAccountModel.account_number == account_number.strip())
        )
        return self.session.scalar(stmt)

    def get_by_id(self, account_id: int) -> BankAccountModel | None:
        """Fetch an account by primary key ID."""
        stmt = (
            select(BankAccountModel)
            .options(
                joinedload(BankAccountModel.status_ref),
                joinedload(BankAccountModel.customer),
            )
            .where(BankAccountModel.id == account_id)
        )
        return self.session.scalar(stmt)

    def get_account_number_by_id(self, account_id: int) -> str | None:
        """Fetch only the account_number for `account_id` without caching an ORM entity."""
        stmt = select(BankAccountModel.account_number).where(
            BankAccountModel.id == account_id
        )
        return self.session.scalar(stmt)

    def get_for_update(self, account_number: str) -> BankAccountModel | None:
        """Fetch an account with a row-level lock when supported by the backend."""
        stmt = (
            select(BankAccountModel)
            .options(
                selectinload(BankAccountModel.status_ref),
                selectinload(BankAccountModel.customer),
            )
            .execution_options(populate_existing=True)
            .where(BankAccountModel.account_number == account_number.strip())
        )
        if not self.is_sqlite:
            stmt = stmt.with_for_update(of=BankAccountModel)
        return self.session.scalar(stmt)

    def get_many_for_update_ordered(
        self, account_numbers: Sequence[str]
    ) -> list[BankAccountModel]:
        """Lock and return accounts in deterministic sorted account_number order."""
        ordered_numbers = sorted({num.strip() for num in account_numbers if num and num.strip()})
        if not ordered_numbers:
            return []

        stmt = (
            select(BankAccountModel)
            .options(
                selectinload(BankAccountModel.status_ref),
                selectinload(BankAccountModel.customer),
            )
            .execution_options(populate_existing=True)
            .where(BankAccountModel.account_number.in_(ordered_numbers))
            .order_by(BankAccountModel.account_number.asc())
        )
        if not self.is_sqlite:
            stmt = stmt.with_for_update(of=BankAccountModel)
        return list(self.session.scalars(stmt).all())

    def update_balance_optimistic(
        self,
        account_model: BankAccountModel,
        new_balance: Decimal,
    ) -> BankAccountModel:
        """Atomically update account balance and version using optimistic concurrency control."""
        quantized_balance = quantize_money(new_balance)
        expected_version = account_model.version
        now = utc_now()

        stmt = (
            update(BankAccountModel)
            .where(
                BankAccountModel.id == account_model.id,
                BankAccountModel.version == expected_version,
            )
            .values(
                balance=quantized_balance,
                version=BankAccountModel.version + 1,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        result = self.session.execute(stmt)
        if result.rowcount != 1:
            raise ConcurrencyError(
                f"Optimistic concurrency conflict while updating account {account_model.account_number}.",
                details={
                    "account_number": account_model.account_number,
                    "expected_version": expected_version,
                },
            )

        self.session.expire(account_model)
        self.session.refresh(account_model)
        return account_model

    def update_status(
        self,
        account_model: BankAccountModel,
        new_status: AccountStatusCode | str,
    ) -> BankAccountModel:
        """Transition an account to a new reference status and increment its version."""
        status_row = self._get_status_row(new_status)
        now = utc_now()
        account_model.status_id = status_row.id
        account_model.status_ref = status_row
        account_model.updated_at = now
        account_model.version += 1
        if status_row.code == AccountStatusCode.CLOSED.value:
            account_model.closed_at = now
        elif status_row.code == AccountStatusCode.ACTIVE.value:
            account_model.closed_at = None
        self.session.flush()
        self.session.refresh(account_model)
        return account_model

    def update_fields(
        self,
        account_model: BankAccountModel,
        **fields: Any,
    ) -> BankAccountModel:
        """Update permitted mutable account configuration fields and increment version."""
        allowed = {
            "pin_hash",
            "daily_limit",
            "minimum_balance",
            "overdraft_limit",
            "interest_rate",
            "account_type",
            "currency",
        }
        unknown = set(fields.keys()) - allowed
        if unknown:
            raise ValidationError(f"Unsupported account update fields: {sorted(unknown)}")

        for key, value in fields.items():
            if value is None and key != "pin_hash":
                continue
            if key in {"daily_limit", "minimum_balance", "overdraft_limit"}:
                setattr(account_model, key, quantize_money(value))
            elif key == "interest_rate":
                setattr(account_model, key, quantize_interest_rate(value))
            elif key == "account_type":
                acct_type = (
                    value.value
                    if isinstance(value, AccountType)
                    else AccountType(str(value).strip().upper()).value
                )
                account_model.account_type = acct_type
            elif key == "currency":
                account_model.currency = str(value).strip().upper()
            else:
                setattr(account_model, key, value)

        account_model.updated_at = utc_now()
        account_model.version += 1
        self.session.flush()
        self.session.refresh(account_model)
        return account_model

    def generate_next_account_number(self) -> str:
        """Generate the next unique ASCII-numeric account number."""
        bind = self.session.get_bind()
        dialect_name = bind.dialect.name if bind is not None else ""
        trimmed = func.ltrim(BankAccountModel.account_number, "0")

        digit_filter: tuple[Any, ...] | None = None
        if dialect_name == "sqlite":
            digit_filter = (
                BankAccountModel.account_number != "",
                not_(
                    BankAccountModel.account_number.op(
                        "GLOB", is_comparison=True
                    )("*[^0-9]*")
                ),
            )
        elif dialect_name == "postgresql":
            digit_filter = (
                BankAccountModel.account_number.op(
                    "~", is_comparison=True
                )("^[0123456789]+$"),
            )

        if digit_filter is not None:
            stmt = (
                select(BankAccountModel.account_number)
                .where(*digit_filter)
                .order_by(func.length(trimmed).desc(), trimmed.desc())
                .limit(1)
            )
            candidate = self.session.scalar(stmt)
            parsed = (
                int(candidate)
                if candidate and candidate.isascii() and candidate.isdigit()
                else 0
            )
            return str(max(_DEFAULT_ACCOUNT_NUMBER_FLOOR, parsed) + 1)

        existing = self.session.scalars(select(BankAccountModel.account_number)).all()
        max_num = _DEFAULT_ACCOUNT_NUMBER_FLOOR
        for num in existing:
            if num.isascii() and num.isdigit():
                parsed = int(num)
                if parsed > max_num:
                    max_num = parsed
        return str(max_num + 1)
