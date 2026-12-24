"""PopDEX symbol rules (tick size, lot size, minimums), read from the public REST API.

Never hard-code a symbolId: PopDEX's ids are in the 20000 range today and may change.
"""

from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal
from typing import Any

from .util import url_opener

USER_AGENT = "popdex-taker/0.1"


@dataclass(frozen=True)
class SymbolSpec:
    symbol: str
    symbol_id: int
    status: str
    tick_size: Decimal
    lot_size: Decimal
    min_qty: Decimal
    min_notional: Decimal
    max_notional: Decimal | None
    default_leverage: int | None


def parse_symbols(payload: dict[str, Any]) -> dict[str, SymbolSpec]:
    """Turn the /api/v1/config/symbols response into SymbolSpec objects keyed by symbol."""
    if str(payload.get("code")) != "200":
        raise RuntimeError(f"PopDEX symbols request failed: {payload.get('code')} {payload.get('msg')}")
    specs: dict[str, SymbolSpec] = {}
    for row in payload.get("data") or []:
        try:
            spec = SymbolSpec(
                symbol=row["symbol"],
                symbol_id=int(row["symbolId"]),
                status=str(row.get("status")),
                tick_size=Decimal(row["tickSize"]),
                lot_size=Decimal(row["lotSize"]),
                min_qty=Decimal(row["minQty"]),
                min_notional=Decimal(row["minNotional"]),
                max_notional=Decimal(row["maxNotional"]) if row.get("maxNotional") else None,
                default_leverage=int(row["defaultLeverage"]) if row.get("defaultLeverage") else None,
            )
        except (KeyError, TypeError, ValueError, ArithmeticError):
            continue  # skip a malformed row rather than fail on all symbols
        specs[spec.symbol] = spec
    return specs


def fetch_symbols_payload(
    rest_base: str, category: str = "Futures", timeout_s: float = 10.0, use_proxy: bool = False
) -> dict[str, Any]:
    """GET /api/v1/config/symbols (public, weight 1). Returns the raw JSON response.
    HTTP errors (403 from the WAF, 429 rate limit) raise urllib.error.HTTPError: callers stop."""
    url = f"{rest_base}/api/v1/config/symbols?category={category}"
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with url_opener(use_proxy).open(request, timeout=timeout_s) as response:
        return json.load(response)


def fetch_symbols(
    rest_base: str, category: str = "Futures", timeout_s: float = 10.0, use_proxy: bool = False
) -> dict[str, SymbolSpec]:
    return parse_symbols(fetch_symbols_payload(rest_base, category, timeout_s, use_proxy))


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    """Round down to a multiple of step (buy limits, quantities)."""
    return (value / step).to_integral_value(rounding=ROUND_FLOOR) * step


def ceil_to_step(value: Decimal, step: Decimal) -> Decimal:
    """Round up to a multiple of step (sell limits)."""
    return (value / step).to_integral_value(rounding=ROUND_CEILING) * step


def nearest_step(value: Decimal, step: Decimal) -> Decimal:
    """Round to the nearest multiple of step."""
    return (value / step).to_integral_value(rounding=ROUND_HALF_EVEN) * step
