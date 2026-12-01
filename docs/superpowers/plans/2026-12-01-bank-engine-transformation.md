# Bank System Management Engine Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Transform the legacy plain-text CLI bank script into a modular, ACID-compliant, SQLAlchemy-backed Python Bank System Management Engine supporting 20+ banking operations, strict Decimal integrity, Alembic migrations, comprehensive pytest suites, and a verified 10,000-transaction benchmark.

**Architecture:** Layered OOP architecture separating configuration (`config/`), core primitives (`app/core/`), custom exceptions (`app/exceptions/`), database/session management (`app/database/`), ORM and domain models (`app/models/`), data repositories (`app/repositories/`), rule validation (`app/validators/`), business orchestration (`app/services/`), and CLI presentation (`app/cli/`, `main.py`). SQLite (WAL + FK + busy_timeout + `BEGIN IMMEDIATE`/optimistic version checks) is the default database while remaining SQL-portable to PostgreSQL.

**Tech Stack:** Python 3.14, SQLAlchemy 2.1+, Alembic 1.20+, Pydantic Settings, python-dotenv, pytest.

**Spec:** `docs/superpowers/specs/2026-12-01-bank-engine-design.md`

## Global Constraints

- Python 3.11+ compatible; no `pandas` dependency; keep dependencies minimal and listed in `requirements.txt`.
- All monetary values MUST use `decimal.Decimal` quantized to 2 decimal places (`ROUND_HALF_UP`); exchange rates use 6 decimal places. Never use `float` for money calculations.
- Default database is SQLite (`sqlite:///bank_system.db`), configurable via `DATABASE_URL`; all ORM types, constraints, and queries MUST remain compatible with PostgreSQL.
- Exact required class names: `Account`, `Customer`, `Transaction` (`app/models/domain.py`), `BankingService` (`app/services/banking_service.py`), `AccountRepository` (`app/repositories/account_repository.py`), `TransactionRepository` (`app/repositories/transaction_repository.py`), `DatabaseManager` (`app/database/manager.py`), `ValidationService` (`app/validators/validation_service.py`).
- Normalized tables: `customers`, `bank_accounts`, `transactions`, `transaction_types`, `account_statuses`, `audit_logs`.
- All 20 banking operations must be implemented with business rules, validation, and transaction/audit records, tested end-to-end.
- No hardcoded credentials or secrets; PIN hashing via PBKDF2-HMAC-SHA256 with random salt (`secrets`).
- All tests use isolated databases and pass cleanly with zero warnings/errors.

## Review Focus

- **Floating-point leakage:** Passing `float` or unquantized strings into deposits, transfers, or conversions must be normalized via `to_decimal()` and never suffer binary float rounding drift.
- **Concurrent balance races:** Multiple threads withdrawing/transferring from the same account on SQLite must never cause lost updates, negative balances (when `overdraft_limit == 0`), or unhandled lock crashes.
- **Idempotency replay & key collision:** Reusing an `idempotency_key` for an already completed operation must reject or safely prevent duplicate debit/credit without corrupting balances (`DuplicateTransactionError`).
- **Self-transfer & closed-account mutations:** Transferring to the same account, closing an account with non-zero balance, or transacting on `SUSPENDED`/`CLOSED`/`PENDING` accounts must fail atomically with rollback.
- **Reversal & refund consistency:** Reversing an internal transfer must reverse both debit and credit legs atomically and block double-reversals or reversals that would force a recipient negative.

---

### Task 1: Project Scaffolding, Configuration, Core Utilities & Custom Exceptions

**Files:**
- Create: `requirements.txt`, `.env.example`, `.gitignore`
- Create: `config/__init__.py`, `config/settings.py`
- Create: `app/__init__.py`, `app/core/__init__.py`, `app/core/enums.py`, `app/core/money.py`, `app/core/security.py`
- Create: `app/exceptions/__init__.py`, `app/exceptions/banking.py`
- Create: `tests/__init__.py`, `tests/conftest.py`, `tests/unit/__init__.py`, `tests/unit/test_money_and_security.py`

