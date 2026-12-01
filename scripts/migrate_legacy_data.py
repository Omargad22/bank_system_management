"""Idempotent migration script for legacy plain-text data.txt and archive.txt files."""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from app.core.enums import AccountType, AuditAction, TransactionStatus, TransactionTypeCode
from app.core.money import quantize_money
from app.database.manager import DatabaseManager
from app.exceptions.banking import DuplicateTransactionError, ValidationError
from app.models.orm import BankAccountModel
from app.repositories.account_repository import AccountRepository
from app.repositories.audit_repository import AuditRepository
from app.repositories.transaction_repository import TransactionRepository
from app.services.banking_service import BankingService
from config.settings import get_settings

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LEGACY_ARCHIVE_IDEMPOTENCY_PREFIX = "legacy-archive-row-"

_ACCOUNT_TYPE_MAP: dict[str, AccountType] = {
    "S": AccountType.SAVINGS,
    "SAVINGS": AccountType.SAVINGS,
    "C": AccountType.CURRENT,
    "CURRENT": AccountType.CURRENT,
}


@dataclass(slots=True)
class MigrationSummary:
    """Counts summarizing a legacy migration execution."""

    accounts_created: int = 0
    accounts_skipped: int = 0
    archive_accounts_created: int = 0
    transactions_imported: int = 0
    transactions_skipped: int = 0


def _normalize_legacy_account_type(raw_type: str) -> AccountType:
    cleaned = raw_type.strip().upper()
    if cleaned not in _ACCOUNT_TYPE_MAP:
        raise ValidationError(f"Unsupported legacy account type: {raw_type!r}")
    return _ACCOUNT_TYPE_MAP[cleaned]


def _is_empty_marker(raw: str | None) -> bool:
    if raw is None:
        return True
    cleaned = raw.strip()
    return not cleaned or cleaned.lower() == "empty"


def _parse_legacy_timestamp(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.strip())
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _account_or_key_exists(
    db_manager: DatabaseManager,
    account_number: str,
    idempotency_key: str,
) -> bool:
    with db_manager.session() as session:
        if AccountRepository(session).get_by_account_number(account_number) is not None:
            return True
        if TransactionRepository(session).get_by_idempotency_key(idempotency_key) is not None:
            return True
    return False


def _import_data_accounts(
    service: BankingService,
    db_manager: DatabaseManager,
    data_path: Path,
    summary: MigrationSummary,
) -> None:
    with data_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            if not row or not any(val and val.strip() for val in row.values()):
                continue

            acct_num = (row.get("account_number") or "").strip()
            full_name = (row.get("name") or "").strip()
            acct_type = _normalize_legacy_account_type(row.get("account_type") or "")
            deposit_dec = quantize_money((row.get("deposit") or "0.00").strip())
            idem_key = f"legacy-account-{acct_num}"

            if _account_or_key_exists(db_manager, acct_num, idem_key):
                summary.accounts_skipped += 1
                continue

            try:
                service.create_account(
                    full_name=full_name,
                    account_type=acct_type,
                    initial_deposit=deposit_dec,
                    account_number=acct_num,
                    activate_immediately=True,
                    idempotency_key=idem_key,
                )
                summary.accounts_created += 1
            except DuplicateTransactionError:
                summary.accounts_skipped += 1


def _ensure_archive_only_accounts(
    service: BankingService,
    db_manager: DatabaseManager,
    archive_rows: list[tuple[int, dict[str, str]]],
    summary: MigrationSummary,
) -> None:
    missing_candidates: dict[str, str] = {}
    with db_manager.session() as session:
        acc_repo = AccountRepository(session)
        for _, row in archive_rows:
            acct_num = (row.get("Account_Number") or "").strip()
            if not acct_num or acct_num in missing_candidates:
                continue
            if acc_repo.get_by_account_number(acct_num) is None:
                raw_name = (row.get("Name") or "").strip()
                missing_candidates[acct_num] = raw_name or f"Legacy Account {acct_num}"

    for acct_num, full_name in missing_candidates.items():
        create_key = f"legacy-archive-account-{acct_num}"
        close_key = f"legacy-archive-account-close-{acct_num}"
        if _account_or_key_exists(db_manager, acct_num, create_key):
            continue
        service.create_account(
            full_name=full_name,
            account_type=AccountType.SAVINGS,
            initial_deposit=Decimal("0.00"),
            account_number=acct_num,
            activate_immediately=True,
            idempotency_key=create_key,
        )
        service.close_account(
            acct_num,
            reason="Legacy deleted account imported from archive",
            actor="legacy_migration",
            idempotency_key=close_key,
        )
        summary.archive_accounts_created += 1


