"""Integration tests for legacy data migration, BankingCLI, and main entrypoint."""

from __future__ import annotations

from decimal import Decimal
import importlib
import io
from pathlib import Path
import re

import pytest

from app.core.enums import AccountStatusCode, AccountType, TransactionTypeCode
from app.database.manager import DatabaseManager
from app.repositories.account_repository import AccountRepository
from app.repositories.transaction_repository import TransactionRepository
from app.services.banking_service import BankingService
from config.settings import Settings

ROOT_DIR = Path(__file__).resolve().parent.parent.parent


def test_migrate_legacy_files_imports_real_data_and_is_idempotent(
    db_manager: DatabaseManager,
    default_settings: Settings,
) -> None:
    """Real data.txt and archive.txt import cleanly with exact Decimals and idempotency."""
    from scripts.migrate_legacy_data import MigrationSummary, migrate_legacy_files

    service = BankingService(db_manager, default_settings)
    data_path = ROOT_DIR / "data.txt"
    archive_path = ROOT_DIR / "archive.txt"

    summary1 = migrate_legacy_files(service, db_manager, data_path, archive_path)
    assert isinstance(summary1, MigrationSummary)
    assert summary1.accounts_created == 7
    assert summary1.accounts_skipped == 0
    assert summary1.archive_accounts_created == 1
    assert summary1.transactions_imported == 32
    assert summary1.transactions_skipped == 0

    expected_accounts = {
        "1200": ("MOHAMED", AccountType.SAVINGS, Decimal("52500.00")),
        "1000": ("Omar", AccountType.SAVINGS, Decimal("6497.50")),
        "1300": ("mahmoud", AccountType.SAVINGS, Decimal("10601.00")),
        "1301": ("osama", AccountType.SAVINGS, Decimal("100.00")),
        "1302": ("mohamed", AccountType.SAVINGS, Decimal("10000.00")),
        "1303": ("hassan", AccountType.SAVINGS, Decimal("10000.00")),
        "1304": ("hassan", AccountType.SAVINGS, Decimal("600.00")),
    }

    with db_manager.session() as session:
        acc_repo = AccountRepository(session)
        txn_repo = TransactionRepository(session)

        for acct_num, (exp_name, exp_type, exp_balance) in expected_accounts.items():
            acc = acc_repo.get_by_account_number(acct_num)
            assert acc is not None, f"Missing migrated account {acct_num}"
            assert acc.customer.full_name == exp_name
            assert AccountType(acc.account_type) == exp_type
            assert acc.status_ref.code == AccountStatusCode.ACTIVE.value
            assert acc.balance == exp_balance

        archived_acc = acc_repo.get_by_account_number("1305")
        assert archived_acc is not None
        assert archived_acc.customer.full_name == "omar gad"
        assert archived_acc.status_ref.code == AccountStatusCode.CLOSED.value
        assert archived_acc.balance == Decimal("0.00")

        txns_1000 = txn_repo.list_for_account(
            acc_repo.get_by_account_number("1000").id, limit=100
        )
        # 2 creation/initial-deposit transactions + 26 archive rows for 1000
        assert len(txns_1000) == 28
        archive_txns_1000 = [
            t for t in txns_1000 if t.idempotency_key and t.idempotency_key.startswith("legacy-archive-row-")
        ]
        assert len(archive_txns_1000) == 26
        assert all(t.created_at.year == 2023 for t in archive_txns_1000)

        transfer_1000 = [
            t
            for t in archive_txns_1000
            if t.transaction_type_ref.code == TransactionTypeCode.INTERNAL_TRANSFER_OUT.value
        ]
        assert len(transfer_1000) == 2
        assert all(t.amount == Decimal("1000.50") for t in transfer_1000)
        acc_1300 = acc_repo.get_by_account_number("1300")
        assert all(t.counterparty_account_id == acc_1300.id for t in transfer_1000)

    # Re-run migration and verify full idempotency
    summary2 = migrate_legacy_files(service, db_manager, data_path, archive_path)
    assert summary2.accounts_created == 0
    assert summary2.accounts_skipped == 7
    assert summary2.archive_accounts_created == 0
    assert summary2.transactions_imported == 0
    assert summary2.transactions_skipped == 32

    for acct_num, (_, _, exp_balance) in expected_accounts.items():
        inquiry = service.get_balance(acct_num)
        assert inquiry.balance == exp_balance