**Interfaces:**
- Produces:
  - `config.settings.Settings`, `config.settings.get_settings() -> Settings`
  - `app.core.enums`: `AccountType`, `AccountStatusCode`, `TransactionTypeCode`, `TransactionStatus`, `AuditAction`
  - `app.core.money`: `to_decimal(value) -> Decimal`, `quantize_money(amount) -> Decimal`, `quantize_rate(rate) -> Decimal`, `CurrencyConverter(rates: dict[str, Decimal])` with `.convert(amount, from_currency, to_currency) -> tuple[Decimal, Decimal]` (converted_amount, effective_rate)
  - `app.core.security`: `hash_pin(pin: str, iterations: int = ...) -> str`, `verify_pin(pin: str, stored_hash: str) -> bool`, `generate_uid() -> str`, `generate_reference(prefix: str = "TXN") -> str`
  - `app.exceptions.banking`: `BankingError`, `ValidationError`, `AccountNotFoundError`, `CustomerNotFoundError`, `TransactionNotFoundError`, `InsufficientFundsError`, `AccountStatusError`, `DuplicateTransactionError`, `LimitExceededError`, `MinimumBalanceError`, `CurrencyConversionError`, `ConcurrencyError`, `DatabaseOperationError`, `AuthenticationError`, `TransactionReversalError`, `RefundError`

- [ ] **Step 1: Write failing unit tests for money, currency conversion, security, and exceptions**

Create `tests/unit/test_money_and_security.py` testing:
- `to_decimal("100.125")` -> `Decimal("100.13")` (`ROUND_HALF_UP`), rejection of `NaN`/`Infinity`/invalid strings (`ValidationError`), rejection of `float` drift (`to_decimal("0.1") + to_decimal("0.2") == Decimal("0.30")`).
- `CurrencyConverter.convert(Decimal("100.00"), "USD", "EGP")` returns accurate quantized `(converted_amount, rate)` and raises `CurrencyConversionError` on unsupported currency or non-positive amount.
- `hash_pin("1234")` produces salted PBKDF2 hash, `verify_pin("1234", h)` returns `True`, `verify_pin("9999", h)` returns `False`, and `generate_uid()` / `generate_reference()` produce unique strings.
- `Settings` loads defaults cleanly without requiring `.env` and allows currency rate overrides.

- [ ] **Step 2: Run pytest to verify tests fail**

Run: `pytest tests/unit/test_money_and_security.py -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: Implement packaging config, settings, enums, money, security, and exceptions**

- `requirements.txt`: `SQLAlchemy>=2.0,<3.0`, `alembic>=1.13,<2.0`, `pydantic>=2.6,<3.0`, `pydantic-settings>=2.2,<3.0`, `python-dotenv>=1.0,<2.0`, `pytest>=8.0,<10.0`.
- `.env.example`: `DATABASE_URL=sqlite:///bank_system.db`, `DEFAULT_CURRENCY=EGP`, `DEFAULT_DAILY_LIMIT=50000.00`, `DEFAULT_MIN_BALANCE=0.00`, `INTERBANK_TRANSFER_FEE=15.00`, `SAVINGS_ANNUAL_INTEREST_RATE=0.0850`, `CURRENT_ANNUAL_INTEREST_RATE=0.0000`, `PBKDF2_ITERATIONS=120000`, `EXCHANGE_RATES_JSON={"USD":1.0,"EGP":49.50,"EUR":0.92,"GBP":0.79,"SAR":3.75}`.
- `.gitignore`: standard Python, `.venv/`, `*.db`, `*.db-wal`, `*.db-shm`, `.env`, `.pytest_cache/`, `__pycache__/`, `.superpowers/`.
- `config/settings.py`: `Settings(BaseSettings)` with `ConfigDict(env_file=".env", extra="ignore")`, default realistic USD-pegged rates (`USD=1.0`, `EGP=49.50`, `EUR=0.92`, `GBP=0.79`, `SAR=3.75`), `@lru_cache` `get_settings(env_file=None)`.
- `app/core/enums.py`: `StrEnum` classes for `AccountType` (`SAVINGS="SAVINGS"`, `CURRENT="CURRENT"`), `AccountStatusCode` (`PENDING`, `ACTIVE`, `SUSPENDED`, `CLOSED`), `TransactionTypeCode` covering all 20 operations (`ACCOUNT_CREATION`, `ACCOUNT_CLOSURE`, `ACCOUNT_ACTIVATION`, `ACCOUNT_SUSPENSION`, `CASH_DEPOSIT`, `CASH_WITHDRAWAL`, `INTERNAL_TRANSFER_OUT`, `INTERNAL_TRANSFER_IN`, `INTERBANK_TRANSFER`, `BALANCE_INQUIRY`, `TRANSACTION_HISTORY`, `STATEMENT_GENERATION`, `CURRENCY_CONVERSION`, `INTEREST_CALCULATION`, `INTEREST_CREDIT`, `SERVICE_FEE`, `REFUND`, `TRANSACTION_REVERSAL`, `DAILY_LIMIT_VALIDATION`, `MINIMUM_BALANCE_VALIDATION`, `ACCOUNT_UPDATE`), `TransactionStatus` (`COMPLETED`, `FAILED`, `REVERSED`), `AuditAction`.
- `app/core/money.py`: `Decimal` helpers (`ROUND_HALF_UP`, 2dp money, 6dp rates) and `CurrencyConverter`.
- `app/core/security.py`: `PBKDF2-HMAC-SHA256` hashing (`pbkdf2_sha256$<iterations>$<salt_hex>$<digest_hex>`) using `hashlib.pbkdf2_hmac`, `hmac.compare_digest`, `secrets.token_hex`, `uuid.uuid4`.
- `app/exceptions/banking.py`: `BankingError(Exception)` base with `code: str` and `message: str`, and all specific exception subclasses.

