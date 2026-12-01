# Bank System Management Engine

An ACID-compliant, SQL-backed **Bank System Management Engine** built in Python. Originally refactored from a plain-text CSV CLI script (`maincode.py`, `data.txt`, `archive.txt`), the engine provides a layered object-oriented architecture with `Decimal` financial arithmetic, normalized relational storage via SQLAlchemy 2.x, Alembic schema migrations, PBKDF2-HMAC-SHA256 PIN authentication, idempotency protection, optimistic concurrency control, and a 10,000-transaction benchmark suite.

---

## Technical Stack

- **Language:** Python 3.11+ (verified on Python 3.14.10)
- **ORM & Database:** SQLAlchemy 2.x (`SQLAlchemy>=2.0,<3.0`), SQLite default (`WAL` mode + `PRAGMA foreign_keys=ON` + `BEGIN IMMEDIATE`), PostgreSQL-compatible SQL and locking (`SELECT ... FOR UPDATE`)
- **Migrations:** Alembic (`alembic>=1.13,<2.0`)
- **Configuration:** Pydantic & Pydantic Settings (`pydantic>=2.6,<3.0`, `pydantic-settings>=2.2,<3.0`, `python-dotenv>=1.0,<2.0`)
- **Financial Precision:** Standard-library `decimal.Decimal` (`NUMERIC(18, 2)` for money, `NUMERIC(18, 6)` for FX rates, `NUMERIC(6, 4)` for annual interest rates, `ROUND_HALF_UP`)
- **Security:** `hashlib.pbkdf2_hmac("sha256", ...)` with per-PIN 16-byte random salts and `hmac.compare_digest`
- **Testing:** `pytest` (`pytest>=8.0,<10.0`) across unit, integration, and concurrency/edge-case suites

---

## Architecture

The codebase follows a decoupled layered architecture separating configuration, domain primitives, persistence, validation, business orchestration, and presentation:

```text
bank_system_management/
├── config/
│   └── settings.py                  # Pydantic BaseSettings (.env + environment overrides)
├── app/
│   ├── core/
│   │   ├── enums.py                 # AccountType, AccountStatusCode, TransactionTypeCode, TransactionStatus, AuditAction
│   │   ├── money.py                 # Decimal quantization helpers & CurrencyConverter
│   │   └── security.py              # PBKDF2-HMAC-SHA256 PIN hashing, UUID4 & reference code generators
│   ├── exceptions/
│   │   └── banking.py               # BankingError exception hierarchy (15 typed subclasses)
│   ├── database/
│   │   ├── base.py                  # SQLAlchemy DeclarativeBase with naming conventions
│   │   └── manager.py               # DatabaseManager: engine, pooling, SQLite WAL/BEGIN IMMEDIATE, ACID transactions
│   ├── models/
│   │   ├── orm.py                   # 6 normalized SQLAlchemy 2.x ORM tables + CHECK constraints & indexes
│   │   └── domain.py                # Customer, Account, Transaction domain models & result DTOs
│   ├── repositories/
│   │   ├── base.py                  # BaseRepository
│   │   ├── customer_repository.py   # CustomerRepository
│   │   ├── account_repository.py    # AccountRepository (deterministic lock ordering, optimistic version updates)
│   │   ├── transaction_repository.py# TransactionRepository (ledger writes, paginated queries, daily debits, refunds)
│   │   └── audit_repository.py      # AuditRepository (success & failure audit trail)
│   ├── validators/
│   │   └── validation_service.py    # ValidationService (input, account status, funds, limits, min balance, refund, reversal)
│   ├── services/
│   │   └── banking_service.py       # BankingService (ACID orchestration for all 20 operations + PIN auth)
│   └── cli/
│       └── interface.py             # BankingCLI (interactive menu-driven interface)
├── migrations/
│   ├── env.py                       # Alembic environment configuration
│   └── versions/
│       └── 0001_initial_schema.py   # Initial normalized 6-table schema migration
├── scripts/
│   ├── init_db.py                   # Schema initialization (Alembic or create_all) + reference seeding
│   └── migrate_legacy_data.py       # Idempotent importer for legacy data.txt and archive.txt
├── benchmarks/
│   └── benchmark_10k.py             # 10,000-transaction workload generator & ledger consistency audit
├── tests/
│   ├── unit/                        # Domain models, Decimal/FX/security utilities, ValidationService
│   ├── integration/                 # Repositories, DB/Alembic migrations, all 20 operations, legacy migration & CLI
│   └── edge_cases/                  # Boundary validation, idempotency, mid-tx rollback, multithreaded concurrency
├── main.py                          # Application entrypoint (--init-db, --migrate-legacy, interactive CLI)
└── maincode.py                      # Legacy wrapper delegating to main.main()
```

