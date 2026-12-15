"""Business identity and exact quantities for crypto research and strategy packages."""

from decimal import Decimal, localcontext
from typing import Literal

from pydantic import Field, field_validator, model_validator

from .unified_runtime import InstrumentRefV1, UnifiedRuntimeModel, canonical_decimal_string


class CryptoMarketContract(UnifiedRuntimeModel):
    schema_version: Literal["crypto-market.v1"] = Field(alias="schemaVersion")
    instrument: InstrumentRefV1
    market_data_instrument_id: str = Field(alias="marketDataInstrumentId", min_length=1, max_length=191)
    native_instrument_id: str = Field(alias="nativeInstrumentId", pattern=r"^[A-Z0-9_-]{1,64}$")
    quantity_unit: Literal["BASE", "CONTRACTS"] = Field(alias="quantityUnit")
    fixed_quantity: str = Field(alias="fixedQuantity", pattern=r"^[0-9]{1,20}(?:\.[0-9]{1,18})?$")

    @property
    def execution_symbol(self) -> str:
        pair = f"{self.instrument.base_currency}/{self.instrument.quote_currency}"
        return f"{pair}:{self.instrument.settlement_currency}" if self.quantity_unit == "CONTRACTS" else pair

    @field_validator("fixed_quantity")
    @classmethod
    def normalize_quantity(cls, value: str) -> str:
        return canonical_decimal_string(value)

    @model_validator(mode="after")
    def match_market_economics(self) -> "CryptoMarketContract":
        asset = self.instrument.asset_class
        perpetual = asset == "CRYPTO_PERPETUAL"
        if asset not in {"CRYPTO_SPOT", "CRYPTO_PERPETUAL"}:
            raise ValueError("Crypto market requires a spot or perpetual instrument")
        prefix = "crypto_future." if perpetual else "crypto_spot."
        if not self.market_data_instrument_id.startswith(prefix):
            raise ValueError("The historical instrument must have the same asset class")
        if self.instrument.trading_calendar_id != "CRYPTO_24X7":
            raise ValueError("Crypto markets require the UTC 24/7 trading calendar")
        if self.instrument.settlement_currency not in {"USDT", "USDC"}:
            raise ValueError("Crypto markets must settle in USDT or USDC")
        base = self.instrument.base_currency
        quote = self.instrument.quote_currency
        settle = self.instrument.settlement_currency
        pair = f"{base}-{quote}"
        venue = self.instrument.venue
        if perpetual:
            if self.quantity_unit != "CONTRACTS" or self.instrument.perpetual_contract_kind != "LINEAR":
                raise ValueError("Linear perpetual quantity must use contracts")
            usd_margin = (venue, base, quote, settle) == ("OKX", "BTC", "USD", "USDC")
            if quote != settle and not usd_margin:
                raise ValueError("Unsupported quote and settlement currency combination")
            native_pair = f"{pair}_UM" if usd_margin else pair
            if self.native_instrument_id != f"{native_pair}-SWAP":
                raise ValueError("Native perpetual identity does not match the instrument")
            expected_id = f"crypto-perpetual:{native_pair}:{settle}:{venue}"
            expected_data = f"{prefix}{pair}-{settle}" if usd_margin else f"{prefix}{pair}"
        elif (self.quantity_unit != "BASE" or self.instrument.perpetual_contract_kind is not None
              or self.instrument.quote_currency != self.instrument.settlement_currency
              or Decimal(self.instrument.contract_multiplier) != 1):
            raise ValueError("Spot quantity must use base units with cash settlement")
        else:
            unified_book = (venue, pair, self.native_instrument_id) == ("OKX", "BTC-USDC", "BTC-USD")
            if not unified_book and self.native_instrument_id != pair:
                raise ValueError("Native spot identity does not match the instrument")
            expected_id = f"crypto-spot:{pair}:{venue}"
            expected_data = f"{prefix}{pair}"
        if self.instrument.instrument_id != expected_id or self.market_data_instrument_id != expected_data:
            raise ValueError("The execution and research instrument identities must match the market")
        self.validate_quantity(self.fixed_quantity)
        return self

    def validate_quantity(self, value: str) -> str:
        canon = canonical_decimal_string(value)
        quantity = Decimal(canon)
        if quantity < Decimal(self.instrument.minimum_quantity):
            raise ValueError("Crypto quantity is below the instrument minimum")
        step = Decimal(self.instrument.quantity_step)
        with localcontext() as context:
            context.prec = max(context.prec, quantity.adjusted() - step.as_tuple().exponent + 2)
            if quantity % step:
                raise ValueError("Crypto quantity does not align with the instrument quantity step")
        return canon