- [ ] **Step 4: Run unit tests to verify pass**

Run: `pytest tests/unit/test_money_and_security.py -v`
Expected: PASS

- [ ] **Step 5: Commit Task 1**

```bash
git add requirements.txt .env.example .gitignore config/ app/ tests/
git commit -m "feat: add project config, core utilities, enums, and exceptions"
```

---

### Task 2: Database Manager, Normalized ORM Models & Alembic Migrations

**Files:**
- Create: `app/database/__init__.py`, `app/database/base.py`, `app/database/manager.py`
- Create: `app/models/__init__.py`, `app/models/orm.py`
- Create: `alembic.ini`, `migrations/env.py`, `migrations/script.py.mako`, `migrations/versions/0001_initial_schema.py`
- Create: `scripts/__init__.py`, `scripts/init_db.py`
- Modify: `tests/conftest.py`
- Create: `tests/integration/__init__.py`, `tests/integration/test_database_and_migrations.py`

**Interfaces:**
- Produces:
  - `app.database.base.Base(DeclarativeBase)`
  - `app.database.manager.DatabaseManager(database_url: str, echo: bool = False, pool_size: int = 10, max_overflow: int = 20)` with:
    - `.engine`
    - `.create_tables() -> None`
    - `.seed_reference_data() -> None` (idempotently seeds `account_statuses` and `transaction_types`)
    - `.session() -> Iterator[Session]` (context manager)
    - `.transaction() -> Iterator[Session]` (ACID context manager: `BEGIN IMMEDIATE` on SQLite, commit on clean exit, rollback on any exception, retry on transient SQLite lock `OperationalError`)
    - `.dispose() -> None`
  - `app.models.orm`: `CustomerModel`, `AccountStatusModel`, `TransactionTypeModel`, `BankAccountModel`, `TransactionModel`, `AuditLogModel`
  - `scripts.init_db.initialize_database(database_url: str | None = None, use_alembic: bool = True) -> DatabaseManager`

- [ ] **Step 1: Write failing integration tests for schema, constraints, reference seeding, ACID rollback, and Alembic migration**

Create `tests/integration/test_database_and_migrations.py` testing:
- Running Alembic upgrade head against a fresh temp SQLite database creates all 6 tables (`customers`, `account_statuses`, `transaction_types`, `bank_accounts`, `transactions`, `audit_logs`) and expected indexes/foreign keys.
- `seed_reference_data()` populates all 4 `AccountStatusCode` rows and all 21 `TransactionTypeCode` rows idempotently (calling twice does not duplicate or fail).
- Foreign key enforcement on SQLite rejects inserting a `BankAccountModel` with nonexistent `customer_id`.
- Check constraint rejects inserting a negative `balance` when `overdraft_limit == 0` (via `balance + overdraft_limit >= 0`).
- `DatabaseManager.transaction()` commits on success and rolls back completely when an exception is raised mid-transaction.