### Key Integrity Mechanisms

- **ACID Transaction Boundaries:** `DatabaseManager.transaction()` wraps every mutation in an atomic session. On SQLite, writes are serialized with a re-entrant lock and `BEGIN IMMEDIATE` (with bounded jittered retry on transient lock errors). On PostgreSQL, `AccountRepository.get_many_for_update_ordered()` acquires row locks in ascending `account_number` order to prevent deadlocks.
- **Optimistic Locking:** `bank_accounts.version` is incremented atomically via conditional `UPDATE ... WHERE id = :id AND version = :expected_version`, raising `ConcurrencyError` on concurrent modification conflicts.
- **Idempotency & Uniqueness:** Operations accept an optional `idempotency_key` enforced at both the service layer and a database `UNIQUE` constraint on `transactions.idempotency_key`, alongside unique `transaction_uid` (UUID4) and `reference_code` values.
- **Outside-Rollback Failure Auditing:** When a business rule or validation fails inside a rolled-back transaction, `BankingService` records a `FAILED` audit entry in a separate transaction so failure diagnostics are never lost.

---

## Database Schema & Relationships

The schema is normalized into **6 tables** in `app/models/orm.py` (and `migrations/versions/0001_initial_schema.py`):

```text
customers (1) ────────< (N) bank_accounts (N) >──────── (1) account_statuses
                              │       ▲
                              │ (1)   │ (0..1 counterparty_account_id)
                              ▼       │
                        transactions (N) >──────── (1) transaction_types
                              │  ▲
                              └──┘ (self-ref related_transaction_id)

audit_logs (polymorphic entity_type + entity_id trail, indexed on entity_type, entity_id)
```

| Table | Purpose | Key Columns, Constraints & Indexes |
| --- | --- | --- |
| `customers` | Customer profile records | `id` (PK), `customer_code` (`UNIQUE`), `full_name`, `email` (`ix_customers_email`), `phone`, `is_active`, `created_at`, `updated_at` |
| `account_statuses` | Lookup table for lifecycle statuses | `id` (PK), `code` (`UNIQUE`: `PENDING`, `ACTIVE`, `SUSPENDED`, `CLOSED`), `description` |
| `transaction_types` | Lookup table for operation types | `id` (PK), `code` (`UNIQUE`, 21 codes covering all 20 operations), `description`, `is_monetary` |
| `bank_accounts` | Account balances, limits, and locking state | `id` (PK), `account_number` (`UNIQUE`), `customer_id` (`FK -> customers.id`, `RESTRICT`), `status_id` (`FK -> account_statuses.id`, `RESTRICT`), `account_type`, `currency`, `balance` (`NUMERIC(18,2)`), `minimum_balance`, `daily_limit`, `overdraft_limit`, `interest_rate` (`NUMERIC(6,4)`), `pin_hash`, `version`; `CHECK` constraints: `balance + overdraft_limit >= 0`, `minimum_balance >= 0`, `daily_limit >= 0`, `overdraft_limit >= 0`, `interest_rate >= 0`, `version >= 1` |
| `transactions` | Immutable financial ledger and non-monetary event log | `id` (PK), `transaction_uid` (`UNIQUE`), `reference_code` (`UNIQUE`), `idempotency_key` (`UNIQUE`, nullable), `account_id` (`FK -> bank_accounts.id`, `RESTRICT`, indexed), `counterparty_account_id` (`FK -> bank_accounts.id`, `RESTRICT`, nullable, indexed), `transaction_type_id` (`FK -> transaction_types.id`, `RESTRICT`, indexed), `related_transaction_id` (`FK -> transactions.id`, `RESTRICT`, nullable, indexed), `amount` (`CHECK amount >= 0`), `currency`, `converted_amount`, `target_currency`, `exchange_rate` (`NUMERIC(18,6)`), `balance_before`, `balance_after`, `status`, `created_at`; composite indexes `ix_transactions_account_created` and `ix_transactions_account_type_created` |
| `audit_logs` | Audit trail for creates, updates, auth, validations, and failures | `id` (PK), `entity_type`, `entity_id`, `action`, `actor`, `status`, `details` (JSON/text), `created_at`; composite index `ix_audit_logs_entity` |

---

## Supported Banking Operations

All **20 banking operations** are exposed on `BankingService` (`app/services/banking_service.py`) and in the interactive `BankingCLI` (`app/cli/interface.py`):

