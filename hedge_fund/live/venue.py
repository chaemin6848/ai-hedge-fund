"""Execution venue — the real brokerage account a live fund trades through.

The engine's `Broker` protocol is three methods over a book. A venue is the
other side of that: the brokerage's own API, reduced to what a live fund
needs — is the market open, what does the account hold, what is the last
trade, submit a market order, look an order up, cancel it.

`LiveBroker` (broker.py) sits between the two: it keeps the fund's own book
and turns each engine `Order` into a venue order it watches to completion.
A venue never sizes, never decides, and never retries on its own.

Implement this protocol for a new brokerage (structural typing, no
inheritance) and every live command works with it unchanged. `AlpacaVenue`
is the first; `FakeVenue` in the tests is the reference behaviour.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel

OrderStatus = Literal["open", "filled", "canceled", "rejected"]


class VenueError(RuntimeError):
    """The venue refused, failed, or answered something the fund cannot trust."""


class MarketClock(BaseModel):
    """The venue's own view of the session: the only clock that decides
    whether an order may be sent now."""

    is_open: bool
    now: datetime
    next_open: datetime
    next_close: datetime


class Account(BaseModel):
    """The brokerage account as a whole — shared by every fund that trades it."""

    cash: float
    buying_power: float
    trading_blocked: bool = False
    currency: str = "USD"


class Asset(BaseModel):
    ticker: str
    tradable: bool
    shortable: bool = False


class VenueOrder(BaseModel):
    """An order as the venue reports it. `status` is normalized: anything
    still working is "open"; a filled order is "filled"; canceled, expired
    and done-for-day are "canceled". `filled_quantity` and
    `average_price` are what actually traded, whatever the status."""

    id: str
    client_order_id: str
    ticker: str
    side: Literal["buy", "sell"]
    quantity: int
    status: OrderStatus
    filled_quantity: int = 0
    average_price: float | None = None
    fees: float = 0.0
    raw_status: str = ""


@runtime_checkable
class ExecutionVenue(Protocol):
    name: str
    is_real_money: bool

    def clock(self) -> MarketClock: ...

    def account(self) -> Account: ...

    def positions(self) -> dict[str, int]:
        """Signed share counts for the whole account."""
        ...

    def asset(self, ticker: str) -> Asset | None: ...

    def last_price(self, ticker: str) -> float | None: ...

    def submit_market_order(
        self, ticker: str, side: Literal["buy", "sell"], quantity: int, client_order_id: str,
    ) -> VenueOrder: ...

    def get_order(self, order_id: str) -> VenueOrder: ...

    def find_order(self, client_order_id: str) -> VenueOrder | None:
        """The order submitted under *client_order_id*, if any. This is what
        makes a retried session safe: an order already sent is watched, not
        sent twice."""
        ...

    def cancel_order(self, order_id: str) -> None: ...
