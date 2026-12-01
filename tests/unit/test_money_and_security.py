from decimal import Decimal

import pytest

from app.core.enums import (
    AccountStatusCode,
    AccountType,
    AuditAction,
    TransactionStatus,
    TransactionTypeCode,
)
from app.core.money import CurrencyConverter, quantize_money, quantize_rate, to_decimal
from app.core.security import generate_reference, generate_uid, hash_pin, verify_pin
from app.exceptions.banking import (
    AccountNotFoundError,
    AccountStatusError,
    AuthenticationError,
    BankingError,
    ConcurrencyError,
    CurrencyConversionError,
    CustomerNotFoundError,
    DatabaseOperationError,
    DuplicateTransactionError,
    InsufficientFundsError,
    LimitExceededError,
    MinimumBalanceError,
    RefundError,
    TransactionNotFoundError,
    TransactionReversalError,
    ValidationError,
)
from config.settings import Settings, get_settings


class TestMoneyUtilities:
    def test_to_decimal_rounds_half_up(self) -> None:
        assert to_decimal("100.125") == Decimal("100.13")
        assert to_decimal("100.124") == Decimal("100.12")
        assert to_decimal(42) == Decimal("42.00")
        assert to_decimal(Decimal("19.995")) == Decimal("20.00")

    def test_to_decimal_avoids_float_drift(self) -> None:
        assert to_decimal("0.1") + to_decimal("0.2") == Decimal("0.30")
        assert to_decimal(0.1) + to_decimal(0.2) == Decimal("0.30")

    @pytest.mark.parametrize(
        "bad_value",
        [None, "", "   ", "abc", "NaN", "Infinity", "-Infinity", float("nan"), float("inf"), True, False],
    )
    def test_to_decimal_rejects_invalid_values(self, bad_value: object) -> None:
        with pytest.raises(ValidationError):
            to_decimal(bad_value)

    def test_quantize_money_and_rate(self) -> None:
        assert quantize_money(Decimal("12.345")) == Decimal("12.35")
        assert quantize_rate("49.5") == Decimal("49.500000")
        assert quantize_rate(Decimal("0.9234567")) == Decimal("0.923457")


class TestCurrencyConverter:
    @pytest.fixture
    def converter(self) -> CurrencyConverter:
        return CurrencyConverter(
            {
                "USD": Decimal("1.000000"),
                "EGP": Decimal("49.500000"),
                "EUR": Decimal("0.920000"),
                "GBP": Decimal("0.790000"),
                "SAR": Decimal("3.750000"),
            }
        )

    def test_convert_usd_to_egp(self, converter: CurrencyConverter) -> None:
        converted, rate = converter.convert(Decimal("100.00"), "USD", "EGP")
        assert converted == Decimal("4950.00")
        assert rate == Decimal("49.500000")

    def test_convert_same_currency(self, converter: CurrencyConverter) -> None:
        converted, rate = converter.convert(Decimal("250.00"), "egp", "EGP")
        assert converted == Decimal("250.00")
        assert rate == Decimal("1.000000")

    def test_convert_cross_currency(self, converter: CurrencyConverter) -> None:
        converted, rate = converter.convert(Decimal("100.00"), "EUR", "EGP")
        expected_rate = quantize_rate(Decimal("49.500000") / Decimal("0.920000"))
        assert rate == expected_rate
        assert converted == quantize_money(Decimal("100.00") * expected_rate)

    def test_convert_rejects_unsupported_currency(self, converter: CurrencyConverter) -> None:
        with pytest.raises(CurrencyConversionError):
            converter.convert(Decimal("10.00"), "USD", "XYZ")
        with pytest.raises(CurrencyConversionError):
            converter.convert(Decimal("10.00"), "XYZ", "USD")

    @pytest.mark.parametrize("amount", [Decimal("0.00"), Decimal("-10.00"), "0", "-5.25"])
    def test_convert_rejects_non_positive_amount(
        self, converter: CurrencyConverter, amount: object
    ) -> None:
        with pytest.raises(CurrencyConversionError):
            converter.convert(amount, "USD", "EGP")

    @pytest.mark.parametrize("amount", [Decimal("0.01"), Decimal("0.20")])
    def test_convert_rejects_amount_that_quantizes_to_zero(
        self, converter: CurrencyConverter, amount: Decimal
    ) -> None:
        with pytest.raises(CurrencyConversionError, match="rounds to zero"):
            converter.convert(amount, "EGP", "USD")

    def test_converter_rejects_invalid_rates(self) -> None:
        with pytest.raises(CurrencyConversionError):
            CurrencyConverter({"USD": Decimal("0")})