| # | Operation | `TransactionTypeCode` | `BankingService` Method |
| --- | --- | --- | --- |
| 1 | Account Creation | `ACCOUNT_CREATION` | `create_account(...)` |
| 2 | Account Closure | `ACCOUNT_CLOSURE` | `close_account(...)` |
| 3 | Account Activation | `ACCOUNT_ACTIVATION` | `activate_account(...)` |
| 4 | Account Suspension | `ACCOUNT_SUSPENSION` | `suspend_account(...)` |
| 5 | Cash Deposit | `CASH_DEPOSIT` | `deposit(...)` |
| 6 | Cash Withdrawal | `CASH_WITHDRAWAL` | `withdraw(...)` |
| 7 | Internal Fund Transfer | `INTERNAL_TRANSFER_OUT` / `INTERNAL_TRANSFER_IN` | `transfer(...)` |
| 8 | Interbank Transfer | `INTERBANK_TRANSFER` (+ optional `SERVICE_FEE`) | `interbank_transfer(...)` |
| 9 | Balance Inquiry | `BALANCE_INQUIRY` | `get_balance(...)` |
| 10 | Transaction History Retrieval | `TRANSACTION_HISTORY` | `get_transaction_history(...)` |
| 11 | Account Statement Generation | `STATEMENT_GENERATION` | `generate_statement(...)` |
| 12 | Currency Conversion | `CURRENCY_CONVERSION` | `convert_currency(...)` |
| 13 | Interest Calculation | `INTEREST_CALCULATION` | `calculate_interest(...)` |
| 14 | Interest Credit | `INTEREST_CREDIT` | `credit_interest(...)` |
| 15 | Service Fee Deduction | `SERVICE_FEE` | `deduct_service_fee(...)` |
| 16 | Refund Processing | `REFUND` | `process_refund(...)` |
| 17 | Transaction Reversal | `TRANSACTION_REVERSAL` | `reverse_transaction(...)` |
| 18 | Daily Limit Validation | `DAILY_LIMIT_VALIDATION` | `validate_daily_limit(...)` |
| 19 | Minimum Balance Validation | `MINIMUM_BALANCE_VALIDATION` | `validate_minimum_balance(...)` |
| 20 | Account Information Update | `ACCOUNT_UPDATE` | `update_account_info(...)` |

*(PIN authentication is additionally provided via `BankingService.authenticate_account(account_number, pin)` with `AUTH_SUCCESS` / `AUTH_FAILURE` audit logging.)*

---

## Installation

1. Clone the repository and enter the project directory:
   ```bash
   git clone <repository-url>
   cd bank_system_management
   ```
2. Create and activate a virtual environment (Python 3.11+):
   ```bash
   python -m venv .venv
   # Windows (PowerShell)
   .venv\Scripts\Activate.ps1
   # Linux / macOS
   source .venv/bin/activate
   ```
3. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

---

## Configuration

Configuration is managed via `config/settings.py` (`Settings` powered by `pydantic-settings`) and reads from a `.env` file or process environment variables. Copy `.env.example` to `.env` to customize settings:

```bash
cp .env.example .env
```

| Environment Variable | Default | Description |
| --- | --- | --- |
| `DATABASE_URL` | `sqlite:///bank_system.db` | SQLAlchemy connection URL (SQLite default or PostgreSQL URL) |
| `DEFAULT_CURRENCY` | `EGP` | Default 3-letter ISO currency code for new accounts |
| `DEFAULT_DAILY_LIMIT` | `50000.00` | Default daily cumulative debit limit for new accounts |
| `DEFAULT_MIN_BALANCE` | `0.00` | Default minimum balance floor for new accounts |
| `INTERBANK_TRANSFER_FEE` | `15.00` | Flat fee charged on outgoing interbank transfers |
| `SAVINGS_ANNUAL_INTEREST_RATE` | `0.0850` | Default annual interest rate for `SAVINGS` accounts (`8.50%`) |
| `CURRENT_ANNUAL_INTEREST_RATE` | `0.0000` | Default annual interest rate for `CURRENT` accounts |
| `PBKDF2_ITERATIONS` | `120000` | PBKDF2-HMAC-SHA256 iteration count for PIN hashing |
| `EXCHANGE_RATES_JSON` | `{"USD":1.0,"EGP":49.50,"EUR":0.92,"GBP":0.79,"SAR":3.75}` | JSON object of USD-pegged FX rates |

---

## Database Initialization & Legacy Data Migration

### Option A: Initialize with Alembic Migrations (Recommended)

Run the initialization script, which runs `alembic upgrade head` and idempotently seeds `account_statuses` and `transaction_types`:

```bash
python -m scripts.init_db
```