- [ ] **Step 2: Run pytest to verify tests fail**

Run: `pytest tests/integration/test_database_and_migrations.py -v`
Expected: FAIL

- [ ] **Step 3: Implement `Base`, `orm.py`, `DatabaseManager`, Alembic configuration + `0001_initial_schema.py`, and `scripts/init_db.py`**

Key implementation details:
- `BankAccountModel`: `Numeric(18, 2)` for `balance`, `minimum_balance`, `daily_limit`, `overdraft_limit`; `Numeric(6, 4)` for `interest_rate`; `CheckConstraint("balance + overdraft_limit >= 0", name="ck_bank_accounts_balance_within_overdraft")`; `CheckConstraint("minimum_balance >= 0", name="ck_bank_accounts_non_negative_min_balance")`; `CheckConstraint("daily_limit >= 0", name="ck_bank_accounts_non_negative_daily_limit")`; `CheckConstraint("overdraft_limit >= 0", name="ck_bank_accounts_non_negative_overdraft")`; `version: Mapped[int]` default `1`.
- `TransactionModel`: `transaction_uid`, `reference_code`, `idempotency_key` (unique nullable), `account_id` FK, `counterparty_account_id` nullable FK, `external_account_ref`, `transaction_type_id` FK, `amount Numeric(18, 2)` with `CheckConstraint("amount >= 0")`, `currency`, `converted_amount`, `target_currency`, `exchange_rate`, `balance_before`, `balance_after`, `status`, `related_transaction_id` self-FK, `description`, `created_at` indexed, plus composite index `ix_transactions_account_created` and `ix_transactions_account_type_created`.
- `DatabaseManager`: detects `sqlite` vs `postgresql` from URL. On SQLite `connect` event: executes `PRAGMA foreign_keys=ON`, `PRAGMA busy_timeout=10000`, `PRAGMA journal_mode=WAL` (skipped for `:memory:`), `PRAGMA synchronous=NORMAL`. In `.transaction()`: uses a SQLite write lock (`threading.RLock()` per `DatabaseManager` for intra-process thread safety + `BEGIN IMMEDIATE` on SQLite + bounded retry with jitter on `OperationalError` locked) so multi-threaded SQLite workloads serialize cleanly without losing updates or failing prematurely.
- `migrations/env.py` configures SQLAlchemy URL dynamically from `config.get_main_option("sqlalchemy.url")` or `get_settings().database_url`, targeting `Base.metadata`.

- [ ] **Step 4: Run integration tests to verify pass**

Run: `pytest tests/integration/test_database_and_migrations.py -v`
Expected: PASS

- [ ] **Step 5: Commit Task 2**

```bash
git add app/database/ app/models/ alembic.ini migrations/ scripts/ tests/
git commit -m "feat: implement SQLAlchemy ORM schema, DatabaseManager, and Alembic migrations"
```

---

### Task 3: Domain Models, Repositories & ValidationService

**Files:**
- Create: `app/models/domain.py`
- Create: `app/repositories/__init__.py`, `app/repositories/base.py`, `app/repositories/customer_repository.py`, `app/repositories/account_repository.py`, `app/repositories/transaction_repository.py`, `app/repositories/audit_repository.py`
- Create: `app/validators/__init__.py`, `app/validators/validation_service.py`
- Create: `tests/unit/test_domain_models.py`, `tests/unit/test_validation_service.py`, `tests/integration/test_repositories.py`

