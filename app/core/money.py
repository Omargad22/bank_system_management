"""Decimal financial arithmetic and currency conversion utilities."""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
from typing import Any

from app.exceptions.banking import CurrencyConversionError, ValidationError

MONEY_QUANT = Decimal("0.01")
RATE_QUANT = Decimal("0.000001")
INTEREST_RATE_QUANT = Decimal("0.0001")


def _parse_decimal(value: Any) -> Decimal:
    """Parse a numeric or string value into a finite Decimal without binary float drift."""
    if value is None or isinstance(value, bool):
        raise ValidationError(f"Invalid monetary value: {value!r}")

    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise ValidationError(f"Non-finite monetary value is not allowed: {value!r}")
        dec = Decimal(str(value))
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValidationError("Monetary value cannot be blank.")
        try:
            dec = Decimal(stripped)
        except InvalidOperation as exc:
            raise ValidationError(f"Invalid numeric string: {value!r}") from exc
    else:
        raise ValidationError(f"Unsupported monetary type: {type(value).__name__}")

    if not dec.is_finite():
        raise ValidationError(f"Non-finite Decimal value is not allowed: {value!r}")
    return dec


def quantize_money(amount: Any) -> Decimal:
    """Quantize a monetary amount to 2 decimal places using ROUND_HALF_UP."""
    dec = _parse_decimal(amount)
    try:
        return dec.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValidationError(f"Monetary value out of representable range: {amount!r}") from exc


def quantize_rate(rate: Any) -> Decimal:
    """Quantize an exchange rate to 6 decimal places using ROUND_HALF_UP."""
    dec = _parse_decimal(rate)
    try:
        return dec.quantize(RATE_QUANT, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValidationError(f"Exchange rate out of representable range: {rate!r}") from exc


def quantize_interest_rate(rate: Any) -> Decimal:
    """Quantize an annual interest rate to 4 decimal places using ROUND_HALF_UP."""
    dec = _parse_decimal(rate)
    try:
        return dec.quantize(INTEREST_RATE_QUANT, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValidationError(f"Interest rate out of representable range: {rate!r}") from exc


def to_decimal(value: Any) -> Decimal:
    """Normalize an input value into a 2-decimal-place Decimal."""
    return quantize_money(value)


class CurrencyConverter:
    """Converts monetary amounts between supported currencies using USD-pegged rates."""

    def __init__(self, rates: dict[str, Any]) -> None:
        if not rates:
            raise CurrencyConversionError("Exchange rates dictionary cannot be empty.")
        normalized: dict[str, Decimal] = {}
        for code, raw_rate in rates.items():
            currency_code = str(code).strip().upper()
            if not currency_code:
                raise CurrencyConversionError("Currency code cannot be empty.")
            try:
                rate_dec = quantize_rate(raw_rate)
            except ValidationError as exc:
                raise CurrencyConversionError(
                    f"Invalid exchange rate for {currency_code}: {raw_rate!r}"
                ) from exc
            if rate_dec <= Decimal("0"):
                raise CurrencyConversionError(
                    f"Exchange rate for {currency_code} must be positive."
                )
            normalized[currency_code] = rate_dec
        self.rates = normalized

    def convert(
        self,
        amount: Any,
        from_currency: str,
        to_currency: str,
    ) -> tuple[Decimal, Decimal]:
        """Convert amount from source currency to target currency.

        Returns a tuple of `(converted_amount, effective_rate)` quantized to
        2 and 6 decimal places respectively.
        """
        source = str(from_currency).strip().upper()
        target = str(to_currency).strip().upper()

        if source not in self.rates:
            raise CurrencyConversionError(f"Unsupported source currency: {source!r}")
        if target not in self.rates:
            raise CurrencyConversionError(f"Unsupported target currency: {target!r}")

        try:
            amount_dec = to_decimal(amount)
        except ValidationError as exc:
            raise CurrencyConversionError(f"Invalid conversion amount: {amount!r}") from exc

        if amount_dec <= Decimal("0.00"):
            raise CurrencyConversionError("Conversion amount must be greater than zero.")

        if source == target:
            return amount_dec, quantize_rate(Decimal("1"))

        from_rate = self.rates[source]
        to_rate = self.rates[target]
        effective_rate = quantize_rate(to_rate / from_rate)
        converted_amount = quantize_money(amount_dec * effective_rate)
        if converted_amount <= Decimal("0.00"):
            raise CurrencyConversionError(
                f"Converted amount from {source} to {target} rounds to zero and cannot be processed.",
                details={
                    "amount": str(amount_dec),
                    "from_currency": source,
                    "to_currency": target,
                    "effective_rate": str(effective_rate),
                },
            )
        return converted_amount, effective_rate