You can also target a specific database URL or run Alembic directly:

```bash
python -m scripts.init_db --database-url sqlite:///bank_system.db
# Or directly with Alembic (followed by scripts.init_db to seed reference rows):
alembic upgrade head
python -m scripts.init_db --no-alembic
```

### Option B: Initialize via `main.py`

```bash
python main.py --init-db
```

### Migrating Legacy `data.txt` & `archive.txt`

Import legacy CSV accounts (`data.txt`) and transaction history (`archive.txt`) idempotently into the SQL database:

```bash
python main.py --migrate-legacy
# Or standalone with custom paths:
python -m scripts.migrate_legacy_data --data-path data.txt --archive-path archive.txt
```

Re-running the migration skips already-imported accounts and archive rows using deterministic idempotency keys (`legacy-account-<acct>`, `legacy-archive-row-<line>`).

---

## Usage Examples

### Programmatic Python API

```python
from decimal import Decimal
from app.core.enums import AccountType
from app.database.manager import DatabaseManager
from app.services.banking_service import BankingService
from config.settings import get_settings

settings = get_settings()
db = DatabaseManager(settings.database_url)
db.create_tables()
db.seed_reference_data()

service = BankingService(db, settings)

# 1. Create two accounts (always pass Decimal or numeric strings, never float)
_, alice = service.create_account(
    full_name="Alice Mansour",
    account_type=AccountType.SAVINGS,
    initial_deposit=Decimal("5000.00"),
    currency="EGP",
    pin="4821",
)
_, bob = service.create_account(
    full_name="Bob Kareem",
    account_type=AccountType.CURRENT,
    initial_deposit=Decimal("1000.00"),
    currency="USD",
)

# 2. Authenticate and perform deposit, cross-currency transfer, and statement generation
service.authenticate_account(alice.account_number, "4821")
service.deposit(alice.account_number, Decimal("750.00"), idempotency_key="dep-001")
out_txn, in_txn = service.transfer(
    alice.account_number,
    bob.account_number,
    amount=Decimal("495.00"),
    idempotency_key="xfer-001",
)

statement = service.generate_statement(alice.account_number, limit=20)
print(f"Closing balance: {statement.closing_balance} {statement.account.currency}")

db.dispose()
```

### Interactive CLI

Launch the interactive menu-driven CLI (after initializing or auto-initializing the configured database):

```bash
python main.py
# Or using the legacy wrapper:
python maincode.py
```

The CLI provides a Main Menu (Sign Up, Log In with PIN, Currency Conversion, Account Administration) and a 20-option Logged-In Menu covering all banking operations.

---

## Testing

Run the full `pytest` suite with warnings treated as errors:

```bash
pytest tests/ -v -W error
```

### Verified Test Results

Executed via `pytest tests/ -v -W error` on Python 3.14.10 (`pytest-9.2.0`):

- **Result:** `156 passed in 13.66s` (`0` failed, `0` skipped, `0` warnings)
- **Suites covered:**
  - `tests/unit/` — Domain models (`Customer`, `Account`, `Transaction`, DTOs), `Decimal` money/FX/PBKDF2 security/settings/enums/exceptions, and `ValidationService` input & business rule validators.
  - `tests/integration/` — Repository CRUD/locking/optimistic concurrency, SQLite pragmas & `CHECK`/FK constraints, Alembic schema parity against ORM metadata, all 20 `BankingService` operations, legacy `data.txt`/`archive.txt` migration idempotency, and interactive CLI flows.
  - `tests/edge_cases/` — Boundary/NaN/Infinity/negative inputs, float-drift avoidance, atomic rollback on simulated mid-transfer DB failure, idempotency replay protection, and multithreaded concurrent withdrawals, bidirectional transfers, reversals, and refunds.

---

## 10,000-Transaction Benchmark & Ledger Audit

The benchmark suite (`benchmarks/benchmark_10k.py`) seeds 200 initial accounts, executes 10,000 deterministic operations weighted across all 20 banking operation types in an isolated temporary SQLite database (auto-cleaned on completion), measures indexed history query latency, and runs a full post-run consistency & ledger reconciliation audit.

### Run Command

```bash
python -m benchmarks.benchmark_10k --transactions 10000
```

Optional flags: `--seed-accounts 200`, `--database-url <url>`, `--seed 20261201`.

### Verified Measured Benchmark Results

Output captured from `python -m benchmarks.benchmark_10k --transactions 10000`:

