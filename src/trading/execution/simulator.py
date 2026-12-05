"""Execution simulator — fills approved orders against later bars, with costs."""

from __future__ import annotations

import math
import statistics
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime
from itertools import pairwise

from trading.bus.event_bus import EventBus
from trading.events.types import (
    ApprovedOrderEvent,
    CancelOrderEvent,
    Direction,
    FillEvent,
    MarketDataEvent,
    OrderCancelledEvent,
    OrderType,
    PortfolioUpdateEvent,
    TimeInForce,
)

# Processing phases within one bar. Lower runs first.
_AT_OPEN_MARKET = 0
_AT_OPEN_GAP = 1  # stop or limit already through its price at the open
_INTRABAR_STOP = 2
_INTRABAR_LIMIT = 3


@dataclass
class _Working:
    order: ApprovedOrderEvent
    remaining: int


class ExecutionSimulator:
    """Fills approved orders using the OHLCV bars that follow them.

    A strategy reacts to bar *t* after it closes, so an order sent then can
    first trade on bar *t+1*. Filling at bar *t*'s close (a common shortcut)
    uses information that was not available when the order was sent, which
    is look-ahead bias.

    **Fill rules** for each later bar of the order's symbol:

    ==============  =====================================================
    Order           Fills
    ==============  =====================================================
    ``MARKET``      at the open
    ``LIMIT``       at the open if it is already at or through the limit,
                    else at the limit if the bar's range reaches it
    ``STOP``        at the open if it gapped through the stop, else at the
                    stop if the bar's range reaches it
    ==============  =====================================================

    Within a bar, orders are processed in that order: market orders, then
    gaps at the open, then intrabar stops, then intrabar limits. When a bar's
    range touches both a protective stop and a take-profit, the stop is
    assumed to have traded first, the conservative reading of an OHLC bar.

    **Costs.** Market and stop fills pay slippage against the trader (never
    past the bar's high or low); limit fills never trade worse than the
    limit. Slippage, as a fraction of the price, is the sum of

    * ``slippage_bps``, a fixed cost;
    * half of ``spread_bps``, the quoted spread crossed to trade;
    * ``impact × σ × sqrt(shares / ADV)``, the square-root market-impact
      law, where σ is the standard deviation of the symbol's log returns
      from close to close and ADV its average volume per bar, both over the
      ``volume_window`` bars before the fill bar (so never the bar being
      traded). With fewer than three earlier bars, or no volume, it is 0.

    Commission is ``max(commission_min, commission_per_share * qty)`` per fill.

    **Volume.** With ``max_volume_pct`` set, at most that share of each bar's
    volume fills per symbol. The rest stays working (``GTC``) or is
    cancelled (``DAY``).

    **Time in force.** ``DAY`` orders are cancelled after the first bar they
    could trade on; ``GTC`` orders stay until filled or cancelled.

    **Reduce-only** orders are capped at the position they reduce and are
    cancelled once nothing is left to reduce, which is how a stop-loss and
    take-profit pair behaves as one-cancels-other.

    **Buying power.** With ``margin_multiplier`` set, an order the account
    cannot fund is rejected when it arrives, as a broker would: once it is
    added, the account's positions and open orders must be worth at most
    ``margin_multiplier`` times its equity (1 for a cash account, 2 for a
    Reg T margin account). Positions are valued at their last close (open
    orders too, or before any bar at their own price) and the new order at
    its limit, stop or reference price; equity is the latest portfolio
    snapshot's. Orders that reduce exposure always go through.

    Orders still working when the data ends are never filled; see
    :attr:`working_orders`.

    Args:
        slippage_bps:          Fixed adverse slippage in basis points (1 bp = 0.01 %).
        spread_bps:            Quoted bid-ask spread in basis points; fills pay half.
        impact:                Square-root impact coefficient (0 = no impact).
        volume_window:         Earlier bars that σ and ADV are measured over.
        commission_per_share:  Commission per share, in currency units.
        commission_min:        Minimum commission per fill.
        max_volume_pct:        Cap on fills as a percentage of bar volume (``None`` = no cap).
        margin_multiplier:     Buying power as a multiple of equity (``None`` = no check).
        starting_equity:       Equity until the first portfolio snapshot.
    """

    def __init__(
        self,
        slippage_bps: float = 1.0,
        commission_per_share: float = 0.01,
        commission_min: float = 0.0,
        max_volume_pct: float | None = None,
        margin_multiplier: float | None = None,
        spread_bps: float = 0.0,
        impact: float = 0.0,
        volume_window: int = 20,
        starting_equity: float = 100_000.0,
    ) -> None:
        if slippage_bps < 0:
            raise ValueError(f"slippage_bps must be non-negative, got {slippage_bps}")
        if commission_per_share < 0:
            raise ValueError(
                f"commission_per_share must be non-negative, got {commission_per_share}"
            )
        if commission_min < 0:
            raise ValueError(f"commission_min must be non-negative, got {commission_min}")
        if max_volume_pct is not None and not 0 < max_volume_pct <= 100:
            raise ValueError(f"max_volume_pct must be in (0, 100], got {max_volume_pct}")
        if spread_bps < 0:
            raise ValueError(f"spread_bps must be non-negative, got {spread_bps}")
        if impact < 0:
            raise ValueError(f"impact must be non-negative, got {impact}")
        if volume_window < 2:
            raise ValueError(f"volume_window must be at least 2, got {volume_window}")
        if margin_multiplier is not None and margin_multiplier <= 0:
            raise ValueError(f"margin_multiplier must be positive, got {margin_multiplier}")
        self.slippage_bps = slippage_bps
        self.commission_per_share = commission_per_share
        self.commission_min = commission_min
        self.max_volume_pct = max_volume_pct
        self.spread_bps = spread_bps
        self.impact = impact
        self.volume_window = volume_window
        self.margin_multiplier = margin_multiplier
        self._equity = starting_equity
        self._marks: dict[str, float] = {}
        # (close, volume) of each symbol's latest bars, the fill bar excluded
        self._history: defaultdict[str, deque[tuple[float, int]]] = defaultdict(
            lambda: deque(maxlen=volume_window + 1)
        )
        self._bus: EventBus | None = None
        self._working: defaultdict[str, list[_Working]] = defaultdict(list)
        self._positions: defaultdict[str, int] = defaultdict(int)
        self._next_id = 1

    def register(self, bus: EventBus) -> None:
        self._bus = bus
        bus.subscribe(ApprovedOrderEvent, self._on_approved)
        bus.subscribe(CancelOrderEvent, self._on_cancel)
        bus.subscribe(MarketDataEvent, self._on_bar)
        bus.subscribe(PortfolioUpdateEvent, self._on_portfolio_update)

    @property
    def working_orders(self) -> int:
        """Approved orders not yet completely filled or cancelled."""
        return sum(len(orders) for orders in self._working.values())

    def fill_price(
        self, direction: Direction, open_price: float, symbol: str = "", quantity: int = 0
    ) -> float:
        """Execution price for a market order of *quantity* shares against *open_price*."""
        return round(open_price * self._slip(direction, symbol, quantity), 4)

    def slippage(self, symbol: str, quantity: int) -> float:
        """Adverse slippage for *quantity* shares of *symbol* now, as a fraction of the price."""
        fixed = (self.slippage_bps + self.spread_bps / 2) / 10_000.0
        return fixed + self.impact * self._sigma_root_participation(symbol, quantity)

    def commission(self, quantity: int) -> float:
        return round(max(self.commission_min, quantity * self.commission_per_share), 4)

    # ------------------------------------------------------------------ handlers

    def buying_power(self) -> float | None:
        """New exposure the account can still fund (``None`` without a margin multiplier)."""
        if self.margin_multiplier is None:
            return None
        return self.margin_multiplier * self._equity - self._gross()

    def _on_approved(self, event: ApprovedOrderEvent) -> None:
        reason = self._unfunded(event)
        if reason is not None:
            self._require_bus().publish(
                OrderCancelledEvent(
                    symbol=event.symbol,
                    timestamp=event.timestamp,
                    order_id=event.order_id,
                    unfilled_quantity=event.quantity,
                    reason=reason,
                )
            )
            return
        self._working[event.symbol].append(_Working(event, event.quantity))

    def _on_portfolio_update(self, event: PortfolioUpdateEvent) -> None:
        self._equity = event.equity

    def _on_cancel(self, event: CancelOrderEvent) -> None:
        for w in self._working.get(event.symbol, ()):
            if w.order.order_id == event.order_id:
                self._remove(w, event.timestamp, event.reason or "cancelled on request")
                return

    def _on_bar(self, bar: MarketDataEvent) -> None:
        self._marks[bar.symbol] = bar.close  # orders that arrive after this bar are valued at it
        orders = self._working.get(bar.symbol)
        if orders:
            self._execute(bar, orders)
        self._history[bar.symbol].append((bar.close, bar.volume))  # after: costs use earlier bars

    def _execute(self, bar: MarketDataEvent, orders: list[_Working]) -> None:

        capacity = (
            math.inf
            if self.max_volume_pct is None
            else math.floor(bar.volume * self.max_volume_pct / 100.0)
        )
        triggered = sorted(
            (
                (phase, i, w)
                for i, w in enumerate(orders)
                if (phase := trigger_phase(w.order, bar)) >= 0
            ),
            key=lambda t: (t[0], t[1]),
        )
        for phase, _, w in triggered:
            if w.remaining == 0:
                continue
            qty = w.remaining
            if w.order.reduce_only:
                qty = min(qty, self._reducible(w.order))
                if qty == 0:
                    self._remove(w, bar.timestamp, "reduce-only: no position left to reduce")
                    continue
            qty = int(min(qty, capacity))
            if qty <= 0:
                continue  # volume exhausted for this bar
            capacity -= qty
            self._fill(w, qty, self._price(w.order, bar, phase, qty), bar)

        for w in list(self._working.get(bar.symbol, ())):
            if w.order.time_in_force is TimeInForce.DAY:
                self._remove(w, bar.timestamp, "expired: DAY order did not fill")
            elif w.order.reduce_only and self._reducible(w.order) == 0:
                self._remove(w, bar.timestamp, "reduce-only: no position left to reduce")

    # ------------------------------------------------------------------ internals

    def _projected(self, symbol: str) -> int:
        """The position in *symbol* once its open orders that add exposure have filled."""
        working = (w for w in self._working.get(symbol, ()) if not w.order.reduce_only)
        return self._positions[symbol] + sum(w.remaining * w.order.direction.sign for w in working)

    def _gross(self) -> float:
        symbols = set(self._positions) | {s for s, orders in self._working.items() if orders}
        return math.fsum(abs(self._projected(s)) * self._mark(s) for s in symbols)

    def _mark(self, symbol: str) -> float:
        """The last close, or before any bar the price of the latest order in *symbol*."""
        if symbol in self._marks:
            return self._marks[symbol]
        orders = self._working.get(symbol)
        return _order_price(orders[-1].order) if orders else 0.0

    def _unfunded(self, order: ApprovedOrderEvent) -> str | None:
        """Why the account cannot fund *order*, or ``None`` if it can."""
        available = self.buying_power()
        if available is None or order.reduce_only:
            return None
        current = self._projected(order.symbol)
        added = abs(current + order.signed_quantity) - abs(current)
        if added <= 0:
            return None
        needed = added * _order_price(order)
        if needed <= available:
            return None
        return (
            f"rejected: insufficient buying power: needs {needed:,.2f}, "
            f"has {max(available, 0.0):,.2f}"
        )

    def _fill(self, w: _Working, qty: int, price: float, bar: MarketDataEvent) -> None:
        bus = self._require_bus()
        fill_id = f"F{self._next_id:06d}"
        self._next_id += 1
        w.remaining -= qty
        self._positions[bar.symbol] += qty * w.order.direction.sign
        if w.remaining == 0:
            self._working[bar.symbol].remove(w)
        bus.publish(
            FillEvent(
                symbol=bar.symbol,
                timestamp=bar.timestamp,
                fill_id=fill_id,
                order_id=w.order.order_id,
                direction=w.order.direction,
                quantity=qty,
                fill_price=price,
                commission=self.commission(qty),
            )
        )

    def _remove(self, w: _Working, timestamp: datetime, reason: str) -> None:
        bus = self._require_bus()
        self._working[w.order.symbol].remove(w)
        bus.publish(
            OrderCancelledEvent(
                symbol=w.order.symbol,
                timestamp=timestamp,
                order_id=w.order.order_id,
                unfilled_quantity=w.remaining,
                reason=reason,
            )
        )

    def _reducible(self, order: ApprovedOrderEvent) -> int:
        """Shares *order* may trade without opening or increasing exposure."""
        pos = self._positions[order.symbol]
        return abs(pos) if pos * order.direction.sign < 0 else 0

    def _sigma_root_participation(self, symbol: str, quantity: int) -> float:
        """``σ × sqrt(quantity / ADV)`` from the bars before this one, or 0 without them."""
        history = self._history.get(symbol)
        if not self.impact or not history or len(history) < 3:  # impact 0: no returns needed
            return 0.0
        closes = [close for close, _ in history]
        sigma = statistics.stdev(math.log(b / a) for a, b in pairwise(closes))
        adv = statistics.fmean(volume for _, volume in list(history)[-self.volume_window :])
        return sigma * math.sqrt(quantity / adv) if adv > 0 else 0.0

    def _slip(self, direction: Direction, symbol: str, quantity: int) -> float:
        slip = self.slippage(symbol, quantity)
        return 1.0 + slip if direction is Direction.BUY else 1.0 - slip

    def _price(
        self, order: ApprovedOrderEvent, bar: MarketDataEvent, phase: int, quantity: int
    ) -> float:
        buy = order.direction is Direction.BUY
        slip = self._slip(order.direction, order.symbol, quantity)
        if order.order_type is OrderType.LIMIT:
            assert order.limit_price is not None
            if phase == _INTRABAR_LIMIT:
                return round(order.limit_price, 4)
            at_open = bar.open * slip
            bound = min(at_open, order.limit_price) if buy else max(at_open, order.limit_price)
            return round(bound, 4)
        base = bar.open
        if order.order_type is OrderType.STOP and phase == _INTRABAR_STOP:
            assert order.stop_price is not None
            base = order.stop_price
        price = base * slip
        price = min(price, bar.high) if buy else max(price, bar.low)
        return round(price, 4)

    def _require_bus(self) -> EventBus:
        if self._bus is None:
            raise RuntimeError("ExecutionSimulator.register() must be called before use")
        return self._bus


def _order_price(order: ApprovedOrderEvent) -> float:
    """What an order is expected to trade at: its limit, its stop, or the reference price."""
    return order.limit_price or order.stop_price or order.price


def trigger_phase(order: ApprovedOrderEvent, bar: MarketDataEvent) -> int:
    """When during *bar* the order becomes executable, or ``-1`` if it does not."""
    buy = order.direction is Direction.BUY
    if order.order_type is OrderType.MARKET:
        return _AT_OPEN_MARKET
    if order.order_type is OrderType.LIMIT:
        limit = order.limit_price
        assert limit is not None
        if (bar.open <= limit) if buy else (bar.open >= limit):
            return _AT_OPEN_GAP
        if (bar.low <= limit) if buy else (bar.high >= limit):
            return _INTRABAR_LIMIT
        return -1
    stop = order.stop_price
    assert stop is not None
    if (bar.open >= stop) if buy else (bar.open <= stop):
        return _AT_OPEN_GAP
    if (bar.high >= stop) if buy else (bar.low <= stop):
        return _INTRABAR_STOP
    return -1
