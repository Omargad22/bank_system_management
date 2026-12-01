"""Application configuration powered by Pydantic Settings."""

from decimal import Decimal
from functools import lru_cache
import json
from typing import Any

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.money import quantize_money, quantize_rate

_DEFAULT_EXCHANGE_RATES: dict[str, Decimal] = {
    "USD": Decimal("1.000000"),
    "EGP": Decimal("49.500000"),
    "EUR": Decimal("0.920000"),
    "GBP": Decimal("0.790000"),
    "SAR": Decimal("3.750000"),
}


class Settings(BaseSettings):
    """Environment-backed banking engine configuration."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    database_url: str = "sqlite:///bank_system.db"
    default_currency: str = "EGP"
    default_daily_limit: Decimal = Decimal("50000.00")
    default_min_balance: Decimal = Decimal("0.00")
    interbank_transfer_fee: Decimal = Decimal("15.00")
    savings_annual_interest_rate: Decimal = Decimal("0.0850")
    current_annual_interest_rate: Decimal = Decimal("0.0000")
    pbkdf2_iterations: int = 120_000
    exchange_rates: dict[str, Decimal] = Field(
        default_factory=lambda: dict(_DEFAULT_EXCHANGE_RATES),
        validation_alias=AliasChoices(
            "exchange_rates",
            "EXCHANGE_RATES_JSON",
            "exchange_rates_json",
        ),
    )

    @field_validator("default_currency")
    @classmethod
    def _normalize_currency(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator(
        "default_daily_limit",
        "default_min_balance",
        "interbank_transfer_fee",
        mode="before",
    )
    @classmethod
    def _quantize_money_fields(cls, value: Any) -> Decimal:
        return quantize_money(value)

    @field_validator(
        "savings_annual_interest_rate",
        "current_annual_interest_rate",
        mode="before",
    )
    @classmethod
    def _parse_interest_rate(cls, value: Any) -> Decimal:
        if isinstance(value, Decimal):
            return value
        return Decimal(str(value))

    @field_validator("exchange_rates", mode="before")
    @classmethod
    def _parse_exchange_rates(cls, value: Any) -> dict[str, Decimal]:
        raw: Any = value
        if isinstance(raw, str):
            raw = json.loads(raw, parse_float=Decimal, parse_int=Decimal)
        if not isinstance(raw, dict):
            raise ValueError("exchange_rates must be a mapping or JSON object")
        return {
            str(code).strip().upper(): quantize_rate(rate)
            for code, rate in raw.items()
        }


@lru_cache(maxsize=8)
def get_settings(env_file: str | None = None) -> Settings:
    """Return a cached Settings instance, optionally loaded from a specific env file."""
    if env_file is not None:
        return Settings(_env_file=env_file)
    return Settings()