```text
Executed At (UTC)         : 2026-12-01T21:19:15.565876+00:00
Total Operations Processed: 10,000
Successful Operations     : 9,742
Business-Rule Rejections  : 258
Unexpected Errors         : 0
Total Duration (s)        : 94.259 s
Throughput (tx/sec)       : 106.09 tx/s
Average Latency (ms)      : 9.422 ms
P95 Latency (ms)          : 27.558 ms
Max Latency (ms)          : 164.734 ms
Indexed History Query Avg : 2.710 ms
Full Ledger Audit Time    : 453.338 ms
Database File Size        : 9.49 MB (9,949,184 bytes)
Total Accounts in DB      : 387
Total Ledger Rows         : 12,432
Total Audit Log Rows      : 10,200
Data Integrity Violations : 0
```

#### Per-Operation Breakdown (All 20 Operations)

| Operation | Total | Success | Rejected |
| --- | ---: | ---: | ---: |
| `ACCOUNT_CREATION` | 187 | 187 | 0 |
| `ACCOUNT_CLOSURE` | 99 | 99 | 0 |
| `ACCOUNT_ACTIVATION` | 129 | 129 | 0 |
| `ACCOUNT_SUSPENSION` | 165 | 165 | 0 |
| `CASH_DEPOSIT` | 1,778 | 1,778 | 0 |
| `CASH_WITHDRAWAL` | 1,553 | 1,485 | 68 |
| `INTERNAL_TRANSFER` | 1,579 | 1,537 | 42 |
| `INTERBANK_TRANSFER` | 703 | 680 | 23 |
| `BALANCE_INQUIRY` | 823 | 823 | 0 |
| `TRANSACTION_HISTORY` | 587 | 587 | 0 |
| `STATEMENT_GENERATION` | 414 | 414 | 0 |
| `CURRENCY_CONVERSION` | 355 | 355 | 0 |
| `INTEREST_CALCULATION` | 268 | 268 | 0 |
| `INTEREST_CREDIT` | 252 | 252 | 0 |
| `SERVICE_FEE` | 248 | 248 | 0 |
| `REFUND` | 203 | 152 | 51 |
| `TRANSACTION_REVERSAL` | 192 | 118 | 74 |
| `DAILY_LIMIT_VALIDATION` | 134 | 134 | 0 |
| `MINIMUM_BALANCE_VALIDATION` | 133 | 133 | 0 |
| `ACCOUNT_UPDATE` | 198 | 198 | 0 |

#### Database Consistency & Ledger Reconciliation Checks

All **14** post-run integrity checks recorded **0 violations**:

- `balance_mismatches`: `0` (every account's live `balance` matches the sum of `balance_after - balance_before` across its ledger rows)
- `ledger_chain_breaks`: `0` (every account's `balance_before` equals the previous transaction's `balance_after`)
- `negative_balance_without_overdraft`: `0`
- `overdraft_limit_breaches`: `0`
- `duplicate_transaction_uids`: `0`
- `duplicate_reference_codes`: `0`
- `duplicate_idempotency_keys`: `0`
- `orphaned_account_customers`: `0`
- `orphaned_account_statuses`: `0`
- `orphaned_txn_accounts`: `0`
- `orphaned_txn_counterparties`: `0`
- `orphaned_txn_related`: `0`
- `orphaned_txn_types`: `0`
- `orphaned_audit_accounts`: `0`

---

## Known Limitations

1. **SQLite Write Serialization:** When using the default SQLite backend, `DatabaseManager.transaction()` serializes writes with a process-local `threading.RLock` and `BEGIN IMMEDIATE` to prevent lock thrashing. High multi-process write concurrency requires switching `DATABASE_URL` to PostgreSQL (where row-level `SELECT ... FOR UPDATE` applies).
2. **Static Exchange Rates:** Currency conversion uses USD-pegged rates configured in `Settings.exchange_rates` (`EXCHANGE_RATES_JSON`) rather than fetching live market rates from an external FX provider.
3. **On-Demand Interest Accrual:** `calculate_interest` and `credit_interest` compute simple interest on a 365-day basis when invoked explicitly; no built-in cron or background scheduler automatically accrues daily/monthly interest.
4. **Simulated Interbank Transfers:** `interbank_transfer` debits the principal and optional service fee locally and records the external bank/account reference, without integrating with an external payment rail (SWIFT/ACH/ISO 20022).
5. **Legacy Archive Balance Snapshots:** Legacy `archive.txt` rows do not contain historical running balances, so `scripts/migrate_legacy_data.py` imports those historical log entries with `balance_before=0.00` and `balance_after=0.00` while preserving current account balances from `data.txt`.
6. **Single-Process CLI Interface:** The application provides a Python service API and an interactive terminal CLI without an HTTP/REST API server or multi-role RBAC/MFA layer.