class TestSecurityUtilities:
    def test_hash_and_verify_pin(self) -> None:
        hashed = hash_pin("1234", iterations=10_000)
        assert hashed.startswith("pbkdf2_sha256$10000$")
        parts = hashed.split("$")
        assert len(parts) == 4
        assert verify_pin("1234", hashed) is True
        assert verify_pin("9999", hashed) is False

    def test_hash_pin_uses_unique_salts(self) -> None:
        h1 = hash_pin("1234", iterations=10_000)
        h2 = hash_pin("1234", iterations=10_000)
        assert h1 != h2
        assert verify_pin("1234", h1) is True
        assert verify_pin("1234", h2) is True

    def test_verify_pin_handles_malformed_hash(self) -> None:
        assert verify_pin("1234", "not-a-valid-hash") is False
        assert verify_pin("1234", "pbkdf2_sha256$bad$salt$digest") is False
        assert verify_pin("", "pbkdf2_sha256$10000$aa$bb") is False

    def test_generate_uid_and_reference_uniqueness(self) -> None:
        uids = {generate_uid() for _ in range(100)}
        refs = {generate_reference() for _ in range(100)}
        assert len(uids) == 100
        assert len(refs) == 100
        assert all(ref.startswith("TXN-") for ref in refs)
        assert generate_reference("REV").startswith("REV-")


class TestSettingsAndEnumsAndExceptions:
    def test_settings_loads_defaults_without_env_file(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: object
    ) -> None:
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.delenv("EXCHANGE_RATES_JSON", raising=False)
        get_settings.cache_clear()
        settings = get_settings(env_file=str(tmp_path / "nonexistent.env"))  # type: ignore[operator]
        assert settings.database_url == "sqlite:///bank_system.db"
        assert settings.default_currency == "EGP"
        assert settings.default_daily_limit == Decimal("50000.00")
        assert settings.default_min_balance == Decimal("0.00")
        assert settings.interbank_transfer_fee == Decimal("15.00")
        assert settings.savings_annual_interest_rate == Decimal("0.0850")
        assert settings.current_annual_interest_rate == Decimal("0.0000")
        assert settings.pbkdf2_iterations == 120000
        assert settings.exchange_rates["USD"] == Decimal("1.000000")
        assert settings.exchange_rates["EGP"] == Decimal("49.500000")

    def test_settings_allows_currency_rate_overrides(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("EXCHANGE_RATES_JSON", '{"USD": 1.0, "EGP": 51.25, "EUR": 0.95}')
        get_settings.cache_clear()
        settings = Settings()
        assert settings.exchange_rates["EGP"] == Decimal("51.250000")
        assert settings.exchange_rates["EUR"] == Decimal("0.950000")
        get_settings.cache_clear()

    def test_settings_loads_from_env_file(self, tmp_path: object) -> None:
        env_path = tmp_path / ".env.test"  # type: ignore[operator]
        env_path.write_text(
            'DEFAULT_CURRENCY=USD\n'
            'INTERBANK_TRANSFER_FEE=22.50\n'
            'EXCHANGE_RATES_JSON={"USD":1.0,"EGP":50.00}\n',
            encoding="utf-8",
        )
        settings = get_settings(env_file=str(env_path))
        assert settings.default_currency == "USD"
        assert settings.interbank_transfer_fee == Decimal("22.50")
        assert settings.exchange_rates == {
            "USD": Decimal("1.000000"),
            "EGP": Decimal("50.000000"),
        }

    def test_enums_cover_all_required_values(self) -> None:
        assert set(AccountType) == {"SAVINGS", "CURRENT"}
        assert set(AccountStatusCode) == {"PENDING", "ACTIVE", "SUSPENDED", "CLOSED"}
        assert len(TransactionTypeCode) == 21
        assert set(TransactionStatus) == {"COMPLETED", "FAILED", "REVERSED"}
        assert len(AuditAction) >= 4

    def test_exception_hierarchy(self) -> None:
        subclasses = [
            ValidationError,
            AccountNotFoundError,
            CustomerNotFoundError,
            TransactionNotFoundError,
            InsufficientFundsError,
            AccountStatusError,
            DuplicateTransactionError,
            LimitExceededError,
            MinimumBalanceError,
            CurrencyConversionError,
            ConcurrencyError,
            DatabaseOperationError,
            AuthenticationError,
            TransactionReversalError,
            RefundError,
        ]
        for exc_cls in subclasses:
            err = exc_cls("something failed")
            assert isinstance(err, BankingError)
            assert err.message == "something failed"
            assert isinstance(err.code, str) and len(err.code) > 0
