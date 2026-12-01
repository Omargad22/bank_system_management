"""Boundary, error-handling, idempotency, atomic rollback, and concurrency tests."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import threading

import pytest

from app.core.enums import AccountStatusCode, AccountType
from app.database.manager import DatabaseManager
from app.exceptions.banking import (
    AccountNotFoundError,
    AccountStatusError,
    BankingError,
    CurrencyConversionError,
    DuplicateTransactionError,
    InsufficientFundsError,
    LimitExceededError,
    MinimumBalanceError,
    TransactionNotFoundError,
    TransactionReversalError,
    ValidationError,
)
from app.repositories.account_repository import AccountRepository
from app.repositories.audit_repository import AuditRepository
from app.repositories.transaction_repository import TransactionRepository
from app.services.banking_service import BankingService
from config.settings import Settings


@pytest.fixture
def service(db_manager: DatabaseManager, default_settings: Settings) -> BankingService:
    """Return a BankingService wired to an isolated test DatabaseManager."""
    return BankingService(db_manager=db_manager, settings=default_settings)


class TestBoundaryAndInputErrors:
    @pytest.mark.parametrize("bad_amount", [0, Decimal("0.00"), -10, "-0.01", "NaN", float("inf")])
    def test_zero_and_negative_amounts_rejected(
        self, service: BankingService, bad_amount
    ) -> None:
        _, a1 = service.create_account("Tester One", AccountType.SAVINGS, Decimal("1000.00"))
        _, a2 = service.create_account("Tester Two", AccountType.SAVINGS, Decimal("500.00"))

        with pytest.raises(ValidationError):
            service.deposit(a1.account_number, bad_amount)
        with pytest.raises(ValidationError):
            service.withdraw(a1.account_number, bad_amount)
        with pytest.raises(ValidationError):
            service.transfer(a1.account_number, a2.account_number, bad_amount)
        with pytest.raises(ValidationError):
            service.interbank_transfer(a1.account_number, "CIB", "EXT-1", bad_amount)
        with pytest.raises(ValidationError):
            service.deduct_service_fee(a1.account_number, bad_amount)
        with pytest.raises((ValidationError, CurrencyConversionError)):
            service.convert_currency(bad_amount, "USD", "EGP")
        with pytest.raises(ValidationError):
            service.validate_daily_limit(a1.account_number, bad_amount)
        with pytest.raises(ValidationError):
            service.validate_minimum_balance(a1.account_number, bad_amount)

    def test_negative_initial_deposit_and_float_drift_avoidance(
        self, service: BankingService
    ) -> None:
        with pytest.raises(ValidationError):
            service.create_account("Bad Initial", AccountType.SAVINGS, Decimal("-1.00"))

        _, acct = service.create_account("Float Safe", AccountType.SAVINGS, Decimal("0.00"))
        service.deposit(acct.account_number, 0.1)
        service.deposit(acct.account_number, 0.2)
        assert service.get_balance(acct.account_number).balance == Decimal("0.30")

    def test_extremely_large_decimal_amounts_preserve_exact_precision(
        self, service: BankingService
    ) -> None:
        huge = Decimal("999999999999.99")
        _, a1 = service.create_account(
            "Whale One",
            AccountType.CURRENT,
            initial_deposit=huge,
            daily_limit=Decimal("9999999999999.99"),
        )
        _, a2 = service.create_account(
            "Whale Two",
            AccountType.CURRENT,
            initial_deposit=Decimal("0.01"),
            daily_limit=Decimal("9999999999999.99"),
        )

        service.transfer(a1.account_number, a2.account_number, Decimal("0.01"))
        service.transfer(a2.account_number, a1.account_number, Decimal("0.02"))
        assert service.get_balance(a1.account_number).balance == Decimal("1000000000000.00")
        assert service.get_balance(a2.account_number).balance == Decimal("0.00")

    def test_invalid_and_nonexistent_account_numbers(self, service: BankingService) -> None:
        for bad_num in ("", "   "):
            with pytest.raises(ValidationError):
                service.get_balance(bad_num)

        with pytest.raises(AccountNotFoundError):
            service.get_balance("999999")
        with pytest.raises(AccountNotFoundError):
            service.deposit("999999", Decimal("10.00"))
        with pytest.raises(AccountNotFoundError):
            service.withdraw("999999", Decimal("10.00"))

    def test_insufficient_funds_limits_and_minimum_balance_violations(
        self, service: BankingService
    ) -> None:
        _, acct = service.create_account(
            full_name="Rules Account",
            account_type=AccountType.SAVINGS,
            initial_deposit=Decimal("1000.00"),
            minimum_balance=Decimal("200.00"),
            daily_limit=Decimal("700.00"),
        )

        # Exceeds available balance
        with pytest.raises(InsufficientFundsError):
            service.withdraw(acct.account_number, Decimal("1000.01"))

        # Interbank fee pushes total over balance (990 + 15 = 1005 > 1000)
        with pytest.raises(InsufficientFundsError):
            service.interbank_transfer(acct.account_number, "NBE", "EXT-1", Decimal("990.00"))

        # Violates minimum balance (1000 - 850 = 150 < 200)
        service.update_account_info(acct.account_number, daily_limit=Decimal("5000.00"))
        with pytest.raises(MinimumBalanceError):
            service.withdraw(acct.account_number, Decimal("850.00"))

        # Cumulative daily limit violation across withdrawal + transfer
        service.update_account_info(
            acct.account_number,
            daily_limit=Decimal("500.00"),
            minimum_balance=Decimal("0.00"),
        )
        service.withdraw(acct.account_number, Decimal("300.00"))
        _, other = service.create_account("Other", AccountType.SAVINGS, Decimal("0.00"))
        with pytest.raises(LimitExceededError):
            service.transfer(acct.account_number, other.account_number, Decimal("200.01"))

        assert service.get_balance(acct.account_number).balance == Decimal("700.00")

    def test_closure_with_balance_and_same_account_transfer_rejected(
        self, service: BankingService
    ) -> None:
        _, acct = service.create_account("Non Zero", AccountType.SAVINGS, Decimal("50.00"))

        with pytest.raises(AccountStatusError):
            service.close_account(acct.account_number)

        with pytest.raises(ValidationError):
            service.transfer(acct.account_number, acct.account_number, Decimal("10.00"))

        assert service.get_balance(acct.account_number).balance == Decimal("50.00")

    def test_non_active_accounts_reject_monetary_and_refund_operations(
        self, service: BankingService
    ) -> None:
        _, active_acc = service.create_account("Active Peer", AccountType.SAVINGS, Decimal("500.00"))
        _, pending_acc = service.create_account(
            "Pending User", AccountType.SAVINGS, Decimal("100.00"), activate_immediately=False
        )
        _, suspended_acc = service.create_account("Suspended User", AccountType.SAVINGS, Decimal("200.00"))
        _, closed_acc = service.create_account("Closed User", AccountType.SAVINGS, Decimal("0.00"))
        closed_result = service.close_account(closed_acc.account_number)
        assert closed_result.status == AccountStatusCode.CLOSED
        fee_txn = service.deduct_service_fee(suspended_acc.account_number, Decimal("10.00"))
        service.suspend_account(suspended_acc.account_number, reason="Hold")

        for blocked in (
            pending_acc.account_number,
            suspended_acc.account_number,
            closed_acc.account_number,
        ):
            with pytest.raises(AccountStatusError):
                service.withdraw(blocked, Decimal("10.00"))
            with pytest.raises(AccountStatusError):
                service.transfer(blocked, active_acc.account_number, Decimal("10.00"))
            with pytest.raises(AccountStatusError):
                service.transfer(active_acc.account_number, blocked, Decimal("10.00"))
            with pytest.raises(AccountStatusError):
                service.interbank_transfer(blocked, "CIB", "EXT-9", Decimal("10.00"))
            with pytest.raises(AccountStatusError):
                service.deduct_service_fee(blocked, Decimal("5.00"))
            with pytest.raises(AccountStatusError):
                service.credit_interest(blocked, days=30)

        with pytest.raises(AccountStatusError):
            service.process_refund(fee_txn.transaction_uid, Decimal("5.00"))
        with pytest.raises(AccountStatusError):
            service.reverse_transaction(fee_txn.transaction_uid)

    def test_unsupported_currency_invalid_days_and_missing_transaction_uid(
        self, service: BankingService
    ) -> None:
        _, acct = service.create_account("Check Params", AccountType.SAVINGS, Decimal("500.00"))
        with pytest.raises(CurrencyConversionError):
            service.convert_currency(Decimal("10.00"), "USD", "XYZ")
        for bad_days in (0, -3, True):
            with pytest.raises(ValidationError):
                service.calculate_interest(acct.account_number, days=bad_days)
            with pytest.raises(ValidationError):
                service.credit_interest(acct.account_number, days=bad_days)
        with pytest.raises(TransactionNotFoundError):
            service.process_refund("nonexistent-uid-123")
        with pytest.raises(TransactionNotFoundError):
            service.reverse_transaction("nonexistent-uid-123")


class TestIdempotencyRollbackAndReversalEdgeCases:
    def test_duplicate_idempotency_keys_prevent_double_execution(
        self, service: BankingService
    ) -> None:
        _, a1 = service.create_account(
            "Idem One",
            AccountType.SAVINGS,
            initial_deposit=Decimal("1000.00"),
            idempotency_key="idem-create-1",
        )
        with pytest.raises(DuplicateTransactionError):
            service.create_account(
                "Idem One Duplicate",
                AccountType.SAVINGS,
                initial_deposit=Decimal("1000.00"),
                idempotency_key="idem-create-1",
            )

        service.deposit(a1.account_number, Decimal("200.00"), idempotency_key="idem-dep-1")
        with pytest.raises(DuplicateTransactionError):
            service.deposit(a1.account_number, Decimal("200.00"), idempotency_key="idem-dep-1")
        assert service.get_balance(a1.account_number).balance == Decimal("1200.00")

        service.withdraw(a1.account_number, Decimal("100.00"), idempotency_key="idem-wd-1")
        with pytest.raises(DuplicateTransactionError):
            service.withdraw(a1.account_number, Decimal("100.00"), idempotency_key="idem-wd-1")
        assert service.get_balance(a1.account_number).balance == Decimal("1100.00")

        _, a2 = service.create_account("Idem Two", AccountType.SAVINGS, Decimal("100.00"))
        service.transfer(
            a1.account_number, a2.account_number, Decimal("300.00"), idempotency_key="idem-xfer-1"
        )
        with pytest.raises(DuplicateTransactionError):
            service.transfer(
                a1.account_number, a2.account_number, Decimal("300.00"), idempotency_key="idem-xfer-1"
            )
        assert service.get_balance(a1.account_number).balance == Decimal("800.00")
        assert service.get_balance(a2.account_number).balance == Decimal("400.00")

    def test_transfer_to_nonexistent_account_rolls_back_atomically(
        self, service: BankingService
    ) -> None:
        _, src = service.create_account("Atomic Sender", AccountType.SAVINGS, Decimal("500.00"))
        before_count = len(service.get_transaction_history(src.account_number))

        with pytest.raises(AccountNotFoundError):
            service.transfer(src.account_number, "999888", Decimal("100.00"))

        assert service.get_balance(src.account_number).balance == Decimal("500.00")
        assert len(service.get_transaction_history(src.account_number)) == before_count

    def test_simulated_mid_transfer_db_failure_rolls_back_completely(
        self, service: BankingService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, src = service.create_account("Fail Sender", AccountType.SAVINGS, Decimal("1000.00"))
        _, dst = service.create_account("Fail Receiver", AccountType.SAVINGS, Decimal("500.00"))
        src_txns_before = len(service.get_transaction_history(src.account_number))
        dst_txns_before = len(service.get_transaction_history(dst.account_number))

        original_create = TransactionRepository.create
        call_count = 0

        def _failing_second_leg(self, *args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise RuntimeError("Simulated mid-transfer DB failure")
            return original_create(self, *args, **kwargs)

        monkeypatch.setattr(TransactionRepository, "create", _failing_second_leg)

        with pytest.raises(RuntimeError, match="Simulated mid-transfer DB failure"):
            service.transfer(src.account_number, dst.account_number, Decimal("250.00"))

        monkeypatch.undo()
        assert service.get_balance(src.account_number).balance == Decimal("1000.00")
        assert service.get_balance(dst.account_number).balance == Decimal("500.00")
        assert len(service.get_transaction_history(src.account_number)) == src_txns_before
        assert len(service.get_transaction_history(dst.account_number)) == dst_txns_before

        # Also simulate failure on second account balance update
        original_update = AccountRepository.update_balance_optimistic
        update_calls = 0

        def _failing_second_balance_update(self, account_model, new_balance):
            nonlocal update_calls
            update_calls += 1
            if update_calls == 2:
                raise RuntimeError("Simulated balance update failure")
            return original_update(self, account_model, new_balance)

        monkeypatch.setattr(
            AccountRepository, "update_balance_optimistic", _failing_second_balance_update
        )

        with pytest.raises(RuntimeError, match="Simulated balance update failure"):
            service.transfer(src.account_number, dst.account_number, Decimal("100.00"))

        monkeypatch.undo()
        assert service.get_balance(src.account_number).balance == Decimal("1000.00")
        assert service.get_balance(dst.account_number).balance == Decimal("500.00")

        with service.db_manager.session() as session:
            audits = AuditRepository(session).list_for_entity("bank_account", src.account_number)
            assert any(a.status == "FAILED" for a in audits)

    def test_reversal_edge_cases(self, service: BankingService) -> None:
        _, a1 = service.create_account("Rev One", AccountType.SAVINGS, Decimal("1000.00"))
        _, a2 = service.create_account("Rev Two", AccountType.SAVINGS, Decimal("100.00"))

        # Reversing already-reversed transaction
        dep = service.deposit(a1.account_number, Decimal("100.00"))
        service.reverse_transaction(dep.transaction_uid)
        with pytest.raises(TransactionReversalError):
            service.reverse_transaction(dep.transaction_uid)

        # Reversing non-reversible transaction type
        bal_txn = [
            t
            for t in service.get_transaction_history(a1.account_number)
            if t.transaction_type.value == "ACCOUNT_CREATION"
        ][0]
        with pytest.raises(TransactionReversalError):
            service.reverse_transaction(bal_txn.transaction_uid)

        # Reversing a transfer when recipient spent the funds (would go negative)
        out_t, _ = service.transfer(a1.account_number, a2.account_number, Decimal("400.00"))
        service.withdraw(a2.account_number, Decimal("450.00"))  # a2 now has 50.00
        with pytest.raises(InsufficientFundsError):
            service.reverse_transaction(out_t.transaction_uid)
        # Sender & recipient remain unchanged on failed reversal
        assert service.get_balance(a1.account_number).balance == Decimal("600.00")
        assert service.get_balance(a2.account_number).balance == Decimal("50.00")

        # Reversing transaction that already has a partial refund
        wd = service.withdraw(a1.account_number, Decimal("200.00"))
        service.process_refund(wd.transaction_uid, Decimal("50.00"))
        with pytest.raises(TransactionReversalError):
            service.reverse_transaction(wd.transaction_uid)


class TestConcurrencySafety:
    def test_concurrent_withdrawals_never_overdraw_or_lose_updates(
        self, service: BankingService
    ) -> None:
        _, acct = service.create_account(
            full_name="Contended Account",
            account_type=AccountType.SAVINGS,
            initial_deposit=Decimal("500.00"),
            daily_limit=Decimal("10000.00"),
        )

        barrier = threading.Barrier(10)
        results: list[str] = []
        lock = threading.Lock()

        def _worker() -> None:
            barrier.wait(timeout=5)
            try:
                service.withdraw(acct.account_number, Decimal("100.00"))
                outcome = "OK"
            except InsufficientFundsError:
                outcome = "INSUFFICIENT"
            with lock:
                results.append(outcome)

        with ThreadPoolExecutor(max_workers=10) as pool:
            futures = [pool.submit(_worker) for _ in range(10)]
            for fut in futures:
                fut.result()

        assert results.count("OK") == 5
        assert results.count("INSUFFICIENT") == 5
        assert service.get_balance(acct.account_number).balance == Decimal("0.00")

    def test_concurrent_bidirectional_transfers_conserve_total_money(
        self, service: BankingService
    ) -> None:
        accounts = [
            service.create_account(
                full_name=f"Concurrent User {idx}",
                account_type=AccountType.SAVINGS,
                initial_deposit=Decimal("2500.00"),
                daily_limit=Decimal("100000.00"),
            )[1].account_number
            for idx in range(4)
        ]

        initial_total = Decimal("10000.00")
        barrier = threading.Barrier(12)
        errors: list[Exception] = []
        withdrawn_total = Decimal("0.00")
        lock = threading.Lock()

        def _worker(worker_id: int) -> None:
            nonlocal withdrawn_total
            barrier.wait(timeout=5)
            for step in range(8):
                src = accounts[(worker_id + step) % 4]
                dst = accounts[(worker_id + step + 1) % 4]
                try:
                    if step % 3 == 0:
                        service.withdraw(src, Decimal("25.00"))
                        with lock:
                            withdrawn_total += Decimal("25.00")
                    else:
                        service.transfer(src, dst, Decimal("50.00"))
                except BankingError:
                    pass
                except Exception as exc:  # pragma: no cover - must never occur
                    with lock:
                        errors.append(exc)

        with ThreadPoolExecutor(max_workers=12) as pool:
            futures = [pool.submit(_worker, idx) for idx in range(12)]
            for fut in futures:
                fut.result()

        assert errors == []
        final_balances = [service.get_balance(num).balance for num in accounts]
        assert all(bal >= Decimal("0.00") for bal in final_balances)
        assert sum(final_balances) + withdrawn_total == initial_total

    def test_concurrent_duplicate_idempotency_key_executes_exactly_once(
        self, service: BankingService
    ) -> None:
        _, acct = service.create_account("Idem Race", AccountType.SAVINGS, Decimal("1000.00"))
        barrier = threading.Barrier(8)
        outcomes: list[str] = []
        lock = threading.Lock()

        def _worker() -> None:
            barrier.wait(timeout=5)
            try:
                service.deposit(acct.account_number, Decimal("250.00"), idempotency_key="race-key-1")
                outcome = "OK"
            except DuplicateTransactionError:
                outcome = "DUP"
            with lock:
                outcomes.append(outcome)

        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(_worker) for _ in range(8)]
            for fut in futures:
                fut.result()

        assert outcomes.count("OK") == 1
        assert outcomes.count("DUP") == 7
        assert service.get_balance(acct.account_number).balance == Decimal("1250.00")