**Interfaces:**
- Produces:
  - `app.models.domain`:
    - `Customer`: dataclass/OOP model (`id`, `customer_code`, `full_name`, `email`, `phone`, `is_active`, `created_at`, `updated_at`, `.from_orm(model)`)
    - `Account`: OOP model (`id`, `account_number`, `customer_id`, `account_type`, `currency`, `balance`, `minimum_balance`, `daily_limit`, `overdraft_limit`, `interest_rate`, `status`, `version`, `opened_at`, `closed_at`, `updated_at`, `.available_balance`, `.can_debit(amount)`, `.from_orm(model)`)
    - `Transaction`: OOP model (`id`, `transaction_uid`, `reference_code`, `idempotency_key`, `account_id`, `counterparty_account_id`, `external_account_ref`, `transaction_type`, `amount`, `currency`, `converted_amount`, `target_currency`, `exchange_rate`, `balance_before`, `balance_after`, `status`, `related_transaction_id`, `description`, `created_at`, `.from_orm(model)`)
    - Result DTOs: `BalanceInquiryResult`, `AccountStatement`, `InterestCalculationResult`, `LimitCheckResult`, `BalanceCheckResult`, `CurrencyConversionResult`
  - `app.repositories.customer_repository.CustomerRepository(session: Session)`
  - `app.repositories.account_repository.AccountRepository(session: Session)`: `create(...)`, `get_by_account_number(...)`, `get_by_id(...)`, `get_for_update(account_number)` (uses `with_for_update()` on non-SQLite), `get_many_for_update_ordered(account_numbers)` (deadlock-free sorted order), `update_balance_optimistic(account_model, new_balance)` (checks `version` match, increments `version`, raises `ConcurrencyError` on conflict), `update_status(...)`, `update_fields(...)`, `generate_next_account_number()`
  - `app.repositories.transaction_repository.TransactionRepository(session: Session)`: `create(...)`, `get_by_uid(...)`, `get_by_idempotency_key(...)`, `list_for_account(...)` (supports limit, offset, start_date, end_date, transaction_type), `get_daily_debit_total(account_id, on_date)`, `get_refunded_total(original_transaction_id)`, `mark_reversed(txn_model)`
  - `app.repositories.audit_repository.AuditRepository(session: Session)`: `log(...)`, `list_for_entity(...)`
  - `app.validators.validation_service.ValidationService`: `validate_positive_amount(...)`, `validate_currency(...)`, `validate_customer_name(...)`, `validate_account_type(...)`, `validate_pin(...)`, `validate_account_active(...)`, `validate_sufficient_funds(...)`, `validate_minimum_balance(...)`, `validate_daily_limit(...)`, `validate_transfer_accounts(...)`, `validate_account_closure(...)`, `validate_reversal(...)`, `validate_refund(...)`

- [ ] **Step 1: Write failing unit & integration tests for domain models, repositories, and ValidationService**

Create:
- `tests/unit/test_domain_models.py` (Account `available_balance`, `can_debit`, `Customer` / `Transaction` construction)
- `tests/unit/test_validation_service.py` (zero/negative amounts, invalid currency, invalid account type, inactive/closed status, minimum balance violation, daily limit exceeded, self-transfer, closure with non-zero balance)
- `tests/integration/test_repositories.py` (CRUD, ordered locking, optimistic version conflict detection raising `ConcurrencyError`, daily debit sum calculation, paginated transaction history, idempotency key lookup, audit log persistence).

- [ ] **Step 2: Run pytest to verify tests fail**

Run: `pytest tests/unit/test_domain_models.py tests/unit/test_validation_service.py tests/integration/test_repositories.py -v`
Expected: FAIL

- [ ] **Step 3: Implement `domain.py`, repositories, and `ValidationService`**

Ensure `AccountRepository.update_balance_optimistic` executes an explicit `UPDATE bank_accounts SET balance=:b, version=version+1, updated_at=:ts WHERE id=:id AND version=:v` and checks `result.rowcount == 1`, raising `ConcurrencyError` if `rowcount == 0`, then refreshes/syncs the ORM object so SQLite and PostgreSQL both enforce atomic optimistic concurrency.

- [ ] **Step 4: Run tests to verify pass**

Run: `pytest tests/unit/test_domain_models.py tests/unit/test_validation_service.py tests/integration/test_repositories.py -v`
Expected: PASS

- [ ] **Step 5: Commit Task 3**

