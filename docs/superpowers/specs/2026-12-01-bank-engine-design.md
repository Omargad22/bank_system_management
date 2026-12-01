# Bank System Management Engine — Design Specification

## 1. Overview & Purpose
Transform the legacy plain-text CLI bank script (`maincode.py`, `data.txt`, `archive.txt`) into a modular, ACID-compliant, SQL-backed **Bank System Management Engine** in Python using OOP, SQLAlchemy 2.x ORM (SQLite default, PostgreSQL-compatible), Decimal financial arithmetic, Alembic migrations, `pytest` test coverage, and a 10,000-transaction benchmark suite.

## 2. Legacy Weaknesses Addressed
- Plain-text CSV files (`data.txt`, `archive.txt`) rewritten in full on every mutation -> replaced by normalized relational tables with ACID transactions and row/optimistic concurrency control.
- Floating-point (`float`) arithmetic -> replaced by `decimal.Decimal` (`NUMERIC(18, 2)` / `NUMERIC(18, 6)`).
- Negative/zero amount bugs (`make_deposit(-x)`, `withdraw_Amount(-x)`) -> strict `ValidationService` + DB `CHECK` constraints.
- Non-atomic transfers and duplicate/inconsistent log rows -> single-transaction atomic dual-leg transfers with deterministic lock ordering and `related_transaction_id` linking.
- Global mutable state and import-time infinite loop -> decoupled layered architecture (`config`, `app/core`, `app/database`, `app/models`, `app/repositories`, `app/validators`, `app/services`, `app/cli`, `main.py`).
- Outdated hardcoded exchange rates and `pandas` dependency for tail-3 reads -> configurable exchange rates in settings and indexed SQL pagination.

## 3. Global Constraints
- Python 3.11+ compatible (running on Python 3.14).
- All monetary values MUST use `decimal.Decimal` quantized to 2 decimal places (`ROUND_HALF_UP`); exchange rates use 6 decimal places. Never use `float` for money calculations.
- Default database is SQLite (`sqlite:///bank_system.db`), configurable via `DATABASE_URL` env var; all SQL, types, and queries MUST remain compatible with PostgreSQL.
- Required public classes (exact names):
  - `Account`, `Customer`, `Transaction` (`app/models/domain.py`)
  - `BankingService` (`app/services/banking_service.py`)
  - `AccountRepository` (`app/repositories/account_repository.py`)
  - `TransactionRepository` (`app/repositories/transaction_repository.py`)
  - `DatabaseManager` (`app/database/manager.py`)
  - `ValidationService` (`app/validators/validation_service.py`)
- Normalized database tables:
  - `customers`, `bank_accounts`, `transactions`, `transaction_types`, `account_statuses`, `audit_logs`.
- Minimum 20 banking operation types implemented end-to-end with validation, transaction/audit recording, and tests:
  1. Account Creation (`ACCOUNT_CREATION`)
  2. Account Closure (`ACCOUNT_CLOSURE`)
  3. Account Activation (`ACCOUNT_ACTIVATION`)
  4. Account Suspension (`ACCOUNT_SUSPENSION`)
  5. Cash Deposit (`CASH_DEPOSIT`)
  6. Cash Withdrawal (`CASH_WITHDRAWAL`)
  7. Internal Fund Transfer (`INTERNAL_TRANSFER_OUT` / `INTERNAL_TRANSFER_IN`)
  8. Interbank Transfer Simulation (`INTERBANK_TRANSFER`)
  9. Balance Inquiry (`BALANCE_INQUIRY`)
  10. Transaction History Retrieval (`TRANSACTION_HISTORY`)
  11. Account Statement Generation (`STATEMENT_GENERATION`)
  12. Currency Conversion (`CURRENCY_CONVERSION`)
  13. Interest Calculation (`INTEREST_CALCULATION`)
  14. Interest Credit (`INTEREST_CREDIT`)
  15. Service Fee Deduction (`SERVICE_FEE`)
  16. Refund Processing (`REFUND`)
  17. Transaction Reversal (`TRANSACTION_REVERSAL`)
  18. Daily Transaction Limit Validation (`DAILY_LIMIT_VALIDATION`)
  19. Minimum Balance Validation (`MINIMUM_BALANCE_VALIDATION`)
  20. Account Information Update (`ACCOUNT_UPDATE`)
- Financial integrity: idempotency keys, unique UUIDs (`transaction_uid`, `reference_code`), atomic ACID transactions, optimistic locking (`version`) + SQLite `BEGIN IMMEDIATE`/retry, PBKDF2-HMAC-SHA256 PIN hashing, zero negative balances unless `overdraft_limit > 0`.
- Benchmark target: 10,000 simulated transactions across all 20 operation types with 0 data integrity violations, with measured metrics reported in `README.md`.
- No hardcoded secrets; configurable via `.env` / environment variables.

## 4. Architecture Layers
1. `config/settings.py`: Environment-backed `Settings` dataclass/Pydantic model (DB URL, default currency, currency rates relative to USD, default limits, fee/interest defaults, PBKDF2 iterations).
2. `app/core/`: `enums.py`, `money.py` (`Money` helpers + `CurrencyConverter`), `security.py` (PIN hashing/verification, ID generators).
3. `app/exceptions/`: `banking.py` (`BankingError` hierarchy).
4. `app/database/`: `base.py` (`Base`), `manager.py` (`DatabaseManager`).
5. `app/models/`: `orm.py` (6 normalized tables + indexes + constraints), `domain.py` (`Customer`, `Account`, `Transaction`, result DTOs).
6. `app/repositories/`: `customer_repository.py`, `account_repository.py`, `transaction_repository.py`, `audit_repository.py`.
7. `app/validators/`: `validation_service.py` (`ValidationService`).
8. `app/services/`: `banking_service.py` (`BankingService`).
9. `app/cli/`: `interface.py` + `main.py` + `maincode.py` wrapper.
10. `migrations/`, `scripts/init_db.py`, `scripts/migrate_legacy_data.py`, `benchmarks/benchmark_10k.py`, `tests/{unit,integration,edge_cases}/`.
