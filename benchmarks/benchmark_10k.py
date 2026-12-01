"""10,000-transaction workload benchmark and ledger consistency audit."""

from __future__ import annotations

import argparse
from collections import Counter, deque
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
import math
from pathlib import Path
import random
import tempfile
import time

from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from app.core.enums import AccountType
from app.core.money import quantize_money
from app.database.manager import DatabaseManager
from app.exceptions.banking import BankingError
from app.models.orm import (
    AccountStatusModel,
    AuditLogModel,
    BankAccountModel,
    CustomerModel,
    TransactionModel,
    TransactionTypeModel,
)
from app.services.banking_service import BankingService
from config.settings import Settings

ALL_20_OPERATIONS: tuple[str, ...] = (
    "ACCOUNT_CREATION",
    "ACCOUNT_CLOSURE",
    "ACCOUNT_ACTIVATION",
    "ACCOUNT_SUSPENSION",
    "CASH_DEPOSIT",
    "CASH_WITHDRAWAL",
    "INTERNAL_TRANSFER",
    "INTERBANK_TRANSFER",
    "BALANCE_INQUIRY",
    "TRANSACTION_HISTORY",
    "STATEMENT_GENERATION",
    "CURRENCY_CONVERSION",
    "INTEREST_CALCULATION",
    "INTEREST_CREDIT",
    "SERVICE_FEE",
    "REFUND",
    "TRANSACTION_REVERSAL",
    "DAILY_LIMIT_VALIDATION",
    "MINIMUM_BALANCE_VALIDATION",
    "ACCOUNT_UPDATE",
)

_OPERATION_WEIGHTS: tuple[tuple[str, float], ...] = (
    ("ACCOUNT_CREATION", 2.0),
    ("ACCOUNT_CLOSURE", 1.0),
    ("ACCOUNT_ACTIVATION", 1.5),
    ("ACCOUNT_SUSPENSION", 1.5),
    ("CASH_DEPOSIT", 18.0),
    ("CASH_WITHDRAWAL", 16.0),
    ("INTERNAL_TRANSFER", 16.0),
    ("INTERBANK_TRANSFER", 7.0),
    ("BALANCE_INQUIRY", 8.0),
    ("TRANSACTION_HISTORY", 6.0),
    ("STATEMENT_GENERATION", 4.0),
    ("CURRENCY_CONVERSION", 4.0),
    ("INTEREST_CALCULATION", 3.0),
    ("INTEREST_CREDIT", 2.5),
    ("SERVICE_FEE", 2.5),
    ("REFUND", 2.0),
    ("TRANSACTION_REVERSAL", 2.0),
    ("DAILY_LIMIT_VALIDATION", 1.5),
    ("MINIMUM_BALANCE_VALIDATION", 1.5),
    ("ACCOUNT_UPDATE", 2.0),
)

_SUPPORTED_CURRENCIES: tuple[str, ...] = ("EGP", "USD", "EUR", "GBP", "SAR")
_EXTERNAL_BANKS: tuple[str, ...] = ("CIBEG", "NBEG", "HSBC", "QNBAL", "ADIB")


@dataclass(slots=True)
class BenchmarkReport:
    """Structured metrics and integrity audit results from a benchmark run."""

    total_transactions: int
    successful_transactions: int
    failed_transactions: int
    unexpected_errors: int
    operation_counts: dict[str, int]
    operation_success_counts: dict[str, int]
    operation_failure_counts: dict[str, int]
    ledger_type_counts: dict[str, int]
    total_duration_seconds: float
    throughput_tx_per_sec: float
    avg_latency_ms: float
    p95_latency_ms: float
    max_latency_ms: float
    history_query_avg_ms: float
    reconciliation_audit_ms: float
    db_file_size_bytes: int | None
    total_accounts: int
    total_ledger_rows: int
    total_audit_rows: int
    data_integrity_violations: int
    integrity_details: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class _WorkloadState:
    """Tracks mutable account pools and eligible transaction UIDs during simulation."""

    rng: random.Random
    active_accounts: list[str] = field(default_factory=list)
    pending_accounts: list[str] = field(default_factory=list)
    suspended_accounts: list[str] = field(default_factory=list)
    zero_balance_accounts: list[str] = field(default_factory=list)
    account_currencies: dict[str, str] = field(default_factory=dict)
    refundable_txns: deque[tuple[str, Decimal]] = field(default_factory=deque)
    reversible_txns: deque[str] = field(default_factory=deque)
    ineligible_refund_uids: deque[str] = field(default_factory=deque)
    already_reversed_uids: deque[str] = field(default_factory=deque)
    counter: int = 0

    def next_seq(self) -> int:
        self.counter += 1
        return self.counter

    def pick_active(self) -> str:
        if self.active_accounts:
            return self.rng.choice(self.active_accounts)
        if self.pending_accounts:
            return self.pending_accounts[0]
        return self.suspended_accounts[0]

    def pick_two_active(self) -> tuple[str, str]:
        if len(self.active_accounts) >= 2:
            src, tgt = self.rng.sample(self.active_accounts, 2)
            return src, tgt
        acct = self.pick_active()
        return acct, acct

    def pick_any_non_closed(self) -> str:
        pool = self.active_accounts or self.pending_accounts or self.suspended_accounts
        return self.rng.choice(pool)

    def remove_from_non_closed_pools(self, account_number: str) -> None:
        for pool in (
            self.active_accounts,
            self.pending_accounts,
            self.suspended_accounts,
            self.zero_balance_accounts,
        ):
            if account_number in pool:
                pool.remove(account_number)