def test_migrate_legacy_files_normalizes_current_accounts(
    tmp_path: Path,
    db_manager: DatabaseManager,
    default_settings: Settings,
) -> None:
    """Legacy CSV rows with 'c'/'C' account types map cleanly to CURRENT."""
    from scripts.migrate_legacy_data import migrate_legacy_files

    data_file = tmp_path / "data.txt"
    archive_file = tmp_path / "archive.txt"
    data_file.write_text(
        "account_number,name,account_type,deposit\n"
        "2001, Alice Smith ,c,1500.25\n"
        "2002,Bob Jones,C,0\n",
        encoding="utf-8",
    )
    archive_file.write_text(
        "Account_Number,Name,Date&Time,Deposit,Withdraw,Transfer,Sent_acc\n",
        encoding="utf-8",
    )

    service = BankingService(db_manager, default_settings)
    summary = migrate_legacy_files(service, db_manager, data_file, archive_file)
    assert summary.accounts_created == 2
    assert summary.transactions_imported == 0

    acc1 = service.get_balance("2001")
    acc2 = service.get_balance("2002")
    assert acc1.account_type == AccountType.CURRENT
    assert acc1.balance == Decimal("1500.25")
    assert acc2.account_type == AccountType.CURRENT
    assert acc2.balance == Decimal("0.00")


