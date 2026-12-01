"""Integration tests covering all 20 BankingService operations and authentication."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from app.core.enums import (
    AccountStatusCode,
    AccountType,
    AuditAction,
    TransactionStatus,
    TransactionTypeCode,
)
from app.core.money import quantize_money, quantize_rate
from app.database.manager import DatabaseManager
from app.exceptions.banking import (
    AccountStatusError,
    AuthenticationError,
    CurrencyConversionError,
    DuplicateTransactionError,
    InsufficientFundsError,
    RefundError,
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
    """Return a BankingService bound to an isolated temp database and clean settings."""
    return BankingService(db_manager=db_manager, settings=default_settings)


class TestAccountLifecycleAndAuth:
    def test_create_account_with_initial_deposit_pin_and_auth(
        self, service: BankingService, db_manager: DatabaseManager
    ) -> None:
        customer, account = service.create_account(
            full_name="  Nadia Mansour  ",
            account_type="savings",
            initial_deposit=Decimal("1500.00"),
            pin="4321",
            email="nadia@example.com",
            phone="+201001112223",
            minimum_balance=Decimal("100.00"),
        )

        assert customer.full_name == "Nadia Mansour"
        assert customer.email == "nadia@example.com"
        assert account.account_type == AccountType.SAVINGS
        assert account.currency == "EGP"
        assert account.balance == Decimal("1500.00")
        assert account.minimum_balance == Decimal("100.00")
        assert account.interest_rate == Decimal("0.0850")
        assert account.status == AccountStatusCode.ACTIVE

        history = service.get_transaction_history(account.account_number)
        txn_types = {txn.transaction_type for txn in history}
        assert TransactionTypeCode.ACCOUNT_CREATION in txn_types
        assert TransactionTypeCode.CASH_DEPOSIT in txn_types

        authed = service.authenticate_account(account.account_number, "4321")
        assert authed.account_number == account.account_number

        with pytest.raises(AuthenticationError):
            service.authenticate_account(account.account_number, "9999")

        _, no_pin_acct = service.create_account(
            full_name="No Pin User",
            account_type=AccountType.CURRENT,
        )
        with pytest.raises(AuthenticationError):
            service.authenticate_account(no_pin_acct.account_number, "1234")

        with db_manager.session() as session:
            audits = AuditRepository(session).list_for_entity("bank_account", account.account_number)
            actions = [(a.action, a.status) for a in audits]
            assert (AuditAction.CREATE.value, "SUCCESS") in actions
            assert (AuditAction.AUTH_SUCCESS.value, "SUCCESS") in actions
            assert (AuditAction.AUTH_FAILURE.value, "FAILED") in actions

    def test_pending_activate_suspend_and_close_lifecycle(
        self, service: BankingService
    ) -> None:
        _, account = service.create_account(
            full_name="Tariq Zaki",
            account_type=AccountType.CURRENT,
            initial_deposit=Decimal("0.00"),
            activate_immediately=False,
        )
        assert account.status == AccountStatusCode.PENDING

        with pytest.raises(AccountStatusError):
            service.deposit(account.account_number, Decimal("100.00"))

        activated = service.activate_account(account.account_number, actor="admin")
        assert activated.status == AccountStatusCode.ACTIVE

        suspended = service.suspend_account(
            account.account_number, reason="Compliance review", actor="compliance"
        )
        assert suspended.status == AccountStatusCode.SUSPENDED

        with pytest.raises(AccountStatusError):
            service.deposit(account.account_number, Decimal("50.00"))

        reactivated = service.activate_account(account.account_number, actor="compliance")
        assert reactivated.status == AccountStatusCode.ACTIVE

        closed = service.close_account(
            account.account_number, reason="Customer request", actor="customer"
        )
        assert closed.status == AccountStatusCode.CLOSED
        assert closed.closed_at is not None

        with pytest.raises(AccountStatusError):
            service.activate_account(account.account_number)

        history = service.get_transaction_history(account.account_number)
        codes = {t.transaction_type for t in history}
        assert {
            TransactionTypeCode.ACCOUNT_CREATION,
            TransactionTypeCode.ACCOUNT_ACTIVATION,
            TransactionTypeCode.ACCOUNT_SUSPENSION,
            TransactionTypeCode.ACCOUNT_CLOSURE,
        }.issubset(codes)

    def test_update_account_info_updates_customer_and_account_fields(
        self, service: BankingService
    ) -> None:
        _, account = service.create_account(
            full_name="Laila Farid",
            account_type=AccountType.SAVINGS,
            initial_deposit=Decimal("500.00"),
            pin="1111",
        )

        updated_cust, updated_acct = service.update_account_info(
            account.account_number,
            full_name="Laila Farid Hassan",
            email="laila.new@example.com",
            phone="+201112223334",
            pin="2222",
            daily_limit=Decimal("75000.00"),
            minimum_balance=Decimal("250.00"),
            interest_rate=Decimal("0.0950"),
            account_type=AccountType.CURRENT,
            actor="staff",
        )

        assert updated_cust.full_name == "Laila Farid Hassan"
        assert updated_cust.email == "laila.new@example.com"
        assert updated_cust.phone == "+201112223334"
        assert updated_acct.daily_limit == Decimal("75000.00")
        assert updated_acct.minimum_balance == Decimal("250.00")
        assert updated_acct.interest_rate == Decimal("0.0950")
        assert updated_acct.account_type == AccountType.CURRENT

        with pytest.raises(AuthenticationError):
            service.authenticate_account(account.account_number, "1111")
        assert service.authenticate_account(account.account_number, "2222").account_number == account.account_number

        history = service.get_transaction_history(account.account_number)
        assert any(t.transaction_type == TransactionTypeCode.ACCOUNT_UPDATE for t in history)

        service.withdraw(account.account_number, Decimal("250.00"))
        service.update_account_info(account.account_number, minimum_balance=Decimal("0.00"))
        service.withdraw(account.account_number, Decimal("250.00"))
        service.close_account(account.account_number)
        with pytest.raises(AccountStatusError):
            service.update_account_info(account.account_number, full_name="Blocked Edit")

        with pytest.raises(ValidationError):
            service.update_account_info(account.account_number)


class TestMonetaryOperations:
    def test_deposit_and_withdraw_with_overdraft(self, service: BankingService) -> None:
        _, acct = service.create_account(
            full_name="Karim Adel",
            account_type=AccountType.CURRENT,
            initial_deposit=Decimal("100.00"),
            overdraft_limit=Decimal("300.00"),
        )

        dep_txn = service.deposit(acct.account_number, Decimal("250.50"), description="Payroll")
        assert dep_txn.transaction_type == TransactionTypeCode.CASH_DEPOSIT
        assert dep_txn.amount == Decimal("250.50")
        assert dep_txn.balance_before == Decimal("100.00")
        assert dep_txn.balance_after == Decimal("350.50")

        wd_txn = service.withdraw(acct.account_number, Decimal("500.00"), description="ATM cash")
        assert wd_txn.transaction_type == TransactionTypeCode.CASH_WITHDRAWAL
        assert wd_txn.balance_before == Decimal("350.50")
        assert wd_txn.balance_after == Decimal("-149.50")

        inquiry = service.get_balance(acct.account_number)
        assert inquiry.balance == Decimal("-149.50")
        assert inquiry.available_balance == Decimal("150.50")

    def test_internal_transfer_same_and_cross_currency(
        self, service: BankingService
    ) -> None:
        _, src_egp = service.create_account(
            full_name="Sender EGP",
            account_type=AccountType.SAVINGS,
            initial_deposit=Decimal("2000.00"),
            currency="EGP",
        )
        _, dst_egp = service.create_account(
            full_name="Receiver EGP",
            account_type=AccountType.SAVINGS,
            initial_deposit=Decimal("500.00"),
            currency="EGP",
        )

        out_txn, in_txn = service.transfer(
            src_egp.account_number,
            dst_egp.account_number,
            Decimal("750.00"),
            description="Rent split",
        )
        assert out_txn.transaction_type == TransactionTypeCode.INTERNAL_TRANSFER_OUT
        assert in_txn.transaction_type == TransactionTypeCode.INTERNAL_TRANSFER_IN
        assert out_txn.related_transaction_id == in_txn.id
        assert in_txn.related_transaction_id == out_txn.id
        assert out_txn.balance_after == Decimal("1250.00")
        assert in_txn.balance_after == Decimal("1250.00")

        _, src_usd = service.create_account(
            full_name="Sender USD",
            account_type=AccountType.CURRENT,
            initial_deposit=Decimal("200.00"),
            currency="USD",
        )
        fx_out, fx_in = service.transfer(
            src_usd.account_number,
            dst_egp.account_number,
            Decimal("100.00"),
            description="USD to EGP transfer",
        )
        assert fx_out.amount == Decimal("100.00")
        assert fx_out.currency == "USD"
        assert fx_out.converted_amount == Decimal("4950.00")
        assert fx_out.target_currency == "EGP"
        assert fx_out.exchange_rate == Decimal("49.500000")
        assert fx_out.balance_after == Decimal("100.00")
        assert fx_in.amount == Decimal("4950.00")
        assert fx_in.currency == "EGP"
        assert fx_in.balance_after == Decimal("6200.00")

    def test_interbank_transfer_with_and_without_fee(
        self, db_manager: DatabaseManager, default_settings: Settings
    ) -> None:
        service = BankingService(db_manager=db_manager, settings=default_settings)
        _, acct = service.create_account(
            full_name="Youssef Samy",
            account_type=AccountType.CURRENT,
            initial_deposit=Decimal("2000.00"),
        )

        principal, fee = service.interbank_transfer(
            acct.account_number,
            external_bank_code="NBEG",
            external_account_ref="IBAN-990011",
            amount=Decimal("1000.00"),
            description="Supplier payment",
        )
        assert principal.transaction_type == TransactionTypeCode.INTERBANK_TRANSFER
        assert principal.amount == Decimal("1000.00")
        assert principal.balance_before == Decimal("2000.00")
        assert principal.balance_after == Decimal("1000.00")
        assert principal.external_account_ref == "NBEG:IBAN-990011"
        assert fee is not None
        assert fee.transaction_type == TransactionTypeCode.SERVICE_FEE
        assert fee.amount == Decimal("15.00")
        assert fee.balance_before == Decimal("1000.00")
        assert fee.balance_after == Decimal("985.00")
        assert fee.related_transaction_id == principal.id
        assert service.get_balance(acct.account_number).balance == Decimal("985.00")

        zero_fee_settings = Settings(
            database_url=default_settings.database_url,
            interbank_transfer_fee=Decimal("0.00"),
        )
        zero_fee_service = BankingService(db_manager=db_manager, settings=zero_fee_settings)
        principal2, fee2 = zero_fee_service.interbank_transfer(
            acct.account_number,
            external_bank_code="CIB",
            external_account_ref="ACC-77",
            amount=Decimal("100.00"),
        )
        assert principal2.balance_after == Decimal("885.00")
        assert fee2 is None


class TestInquiriesStatementsConversionInterestAndChecks:
    def test_balance_inquiry_and_history_with_optional_event_recording(
        self, service: BankingService
    ) -> None:
        _, acct = service.create_account(
            full_name="Mona Sherif",
            account_type=AccountType.SAVINGS,
            initial_deposit=Decimal("1000.00"),
        )
        service.deposit(acct.account_number, Decimal("200.00"))
        service.withdraw(acct.account_number, Decimal("50.00"))

        bal_no_event = service.get_balance(acct.account_number, record_event=False)
        assert bal_no_event.balance == Decimal("1150.00")
        assert len(service.get_transaction_history(acct.account_number)) == 4

        bal_with_event = service.get_balance(acct.account_number, record_event=True)
        assert bal_with_event.balance == Decimal("1150.00")

        deposits_only = service.get_transaction_history(
            acct.account_number,
            transaction_type=TransactionTypeCode.CASH_DEPOSIT,
            record_event=True,
        )
        assert len(deposits_only) == 2

        full_history = service.get_transaction_history(acct.account_number)
        codes = [t.transaction_type for t in full_history]
        assert TransactionTypeCode.BALANCE_INQUIRY in codes
        assert TransactionTypeCode.TRANSACTION_HISTORY in codes

        page1 = service.get_transaction_history(acct.account_number, limit=2, offset=0)
        page2 = service.get_transaction_history(acct.account_number, limit=2, offset=2)
        assert len(page1) == 2
        assert len(page2) == 2
        assert {t.transaction_uid for t in page1}.isdisjoint({t.transaction_uid for t in page2})

    def test_generate_statement_reconciles_opening_credits_debits_and_closing(
        self, service: BankingService
    ) -> None:
        _, acct = service.create_account(
            full_name="Hany Gamal",
            account_type=AccountType.SAVINGS,
            initial_deposit=Decimal("1000.00"),
        )
        service.deposit(acct.account_number, Decimal("500.00"))
        wd = service.withdraw(acct.account_number, Decimal("200.00"))
        service.deduct_service_fee(acct.account_number, Decimal("25.00"))
        service.process_refund(wd.transaction_uid, amount=Decimal("50.00"))

        stmt = service.generate_statement(acct.account_number, record_event=True)
        assert stmt.opening_balance == Decimal("0.00")
        assert stmt.total_credits == Decimal("1550.00")
        assert stmt.total_debits == Decimal("225.00")
        assert stmt.closing_balance == Decimal("1325.00")
        assert stmt.opening_balance + stmt.total_credits - stmt.total_debits == stmt.closing_balance
        assert stmt.transaction_count == len(stmt.transactions)

        # Confirm STATEMENT_GENERATION event was persisted
        history = service.get_transaction_history(
            acct.account_number, transaction_type=TransactionTypeCode.STATEMENT_GENERATION
        )
        assert len(history) == 1

        # Future empty window should preserve prior balance as opening & closing
        future_start = datetime.now(timezone.utc) + timedelta(days=2)
        future_end = future_start + timedelta(days=1)
        empty_stmt = service.generate_statement(
            acct.account_number,
            start_date=future_start,
            end_date=future_end,
            record_event=False,
        )
        assert empty_stmt.transaction_count == 0
        assert empty_stmt.opening_balance == Decimal("1325.00")
        assert empty_stmt.closing_balance == Decimal("1325.00")

        # Past end_date before any account activity with start_date=None must return 0.00
        past_end = datetime.now(timezone.utc) - timedelta(days=2)
        past_stmt = service.generate_statement(
            acct.account_number,
            start_date=None,
            end_date=past_end,
            record_event=False,
        )
        assert past_stmt.transaction_count == 0
        assert past_stmt.opening_balance == Decimal("0.00")
        assert past_stmt.closing_balance == Decimal("0.00")

    def test_convert_currency_quote_and_account_event(
        self, service: BankingService
    ) -> None:
        quote = service.convert_currency(Decimal("100.00"), "USD", "EGP")
        assert quote.original_amount == Decimal("100.00")
        assert quote.converted_amount == Decimal("4950.00")
        assert quote.exchange_rate == Decimal("49.500000")
        assert quote.transaction is None

        with pytest.raises(ValidationError):
            service.convert_currency(Decimal("50.00"), "USD", "EUR", record_event=True)

        _, acct = service.create_account(
            full_name="FX Tester",
            account_type=AccountType.CURRENT,
            initial_deposit=Decimal("500.00"),
            currency="EUR",
        )
        recorded = service.convert_currency(
            Decimal("100.00"),
            "EUR",
            "GBP",
            account_number=acct.account_number,
            record_event=True,
        )
        expected_rate = quantize_rate(Decimal("0.790000") / Decimal("0.920000"))
        assert recorded.exchange_rate == expected_rate
        assert recorded.converted_amount == quantize_money(Decimal("100.00") * expected_rate)
        assert recorded.transaction is not None
        assert recorded.transaction.transaction_type == TransactionTypeCode.CURRENCY_CONVERSION
        assert service.get_balance(acct.account_number).balance == Decimal("500.00")

    def test_calculate_and_credit_interest(self, service: BankingService) -> None:
        _, savings = service.create_account(
            full_name="Interest Saver",
            account_type=AccountType.SAVINGS,
            initial_deposit=Decimal("10000.00"),
        )
        preview = service.calculate_interest(
            savings.account_number, days=30, record_event=True
        )
        expected_interest = quantize_money(
            Decimal("10000.00") * Decimal("0.0850") * Decimal(30) / Decimal(365)
        )
        assert preview.interest_amount == expected_interest
        assert preview.projected_balance == Decimal("10000.00") + expected_interest
        assert service.get_balance(savings.account_number).balance == Decimal("10000.00")

        credit_txn = service.credit_interest(savings.account_number, days=30)
        assert credit_txn.transaction_type == TransactionTypeCode.INTEREST_CREDIT
        assert credit_txn.amount == expected_interest
        assert credit_txn.balance_after == Decimal("10000.00") + expected_interest

        history = service.get_transaction_history(savings.account_number)
        assert any(t.transaction_type == TransactionTypeCode.INTEREST_CALCULATION for t in history)

    def test_refunds_partial_full_and_reversals(self, service: BankingService) -> None:
        _, acc1 = service.create_account(
            full_name="Refund Owner",
            account_type=AccountType.SAVINGS,
            initial_deposit=Decimal("2000.00"),
        )
        _, acc2 = service.create_account(
            full_name="Recipient",
            account_type=AccountType.SAVINGS,
            initial_deposit=Decimal("500.00"),
        )

        fee_txn = service.deduct_service_fee(acc1.account_number, Decimal("200.00"))
        assert service.get_balance(acc1.account_number).balance == Decimal("1800.00")

        # Partial refund
        r1 = service.process_refund(fee_txn.transaction_uid, amount=Decimal("75.00"), reason="Partial")
        assert r1.transaction_type == TransactionTypeCode.REFUND
        assert r1.amount == Decimal("75.00")
        assert r1.related_transaction_id == fee_txn.id
        assert service.get_balance(acc1.account_number).balance == Decimal("1875.00")

        # Remaining full refund when amount=None
        r2 = service.process_refund(fee_txn.transaction_uid, reason="Remainder")
        assert r2.amount == Decimal("125.00")
        assert service.get_balance(acc1.account_number).balance == Decimal("2000.00")

        with pytest.raises(RefundError):
            service.process_refund(fee_txn.transaction_uid)

        # Single-leg deposit reversal
        dep = service.deposit(acc1.account_number, Decimal("300.00"))
        revs_dep = service.reverse_transaction(dep.transaction_uid, reason="Erroneous deposit")
        assert len(revs_dep) == 1
        assert revs_dep[0].transaction_type == TransactionTypeCode.TRANSACTION_REVERSAL
        assert revs_dep[0].balance_after == Decimal("2000.00")

        # Dual-leg transfer reversal from OUT leg
        out_t, in_t = service.transfer(
            acc1.account_number, acc2.account_number, Decimal("400.00")
        )
        revs_transfer = service.reverse_transaction(out_t.transaction_uid, reason="Misdirected")
        assert len(revs_transfer) == 2
        assert service.get_balance(acc1.account_number).balance == Decimal("2000.00")
        assert service.get_balance(acc2.account_number).balance == Decimal("500.00")

        # Dual-leg transfer reversal initiated from IN leg
        out_t2, in_t2 = service.transfer(
            acc1.account_number, acc2.account_number, Decimal("150.00")
        )
        revs_from_in = service.reverse_transaction(in_t2.transaction_uid, reason="Recipient return")
        assert len(revs_from_in) == 2
        assert service.get_balance(acc1.account_number).balance == Decimal("2000.00")
        assert service.get_balance(acc2.account_number).balance == Decimal("500.00")

        with db_manager_session_helper(service) as session:
            orig = TransactionRepository(session).get_by_uid(out_t2.transaction_uid)
            paired = TransactionRepository(session).get_by_uid(in_t2.transaction_uid)
            assert orig is not None and orig.status == TransactionStatus.REVERSED.value
            assert paired is not None and paired.status == TransactionStatus.REVERSED.value

        # Single-leg withdrawal, fee, interest credit, interbank transfer, and cross-currency reversals
        wd_rev_target = service.withdraw(acc1.account_number, Decimal("100.00"))
        service.reverse_transaction(wd_rev_target.transaction_uid)
        assert service.get_balance(acc1.account_number).balance == Decimal("2000.00")

        fee_rev_target = service.deduct_service_fee(acc1.account_number, Decimal("20.00"))
        service.reverse_transaction(fee_rev_target.transaction_uid)
        assert service.get_balance(acc1.account_number).balance == Decimal("2000.00")

        int_rev_target = service.credit_interest(acc1.account_number, days=30)
        service.reverse_transaction(int_rev_target.transaction_uid)
        assert service.get_balance(acc1.account_number).balance == Decimal("2000.00")

        ib_principal, ib_fee = service.interbank_transfer(
            acc1.account_number, "CIBEG", "EXT-4455", Decimal("100.00")
        )
        service.reverse_transaction(ib_principal.transaction_uid)
        assert ib_fee is not None
        assert service.get_balance(acc1.account_number).balance == Decimal("2000.00") - ib_fee.amount
        service.reverse_transaction(ib_fee.transaction_uid)
        assert service.get_balance(acc1.account_number).balance == Decimal("2000.00")

        _, usd_acc = service.create_account(
            "FX Reversal USD", AccountType.CURRENT, Decimal("100.00"), currency="USD"
        )
        fx_out, _ = service.transfer(usd_acc.account_number, acc2.account_number, Decimal("50.00"))
        assert service.get_balance(usd_acc.account_number).balance == Decimal("50.00")
        assert service.get_balance(acc2.account_number).balance == Decimal("500.00") + Decimal("2475.00")
        service.reverse_transaction(fx_out.transaction_uid)
        assert service.get_balance(usd_acc.account_number).balance == Decimal("100.00")
        assert service.get_balance(acc2.account_number).balance == Decimal("500.00")

    def test_validate_daily_limit_minimum_balance_and_failure_audit(
        self, service: BankingService
    ) -> None:
        _, acct = service.create_account(
            full_name="Check User",
            account_type=AccountType.SAVINGS,
            initial_deposit=Decimal("5000.00"),
            daily_limit=Decimal("3000.00"),
            minimum_balance=Decimal("1000.00"),
        )
        service.withdraw(acct.account_number, Decimal("2000.00"))

        limit_ok = service.validate_daily_limit(
            acct.account_number, Decimal("1000.00"), record_event=True
        )
        assert limit_ok.daily_used == Decimal("2000.00")
        assert limit_ok.remaining_limit == Decimal("1000.00")
        assert limit_ok.within_limit is True

        limit_fail = service.validate_daily_limit(acct.account_number, Decimal("1000.01"))
        assert limit_fail.within_limit is False

        min_ok = service.validate_minimum_balance(
            acct.account_number, Decimal("2000.00"), record_event=True
        )
        assert min_ok.projected_balance == Decimal("1000.00")
        assert min_ok.meets_minimum_balance is True

        min_fail = service.validate_minimum_balance(acct.account_number, Decimal("2000.01"))
        assert min_fail.meets_minimum_balance is False

        # Trigger InsufficientFundsError and ensure rollback + FAILED audit log persisted
        with pytest.raises(InsufficientFundsError):
            service.withdraw(acct.account_number, Decimal("9999.00"))
        assert service.get_balance(acct.account_number).balance == Decimal("3000.00")

        with db_manager_session_helper(service) as session:
            audits = AuditRepository(session).list_for_entity("bank_account", acct.account_number)
            assert any(a.status == "FAILED" for a in audits)

    def test_refund_rejects_internal_transfer_out(self, service: BankingService) -> None:
        _, src = service.create_account("Sender", AccountType.SAVINGS, Decimal("1000.00"))
        _, tgt = service.create_account("Receiver", AccountType.SAVINGS, Decimal("500.00"))
        out_txn, _ = service.transfer(src.account_number, tgt.account_number, Decimal("250.00"))

        with pytest.raises(RefundError, match="not eligible for refund"):
            service.process_refund(out_txn.transaction_uid, amount=Decimal("100.00"))

        assert service.get_balance(src.account_number).balance == Decimal("750.00")
        assert service.get_balance(tgt.account_number).balance == Decimal("750.00")

        # Internal transfers must still unwind cleanly via reverse_transaction
        revs = service.reverse_transaction(out_txn.transaction_uid, reason="Unwind via reversal")
        assert len(revs) == 2
        assert service.get_balance(src.account_number).balance == Decimal("1000.00")
        assert service.get_balance(tgt.account_number).balance == Decimal("500.00")

    def test_tiny_cross_currency_transfer_quantizing_to_zero_raises_without_debit(
        self, service: BankingService
    ) -> None:
        _, egp_acc = service.create_account(
            "Tiny EGP", AccountType.SAVINGS, Decimal("100.00"), currency="EGP"
        )
        _, usd_acc = service.create_account(
            "Tiny USD", AccountType.CURRENT, Decimal("50.00"), currency="USD"
        )

        with pytest.raises(CurrencyConversionError, match="rounds to zero"):
            service.transfer(egp_acc.account_number, usd_acc.account_number, Decimal("0.10"))

        assert service.get_balance(egp_acc.account_number).balance == Decimal("100.00")
        assert service.get_balance(usd_acc.account_number).balance == Decimal("50.00")

    def test_create_account_retries_auto_number_collision_without_masking_idempotency(
        self,
        service: BankingService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        orig_create = AccountRepository.create
        calls = 0

        def flaky_create(repo_self: AccountRepository, **kwargs: object):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise IntegrityError(
                    "INSERT INTO bank_accounts ...",
                    {},
                    Exception("duplicate key value violates unique constraint uq_bank_accounts_account_number"),
                )
            return orig_create(repo_self, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(AccountRepository, "create", flaky_create)
        _, created = service.create_account(
            full_name="Retry Winner",
            account_type=AccountType.SAVINGS,
            initial_deposit=Decimal("250.00"),
            idempotency_key="retry-idem-1",
        )
        assert calls == 2
        assert created.account_number == "100001"
        assert service.get_balance(created.account_number).balance == Decimal("250.00")

        # Idempotency IntegrityError must NEVER be retried or masked as an account_number collision
        idem_calls = 0

        def idem_collision(repo_self: AccountRepository, **kwargs: object):
            nonlocal idem_calls
            idem_calls += 1
            raise IntegrityError(
                "INSERT INTO transactions ...",
                {},
                Exception("UNIQUE constraint failed: transactions.idempotency_key"),
            )

        monkeypatch.setattr(AccountRepository, "create", orig_create)
        monkeypatch.setattr(TransactionRepository, "create", idem_collision)
        with pytest.raises(DuplicateTransactionError):
            service.create_account(
                full_name="Idem Collision",
                account_type=AccountType.SAVINGS,
                idempotency_key="retry-idem-2",
            )
        assert idem_calls == 1

    def test_reverse_internal_transfer_rejects_missing_paired_leg(
        self, service: BankingService
    ) -> None:
        _, src = service.create_account("Solo Src", AccountType.SAVINGS, Decimal("500.00"))
        with service.db_manager.transaction() as session:
            src_model = AccountRepository(session).get_by_account_number(src.account_number)
            assert src_model is not None
            orphan_out = TransactionRepository(session).create(
                account_id=src_model.id,
                transaction_type=TransactionTypeCode.INTERNAL_TRANSFER_OUT,
                amount=Decimal("100.00"),
                currency="EGP",
                balance_before=Decimal("500.00"),
                balance_after=Decimal("400.00"),
                description="Corrupted unpaired transfer out",
            )
            orphan_uid = orphan_out.transaction_uid

        with pytest.raises(TransactionReversalError, match="paired transfer leg is missing"):
            service.reverse_transaction(orphan_uid)
        assert service.get_balance(src.account_number).balance == Decimal("500.00")

    def test_non_monetary_record_event_acquires_for_update_lock(
        self,
        service: BankingService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _, acct = service.create_account(
            "Lock Check", AccountType.SAVINGS, Decimal("1000.00")
        )
        recorded_for_update: list[bool] = []
        orig_require = service._require_account

        def spy_require(acc_repo: AccountRepository, account_number: str, *, for_update: bool = False):
            recorded_for_update.append(for_update)
            return orig_require(acc_repo, account_number, for_update=for_update)

        monkeypatch.setattr(service, "_require_account", spy_require)

        service.get_balance(acct.account_number, record_event=True)
        service.get_transaction_history(acct.account_number, record_event=True)
        service.generate_statement(acct.account_number, record_event=True)
        service.calculate_interest(acct.account_number, days=30, record_event=True)
        service.validate_daily_limit(acct.account_number, Decimal("100.00"), record_event=True)
        service.validate_minimum_balance(acct.account_number, Decimal("100.00"), record_event=True)
        assert recorded_for_update == [True, True, True, True, True, True]

        recorded_for_update.clear()
        service.get_balance(acct.account_number, record_event=False)
        service.get_transaction_history(acct.account_number, record_event=False)
        service.generate_statement(acct.account_number, record_event=False)
        service.calculate_interest(acct.account_number, days=30, record_event=False)
        service.validate_daily_limit(acct.account_number, Decimal("100.00"), record_event=False)
        service.validate_minimum_balance(acct.account_number, Decimal("100.00"), record_event=False)
        assert recorded_for_update == [False, False, False, False, False, False]


def db_manager_session_helper(service: BankingService):
    """Open a read session on the service's DatabaseManager."""
    return service.db_manager.session()
