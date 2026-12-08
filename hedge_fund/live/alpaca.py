"""AlpacaVenue — US equities through Alpaca's trading API.

Two accounts, one code path: `account="paper"` talks to Alpaca's paper
endpoint (fake money, real market data, real order lifecycle — the place
to rehearse), `account="live"` to the real-money endpoint. Which one is a
property of the deployed fund, never of an environment variable, so a fund
cannot drift from paper to real money by someone exporting the wrong key.

Credentials come from the environment (or ~/.hedge-fund/.env):

    ALPACA_API_KEY_ID / ALPACA_API_SECRET_KEY          (APCA_* names also work)

Use separate keys for the paper and the live account; Alpaca issues them
separately anyway. `ALPACA_LIVE_API_KEY_ID` / `ALPACA_LIVE_API_SECRET_KEY`,
when set, are used for the live account in preference to the generic pair.

Every failure raises VenueError: an HTTP error, a malformed body, a field
that does not parse. Nothing here retries a POST — an order that may or may
not have been sent is looked up by its client order id instead.
"""

from __future__ import annotations

import os
import re
from datetime import datetime
from typing import Any, Literal

import requests

from hedge_fund.live.venue import Account, Asset, MarketClock, OrderStatus, VenueError, VenueOrder

TRADING_URLS = {
    "paper": "https://paper-api.alpaca.markets",
    "live": "https://api.alpaca.markets",
}
DATA_URL = "https://data.alpaca.markets"

_OPEN = {"new", "accepted", "pending_new", "accepted_for_bidding", "partially_filled",
         "pending_cancel", "pending_replace", "replaced", "calculated", "held", "suspended", "stopped"}
_CANCELED = {"canceled", "expired", "done_for_day"}


def _status(raw: str) -> OrderStatus:
    if raw == "filled":
        return "filled"
    if raw == "rejected":
        return "rejected"
    if raw in _CANCELED:
        return "canceled"
    if raw in _OPEN:
        return "open"
    raise VenueError(f"alpaca: unknown order status {raw!r}")