def test_banking_cli_signup_login_operations_and_error_recovery(
    db_manager: DatabaseManager,
    default_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """BankingCLI handles sign up, login, inquiry, deposit, FX conversion, errors, and exit."""
    from app.cli.interface import BankingCLI

    service = BankingService(db_manager, default_settings)
    cli = BankingCLI(service)

    # Step 1: Sign up + main menu currency conversion + invalid menu choice + exit
    signup_stream = io.StringIO(
        "\n".join(
            [
                "99",  # invalid main menu choice
                "1",  # Sign up
                "Alice Tester",
                "S",
                "1000.00",
                "EGP",
                "1234",  # PIN
                "alice@example.com",
                "",  # skip phone
                "3",  # Currency conversion from main menu
                "100",
                "USD",
                "EGP",
                "5",  # Exit
            ]
        )
        + "\n"
    )
    monkeypatch.setattr("sys.stdin", signup_stream)
    cli.run()
    out1 = capsys.readouterr().out
    assert "Please enter a valid choice" in out1 or "Invalid choice" in out1
    assert "4950.00" in out1

    match = re.search(r"Account Number\s*:\s*(\d+)", out1)
    assert match is not None, f"Could not find created account number in:\n{out1}"
    created_acct = match.group(1)

    # Step 2: Failed login (wrong PIN), then successful login, balance, deposit, error withdrawal, FX, return, exit
    session_stream = io.StringIO(
        "\n".join(
            [
                "2",  # Log in
                created_acct,
                "9999",  # wrong PIN -> graceful AuthenticationError
                "2",  # Log in
                created_acct,
                "1234",  # valid PIN
                "1",  # Balance Inquiry
                "3",  # Deposit
                "250.50",
                "CLI deposit",
                "2",  # Withdraw
                "999999.00",  # exceeds balance -> graceful InsufficientFundsError
                "",  # optional description
                "9",  # Currency conversion (logged-in, records event)
                "10",
                "USD",
                "EGP",
                "15",  # Validate daily limit
                "500",
                "16",  # Validate minimum balance
                "100",
                "10",  # Calculate interest
                "30",
                "19",  # Return to main menu
                "5",  # Exit
            ]
        )
        + "\n"
    )
    monkeypatch.setattr("sys.stdin", session_stream)
    cli.run()
    out2 = capsys.readouterr().out
    assert "1000.00" in out2
    assert "1250.50" in out2
    assert "495.00" in out2
    assert "AUTHENTICATION_ERROR" in out2 or "Invalid account number or PIN" in out2
    assert "INSUFFICIENT_FUNDS" in out2 or "Insufficient funds" in out2

    final_balance = service.get_balance(created_acct)
    assert final_balance.balance == Decimal("1250.50")


def test_main_entrypoint_cli_flags_and_maincode_wrapper(
    temp_db_url: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """main.main supports --init-db and --migrate-legacy, and maincode imports cleanly."""
    import main
    import maincode

    assert hasattr(maincode, "main")

    rc_init = main.main(["--init-db", "--database-url", temp_db_url])
    assert rc_init == 0

    rc_mig = main.main(
        [
            "--migrate-legacy",
            "--database-url",
            temp_db_url,
            "--data-path",
            str(ROOT_DIR / "data.txt"),
            "--archive-path",
            str(ROOT_DIR / "archive.txt"),
        ]
    )
    assert rc_mig == 0
    output = capsys.readouterr().out
    assert "7" in output

    # Reloading maincode does not hang or execute main loop at import time
    reloaded = importlib.reload(maincode)
    assert reloaded.main is main.main


def test_banking_cli_extended_operations_admin_and_eof(
    db_manager: DatabaseManager,
    default_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """BankingCLI exposes transfers, statements, interest, fees, refunds, reversals, admin, and EOF exit."""
    from app.cli.interface import BankingCLI

    service = BankingService(db_manager, default_settings)
    _, acc1 = service.create_account(
        full_name="Primary User",
        account_type=AccountType.SAVINGS,
        initial_deposit=Decimal("2000.00"),
        pin="4321",
    )
    _, acc2 = service.create_account(
        full_name="Target User",
        account_type=AccountType.CURRENT,
        initial_deposit=Decimal("500.00"),
        pin="5678",
    )
    fee_txn = service.deduct_service_fee(acc1.account_number, Decimal("25.00"))
    dep_txn = service.deposit(acc1.account_number, Decimal("100.00"))

    cli = BankingCLI(service)
    stream = io.StringIO(
        "\n".join(
            [
                "2",  # Log in
                acc1.account_number,
                "4321",
                "2",  # Withdraw
                "100.00",
                "ATM",
                "4",  # Internal transfer
                acc2.account_number,
                "200.00",
                "Rent",
                "8",  # Interbank transfer
                "CIB",
                "EG12345",
                "100.00",
                "Wire",
                "6",  # Transaction history
                "5",
                "7",  # Account statement
                "10",
                "11",  # Credit interest
                "30",
                "12",  # Deduct service fee
                "10.00",
                "Paper fee",
                "13",  # Process refund
                fee_txn.transaction_uid,
                "25.00",
                "Fee waiver",
                "14",  # Reverse transaction
                dep_txn.transaction_uid,
                "Duplicate deposit",
                "17",  # Update account info
                "Primary Updated",
                "",  # email
                "",  # phone
                "",  # pin
                "",  # daily limit
                "",  # min balance
                "",  # account type
                "18",  # Suspend account
                "User request",
                "19",  # Return to main menu
                "4",  # Account Administration
                "1",  # Activate account
                acc1.account_number,
                "3",  # Set PIN via admin (requires current PIN because one is configured)
                acc1.account_number,
                "4321",
                "2468",
                "4",  # Back to main menu
                "20",  # Invalid main menu choice -> non-crash
                "5",  # Exit
            ]
        )
        + "\n"
    )
    monkeypatch.setattr("sys.stdin", stream)
    cli.run()
    output = capsys.readouterr().out
    assert "Withdrawal successful" in output
    assert "Transfer complete" in output
    assert "Interbank transfer sent" in output
    assert "Statement for Primary User" in output
    assert "Interest credited" in output
    assert "Service fee deducted" in output
    assert "Refund processed" in output
    assert "Reversed leg created" in output
    assert "Primary Updated" in output
    assert f"Account {acc1.account_number} is now ACTIVE." in output
    assert f"PIN updated for account {acc1.account_number}." in output

    # Verify close account & EOF graceful termination
    _, zero_acc = service.create_account(
        full_name="Closing User",
        account_type=AccountType.CURRENT,
        initial_deposit=Decimal("0.00"),
        pin="1111",
    )
    eof_stream = io.StringIO(
        "\n".join(
            [
                "2",
                zero_acc.account_number,
                "1111",
                "5",  # Close account (returns to main menu)
                "Done",
                # Truncated stream -> EOFError handled cleanly
            ]
        )
        + "\n"
    )
    monkeypatch.setattr("sys.stdin", eof_stream)
    cli.run()
    eof_out = capsys.readouterr().out
    assert f"Account {zero_acc.account_number} has been CLOSED." in eof_out
    assert "Exiting Bank System Management Engine." in eof_out
    assert service.get_balance(zero_acc.account_number).status == AccountStatusCode.CLOSED


def test_banking_cli_rejects_unauthenticated_pin_overwrite_and_cross_account_ops(
    db_manager: DatabaseManager,
    default_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI blocks unauthenticated PIN overwrites and cross-account refund/reversal."""
    from app.cli.interface import BankingCLI

    service = BankingService(db_manager, default_settings)
    _, owner_acc = service.create_account(
        full_name="Owner User",
        account_type=AccountType.SAVINGS,
        initial_deposit=Decimal("1000.00"),
        pin="1234",
    )
    _, other_acc = service.create_account(
        full_name="Other User",
        account_type=AccountType.SAVINGS,
        initial_deposit=Decimal("1000.00"),
        pin="5678",
    )
    _, legacy_no_pin = service.create_account(
        full_name="Legacy User",
        account_type=AccountType.SAVINGS,
        initial_deposit=Decimal("500.00"),
        pin=None,
    )
    other_fee = service.deduct_service_fee(other_acc.account_number, Decimal("50.00"))
    other_dep = service.deposit(other_acc.account_number, Decimal("200.00"))

    cli = BankingCLI(service)
    stream = io.StringIO(
        "\n".join(
            [
                "4",  # Account Administration
                "3",  # Attempt overwrite on owner_acc with wrong current PIN
                owner_acc.account_number,
                "9999",
                "3",  # Initial PIN setup allowed on PIN-less legacy account
                legacy_no_pin.account_number,
                "7777",
                "4",  # Back to main menu
                "2",  # Log in as owner_acc (still PIN 1234)
                owner_acc.account_number,
                "1234",
                "13",  # Attempt refund of other_acc's fee UID
                other_fee.transaction_uid,
                "14",  # Attempt reversal of other_acc's deposit UID
                other_dep.transaction_uid,
                "19",  # Return to main menu
                "5",  # Exit
            ]
        )
        + "\n"
    )
    monkeypatch.setattr("sys.stdin", stream)
    cli.run()
    out = capsys.readouterr().out

    assert "AUTHENTICATION_ERROR" in out
    assert f"PIN updated for account {legacy_no_pin.account_number}." in out
    assert f"Transaction {other_fee.transaction_uid} does not belong to account {owner_acc.account_number}." in out
    assert f"Transaction {other_dep.transaction_uid} does not belong to account {owner_acc.account_number}." in out

    # Original PINs and other account's balance remain intact
    assert service.authenticate_account(owner_acc.account_number, "1234").account_number == owner_acc.account_number
    assert service.authenticate_account(legacy_no_pin.account_number, "7777").account_number == legacy_no_pin.account_number
    assert service.get_balance(other_acc.account_number).balance == Decimal("1150.00")
    assert service.get_balance(owner_acc.account_number).balance == Decimal("1000.00")


def test_legacy_archive_rows_cannot_be_refunded_or_reversed_against_live_balances(
    db_manager: DatabaseManager,
    default_settings: Settings,
) -> None:
    from app.exceptions.banking import RefundError, TransactionReversalError
    from scripts.migrate_legacy_data import migrate_legacy_files

    service = BankingService(db_manager, default_settings)
    migrate_legacy_files(
        service,
        db_manager,
        ROOT_DIR / "data.txt",
        ROOT_DIR / "archive.txt",
    )

    before_1000 = service.get_balance("1000").balance
    before_1300 = service.get_balance("1300").balance

    with db_manager.session() as session:
        acc_1000 = AccountRepository(session).get_by_account_number("1000")
        assert acc_1000 is not None
        txns = TransactionRepository(session).list_for_account(acc_1000.id, limit=100)
        archive_txns = [
            t
            for t in txns
            if t.idempotency_key and t.idempotency_key.startswith("legacy-archive-row-")
        ]
        archive_withdrawal = next(
            t
            for t in archive_txns
            if t.transaction_type_ref.code == TransactionTypeCode.CASH_WITHDRAWAL.value
        )
        archive_deposit = next(
            t
            for t in archive_txns
            if t.transaction_type_ref.code == TransactionTypeCode.CASH_DEPOSIT.value
        )
        archive_transfer = next(
            t
            for t in archive_txns
            if t.transaction_type_ref.code == TransactionTypeCode.INTERNAL_TRANSFER_OUT.value
        )

    with pytest.raises(RefundError, match="Legacy archive"):
        service.process_refund(archive_withdrawal.transaction_uid, amount=Decimal("10.00"))

    for legacy_txn in (archive_deposit, archive_withdrawal, archive_transfer):
        with pytest.raises(TransactionReversalError, match="Legacy archive"):
            service.reverse_transaction(legacy_txn.transaction_uid)

    assert service.get_balance("1000").balance == before_1000
    assert service.get_balance("1300").balance == before_1300

