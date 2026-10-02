from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping
from ati_shared_sdk.common.pricing_defaults import extract_index_future_root

__all__ = ["PriceNormalizationContext", "PriceNormalizer"]


@dataclass(slots=True)
class PriceNormalizationContext:
    """Represents the scaling rule applied to raw market prices."""

    scale: float
    source: str

    def apply(self, value: Any | None) -> float | None:
        """Return the normalised price for *value* using this context."""

        if value is None:
            return None
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            return None
        return numeric * self.scale


def _coerce_scale(value: Any | None) -> float | None:
    if value is None:
        return None
    try:
        scale = float(value)
    except (TypeError, ValueError):
        return None
    if scale <= 0.0:
        return None
    return scale


class PriceNormalizer:
    """Resolve and apply price normalisation factors for market payloads."""

    _MULTIPLIER_KEYS = (
        "price_scale",
        "price_multiplier",
        "price_factor",
        "price_tick_scale",
        "price_tick_multiplier",
    )
    _DIVISOR_KEYS = ("price_divisor", "price_denominator")

    def __init__(self, *, rules: Mapping[str, float] | None = None) -> None:
        symbol_rules: dict[str, float] = {}
        sec_symbol_rules: dict[tuple[str, str], float] = {}
        for key, value in (rules or {}).items():
            scale = _coerce_scale(value)
            if scale is None:
                continue
            token = str(key).strip().upper()
            if not token:
                continue
            if ":" in token:
                sec, _, symbol = token.partition(":")
                sec = sec.strip()
                symbol = symbol.strip()
                if sec and symbol:
                    sec_symbol_rules[(sec, symbol)] = scale
                continue
            symbol_rules[token] = scale
        self._symbol_rules = symbol_rules
        self._sec_symbol_rules = sec_symbol_rules

    def resolve(
        self,
        symbol: str | None,
        sec_type: str | None,
        metadata: Mapping[str, Any] | None = None,
    ) -> PriceNormalizationContext:
        """Return the applicable normalisation context for *symbol*."""

        metadata = metadata or {}
        for key in self._MULTIPLIER_KEYS:
            scale = _coerce_scale(metadata.get(key))
            if scale is not None:
                return PriceNormalizationContext(scale=scale, source=f"metadata.{key}")
        for key in self._DIVISOR_KEYS:
            divisor = _coerce_scale(metadata.get(key))
            if divisor is not None and divisor != 0.0:
                return PriceNormalizationContext(
                    scale=1.0 / divisor,
                    source=f"metadata.{key}",
                )
        symbol_key = (symbol or "").upper()
        sec_key = (sec_type or "").upper()
        root_key = extract_index_future_root(symbol_key) if symbol_key else ""
        if sec_key and symbol_key:
            rule = self._sec_symbol_rules.get((sec_key, symbol_key))
            if rule is not None:
                return PriceNormalizationContext(
                    scale=rule, source=f"rule.{sec_key}:{symbol_key}"
                )
        # Fallback to index future root symbol if present (e.g., M2KZ25 -> M2K)
        if sec_key and root_key:
            rule = self._sec_symbol_rules.get((sec_key, root_key))
            if rule is not None:
                return PriceNormalizationContext(
                    scale=rule, source=f"rule.{sec_key}:{root_key}"
                )
        if symbol_key:
            rule = self._symbol_rules.get(symbol_key)
            if rule is not None:
                return PriceNormalizationContext(
                    scale=rule, source=f"rule.{symbol_key}"
                )
        if root_key:
            rule = self._symbol_rules.get(root_key)
            if rule is not None:
                return PriceNormalizationContext(
                    scale=rule, source=f"rule.{root_key}"
                )
        return PriceNormalizationContext(scale=1.0, source="default")
