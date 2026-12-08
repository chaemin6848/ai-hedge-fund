"""LiveBroker — the engine's Broker protocol over a real brokerage account.

The fund keeps its own book (broker.json, the same format as a paper fund's)
and the venue keeps the account. They are different things on purpose: an
account can hold cash and shares that are not the fund's — your own
holdings, another fund's — and the fund must only ever trade its slice.
`advance` reconciles the fund's book against its ledger before every
session, exactly as in paper; `verify_account` additionally checks that
the real account still holds at least what the fund's book says it owns.

The book changes only by what the venue reports as filled, at the venue's
average price. Nothing is assumed.

Every order goes through, in order:

1. the pre-trade guards (LiveConfig): market open and not too close to the
   close, tradable name, no accidental short, per-order and per-session
   notional caps, a price collar against the venue's last trade, and cash
   in the fund's own book to pay for a buy;
2. an *intent* line in orders.jsonl, written before anything is sent, with
   a deterministic client order id;
3. submission — or, if the venue already has an order under that id, that
   order is watched instead of sending a second one;
4. polling until filled, rejected, or the fill timeout, when it is canceled;
5. the book updated by exactly what filled, then a *settled* line.

An order that does not fill completely raises (PartialFill/OrderRejected),
which halts the fund through tick's failure path: the engine's contract is
"fill completely or raise", and a half-done rebalance needs a human. An
intent without a settled line means a run died mid-order; the next run
refuses to start until `aihf live liquidate` (or a human) settles it.
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timedelta
from math import isfinite
from pathlib import Path
from typing import Callable

from hedge_fund.brokers.models import Fill, Order, Position
from hedge_fund.data.sessions import NEW_YORK
from hedge_fund.live.config import LiveConfig
from hedge_fund.live.venue import ExecutionVenue, VenueError, VenueOrder
from hedge_fund.paths import write_atomic

AUDIT_FILE = "orders.jsonl"
_SETTLE_POLLS = 20  # after a cancel, how many more polls for the final state


class GuardViolation(RuntimeError):
    """A pre-trade limit refused an order; nothing was sent."""


class OrderRejected(RuntimeError):
    """The venue rejected or canceled an order and nothing filled."""


class PartialFill(RuntimeError):
    """Some, not all, of an order filled. The book holds what filled."""


class UnsettledOrders(RuntimeError):
    """orders.jsonl has an intent with no outcome: a run died mid-order."""


def client_order_id(fund: str, session: str, order: Order) -> str:
    """The same order of the same fund at the same session always gets the
    same id, so a retry finds the first attempt instead of sending again."""
    key = f"{fund}|{session}|{order.ticker}|{order.side}|{order.quantity}"
    return "aihf-" + hashlib.sha256(key.encode()).hexdigest()[:24]


class LiveBroker:
    """A fund's own book, traded through a real venue."""

    def __init__(
        self,
        directory: str | Path,
        book_file: str,
        venue: ExecutionVenue,
        config: LiveConfig,
        *,
        fund: str,
        session: str,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        flatten: bool = False,
    ) -> None:
        self._flatten = flatten
        self._directory = Path(directory)
        self._path = self._directory / book_file
        self._audit = self._directory / AUDIT_FILE
        self._venue = venue
        self._config = config
        self._fund = fund
        self._session = session
        self._sleep = sleep
        self._monotonic = monotonic
        self._traded = 0.0
        try:
            data = json.loads(self._path.read_text())
            self._cash = float(data["cash"])
            self._shares = {t: int(s) for t, s in data.get("shares", {}).items() if int(s) != 0}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"{self._path}: cannot read the live fund's book: {exc}") from exc

    @staticmethod
    def create(path: str | Path, cash: float) -> None:
        path = Path(path)
        if path.exists():
            raise FileExistsError(f"{path}: a live fund book already exists")
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, json.dumps({"cash": cash, "shares": {}}, indent=2))

    # -- Broker protocol --------------------------------------------------

    def positions(self) -> dict[str, Position]:
        return {t: Position(ticker=t, shares=s) for t, s in self._shares.items() if s != 0}

    def cash(self) -> float:
        return self._cash

    def place_order(self, order: Order) -> Fill:
        self._guard(order)
        coid = client_order_id(self._fund, self._session, order)
        self._log("intent", client_order_id=coid, ticker=order.ticker, side=order.side,
                  quantity=order.quantity, reference=order.price, session=self._session)
        try:
            venue_order = self._venue.find_order(coid) or self._venue.submit_market_order(
                order.ticker, order.side, order.quantity, coid)
        except VenueError as exc:
            # Unknown whether it reached the venue: leave the intent unsettled
            # so the next run looks it up before doing anything else.
            raise VenueError(f"{order.ticker}: submitting {coid} failed: {exc}") from exc
        final = self._await(venue_order).model_copy(update={"client_order_id": coid})
        self._traded += order.quantity * order.price
        return self._settle(order, final)

    # -- account checks ---------------------------------------------------

    def verify_account(self) -> None:
        """The real account must hold at least the fund's positions, on the
        same side, and must be allowed to trade. Raises otherwise."""
        unsettled = unsettled_intents(self._directory)
        if unsettled:
            ids = ", ".join(i["client_order_id"] for i in unsettled)
            raise UnsettledOrders(
                f"{self._fund}: orders {ids} were sent (or about to be) when a run stopped and never "
                "settled; check them at the broker, then run `aihf live liquidate` to settle and flatten"
            )
        account = self._venue.account()
        if account.trading_blocked:
            raise GuardViolation(f"{self._venue.name}: the account is blocked from trading")
        held = self._venue.positions()
        problems = []
        for ticker, shares in sorted(self._shares.items()):
            real = held.get(ticker, 0)
            if real * shares <= 0 or abs(real) < abs(shares):
                problems.append(f"{ticker}: fund {shares:+d}, account {real:+d}")
        if problems:
            from hedge_fund.pipeline.session import BookMismatch
            raise BookMismatch(
                f"{self._fund}: the account no longer holds the fund's book — " + "; ".join(problems)
                + " (was something sold by hand?)"
            )

    def resolve(self, intent: dict) -> VenueOrder | None:
        """Settle an intent a dead run left behind: find the order at the
        venue by its client id, cancel it if it is still working, and book
        whatever filled. Returns the venue's order, or None when it was
        never sent."""
        coid = intent["client_order_id"]
        found = self._venue.find_order(coid)
        if found is None:
            self._log("resolved", client_order_id=coid, outcome="never_sent")
            return None
        final = (self._await(found) if found.status == "open" else found).model_copy(
            update={"client_order_id": coid})
        if final.status == "open":
            raise VenueError(f"{coid}: still working at the venue after cancel; check it at the broker")
        order = Order(ticker=final.ticker, side=final.side, quantity=final.quantity,
                      price=final.average_price or float(intent.get("reference") or 1.0))
        try:
            self._settle(order, final)
        except (OrderRejected, PartialFill):
            pass  # resolved: the book now holds exactly what filled
        return final

    # -- internals --------------------------------------------------------

    def _guard(self, order: Order) -> None:
        cfg = self._config
        if not isfinite(order.price) or order.price <= 0:
            raise GuardViolation(f"{order.ticker}: no valid reference price ({order.price})")
        clock = self._venue.clock()
        if not clock.is_open:
            raise GuardViolation(f"{self._venue.name}: the market is closed")
        if clock.next_close - clock.now < timedelta(minutes=cfg.stop_before_close_minutes):
            raise GuardViolation(
                f"{self._venue.name}: within {cfg.stop_before_close_minutes} minutes of the close; not sending")
        asset = self._venue.asset(order.ticker)
        if asset is None or not asset.tradable:
            raise GuardViolation(f"{order.ticker}: not tradable at {self._venue.name}")
        held = self._shares.get(order.ticker, 0)
        after = held + (order.quantity if order.side == "buy" else -order.quantity)
        if after < 0 and not cfg.allow_short:
            raise GuardViolation(f"{order.ticker}: selling {order.quantity} of {held} would go short")
        if after < 0 and not asset.shortable:
            raise GuardViolation(f"{order.ticker}: not shortable at {self._venue.name}")
        if self._flatten:
            # Liquidation only ever moves the book toward zero; the size and
            # cash limits exist to stop the book growing, not to trap it.
            if abs(after) > abs(held) or after * held < 0:
                raise GuardViolation(f"{order.ticker}: a liquidation order may only reduce the position")
            return
        notional = order.quantity * order.price
        if cfg.max_order_notional is not None and notional > cfg.max_order_notional:
            raise GuardViolation(
                f"{order.ticker}: order worth ${notional:,.2f} exceeds max_order_notional "
                f"${cfg.max_order_notional:,.2f}")
        if cfg.max_session_notional is not None and self._traded + notional > cfg.max_session_notional:
            raise GuardViolation(
                f"{order.ticker}: session would trade ${self._traded + notional:,.2f}, over "
                f"max_session_notional ${cfg.max_session_notional:,.2f}")
        last = self._venue.last_price(order.ticker)
        if last is None or not isfinite(last) or last <= 0:
            raise GuardViolation(f"{order.ticker}: the venue has no last trade to check the price against")
        deviation = abs(last / order.price - 1)
        if deviation > cfg.max_price_deviation_pct:
            raise GuardViolation(
                f"{order.ticker}: venue last {last:,.2f} is {deviation:.1%} from the engine's mark "
                f"{order.price:,.2f} (limit {cfg.max_price_deviation_pct:.1%}); stale or wrong data")
        if order.side == "buy":
            cost = order.quantity * max(last, order.price)
            if cost > self._cash:
                raise GuardViolation(
                    f"{order.ticker}: buy costs about ${cost:,.2f}, the fund has ${self._cash:,.2f}")
            buying_power = self._venue.account().buying_power
            if cost > buying_power:
                raise GuardViolation(
                    f"{order.ticker}: buy costs about ${cost:,.2f}, the account's buying power is "
                    f"${buying_power:,.2f}")

    def _await(self, order: VenueOrder) -> VenueOrder:
        deadline = self._monotonic() + self._config.fill_timeout_seconds
        delay = 0.5
        while order.status == "open" and self._monotonic() < deadline:
            self._sleep(delay)
            delay = min(delay * 1.5, 5.0)
            order = self._venue.get_order(order.id)
        if order.status != "open":
            return order
        self._venue.cancel_order(order.id)
        for _ in range(_SETTLE_POLLS):
            self._sleep(1.0)
            order = self._venue.get_order(order.id)
            if order.status != "open":
                return order
        return order

    def _settle(self, order: Order, final: VenueOrder) -> Fill:
        filled = final.filled_quantity
        if filled > 0:
            if final.average_price is None or not isfinite(final.average_price) or final.average_price <= 0:
                raise VenueError(f"{order.ticker}: {filled} shares filled without an average price")
            signed = filled if order.side == "buy" else -filled
            self._shares[order.ticker] = self._shares.get(order.ticker, 0) + signed
            if self._shares[order.ticker] == 0:
                del self._shares[order.ticker]
            self._cash -= signed * final.average_price + final.fees
            self._save()
        event = "settled" if final.status != "open" else "stuck"
        self._log(event, client_order_id=final.client_order_id, venue_id=final.id,
                  status=final.raw_status or final.status, filled=filled,
                  average_price=final.average_price, fees=final.fees)
        if final.status == "filled" and filled == order.quantity:
            return Fill(ticker=order.ticker, side=order.side, quantity=filled, price=final.average_price)
        if final.status == "open":
            raise VenueError(
                f"{order.ticker}: order {final.id} is still working after cancel; {filled} of "
                f"{order.quantity} filled so far. Check it at the broker.")
        if filled == 0:
            raise OrderRejected(f"{order.ticker}: {order.side} {order.quantity} {final.raw_status or final.status}")
        raise PartialFill(
            f"{order.ticker}: {order.side} {filled} of {order.quantity} filled at "
            f"{final.average_price:,.2f} before it was {final.raw_status or final.status}")

    def _save(self) -> None:
        write_atomic(self._path, json.dumps({
            "cash": self._cash, "shares": dict(sorted(self._shares.items())),
        }, indent=2))

    def _log(self, event: str, **fields) -> None:
        line = {"at": datetime.now(NEW_YORK).isoformat(timespec="seconds"), "event": event, **fields}
        with self._audit.open("a") as fh:
            fh.write(json.dumps(line) + "\n")


def read_audit(directory: str | Path) -> list[dict]:
    path = Path(directory) / AUDIT_FILE
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def unsettled_intents(directory: str | Path) -> list[dict]:
    """Intents with no settled/resolved line after them: orders that may be
    at the venue while the book does not know."""
    open_: dict[str, dict] = {}
    for line in read_audit(directory):
        coid = line.get("client_order_id")
        if line["event"] == "intent":
            open_[coid] = line
        elif line["event"] in ("settled", "resolved"):
            open_.pop(coid, None)
    return list(open_.values())
