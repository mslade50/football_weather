"""Exchange fee estimates in USD. The caller supplies the fee schedule and venue policy."""

import math
from datetime import datetime, timezone
from decimal import ROUND_CEILING, ROUND_HALF_EVEN, Decimal
from typing import Any

KALSHI_TAKER_RATE = 0.07
KALSHI_FEE_QUANTUM = Decimal(".000001")
KALSHI_DEBIT_QUANTUM = Decimal(".0001")
NOVIG_CONTRACT_VALUE = Decimal(".01")
NOVIG_FEE_QUANTUM = Decimal(".00001")
POLYMARKET_US_FEE_QUANTUM = Decimal(".01")
POLYMARKET_US_RETAIL_TIERS = (0.11, 0.10, 0.09, 0.0695)
POLYMARKET_US_TIERED_SINCE = datetime(2026, 11, 26, 2, 45, tzinfo=timezone.utc)


def kalshi_trade_fee(price: Decimal, count: Decimal, rate: Decimal) -> Decimal:
    """Rounded fee for validated inputs, before direct-member debit alignment."""
    return (rate * count * price * (1 - price)).quantize(KALSHI_FEE_QUANTUM, rounding=ROUND_CEILING)


def kalshi_round_debit(debit: Decimal) -> Decimal:
    return debit.quantize(KALSHI_DEBIT_QUANTUM, rounding=ROUND_CEILING)


def kalshi_effective_price(price: float, coefficient: float = KALSHI_TAKER_RATE, count: int = 1) -> float:
    """Estimate direct-member debit per contract, excluding potential rebates."""
    p, rate, n = Decimal(str(price)), Decimal(str(round(coefficient, 12))), Decimal(count)
    if not p.is_finite() or not rate.is_finite() or not 0 < p < 1 or not 0 <= rate <= Decimal(".7") or count <= 0:
        raise ValueError("invalid taker fee input")
    return float(kalshi_round_debit(p * n + kalshi_trade_fee(p, n, rate)) / n)


def kalshi_series_fee_coefficient(payload: Any) -> float | None:
    series = payload.get("series") if isinstance(payload, dict) else None
    if not isinstance(series, dict) or series.get("fee_type") not in ("quadratic", "quadratic_with_maker_fees"):
        return None
    multiplier = series.get("fee_multiplier")
    try:
        n = float(multiplier)
    except (ValueError, TypeError):
        return None
    return KALSHI_TAKER_RATE * n if not isinstance(multiplier, bool) and math.isfinite(n) and 0 <= n <= 10 else None


def polymarket_taker_cost(price: float, coefficient: float) -> float | None:
    """Continuous per-contract entry estimate before aggregate fill rounding."""
    if not (0 < price < 1 and 0 <= coefficient <= 1):
        return None
    cost = price + coefficient * price * (1 - price)
    return cost if 0 < cost < 1 else None


def polymarket_fee_profile(
    catalog_coefficient: float | None, observed_at: datetime, *, channel: str = "manual",
    retail_tier: int | None = None,
) -> tuple[float | None, str]:
    """Gross straight-trade estimate under an explicit channel and tier assumption."""
    if catalog_coefficient is None or not 0 <= catalog_coefficient <= 1:
        return None, "unavailable"
    if channel == "api":
        return catalog_coefficient, "published_api_schedule"
    if channel != "manual":
        return None, "unavailable"
    if observed_at < POLYMARKET_US_TIERED_SINCE:
        return catalog_coefficient, "estimated_legacy_manual"
    if type(retail_tier) is int and 1 <= retail_tier <= len(POLYMARKET_US_RETAIL_TIERS):
        return POLYMARKET_US_RETAIL_TIERS[retail_tier - 1], f"estimated_retail_tier_{retail_tier}"
    return max(POLYMARKET_US_RETAIL_TIERS[0], catalog_coefficient), "estimated_manual_tier_unknown"


def polymarket_fill_fee(price: Decimal, count: int, rate: Decimal) -> Decimal:
    """Aggregate fee for validated inputs at one price on a one-dollar contract."""
    return (rate * price * (1 - price) * count).quantize(POLYMARKET_US_FEE_QUANTUM, rounding=ROUND_HALF_EVEN)


def novig_fill_fee(price: Decimal, count: int, rate: Decimal) -> Decimal:
    """Aggregate fee for validated inputs at one price on a one-cent contract."""
    return (rate * price * (1 - price) * count * NOVIG_CONTRACT_VALUE).quantize(
        NOVIG_FEE_QUANTUM,
        rounding=ROUND_CEILING,
    )
