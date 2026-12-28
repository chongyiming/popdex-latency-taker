"""Risk limits (PROMPT.md section 4) that do not belong to one symbol.

- size: per order, per symbol (2×, a resend may fill too) and gross (3×); open entry
  orders count as fully filled until their result is known (3.5). The more of the gross limit
  is taken, the smaller the next order (allowance)
- at most max_entries_per_min new entries per minute
- more than reject_limit rejects in reject_window_s: stop
- X-RateLimit-WriteQuota below write_quota_reserve: exits only; quota used up (-32001/-32002):
  exits only, and writes wait 10 s (PopDEX lets a write through 10 s after the last one)
- HTTP 429: nothing is sent until Retry-After has passed
- daily loss (the account's USDT equity now minus at the first start of the UTC day, so fees
  and open positions count; in USDT because the USD equity also moves with the USDT price):
  stop, and the runner writes the HALT file
"""

from __future__ import annotations

from collections import deque
from decimal import Decimal

from .chain.client import Limits
from .config import Config

ZERO = Decimal(0)
SMALLEST_ORDER = Decimal("0.1")  # of the full order size; anything smaller is not worth an order
QUOTA_WAIT_US = 10_000_000


class Risk:
    def __init__(self, cfg: Config) -> None:
        r = cfg.risk
        self.r = r
        self.order_usd = Decimal(str(r.order_notional_usd))
        self.symbol_usd = Decimal(str(r.pos_limit_usd))
        self.gross_usd = Decimal(str(r.gross_limit_usd))
        self.loss_limit = Decimal(str(r.daily_loss_limit_usd)) if r.daily_loss_limit_usd is not None else None
        self.entry_times: deque[int] = deque()
        self.reject_times: deque[int] = deque()
        self.write_quota: int | None = None
        self.cancel_quota: int | None = None
        self.weight_used: int | None = None
        self.no_sends_until_us = 0  # HTTP 429 or quota used up
        self.day: str | None = None
        self.start_equity: Decimal | None = None
        self.equity: Decimal | None = None

    # ---- inputs ----

    def note_entry(self, now_us: int) -> None:
        self.entry_times.append(now_us)

    def note_reject(self, now_us: int) -> bool:
        """Count one reject. True when there were more than reject_limit in the window."""
        self.reject_times.append(now_us)
        window = int(self.r.reject_window_s * 1_000_000)
        while self.reject_times and self.reject_times[0] <= now_us - window:
            self.reject_times.popleft()
        return len(self.reject_times) > self.r.reject_limit

    def note_limits(self, limits: Limits | None) -> None:
        if limits is None:
            return
        if limits.write_quota is not None:
            self.write_quota = limits.write_quota
        if limits.cancel_quota is not None:
            self.cancel_quota = limits.cancel_quota
        if limits.weight_used is not None:
            self.weight_used = limits.weight_used

    def note_quota_used_up(self, now_us: int) -> None:
        self.write_quota = 0
        self.no_sends_until_us = max(self.no_sends_until_us, now_us + QUOTA_WAIT_US)

    def note_rate_limited(self, now_us: int, retry_after_s: float) -> None:
        self.no_sends_until_us = max(self.no_sends_until_us, now_us + int(retry_after_s * 1_000_000))

    def start_day(self, day: str, equity: Decimal) -> None:
        self.day = day
        self.start_equity = equity
        self.equity = equity

    def day_pnl(self) -> Decimal | None:
        if self.start_equity is None or self.equity is None:
            return None
        return self.equity - self.start_equity

    def note_equity(self, equity: Decimal) -> bool:
        """True when today's loss reached daily_loss_limit_usd."""
        self.equity = equity
        pnl = self.day_pnl()
        return self.loss_limit is not None and pnl is not None and pnl <= -self.loss_limit

    # ---- checks ----

    def can_send(self, now_us: int) -> bool:
        return now_us >= self.no_sends_until_us

    def entry_block(self, now_us: int) -> str | None:
        """Why a new entry is not allowed now, or None."""
        if now_us < self.no_sends_until_us:
            return "sends_paused"
        if self.write_quota is not None and self.write_quota < self.r.write_quota_reserve:
            return "quota_low"
        if self.weight_used is not None and self.weight_used >= self.r.max_ip_weight_used:
            return "ip_weight"
        while self.entry_times and self.entry_times[0] <= now_us - 60_000_000:
            self.entry_times.popleft()
        if len(self.entry_times) >= self.r.max_entries_per_min:
            return "entry_rate"
        return None

    def allowance(self, used_symbol: Decimal, used_total: Decimal) -> Decimal:
        """USD a new entry order may use, 0 for none: the per-order size times the part of the gross
        limit that is still free (500 an order and 2000 in all: 500, 375, 281, ...), cut to what the
        symbol limit has left. With full-size orders the first four took all the room, and when many
        coins moved at once the others got nothing until those four had their results."""
        usd = min(self.order_usd * (self.gross_usd - used_total) / self.gross_usd, self.symbol_usd - used_symbol)
        return usd if usd >= self.order_usd * SMALLEST_ORDER else ZERO

    def sizes(self, one_symbol: bool) -> list[Decimal]:
        """USD of the entry orders that can be on their way at the same time, in the order they are
        sent: all on one symbol, or each on another one."""
        sizes, used = [], ZERO
        while usd := self.allowance(used if one_symbol else ZERO, used):
            sizes.append(usd)
            used += usd
        return sizes