```bash
git add app/models/domain.py app/repositories/ app/validators/ tests/
git commit -m "feat: add domain models, repositories with optimistic locking, and ValidationService"
```

---

### Task 4: BankingService (All 20 Operations, ACID Transactions, Idempotency & Concurrency)

**Files:**
- Create: `app/services/__init__.py`, `app/services/banking_service.py`
- Create: `tests/integration/test_banking_operations.py`
- Create: `tests/edge_cases/__init__.py`, `tests/edge_cases/test_edge_cases_and_concurrency.py`

**Interfaces:**
- Produces:
  - `app.services.banking_service.BankingService(db_manager: DatabaseManager, settings: Settings | None = None)` with all 20 operations:
    1. `create_account(full_name, account_type, initial_deposit=Decimal("0.00"), currency=None, pin=None, email=None, phone=None, minimum_balance=None, daily_limit=None, overdraft_limit=None, interest_rate=None, activate_immediately=True, account_number=None, idempotency_key=None) -> tuple[Customer, Account]`
    2. `close_account(account_number, reason="", actor="system", idempotency_key=None) -> Account`
    3. `activate_account(account_number, actor="system", idempotency_key=None) -> Account`
    4. `suspend_account(account_number, reason="", actor="system", idempotency_key=None) -> Account`
    5. `deposit(account_number, amount, description="Cash deposit", actor="customer", idempotency_key=None) -> Transaction`
    6. `withdraw(account_number, amount, description="Cash withdrawal", actor="customer", idempotency_key=None) -> Transaction`
    7. `transfer(source_account_number, target_account_number, amount, description="Internal transfer", actor="customer", idempotency_key=None) -> tuple[Transaction, Transaction]`
    8. `interbank_transfer(source_account_number, external_bank_code, external_account_ref, amount, description="Interbank transfer", actor="customer", idempotency_key=None) -> tuple[Transaction, Transaction | None]`
    9. `get_balance(account_number, record_event=False, actor="customer") -> BalanceInquiryResult`
    10. `get_transaction_history(account_number, limit=50, offset=0, start_date=None, end_date=None, transaction_type=None, record_event=False) -> list[Transaction]`
    11. `generate_statement(account_number, start_date=None, end_date=None, limit=100, record_event=True) -> AccountStatement`
    12. `convert_currency(amount, from_currency, to_currency, account_number=None, record_event=False, idempotency_key=None) -> CurrencyConversionResult`
    13. `calculate_interest(account_number, days=30, record_event=False) -> InterestCalculationResult`
    14. `credit_interest(account_number, days=30, actor="system", idempotency_key=None) -> Transaction`
    15. `deduct_service_fee(account_number, amount, reason="Account service fee", actor="system", idempotency_key=None) -> Transaction`
    16. `process_refund(original_transaction_uid, amount=None, reason="Refund", actor="system", idempotency_key=None) -> Transaction`
    17. `reverse_transaction(original_transaction_uid, reason="Reversal", actor="system", idempotency_key=None) -> list[Transaction]`
    18. `validate_daily_limit(account_number, amount, record_event=False) -> LimitCheckResult`
    19. `validate_minimum_balance(account_number, amount, record_event=False) -> BalanceCheckResult`
    20. `update_account_info(account_number, full_name=None, email=None, phone=None, pin=None, daily_limit=None, minimum_balance=None, interest_rate=None, account_type=None, actor="customer", idempotency_key=None) -> tuple[Customer, Account]`
    - Plus `authenticate_account(account_number, pin) -> Account` for PIN verification when PIN is configured.

- [ ] **Step 1: Write failing integration and edge-case tests covering all 20 operations + concurrency + failure rollback**