def _resolve_archive_operation(
    row: dict[str, str],
    account_map: dict[str, BankAccountModel],
) -> tuple[TransactionTypeCode, Decimal, int | None, str | None, str] | None:
    deposit_raw = row.get("Deposit")
    withdraw_raw = row.get("Withdraw")
    transfer_raw = row.get("Transfer")
    sent_acc_raw = (row.get("Sent_acc") or "").strip()

    if not _is_empty_marker(deposit_raw):
        amount = quantize_money(deposit_raw.strip())  # type: ignore[union-attr]
        return (
            TransactionTypeCode.CASH_DEPOSIT,
            amount,
            None,
            None,
            "Legacy archive deposit",
        )
    if not _is_empty_marker(withdraw_raw):
        amount = quantize_money(withdraw_raw.strip())  # type: ignore[union-attr]
        return (
            TransactionTypeCode.CASH_WITHDRAWAL,
            amount,
            None,
            None,
            "Legacy archive withdrawal",
        )
    if not _is_empty_marker(transfer_raw):
        amount = quantize_money(transfer_raw.strip())  # type: ignore[union-attr]
        counterparty_id: int | None = None
        external_ref: str | None = None
        desc = "Legacy archive transfer"
        if not _is_empty_marker(sent_acc_raw):
            target = account_map.get(sent_acc_raw)
            if target is not None:
                counterparty_id = target.id
            else:
                external_ref = f"LEGACY:{sent_acc_raw}"
            desc = f"Legacy archive transfer to {sent_acc_raw}"
        return (
            TransactionTypeCode.INTERNAL_TRANSFER_OUT,
            amount,
            counterparty_id,
            external_ref,
            desc,
        )
    return None


def _import_archive_transactions(
    db_manager: DatabaseManager,
    archive_rows: list[tuple[int, dict[str, str]]],
    summary: MigrationSummary,
) -> None:
    if not archive_rows:
        return

    with db_manager.transaction() as session:
        acc_repo = AccountRepository(session)
        txn_repo = TransactionRepository(session)
        account_map: dict[str, BankAccountModel] = {}

        for _, row in archive_rows:
            for key in ("Account_Number", "Sent_acc"):
                candidate = (row.get(key) or "").strip()
                if candidate and not _is_empty_marker(candidate) and candidate not in account_map:
                    found = acc_repo.get_by_account_number(candidate)
                    if found is not None:
                        account_map[candidate] = found

        for line_no, row in archive_rows:
            idem_key = f"{LEGACY_ARCHIVE_IDEMPOTENCY_PREFIX}{line_no}"
            if txn_repo.get_by_idempotency_key(idem_key) is not None:
                summary.transactions_skipped += 1
                continue

            acct_num = (row.get("Account_Number") or "").strip()
            account_model = account_map.get(acct_num)
            if account_model is None:
                summary.transactions_skipped += 1
                continue

            resolved = _resolve_archive_operation(row, account_map)
            if resolved is None:
                summary.transactions_skipped += 1
                continue

            txn_type, amount_dec, counterparty_id, external_ref, desc = resolved
            created_at = _parse_legacy_timestamp(row.get("Date&Time") or "")

            txn_repo.create(
                account_id=account_model.id,
                counterparty_account_id=counterparty_id,
                external_account_ref=external_ref,
                transaction_type=txn_type,
                amount=amount_dec,
                currency=account_model.currency,
                balance_before=Decimal("0.00"),
                balance_after=Decimal("0.00"),
                status=TransactionStatus.COMPLETED,
                idempotency_key=idem_key,
                description=f"{desc} (line {line_no})",
                created_at=created_at,
            )
            summary.transactions_imported += 1

        if summary.transactions_imported > 0:
            AuditRepository(session).log(
                entity_type="legacy_migration",
                entity_id="archive",
                action=AuditAction.CREATE,
                actor="legacy_migration",
                status="SUCCESS",
                details={
                    "transactions_imported": summary.transactions_imported,
                    "transactions_skipped": summary.transactions_skipped,
                },
            )


def migrate_legacy_files(
    service: BankingService,
    db_manager: DatabaseManager,
    data_path: Path,
    archive_path: Path,
) -> MigrationSummary:
    """Idempotently import legacy data.txt accounts and archive.txt history into SQL."""
    if not data_path.exists():
        raise FileNotFoundError(f"Legacy data file not found: {data_path}")
    if not archive_path.exists():
        raise FileNotFoundError(f"Legacy archive file not found: {archive_path}")

    summary = MigrationSummary()
    _import_data_accounts(service, db_manager, data_path, summary)

    with archive_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        archive_rows = [
            (line_no, row)
            for line_no, row in enumerate(reader, start=2)
            if row and any(val and val.strip() for val in row.values())
        ]

    _ensure_archive_only_accounts(service, db_manager, archive_rows, summary)
    _import_archive_transactions(db_manager, archive_rows, summary)
    return summary


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for standalone legacy data migration."""
    parser = argparse.ArgumentParser(
        description="Migrate legacy data.txt and archive.txt into the SQL banking engine."
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="Target database URL (defaults to Settings.database_url).",
    )
    parser.add_argument(
        "--data-path",
        type=Path,
        default=PROJECT_ROOT / "data.txt",
        help="Path to legacy data.txt file.",
    )
    parser.add_argument(
        "--archive-path",
        type=Path,
        default=PROJECT_ROOT / "archive.txt",
        help="Path to legacy archive.txt file.",
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    resolved_url = args.database_url or settings.database_url
    db_manager = DatabaseManager(resolved_url)
    try:
        db_manager.create_tables()
        db_manager.seed_reference_data()
        service = BankingService(db_manager, settings)
        summary = migrate_legacy_files(
            service=service,
            db_manager=db_manager,
            data_path=args.data_path,
            archive_path=args.archive_path,
        )
        print(
            "Legacy migration completed: "
            f"accounts_created={summary.accounts_created}, "
            f"accounts_skipped={summary.accounts_skipped}, "
            f"archive_accounts_created={summary.archive_accounts_created}, "
            f"transactions_imported={summary.transactions_imported}, "
            f"transactions_skipped={summary.transactions_skipped}"
        )
    finally:
        db_manager.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
