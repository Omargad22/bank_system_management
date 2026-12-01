"""Interactive command-line interface exposing all 20 ACID banking operations."""

from __future__ import annotations

from typing import Callable

from app.core.enums import AccountType
from app.exceptions.banking import (
    AccountNotFoundError,
    BankingError,
    TransactionNotFoundError,
    ValidationError,
)
from app.models.domain import Account
from app.repositories.account_repository import AccountRepository
from app.repositories.transaction_repository import TransactionRepository
from app.services.banking_service import BankingService

_ACCOUNT_TYPE_ALIASES: dict[str, str] = {
    "S": AccountType.SAVINGS.value,
    "SAVING": AccountType.SAVINGS.value,
    "SAVINGS": AccountType.SAVINGS.value,
    "C": AccountType.CURRENT.value,
    "CURRENT": AccountType.CURRENT.value,
}


class BankingCLI:
    """Menu-driven interactive CLI preserving legacy flows over BankingService."""

    def __init__(self, service: BankingService) -> None:
        self.service = service

    def _prompt(self, message: str) -> str:
        return input(message).strip()

    def _prompt_optional(self, message: str) -> str | None:
        value = self._prompt(message)
        return value if value else None

    def _prompt_int(self, message: str, default: int | None = None) -> int:
        raw = self._prompt(message)
        if not raw and default is not None:
            return default
        try:
            return int(raw)
        except ValueError as exc:
            raise ValidationError(f"Invalid integer value: {raw!r}") from exc

    def _print_error(self, exc: BankingError) -> None:
        print(f"[ERROR] {exc.code}: {exc.message}")

    def _run_guarded(self, fn: Callable[[], None]) -> bool:
        try:
            fn()
            return True
        except BankingError as exc:
            self._print_error(exc)
            return False

    def _print_banner(self) -> None:
        print("=" * 60)
        print("              BANK SYSTEM MANAGEMENT ENGINE")
        print("=" * 60)

    def _print_main_menu(self) -> None:
        print("\nMAIN MENU")
        print("  1. Sign Up (Create Account)")
        print("  2. Log In")
        print("  3. Currency Conversion")
        print("  4. Account Administration (Activate / Suspend / Set PIN)")
        print("  5. Exit")

    def _print_logged_in_menu(self, account: Account) -> None:
        print("\n" + "-" * 60)
        print(
            f"LOGGED IN | Account: {account.account_number} "
            f"({account.account_type.value}, {account.currency}, {account.status.value})"
        )
        print("-" * 60)
        print("  1.  Balance Inquiry")
        print("  2.  Withdraw")
        print("  3.  Deposit")
        print("  4.  Internal Transfer")
        print("  5.  Close Account")
        print("  6.  Transaction History")
        print("  7.  Account Statement")
        print("  8.  Interbank Transfer")
        print("  9.  Currency Conversion")
        print("  10. Calculate Interest")
        print("  11. Credit Interest")
        print("  12. Deduct Service Fee")
        print("  13. Process Refund")
        print("  14. Reverse Transaction")
        print("  15. Validate Daily Limit")
        print("  16. Validate Minimum Balance")
        print("  17. Update Account Info")
        print("  18. Suspend Account")
        print("  19. Return to Main Menu")
        print("  20. Exit")

    # ------------------------------------------------------------------
    # Main menu handlers
    # ------------------------------------------------------------------

    def _handle_signup(self) -> None:
        full_name = self._prompt("Enter Your Name: ")
        raw_type = self._prompt("Enter Account Type [S for Savings | C for Current]: ")
        normalized_type = _ACCOUNT_TYPE_ALIASES.get(raw_type.upper(), raw_type)
        initial_deposit = self._prompt("Enter Initial Deposit Amount: ")
        currency = self._prompt_optional(
            f"Enter Currency [default {self.service.settings.default_currency}]: "
        )
        pin = self._prompt_optional("Set 4-8 Digit PIN (recommended for login, Enter to skip): ")
        email = self._prompt_optional("Email (optional, Enter to skip): ")
        phone = self._prompt_optional("Phone (optional, Enter to skip): ")

        customer, account = self.service.create_account(
            full_name=full_name,
            account_type=normalized_type,
            initial_deposit=initial_deposit,
            currency=currency,
            pin=pin,
            email=email,
            phone=phone,
        )
        print(
            f"Account Created Successfully! Holder: {customer.full_name} | "
            f"Account Number : {account.account_number} | "
            f"Balance: {account.balance} {account.currency}"
        )

    def _handle_login(self) -> bool:
        account_number = self._prompt("Enter Account Number: ")
        pin = self._prompt("Enter PIN: ")
        account = self.service.authenticate_account(account_number, pin)
        print(f"Welcome back! Logged into account {account.account_number}.")
        return self._logged_in_loop(account)

    def _handle_currency_conversion(self, account_number: str | None = None) -> None:
        amount = self._prompt("Amount to convert: ")
        from_currency = self._prompt("From currency (USD, EUR, GBP, EGP, SAR): ")
        to_currency = self._prompt("To currency (USD, EUR, GBP, EGP, SAR): ")
        result = self.service.convert_currency(
            amount=amount,
            from_currency=from_currency,
            to_currency=to_currency,
            account_number=account_number,
            record_event=account_number is not None,
        )
        print(
            f"Conversion Result: {result.original_amount} {result.from_currency} = "
            f"{result.converted_amount} {result.to_currency} "
            f"(rate: {result.exchange_rate})"
        )

    def _handle_admin_menu(self) -> None:
        while True:
            print("\nACCOUNT ADMINISTRATION")
            print("  1. Activate Account")
            print("  2. Suspend Account")
            print("  3. Set / Update Account PIN")
            print("  4. Back to Main Menu")
            choice = self._prompt("Enter choice: ")
            if choice == "1":
                def _activate() -> None:
                    acct_num = self._prompt("Account Number to activate: ")
                    updated = self.service.activate_account(acct_num, actor="admin")
                    print(f"Account {updated.account_number} is now {updated.status.value}.")

                self._run_guarded(_activate)
            elif choice == "2":
                def _suspend() -> None:
                    acct_num = self._prompt("Account Number to suspend: ")
                    reason = self._prompt("Reason (optional): ")
                    updated = self.service.suspend_account(
                        acct_num, reason=reason, actor="admin"
                    )
                    print(f"Account {updated.account_number} is now {updated.status.value}.")

                self._run_guarded(_suspend)
            elif choice == "3":
                def _set_pin() -> None:
                    acct_num = self._prompt("Account Number: ")
                    if not acct_num:
                        raise ValidationError("Account number must be a non-empty string.")
                    with self.service.db_manager.session() as session:
                        acct_model = AccountRepository(session).get_by_account_number(
                            acct_num
                        )
                        if acct_model is None:
                            raise AccountNotFoundError(
                                f"Account {acct_num!r} was not found.",
                                details={"account_number": acct_num},
                            )
                        has_pin = bool(acct_model.pin_hash)

                    if has_pin:
                        current_pin = self._prompt("Current PIN: ")
                        self.service.authenticate_account(acct_num, current_pin)

                    new_pin = self._prompt("New 4-8 Digit PIN: ")
                    _, updated = self.service.update_account_info(
                        acct_num,
                        pin=new_pin,
                        actor="customer" if has_pin else "admin",
                    )
                    print(f"PIN updated for account {updated.account_number}.")

                self._run_guarded(_set_pin)
            elif choice == "4":
                return
            else:
                print("Invalid choice. Please enter 1-4.")

    # ------------------------------------------------------------------
    # Logged-in operations
    # ------------------------------------------------------------------

    def _handle_balance_inquiry(self, acct_num: str) -> None:
        res = self.service.get_balance(acct_num, record_event=True)
        print(
            f"Balance: {res.balance} {res.currency} | "
            f"Available: {res.available_balance} {res.currency} | "
            f"Status: {res.status.value}"
        )

    def _handle_withdraw(self, acct_num: str) -> None:
        amount = self._prompt("Enter amount to withdraw: ")
        desc = self._prompt_optional("Description (optional): ") or "Cash withdrawal"
        txn = self.service.withdraw(acct_num, amount, description=desc)
        print(
            f"Withdrawal successful. Ref: {txn.reference_code} | "
            f"New Balance: {txn.balance_after} {txn.currency}"
        )

    def _handle_deposit(self, acct_num: str) -> None:
        amount = self._prompt("Enter amount to deposit: ")
        desc = self._prompt_optional("Description (optional): ") or "Cash deposit"
        txn = self.service.deposit(acct_num, amount, description=desc)
        print(
            f"Deposit successful. Ref: {txn.reference_code} | "
            f"New Balance: {txn.balance_after} {txn.currency}"
        )

    def _handle_internal_transfer(self, acct_num: str) -> None:
        target = self._prompt("Target Account Number: ")
        amount = self._prompt("Transfer Amount: ")
        desc = self._prompt_optional("Description (optional): ") or "Internal transfer"
        out_txn, in_txn = self.service.transfer(acct_num, target, amount, description=desc)
        print(
            f"Transfer complete. Out Ref: {out_txn.reference_code} | "
            f"Debited: {out_txn.amount} {out_txn.currency} | "
            f"Credited: {in_txn.amount} {in_txn.currency} | "
            f"New Balance: {out_txn.balance_after} {out_txn.currency}"
        )

    def _handle_close_account(self, acct_num: str) -> bool:
        reason = self._prompt("Reason for closing account (optional): ")
        closed = self.service.close_account(acct_num, reason=reason, actor="customer")
        print(f"Account {closed.account_number} has been CLOSED.")
        return True

    def _handle_transaction_history(self, acct_num: str) -> None:
        limit = self._prompt_int("Number of recent transactions [default 10]: ", default=10)
        txns = self.service.get_transaction_history(
            acct_num, limit=limit, record_event=True
        )
        if not txns:
            print("No transactions found.")
            return
        for txn in txns:
            print(
                f"  {txn.created_at.isoformat()} | {txn.transaction_type.value} | "
                f"{txn.amount} {txn.currency} | Bal: {txn.balance_after} | "
                f"UID: {txn.transaction_uid} | Status: {txn.status.value}"
            )

    def _handle_statement(self, acct_num: str) -> None:
        limit = self._prompt_int("Max statement rows [default 20]: ", default=20)
        stmt = self.service.generate_statement(acct_num, limit=limit, record_event=True)
        print(
            f"Statement for {stmt.customer.full_name} ({stmt.account.account_number}) | "
            f"Opening: {stmt.opening_balance} | Closing: {stmt.closing_balance} | "
            f"Credits: {stmt.total_credits} | Debits: {stmt.total_debits} | "
            f"Rows: {stmt.transaction_count}"
        )
        for txn in stmt.transactions:
            print(
                f"  {txn.created_at.isoformat()} | {txn.transaction_type.value} | "
                f"{txn.amount} {txn.currency} -> {txn.balance_after}"
            )

    def _handle_interbank_transfer(self, acct_num: str) -> None:
        bank_code = self._prompt("External Bank Code: ")
        ext_ref = self._prompt("External Account / IBAN: ")
        amount = self._prompt("Transfer Amount: ")
        desc = self._prompt_optional("Description (optional): ") or "Interbank transfer"
        principal, fee = self.service.interbank_transfer(
            acct_num, bank_code, ext_ref, amount, description=desc
        )
        fee_msg = f" + Fee: {fee.amount} {fee.currency}" if fee else ""
        final_bal = fee.balance_after if fee else principal.balance_after
        print(
            f"Interbank transfer sent ({principal.external_account_ref}): "
            f"{principal.amount} {principal.currency}{fee_msg} | New Balance: {final_bal}"
        )

    def _handle_calculate_interest(self, acct_num: str) -> None:
        days = self._prompt_int("Days to project [default 30]: ", default=30)
        res = self.service.calculate_interest(acct_num, days=days, record_event=True)
        print(
            f"Interest Preview ({res.days} days @ {res.annual_rate}): "
            f"Interest = {res.interest_amount} {res.currency} | "
            f"Projected Balance = {res.projected_balance} {res.currency}"
        )

    def _handle_credit_interest(self, acct_num: str) -> None:
        days = self._prompt_int("Days to credit [default 30]: ", default=30)
        txn = self.service.credit_interest(acct_num, days=days, actor="customer")
        print(
            f"Interest credited: {txn.amount} {txn.currency} | "
            f"New Balance: {txn.balance_after} {txn.currency}"
        )

    def _handle_service_fee(self, acct_num: str) -> None:
        amount = self._prompt("Fee Amount: ")
        reason = self._prompt_optional("Reason (optional): ") or "Account service fee"
        txn = self.service.deduct_service_fee(
            acct_num, amount, reason=reason, actor="customer"
        )
        print(
            f"Service fee deducted: {txn.amount} {txn.currency} | "
            f"New Balance: {txn.balance_after} {txn.currency}"
        )

    def _require_owned_transaction(self, acct_num: str, transaction_uid: str) -> str:
        uid = transaction_uid.strip()
        if not uid:
            raise ValidationError("transaction_uid must be a non-empty string.")
        with self.service.db_manager.session() as session:
            acct_model = AccountRepository(session).get_by_account_number(acct_num)
            if acct_model is None:
                raise AccountNotFoundError(
                    f"Account {acct_num!r} was not found.",
                    details={"account_number": acct_num},
                )
            txn_model = TransactionRepository(session).get_by_uid(uid)
            if txn_model is None:
                raise TransactionNotFoundError(
                    f"Transaction {uid!r} was not found.",
                    details={"transaction_uid": uid},
                )
            if txn_model.account_id != acct_model.id:
                raise ValidationError(
                    f"Transaction {uid} does not belong to account {acct_num}.",
                    details={"transaction_uid": uid, "account_number": acct_num},
                )
        return uid

    def _handle_refund(self, acct_num: str) -> None:
        uid = self._require_owned_transaction(
            acct_num, self._prompt("Original Transaction UID: ")
        )
        amount = self._prompt_optional("Refund Amount (Enter for full remaining): ")
        reason = self._prompt_optional("Reason (optional): ") or "Refund"
        txn = self.service.process_refund(
            uid, amount=amount, reason=reason, actor="customer"
        )
        print(
            f"Refund processed: {txn.amount} {txn.currency} | "
            f"New Balance: {txn.balance_after} {txn.currency}"
        )

    def _handle_reversal(self, acct_num: str) -> None:
        uid = self._require_owned_transaction(
            acct_num, self._prompt("Original Transaction UID to reverse: ")
        )
        reason = self._prompt_optional("Reason (optional): ") or "Reversal"
        revs = self.service.reverse_transaction(uid, reason=reason, actor="customer")
        for rev in revs:
            print(
                f"Reversed leg created: {rev.transaction_uid} | "
                f"Amount: {rev.amount} {rev.currency} | Balance: {rev.balance_after}"
            )

    def _handle_validate_daily_limit(self, acct_num: str) -> None:
        amount = self._prompt("Amount to check against daily limit: ")
        res = self.service.validate_daily_limit(acct_num, amount, record_event=True)
        status_txt = "WITHIN LIMIT" if res.within_limit else "EXCEEDS LIMIT"
        print(
            f"Daily Limit Check [{status_txt}]: Requested {res.requested_amount} | "
            f"Used {res.daily_used} / {res.daily_limit} | Remaining {res.remaining_limit}"
        )

    def _handle_validate_min_balance(self, acct_num: str) -> None:
        amount = self._prompt("Debit amount to check against minimum balance: ")
        res = self.service.validate_minimum_balance(acct_num, amount, record_event=True)
        status_txt = "PASS" if res.meets_minimum_balance else "FAIL"
        print(
            f"Minimum Balance Check [{status_txt}]: Current {res.current_balance} | "
            f"Projected {res.projected_balance} | Minimum {res.minimum_balance}"
        )

    def _handle_update_account_info(self, acct_num: str) -> Account:
        full_name = self._prompt_optional("New Full Name (Enter to keep): ")
        email = self._prompt_optional("New Email (Enter to keep): ")
        phone = self._prompt_optional("New Phone (Enter to keep): ")
        pin = self._prompt_optional("New PIN (4-8 digits, Enter to keep): ")
        daily_limit = self._prompt_optional("New Daily Limit (Enter to keep): ")
        min_balance = self._prompt_optional("New Minimum Balance (Enter to keep): ")
        raw_type = self._prompt_optional("New Account Type [S/C] (Enter to keep): ")
        acct_type = (
            _ACCOUNT_TYPE_ALIASES.get(raw_type.upper(), raw_type)
            if raw_type is not None
            else None
        )

        customer, updated = self.service.update_account_info(
            acct_num,
            full_name=full_name,
            email=email,
            phone=phone,
            pin=pin,
            daily_limit=daily_limit,
            minimum_balance=min_balance,
            account_type=acct_type,
        )
        print(
            f"Account {updated.account_number} updated for {customer.full_name} "
            f"({updated.account_type.value}, limit={updated.daily_limit})."
        )
        return updated

    def _handle_suspend_account(self, acct_num: str) -> Account:
        reason = self._prompt("Reason for suspension (optional): ")
        updated = self.service.suspend_account(acct_num, reason=reason, actor="customer")
        print(f"Account {updated.account_number} is now {updated.status.value}.")
        return updated

    def _logged_in_loop(self, account: Account) -> bool:
        current = account
        while True:
            self._print_logged_in_menu(current)
            choice = self._prompt("Enter a choice: ")
            acct_num = current.account_number

            if choice == "1":
                self._run_guarded(lambda: self._handle_balance_inquiry(acct_num))
            elif choice == "2":
                self._run_guarded(lambda: self._handle_withdraw(acct_num))
            elif choice == "3":
                self._run_guarded(lambda: self._handle_deposit(acct_num))
            elif choice == "4":
                self._run_guarded(lambda: self._handle_internal_transfer(acct_num))
            elif choice == "5":
                closed = False

                def _close() -> None:
                    nonlocal closed
                    closed = self._handle_close_account(acct_num)

                if self._run_guarded(_close) and closed:
                    return False
            elif choice == "6":
                self._run_guarded(lambda: self._handle_transaction_history(acct_num))
            elif choice == "7":
                self._run_guarded(lambda: self._handle_statement(acct_num))
            elif choice == "8":
                self._run_guarded(lambda: self._handle_interbank_transfer(acct_num))
            elif choice == "9":
                self._run_guarded(
                    lambda: self._handle_currency_conversion(account_number=acct_num)
                )
            elif choice == "10":
                self._run_guarded(lambda: self._handle_calculate_interest(acct_num))
            elif choice == "11":
                self._run_guarded(lambda: self._handle_credit_interest(acct_num))
            elif choice == "12":
                self._run_guarded(lambda: self._handle_service_fee(acct_num))
            elif choice == "13":
                self._run_guarded(lambda: self._handle_refund(acct_num))
            elif choice == "14":
                self._run_guarded(lambda: self._handle_reversal(acct_num))
            elif choice == "15":
                self._run_guarded(lambda: self._handle_validate_daily_limit(acct_num))
            elif choice == "16":
                self._run_guarded(lambda: self._handle_validate_min_balance(acct_num))
            elif choice == "17":
                def _update() -> None:
                    nonlocal current
                    current = self._handle_update_account_info(acct_num)

                self._run_guarded(_update)
            elif choice == "18":
                def _suspend() -> None:
                    nonlocal current
                    current = self._handle_suspend_account(acct_num)

                self._run_guarded(_suspend)
            elif choice == "19":
                return False
            elif choice == "20":
                print("Thanks For Using Our Program.")
                return True
            else:
                print("Please enter a valid choice (1-20).")

    def run(self) -> None:
        """Start the interactive banking CLI loop."""
        self._print_banner()
        try:
            while True:
                self._print_main_menu()
                choice = self._prompt("Enter a choice: ")
                if choice == "1":
                    self._run_guarded(self._handle_signup)
                elif choice == "2":
                    should_exit = False

                    def _login() -> None:
                        nonlocal should_exit
                        should_exit = self._handle_login()

                    self._run_guarded(_login)
                    if should_exit:
                        break
                elif choice == "3":
                    self._run_guarded(self._handle_currency_conversion)
                elif choice == "4":
                    self._handle_admin_menu()
                elif choice == "5":
                    print("Thanks For Using Our Program.")
                    break
                else:
                    print("Please enter a valid choice (1-5).")
        except (EOFError, KeyboardInterrupt):
            print("\nExiting Bank System Management Engine.")