Create:
- `tests/integration/test_banking_operations.py`: dedicated tests exercising all 20 banking operations end-to-end, verifying balance changes, transaction records, audit logs, cross-currency internal transfers, statement opening/closing balances, partial & full refunds, single-leg & dual-leg transfer reversals, and failure audit/rollback.
- `tests/edge_cases/test_edge_cases_and_concurrency.py`: tests covering all boundary/edge cases from Spec Section 7:
  - Zero and negative amounts
  - Extremely large amounts (e.g. `Decimal("999999999999.99")`)
  - Insufficient balance
  - Invalid/nonexistent account numbers
  - Duplicate idempotency keys (raises `DuplicateTransactionError` and does not double-debit/credit)
  - Transfer to nonexistent account (atomic rollback)
  - Transfer between same account (`ValidationError`)
  - Concurrent multi-threaded withdrawals and transfers on a file-backed SQLite database (verifies exact conservation of total money and zero negative balances)
  - Simulated mid-transfer DB failure (verifies atomic rollback leaves sender & receiver unchanged)
  - Account closure with outstanding balance (`AccountStatusError` / `ValidationError`)
  - Daily transaction limit violations (`LimitExceededError`) and minimum balance violations (`MinimumBalanceError`)
  - Reversing an already-reversed transaction (`TransactionReversalError`).

- [ ] **Step 2: Run pytest to verify tests fail**

Run: `pytest tests/integration/test_banking_operations.py tests/edge_cases/test_edge_cases_and_concurrency.py -v`
Expected: FAIL

- [ ] **Step 3: Implement `BankingService` in `app/services/banking_service.py`**

Key design notes:
- Keep `BankingService` clean by decomposing shared helpers: `_record_audit_outside_rollback` (if needed) or transactional helpers `_execute_credit`, `_execute_debit`, `_get_transaction_type_id`.
- For `transfer`: sort `[source_account_number, target_account_number]` before locking via `get_many_for_update_ordered`, convert currency if `source.currency != target.currency`, debit source, credit target, insert both `TransactionModel` rows linked via `related_transaction_id`, log audit event.
- For `interbank_transfer`: debit principal (`INTERBANK_TRANSFER`) and configurable interbank fee (`SERVICE_FEE` if fee > 0) atomically inside one transaction, checking daily limit against `amount` (or total debit) and available funds against `amount + fee`.
- For `reverse_transaction`: handle `CASH_DEPOSIT`, `CASH_WITHDRAWAL`, `SERVICE_FEE`, `INTEREST_CREDIT`, `INTERBANK_TRANSFER`, and paired `INTERNAL_TRANSFER_OUT`/`INTERNAL_TRANSFER_IN` (reversing both sides atomically!).

- [ ] **Step 4: Run all tests so far to verify pass**

Run: `pytest tests/ -v`
Expected: PASS (0 failures, 0 warnings)

- [ ] **Step 5: Commit Task 4**

```bash
git add app/services/ tests/
git commit -m "feat: implement BankingService with all 20 operations, ACID safety, and edge-case tests"
```

---

### Task 5: Interactive CLI, Legacy Data Migration Script & Entrypoint

**Files:**
- Create: `app/cli/__init__.py`, `app/cli/interface.py`
- Create: `scripts/migrate_legacy_data.py`
- Create: `main.py`
- Modify: `maincode.py`
- Create: `tests/integration/test_legacy_migration.py`

**Interfaces:**
- Produces:
  - `app.cli.interface.BankingCLI(service: BankingService)` with `.run()`
  - `scripts.migrate_legacy_data.migrate_legacy_files(service: BankingService, db_manager: DatabaseManager, data_path: Path, archive_path: Path) -> MigrationSummary`
  - `main.main()`

- [ ] **Step 1: Write failing integration test for legacy `data.txt` & `archive.txt` migration + CLI smoke test**

Create `tests/integration/test_legacy_migration.py`:
- Tests importing the real `data.txt` and `archive.txt` into a fresh temporary SQLite DB:
  - Verifies all 7 legacy accounts (`1200`, `1000`, `1300`, `1301`, `1302`, `1303`, `1304`) are created with trimmed names, normalized `SAVINGS`/`CURRENT` types, exact `Decimal` balances (`52500.00`, `6497.50`, `10601.00`, `100.00`, `10000.00`, `10000.00`, `600.00`).
  - Verifies historical transactions from `archive.txt` (including accounts like `1305` if present only in archive, handled safely as historical/closed or archived customer record without corrupting active balances!) are imported idempotently (re-running migration skips already imported entries).
- Tests `BankingCLI` non-interactive input stream (using `io.StringIO` / `monkeypatch` stdin) for sign up, login, balance inquiry, deposit, currency conversion, and exit.