def _build_operation_schedule(
    total_transactions: int, rng: random.Random
) -> list[str]:
    """Build a deterministic workload plan covering all 20 operation types."""
    if total_transactions <= 0:
        raise ValueError("total_transactions must be a positive integer.")

    if total_transactions < len(ALL_20_OPERATIONS):
        schedule = list(ALL_20_OPERATIONS[:total_transactions])
        rng.shuffle(schedule)
        return schedule

    # Guarantee every one of the 20 operations runs at least once.
    schedule = list(ALL_20_OPERATIONS)
    remaining = total_transactions - len(ALL_20_OPERATIONS)
    if remaining > 0:
        ops = [op for op, _ in _OPERATION_WEIGHTS]
        weights = [weight for _, weight in _OPERATION_WEIGHTS]
        schedule.extend(rng.choices(ops, weights=weights, k=remaining))
    rng.shuffle(schedule)
    return schedule


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Compute nearest-rank percentile on a pre-sorted non-empty list."""
    if not sorted_values:
        return 0.0
    rank = max(1, math.ceil((pct / 100.0) * len(sorted_values)))
    return sorted_values[min(rank - 1, len(sorted_values) - 1)]


def _seed_initial_accounts(
    service: BankingService,
    state: _WorkloadState,
    seed_accounts: int,
) -> None:
    """Populate initial customers and bank accounts across types and currencies."""
    if seed_accounts < 2:
        raise ValueError("seed_accounts must be at least 2.")

    pending_target = max(1, seed_accounts // 20)
    zero_target = max(1, seed_accounts // 10)

    for idx in range(seed_accounts):
        seq = state.next_seq()
        acct_type = AccountType.SAVINGS if idx % 2 == 0 else AccountType.CURRENT
        currency = _SUPPORTED_CURRENCIES[idx % len(_SUPPORTED_CURRENCIES)]
        activate_immediately = idx >= pending_target

        if not activate_immediately or idx < pending_target + zero_target:
            initial_deposit = Decimal("0.00")
        else:
            cents = state.rng.randint(50_000_00, 250_000_00)
            initial_deposit = quantize_money(Decimal(cents) / Decimal(100))

        overdraft = (
            Decimal("2000.00")
            if acct_type == AccountType.CURRENT and idx % 4 == 1
            else Decimal("0.00")
        )
        min_balance = (
            Decimal("500.00")
            if acct_type == AccountType.SAVINGS and idx % 5 == 0
            else Decimal("0.00")
        )
        daily_limit = Decimal("250000.00") if idx % 25 != 0 else Decimal("5000.00")
        pin = f"{1000 + (idx % 9000):04d}" if idx < 10 else None

        _, account = service.create_account(
            full_name=f"Benchmark Customer {seq}",
            account_type=acct_type,
            initial_deposit=initial_deposit,
            currency=currency,
            pin=pin,
            email=f"customer{seq}@example.com",
            phone=f"+20100{seq:07d}",
            minimum_balance=min_balance,
            daily_limit=daily_limit,
            overdraft_limit=overdraft,
            activate_immediately=activate_immediately,
            idempotency_key=f"seed-create-{seq}",
        )
        state.account_currencies[account.account_number] = account.currency
        if initial_deposit == Decimal("0.00"):
            state.zero_balance_accounts.append(account.account_number)
            if not activate_immediately:
                state.pending_accounts.append(account.account_number)
        elif activate_immediately:
            state.active_accounts.append(account.account_number)
        else:
            state.pending_accounts.append(account.account_number)


def _random_amount(rng: random.Random, min_cents: int, max_cents: int) -> Decimal:
    cents = rng.randint(min_cents, max_cents)
    return quantize_money(Decimal(cents) / Decimal(100))


def _execute_operation(
    service: BankingService,
    state: _WorkloadState,
    op_name: str,
    step_idx: int,
) -> None:
    """Execute a single simulated banking operation against BankingService."""
    rng = state.rng
    seq = state.next_seq()
    idem = f"bench-op-{step_idx}-{seq}"

    if op_name == "ACCOUNT_CREATION":
        acct_type = AccountType.SAVINGS if rng.random() < 0.6 else AccountType.CURRENT
        currency = rng.choice(_SUPPORTED_CURRENCIES)
        activate = rng.random() >= 0.30
        zero_bal = (not activate) or rng.random() < 0.45
        deposit = Decimal("0.00") if zero_bal else _random_amount(rng, 10_000_00, 100_000_00)
        _, account = service.create_account(
            full_name=f"Dynamic Client {seq}",
            account_type=acct_type,
            initial_deposit=deposit,
            currency=currency,
            email=f"dynamic{seq}@example.com",
            daily_limit=Decimal("250000.00"),
            activate_immediately=activate,
            idempotency_key=idem,
        )
        state.account_currencies[account.account_number] = account.currency
        if deposit == Decimal("0.00"):
            state.zero_balance_accounts.append(account.account_number)
            if not activate:
                state.pending_accounts.append(account.account_number)
        elif activate:
            state.active_accounts.append(account.account_number)
        else:
            state.pending_accounts.append(account.account_number)
        return

    if op_name == "ACCOUNT_CLOSURE":
        if state.zero_balance_accounts:
            acct_num = state.zero_balance_accounts.pop(0)
            service.close_account(
                acct_num,
                reason="Benchmark lifecycle closure",
                actor="benchmark_admin",
                idempotency_key=idem,
            )
            state.remove_from_non_closed_pools(acct_num)
        else:
            # Controlled failure: attempting to close a funded account
            acct_num = state.pick_active()
            service.close_account(
                acct_num,
                reason="Benchmark invalid non-zero closure",
                actor="benchmark_admin",
                idempotency_key=idem,
            )
        return

    if op_name == "ACCOUNT_ACTIVATION":
        if state.pending_accounts:
            acct_num = state.pending_accounts.pop(0)
        elif state.suspended_accounts:
            acct_num = state.suspended_accounts.pop(0)
        else:
            # Controlled failure: activating an already active account
            acct_num = state.pick_active()
        activated = service.activate_account(
            acct_num, actor="benchmark_admin", idempotency_key=idem
        )
        if activated.balance > Decimal("0.00") and acct_num not in state.active_accounts:
            state.active_accounts.append(acct_num)
        return

    if op_name == "ACCOUNT_SUSPENSION":
        # Keep at least 20 active accounts so transfers/debits stay healthy
        if len(state.active_accounts) > 20:
            acct_num = state.active_accounts.pop(rng.randrange(len(state.active_accounts)))
            service.suspend_account(
                acct_num,
                reason="Benchmark periodic review",
                actor="benchmark_admin",
                idempotency_key=idem,
            )
            state.suspended_accounts.append(acct_num)
        else:
            acct_num = (
                state.suspended_accounts[0]
                if state.suspended_accounts
                else state.pick_active()
            )
            service.suspend_account(
                acct_num,
                reason="Benchmark duplicate suspension check",
                actor="benchmark_admin",
                idempotency_key=idem,
            )
        return

    if op_name == "CASH_DEPOSIT":
        acct_num = state.pick_active()
        amount = _random_amount(rng, 250_00, 15_000_00)
        txn = service.deposit(
            acct_num,
            amount=amount,
            description=f"Benchmark deposit #{seq}",
            idempotency_key=idem,
        )
        if acct_num in state.zero_balance_accounts:
            state.zero_balance_accounts.remove(acct_num)
        if acct_num not in state.active_accounts:
            state.active_accounts.append(acct_num)
        state.reversible_txns.append(txn.transaction_uid)
        state.ineligible_refund_uids.append(txn.transaction_uid)
        return

    if op_name == "CASH_WITHDRAWAL":
        # ~3% controlled failure (insufficient funds or suspended account)
        if rng.random() < 0.03:
            if state.suspended_accounts and rng.random() < 0.4:
                target_acct = state.suspended_accounts[0]
                amount = Decimal("50.00")
            else:
                target_acct = state.pick_active()
                amount = Decimal("99999999.00")
            service.withdraw(target_acct, amount=amount, idempotency_key=idem)
            return

        acct_num = state.pick_active()
        amount = _random_amount(rng, 20_00, 800_00)
        txn = service.withdraw(
            acct_num,
            amount=amount,
            description=f"Benchmark withdrawal #{seq}",
            idempotency_key=idem,
        )
        if rng.random() < 0.5:
            state.refundable_txns.append((txn.transaction_uid, txn.amount))
        else:
            state.reversible_txns.append(txn.transaction_uid)
        return

    if op_name == "INTERNAL_TRANSFER":
        src, tgt = state.pick_two_active()
        if rng.random() < 0.03:
            service.transfer(src, tgt, amount=Decimal("99999999.00"), idempotency_key=idem)
            return
        amount = _random_amount(rng, 25_00, 1_000_00)
        out_txn, _ = service.transfer(
            src,
            tgt,
            amount=amount,
            description=f"Benchmark internal transfer #{seq}",
            idempotency_key=idem,
        )
        if tgt in state.zero_balance_accounts:
            state.zero_balance_accounts.remove(tgt)
        if tgt not in state.active_accounts:
            state.active_accounts.append(tgt)
        if rng.random() < 0.35:
            state.refundable_txns.append((out_txn.transaction_uid, out_txn.amount))
        else:
            state.reversible_txns.append(out_txn.transaction_uid)
        return

    if op_name == "INTERBANK_TRANSFER":
        src = state.pick_active()
        bank_code = rng.choice(_EXTERNAL_BANKS)
        ext_ref = f"IBAN-{seq:08d}"
        if rng.random() < 0.03:
            service.interbank_transfer(
                src, bank_code, ext_ref, amount=Decimal("99999999.00"), idempotency_key=idem
            )
            return
        amount = _random_amount(rng, 50_00, 1_200_00)
        principal_txn, fee_txn = service.interbank_transfer(
            src,
            external_bank_code=bank_code,
            external_account_ref=ext_ref,
            amount=amount,
            description=f"Benchmark interbank wire #{seq}",
            idempotency_key=idem,
        )
        if rng.random() < 0.4:
            state.refundable_txns.append((principal_txn.transaction_uid, principal_txn.amount))
        else:
            state.reversible_txns.append(principal_txn.transaction_uid)
        if fee_txn is not None and rng.random() < 0.25:
            state.reversible_txns.append(fee_txn.transaction_uid)
        return

    if op_name == "BALANCE_INQUIRY":
        acct_num = state.pick_any_non_closed()
        service.get_balance(acct_num, record_event=True)
        return

    if op_name == "TRANSACTION_HISTORY":
        acct_num = state.pick_any_non_closed()
        service.get_transaction_history(acct_num, limit=25, offset=0, record_event=True)
        return

    if op_name == "STATEMENT_GENERATION":
        acct_num = state.pick_any_non_closed()
        service.generate_statement(acct_num, limit=50, record_event=True)
        return

    if op_name == "CURRENCY_CONVERSION":
        acct_num = state.pick_active()
        from_curr = state.account_currencies.get(acct_num, "EGP")
        other_currencies = [c for c in _SUPPORTED_CURRENCIES if c != from_curr]
        to_curr = rng.choice(other_currencies)
        amount = _random_amount(rng, 10_00, 5_000_00)
        service.convert_currency(
            amount,
            from_currency=from_curr,
            to_currency=to_curr,
            account_number=acct_num,
            record_event=True,
            idempotency_key=idem,
        )
        return

    if op_name == "INTEREST_CALCULATION":
        acct_num = state.pick_active()
        days = rng.choice((30, 60, 90, 180, 365))
        service.calculate_interest(acct_num, days=days, record_event=True)
        return

    if op_name == "INTEREST_CREDIT":
        acct_num = state.pick_active()
        days = rng.choice((30, 60, 90))
        txn = service.credit_interest(acct_num, days=days, idempotency_key=idem)
        state.reversible_txns.append(txn.transaction_uid)
        return

    if op_name == "SERVICE_FEE":
        acct_num = state.pick_active()
        fee = _random_amount(rng, 5_00, 50_00)
        txn = service.deduct_service_fee(
            acct_num,
            amount=fee,
            reason=f"Monthly maintenance fee #{seq}",
            idempotency_key=idem,
        )
        if rng.random() < 0.5:
            state.refundable_txns.append((txn.transaction_uid, txn.amount))
        else:
            state.reversible_txns.append(txn.transaction_uid)
        return

    if op_name == "REFUND":
        if state.refundable_txns:
            orig_uid, orig_amt = state.refundable_txns.popleft()
            refund_amt = quantize_money(orig_amt * Decimal("0.50"))
            if refund_amt <= Decimal("0.00"):
                refund_amt = orig_amt
            service.process_refund(
                orig_uid,
                amount=refund_amt,
                reason=f"Benchmark partial refund #{seq}",
                idempotency_key=idem,
            )
        elif state.ineligible_refund_uids:
            # Controlled failure: refund against an ineligible credit transaction
            service.process_refund(
                state.ineligible_refund_uids[0],
                amount=Decimal("10.00"),
                reason="Benchmark ineligible refund check",
                idempotency_key=idem,
            )
        else:
            service.process_refund(
                "00000000-0000-0000-0000-000000000000",
                reason="Benchmark missing txn refund",
                idempotency_key=idem,
            )
        return

    if op_name == "TRANSACTION_REVERSAL":
        if state.reversible_txns:
            orig_uid = state.reversible_txns.popleft()
            service.reverse_transaction(
                orig_uid,
                reason=f"Benchmark reversal #{seq}",
                idempotency_key=idem,
            )
            state.already_reversed_uids.append(orig_uid)
        elif state.already_reversed_uids:
            # Controlled failure: double-reversal rejection check
            service.reverse_transaction(
                state.already_reversed_uids[0],
                reason="Benchmark duplicate reversal check",
                idempotency_key=idem,
            )
        else:
            service.reverse_transaction(
                "00000000-0000-0000-0000-000000000000",
                reason="Benchmark missing txn reversal",
                idempotency_key=idem,
            )
        return

    if op_name == "DAILY_LIMIT_VALIDATION":
        acct_num = state.pick_active()
        probe = _random_amount(rng, 100_00, 10_000_00)
        service.validate_daily_limit(acct_num, amount=probe, record_event=True)
        return

    if op_name == "MINIMUM_BALANCE_VALIDATION":
        acct_num = state.pick_active()
        probe = _random_amount(rng, 100_00, 10_000_00)
        service.validate_minimum_balance(acct_num, amount=probe, record_event=True)
        return

    if op_name == "ACCOUNT_UPDATE":
        acct_num = state.pick_any_non_closed()
        new_limit = _random_amount(rng, 100_000_00, 300_000_00)
        # Exercise PIN hashing periodically without slowing down every update
        new_pin = f"{rng.randint(1000, 9999)}" if seq % 20 == 0 else None
        service.update_account_info(
            acct_num,
            email=f"updated{seq}@example.com",
            phone=f"+20111{seq:07d}",
            daily_limit=new_limit,
            pin=new_pin,
            idempotency_key=idem,
        )
        return

    raise ValueError(f"Unknown benchmark operation: {op_name!r}")


def _audit_database_consistency(
    db_manager: DatabaseManager,
) -> tuple[int, dict[str, int], dict[str, int], int, int, int]:
    """Run full ledger reconciliation, uniqueness, and FK integrity verification."""
    details: dict[str, int] = {
        "balance_mismatches": 0,
        "ledger_chain_breaks": 0,
        "negative_balance_without_overdraft": 0,
        "overdraft_limit_breaches": 0,
        "duplicate_transaction_uids": 0,
        "duplicate_reference_codes": 0,
        "duplicate_idempotency_keys": 0,
        "orphaned_account_customers": 0,
        "orphaned_account_statuses": 0,
        "orphaned_txn_accounts": 0,
        "orphaned_txn_counterparties": 0,
        "orphaned_txn_related": 0,
        "orphaned_txn_types": 0,
        "orphaned_audit_accounts": 0,
    }

    with db_manager.session() as session:
        accounts = session.scalars(select(BankAccountModel)).all()
        customer_ids = set(session.scalars(select(CustomerModel.id)).all())
        status_ids = set(session.scalars(select(AccountStatusModel.id)).all())
        txn_type_rows = session.scalars(select(TransactionTypeModel)).all()
        type_id_to_code = {row.id: row.code for row in txn_type_rows}
        account_ids = {acc.id for acc in accounts}
        account_numbers = {acc.account_number for acc in accounts}

        # Group all transactions per account in chronological/insertion order
        txns = session.scalars(select(TransactionModel).order_by(TransactionModel.id.asc())).all()
        txn_ids = {txn.id for txn in txns}
        txn_uids = {txn.transaction_uid for txn in txns}
        txns_by_account: dict[int, list[TransactionModel]] = {}
        ledger_counts: Counter[str] = Counter()

        uid_counts: Counter[str] = Counter()
        ref_counts: Counter[str] = Counter()
        idem_counts: Counter[str] = Counter()

        for txn in txns:
            txns_by_account.setdefault(txn.account_id, []).append(txn)
            code = type_id_to_code.get(txn.transaction_type_id, "UNKNOWN")
            ledger_counts[code] += 1

            uid_counts[txn.transaction_uid] += 1
            ref_counts[txn.reference_code] += 1
            if txn.idempotency_key is not None:
                idem_counts[txn.idempotency_key] += 1

            if txn.account_id not in account_ids:
                details["orphaned_txn_accounts"] += 1
            if (
                txn.counterparty_account_id is not None
                and txn.counterparty_account_id not in account_ids
            ):
                details["orphaned_txn_counterparties"] += 1
            if (
                txn.related_transaction_id is not None
                and txn.related_transaction_id not in txn_ids
            ):
                details["orphaned_txn_related"] += 1
            if txn.transaction_type_id not in type_id_to_code:
                details["orphaned_txn_types"] += 1

        details["duplicate_transaction_uids"] = sum(
            1 for cnt in uid_counts.values() if cnt > 1
        )
        details["duplicate_reference_codes"] = sum(
            1 for cnt in ref_counts.values() if cnt > 1
        )
        details["duplicate_idempotency_keys"] = sum(
            1 for cnt in idem_counts.values() if cnt > 1
        )

        for acc in accounts:
            if acc.customer_id not in customer_ids:
                details["orphaned_account_customers"] += 1
            if acc.status_id not in status_ids:
                details["orphaned_account_statuses"] += 1

            live_balance = quantize_money(acc.balance)
            overdraft = quantize_money(acc.overdraft_limit)
            if overdraft == Decimal("0.00") and live_balance < Decimal("0.00"):
                details["negative_balance_without_overdraft"] += 1
            if live_balance + overdraft < Decimal("0.00"):
                details["overdraft_limit_breaches"] += 1

            acct_txns = txns_by_account.get(acc.id, [])
            running_delta = Decimal("0.00")
            prev_after = Decimal("0.00")
            for txn in acct_txns:
                bal_before = quantize_money(txn.balance_before)
                bal_after = quantize_money(txn.balance_after)
                if bal_before != prev_after:
                    details["ledger_chain_breaks"] += 1
                running_delta = quantize_money(running_delta + (bal_after - bal_before))
                prev_after = bal_after

            if running_delta != live_balance:
                details["balance_mismatches"] += 1

        audit_rows = session.scalars(select(AuditLogModel)).all()
        for audit in audit_rows:
            if audit.entity_type != "bank_account":
                continue
            if audit.status == "SUCCESS":
                if audit.entity_id not in account_numbers:
                    details["orphaned_audit_accounts"] += 1
            elif audit.action in ("REFUND", "REVERSAL"):
                if (
                    audit.entity_id != "00000000-0000-0000-0000-000000000000"
                    and audit.entity_id not in txn_uids
                ):
                    details["orphaned_audit_accounts"] += 1
            elif (
                audit.entity_id != "NEW_ACCOUNT"
                and audit.entity_id not in account_numbers
            ):
                details["orphaned_audit_accounts"] += 1

        total_accounts = len(accounts)
        total_ledger_rows = len(txns)
        total_audit_rows = session.scalar(select(func.count(AuditLogModel.id))) or 0

    total_violations = sum(details.values())
    return (
        total_violations,
        details,
        dict(sorted(ledger_counts.items())),
        total_accounts,
        total_ledger_rows,
        int(total_audit_rows),
    )


def _measure_sqlite_file_size(
    db_manager: DatabaseManager, database_url: str
) -> int | None:
    """Checkpoint SQLite WAL and return persisted database file size in bytes."""
    parsed = make_url(database_url)
    if parsed.get_backend_name() != "sqlite" or db_manager.is_memory_sqlite:
        return None
    if not parsed.database:
        return None

    with db_manager.engine.connect() as conn:
        try:
            conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception:
            pass

    db_manager.dispose()
    db_path = Path(parsed.database)
    if not db_path.exists():
        return None
    total_size = db_path.stat().st_size
    wal_path = Path(f"{db_path}-wal")
    if wal_path.exists():
        total_size += wal_path.stat().st_size
    return total_size


def run_benchmark(
    total_transactions: int = 10000,
    database_url: str | None = None,
    seed_accounts: int = 200,
    seed: int = 20261201,
) -> BenchmarkReport:
    """Execute a full banking workload benchmark and verify ledger integrity."""
    rng = random.Random(seed)
    schedule = _build_operation_schedule(total_transactions, rng)

    temp_ctx = (
        tempfile.TemporaryDirectory(prefix="bank_bench_")
        if database_url is None
        else nullcontext(None)
    )

    with temp_ctx as tmpdir:
        if database_url is None:
            assert tmpdir is not None
            db_path = Path(tmpdir) / "benchmark_10k.db"
            resolved_url = f"sqlite:///{db_path.as_posix()}"
        else:
            resolved_url = database_url

        settings = Settings(database_url=resolved_url)
        db_manager = DatabaseManager(resolved_url)
        try:
            db_manager.create_tables()
            db_manager.seed_reference_data()
            service = BankingService(db_manager, settings)
            state = _WorkloadState(rng=rng)

            _seed_initial_accounts(service, state, seed_accounts=seed_accounts)

            op_counts: Counter[str] = Counter()
            op_success: Counter[str] = Counter()
            op_failure: Counter[str] = Counter()
            latencies_ms: list[float] = []
            unexpected_errors = 0

            bench_start = time.perf_counter()
            for idx, op_name in enumerate(schedule, start=1):
                op_counts[op_name] += 1
                op_start = time.perf_counter()
                try:
                    _execute_operation(service, state, op_name, idx)
                    op_success[op_name] += 1
                except BankingError:
                    op_failure[op_name] += 1
                except Exception:
                    unexpected_errors += 1
                    raise
                finally:
                    op_elapsed_ms = (time.perf_counter() - op_start) * 1000.0
                    latencies_ms.append(op_elapsed_ms)
            total_duration = max(time.perf_counter() - bench_start, 1e-9)

            # Measure indexed history query performance across active accounts
            sample_accounts = (
                state.active_accounts[: min(50, len(state.active_accounts))]
                or [state.pick_any_non_closed()]
            )
            query_start = time.perf_counter()
            for acct_num in sample_accounts:
                service.get_transaction_history(acct_num, limit=50, record_event=False)
            history_query_avg_ms = (
                (time.perf_counter() - query_start) * 1000.0
            ) / len(sample_accounts)

            # Run full ledger reconciliation & DB consistency audit
            audit_start = time.perf_counter()
            (
                violations,
                integrity_details,
                ledger_type_counts,
                total_accounts,
                total_ledger_rows,
                total_audit_rows,
            ) = _audit_database_consistency(db_manager)
            reconciliation_audit_ms = (time.perf_counter() - audit_start) * 1000.0

            db_size_bytes = _measure_sqlite_file_size(db_manager, resolved_url)

            latencies_ms.sort()
            avg_latency = sum(latencies_ms) / len(latencies_ms)
            p95_latency = _percentile(latencies_ms, 95.0)
            max_latency = latencies_ms[-1]

            successful_total = sum(op_success.values())
            failed_total = sum(op_failure.values())
            throughput = total_transactions / total_duration

            ordered_op_counts = {op: op_counts.get(op, 0) for op in ALL_20_OPERATIONS}
            ordered_op_success = {op: op_success.get(op, 0) for op in ALL_20_OPERATIONS}
            ordered_op_failure = {op: op_failure.get(op, 0) for op in ALL_20_OPERATIONS}

            return BenchmarkReport(
                total_transactions=total_transactions,
                successful_transactions=successful_total,
                failed_transactions=failed_total,
                unexpected_errors=unexpected_errors,
                operation_counts=ordered_op_counts,
                operation_success_counts=ordered_op_success,
                operation_failure_counts=ordered_op_failure,
                ledger_type_counts=ledger_type_counts,
                total_duration_seconds=total_duration,
                throughput_tx_per_sec=throughput,
                avg_latency_ms=avg_latency,
                p95_latency_ms=p95_latency,
                max_latency_ms=max_latency,
                history_query_avg_ms=history_query_avg_ms,
                reconciliation_audit_ms=reconciliation_audit_ms,
                db_file_size_bytes=db_size_bytes,
                total_accounts=total_accounts,
                total_ledger_rows=total_ledger_rows,
                total_audit_rows=total_audit_rows,
                data_integrity_violations=violations + unexpected_errors,
                integrity_details=integrity_details,
            )
        finally:
            db_manager.dispose()


def format_report(report: BenchmarkReport) -> str:
    """Format a BenchmarkReport into a readable multi-line summary."""
    lines: list[str] = [
        "=" * 74,
        "        BANK SYSTEM MANAGEMENT ENGINE — BENCHMARK REPORT",
        "=" * 74,
        f"Executed At (UTC)         : {datetime.now(timezone.utc).isoformat()}",
        f"Total Operations Processed: {report.total_transactions:,}",
        f"Successful Operations     : {report.successful_transactions:,}",
        f"Business-Rule Rejections  : {report.failed_transactions:,}",
        f"Unexpected Errors         : {report.unexpected_errors}",
        f"Total Duration (s)        : {report.total_duration_seconds:.3f} s",
        f"Throughput (tx/sec)       : {report.throughput_tx_per_sec:,.2f} tx/s",
        f"Average Latency (ms)      : {report.avg_latency_ms:.3f} ms",
        f"P95 Latency (ms)          : {report.p95_latency_ms:.3f} ms",
        f"Max Latency (ms)          : {report.max_latency_ms:.3f} ms",
        f"Indexed History Query Avg : {report.history_query_avg_ms:.3f} ms",
        f"Full Ledger Audit Time    : {report.reconciliation_audit_ms:.3f} ms",
        (
            f"Database File Size        : {report.db_file_size_bytes / (1024 * 1024):.2f} MB "
            f"({report.db_file_size_bytes:,} bytes)"
            if report.db_file_size_bytes is not None
            else "Database File Size        : N/A (in-memory or external engine)"
        ),
        f"Total Accounts in DB      : {report.total_accounts:,}",
        f"Total Ledger Rows         : {report.total_ledger_rows:,}",
        f"Total Audit Log Rows      : {report.total_audit_rows:,}",
        f"Data Integrity Violations : {report.data_integrity_violations}",
        "-" * 74,
        "Per-Operation Breakdown (All 20 Operations):",
        f"{'Operation':<30} {'Total':>8} {'Success':>9} {'Rejected':>9}",
        "-" * 74,
    ]
    for op_name in ALL_20_OPERATIONS:
        total = report.operation_counts.get(op_name, 0)
        succ = report.operation_success_counts.get(op_name, 0)
        fail = report.operation_failure_counts.get(op_name, 0)
        lines.append(f"{op_name:<30} {total:>8,} {succ:>9,} {fail:>9,}")

    lines.extend(
        [
            "-" * 74,
            "Database Consistency & Ledger Reconciliation Checks:",
        ]
    )
    for check_name, count in report.integrity_details.items():
        lines.append(f"  - {check_name:<38}: {count}")
    lines.append("=" * 74)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for running the banking engine benchmark."""
    parser = argparse.ArgumentParser(
        description="Run the 10,000-transaction banking engine benchmark and ledger audit."
    )
    parser.add_argument(
        "--transactions",
        type=int,
        default=10000,
        help="Number of simulated banking operations to execute (default: 10000).",
    )
    parser.add_argument(
        "--seed-accounts",
        type=int,
        default=200,
        help="Number of initial customer accounts to seed before timing (default: 200).",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="Optional target database URL (defaults to an auto-cleaned temporary SQLite DB).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=20261201,
        help="Deterministic PRNG seed for reproducible workloads.",
    )
    args = parser.parse_args(argv)

    report = run_benchmark(
        total_transactions=args.transactions,
        database_url=args.database_url,
        seed_accounts=args.seed_accounts,
        seed=args.seed,
    )
    print(format_report(report))
    assert report.data_integrity_violations == 0, (
        f"Data integrity violations detected: {report.integrity_details}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