def credentials(account: Literal["paper", "live"]) -> tuple[str, str]:
    """The key pair for *account*, or VenueError naming what to set."""
    pairs = [("ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY"), ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY")]
    if account == "live":
        pairs.insert(0, ("ALPACA_LIVE_API_KEY_ID", "ALPACA_LIVE_API_SECRET_KEY"))
    for key_name, secret_name in pairs:
        key, secret = os.environ.get(key_name), os.environ.get(secret_name)
        if key and secret:
            return key, secret
    raise VenueError(
        f"alpaca ({account}): no API keys; set ALPACA_API_KEY_ID and ALPACA_API_SECRET_KEY "
        "in your shell or in ~/.hedge-fund/.env"
    )


class AlpacaVenue:
    """Alpaca's REST API, reduced to the ExecutionVenue protocol."""

    def __init__(
        self,
        account: Literal["paper", "live"] = "paper",
        *,
        key: str | None = None,
        secret: str | None = None,
        data_feed: str = "iex",
        session: requests.Session | None = None,
        timeout: float = 10.0,
    ) -> None:
        if account not in TRADING_URLS:
            raise ValueError(f"alpaca account must be 'paper' or 'live', got {account!r}")
        if key is None or secret is None:
            key, secret = credentials(account)
        self.name = f"alpaca-{account}"
        self.is_real_money = account == "live"
        self._base = TRADING_URLS[account]
        self._feed = data_feed
        self._timeout = timeout
        self._http = session or requests.Session()
        self._headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}

    # -- protocol ---------------------------------------------------------

    def clock(self) -> MarketClock:
        body = self._get("/v2/clock")
        try:
            return MarketClock(
                is_open=bool(body["is_open"]),
                now=_time(body["timestamp"]),
                next_open=_time(body["next_open"]),
                next_close=_time(body["next_close"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise VenueError(f"alpaca: malformed clock {body!r}") from exc

    def account(self) -> Account:
        body = self._get("/v2/account")
        try:
            return Account(
                cash=float(body["cash"]),
                buying_power=float(body["buying_power"]),
                trading_blocked=bool(body.get("trading_blocked") or body.get("account_blocked")),
                currency=body.get("currency") or "USD",
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise VenueError(f"alpaca: malformed account {body!r}") from exc

    def positions(self) -> dict[str, int]:
        held: dict[str, int] = {}
        for row in self._get("/v2/positions"):
            try:
                quantity = float(row["qty"])
                if quantity != int(quantity):
                    raise VenueError(
                        f"alpaca: {row['symbol']} holds a fractional {quantity} shares; "
                        "a live fund trades whole shares only"
                    )
                shares = abs(int(quantity))
                held[row["symbol"]] = -shares if row.get("side") == "short" or quantity < 0 else shares
            except (KeyError, TypeError, ValueError) as exc:
                raise VenueError(f"alpaca: malformed position {row!r}") from exc
        return held

    def asset(self, ticker: str) -> Asset | None:
        try:
            body = self._get(f"/v2/assets/{ticker}")
        except VenueError as exc:
            if "404" in str(exc):
                return None
            raise
        return Asset(
            ticker=ticker,
            tradable=bool(body.get("tradable")) and body.get("status") == "active",
            shortable=bool(body.get("shortable")) and bool(body.get("easy_to_borrow")),
        )

    def last_price(self, ticker: str) -> float | None:
        body = self._get(f"/v2/stocks/{ticker}/trades/latest", base=DATA_URL, params={"feed": self._feed})
        trade = body.get("trade") if isinstance(body, dict) else None
        if not trade:
            return None
        try:
            return float(trade["p"])
        except (KeyError, TypeError, ValueError) as exc:
            raise VenueError(f"alpaca: malformed trade for {ticker}: {trade!r}") from exc

    def submit_market_order(
        self, ticker: str, side: Literal["buy", "sell"], quantity: int, client_order_id: str,
    ) -> VenueOrder:
        body = self._request("POST", "/v2/orders", json={
            "symbol": ticker,
            "qty": str(int(quantity)),
            "side": side,
            "type": "market",
            "time_in_force": "day",
            "client_order_id": client_order_id,
        })
        return _order(body)

    def get_order(self, order_id: str) -> VenueOrder:
        return _order(self._get(f"/v2/orders/{order_id}"))

    def find_order(self, client_order_id: str) -> VenueOrder | None:
        try:
            body = self._get("/v2/orders:by_client_order_id", params={"client_order_id": client_order_id})
        except VenueError as exc:
            if "404" in str(exc):
                return None
            raise
        return _order(body)

    def cancel_order(self, order_id: str) -> None:
        self._request("DELETE", f"/v2/orders/{order_id}", allow_empty=True)

    # -- http -------------------------------------------------------------

    def _get(self, path: str, *, base: str | None = None, params: dict | None = None) -> Any:
        return self._request("GET", path, base=base, params=params)

    def _request(
        self, method: str, path: str, *, base: str | None = None, params: dict | None = None,
        json: dict | None = None, allow_empty: bool = False,
    ) -> Any:
        url = f"{base or self._base}{path}"
        try:
            response = self._http.request(method, url, headers=self._headers, params=params,
                                          json=json, timeout=self._timeout)
        except requests.RequestException as exc:
            raise VenueError(f"alpaca {method} {path}: {type(exc).__name__}: {exc}") from exc
        if response.status_code >= 400:
            detail = response.text[:300]
            raise VenueError(f"alpaca {method} {path}: HTTP {response.status_code}: {detail}")
        if allow_empty and not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            if allow_empty:
                return None
            raise VenueError(f"alpaca {method} {path}: response is not JSON") from exc


def _order(body: Any) -> VenueOrder:
    try:
        raw = body["status"]
        average = body.get("filled_avg_price")
        return VenueOrder(
            id=body["id"],
            client_order_id=body.get("client_order_id") or "",
            ticker=body["symbol"],
            side=body["side"],
            quantity=int(float(body["qty"])),
            status=_status(raw),
            filled_quantity=int(float(body.get("filled_qty") or 0)),
            average_price=float(average) if average not in (None, "") else None,
            raw_status=raw,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise VenueError(f"alpaca: malformed order {body!r}") from exc


def _time(text: str) -> datetime:
    # Alpaca stamps nanoseconds; datetime holds microseconds.
    text = re.sub(r"(\.\d{6})\d+", r"\1", text.replace("Z", "+00:00"))
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise ValueError(f"timestamp without a zone: {text}")
    return moment