- [ ] **Step 2: Run pytest to verify tests fail**

Run: `pytest tests/integration/test_legacy_migration.py -v`
Expected: FAIL

- [ ] **Step 3: Implement `scripts/migrate_legacy_data.py`, `app/cli/interface.py`, `main.py`, and update `maincode.py`**

- `scripts/migrate_legacy_data.py`: parses CSV rows, strips whitespace, normalizes `S`/`C`, skips duplicate runs via deterministic idempotency keys (`legacy-account-<num>`, `legacy-archive-row-<line_no>`), preserves current balances from `data.txt` as authoritative while importing `archive.txt` history cleanly.
- `app/cli/interface.py`: preserves the familiar main menu & logged-in banking menu while exposing all 20 banking operations cleanly, catching `BankingError` subclasses gracefully with clear messages and zero crashes.
- `main.py`: initializes `Settings`, `DatabaseManager`, runs `create_tables()` + `seed_reference_data()`, instantiates `BankingService` and `BankingCLI`, supports `--init-db`, `--migrate-legacy`, `--help`.
- `maincode.py`: thin wrapper calling `main.main()` under `if __name__ == "__main__":` so legacy invocation still works.

- [ ] **Step 4: Run full pytest suite to verify pass**

Run: `pytest tests/ -v`
Expected: PASS

- [ ] **Step 5: Commit Task 5**

```bash
git add app/cli/ scripts/ main.py maincode.py tests/
git commit -m "feat: add interactive CLI, legacy data migration script, and main entrypoint"
```

---

### Task 6: 10,000-Transaction Benchmark & README Documentation

**Files:**
- Create: `benchmarks/__init__.py`, `benchmarks/benchmark_10k.py`
- Modify: `README.md`

**Interfaces:**
- Produces:
  - `benchmarks.benchmark_10k.run_benchmark(total_transactions: int = 10000, database_url: str | None = None, seed_accounts: int = 200) -> BenchmarkReport`
  - CLI executable `python -m benchmarks.benchmark_10k` outputting structured metrics: total processed, successful, failed, per-operation counts, total duration, throughput (tx/sec), average/p95/max latency (ms), DB file size & query timing, and data integrity violation count (`0`).

- [ ] **Step 1: Implement `benchmarks/benchmark_10k.py`**

- Generates a realistic workload of **10,000 simulated transactions** spanning **all 20 banking operation types** (creations, activations, suspensions, closures, deposits, withdrawals, internal transfers, interbank transfers, balance inquiries, history queries, statement generations, currency conversions, interest calculations, interest credits, service fees, refunds, reversals, daily limit checks, minimum balance checks, account info updates).
- Uses an isolated benchmark database (temporary or `benchmarks/benchmark_run.db`, cleaned up or selectable via CLI args).
- After execution, runs a full database consistency & ledger reconciliation audit verifying:
  - All balances match expected arithmetic and satisfy `balance + overdraft_limit >= 0`.
  - Zero duplicate `transaction_uid`, `reference_code`, or `idempotency_key`.
  - Zero orphaned foreign keys across `bank_accounts`, `transactions`, `audit_logs`.
- Prints full measured report and asserts `data_integrity_violations == 0`.

- [ ] **Step 2: Run the 10,000-transaction benchmark and record actual measured numbers**

Run: `python -m benchmarks.benchmark_10k --transactions 10000`
Expected: 10,000 transactions processed across all 20 operation types, 0 data integrity violations.

- [ ] **Step 3: Run full pytest suite**

Run: `pytest tests/ -v`
Expected: All tests pass.

- [ ] **Step 4: Update `README.md` with complete professional documentation & verified results**

Include: overview, stack, architecture, ER/schema & relationships, all 20 operations, installation, configuration, DB init & Alembic migrations, legacy migration, programmatic & CLI usage examples, testing instructions, benchmark instructions, actual measured benchmark & test results, and known limitations.

- [ ] **Step 5: Commit Task 6**

```bash
git add benchmarks/ README.md
git commit -m "feat: add 10k-transaction benchmark suite and update README with verified metrics"
```
