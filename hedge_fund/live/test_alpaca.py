"""AlpacaVenue — the HTTP mapping, against a fake requests session (no network)."""

import json

import pytest

from hedge_fund.live.alpaca import AlpacaVenue, credentials, DATA_URL, TRADING_URLS
from hedge_fund.live.venue import ExecutionVenue, VenueError


class FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.content = b"" if body is None else json.dumps(body).encode()
        self.text = self.content.decode()

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakeSession:
    def __init__(self, routes):
        self.routes = routes          # {(method, url): (status, body)}
        self.calls = []

    def request(self, method, url, headers=None, params=None, json=None, timeout=None):
        self.calls.append({"method": method, "url": url, "headers": headers, "params": params, "json": json})
        status, body = self.routes[(method, url)]
        return FakeResponse(status, body)


def venue(routes, account="paper"):
    session = FakeSession(routes)
    return AlpacaVenue(account, key="k", secret="s", session=session), session


PAPER = TRADING_URLS["paper"]

ORDER = {"id": "o1", "client_order_id": "aihf-1", "symbol": "AAPL", "side": "buy", "qty": "10",
         "status": "partially_filled", "filled_qty": "4", "filled_avg_price": "189.5"}


def test_it_is_an_execution_venue_and_paper_is_not_real_money():
    paper, _ = venue({})
    live, _ = venue({}, account="live")
    assert isinstance(paper, ExecutionVenue)
    assert not paper.is_real_money and live.is_real_money
    assert paper.name == "alpaca-paper" and live.name == "alpaca-live"


def test_orders_go_to_the_accounts_endpoint_with_its_keys():
    new = {**ORDER, "status": "new", "filled_qty": "0", "filled_avg_price": None}
    v, session = venue({("POST", f"{PAPER}/v2/orders"): (200, new)})
    order = v.submit_market_order("AAPL", "buy", 10, "aihf-1")
    call = session.calls[0]
    assert call["headers"] == {"APCA-API-KEY-ID": "k", "APCA-API-SECRET-KEY": "s"}
    assert call["json"] == {"symbol": "AAPL", "qty": "10", "side": "buy", "type": "market",
                            "time_in_force": "day", "client_order_id": "aihf-1"}
    assert order.status == "open" and order.filled_quantity == 0 and order.average_price is None


@pytest.mark.parametrize("raw, status", [
    ("partially_filled", "open"), ("filled", "filled"), ("canceled", "canceled"),
    ("expired", "canceled"), ("done_for_day", "canceled"), ("rejected", "rejected"),
])
def test_order_status_is_normalized(raw, status):
    v, _ = venue({("GET", f"{PAPER}/v2/orders/o1"): (200, {**ORDER, "status": raw})})
    order = v.get_order("o1")
    assert order.status == status and order.raw_status == raw
    assert order.filled_quantity == 4 and order.average_price == 189.5


def test_an_unknown_status_is_not_guessed():
    v, _ = venue({("GET", f"{PAPER}/v2/orders/o1"): (200, {**ORDER, "status": "mystery"})})
    with pytest.raises(VenueError, match="unknown order status"):
        v.get_order("o1")


def test_find_order_answers_none_for_an_order_never_sent():
    v, _ = venue({("GET", f"{PAPER}/v2/orders:by_client_order_id"): (404, {"message": "order not found"})})
    assert v.find_order("aihf-1") is None


def test_positions_are_signed_and_fractions_refused():
    v, _ = venue({("GET", f"{PAPER}/v2/positions"): (200, [
        {"symbol": "AAPL", "qty": "10", "side": "long"},
        {"symbol": "TSLA", "qty": "-3", "side": "short"},
    ])})
    assert v.positions() == {"AAPL": 10, "TSLA": -3}
    v, _ = venue({("GET", f"{PAPER}/v2/positions"): (200, [{"symbol": "AAPL", "qty": "1.5", "side": "long"}])})
    with pytest.raises(VenueError, match="fractional"):
        v.positions()


def test_clock_parses_nanosecond_timestamps():
    v, _ = venue({("GET", f"{PAPER}/v2/clock"): (200, {
        "is_open": True, "timestamp": "2024-06-04T15:45:01.123456789-04:00",
        "next_open": "2024-06-05T09:30:00-04:00", "next_close": "2024-06-04T16:00:00-04:00"})})
    clock = v.clock()
    assert clock.is_open and (clock.next_close - clock.now).total_seconds() == pytest.approx(898.876544)


def test_account_and_last_price():
    v, session = venue({
        ("GET", f"{PAPER}/v2/account"): (200, {"cash": "1000.5", "buying_power": "2001", "trading_blocked": False}),
        ("GET", f"{DATA_URL}/v2/stocks/AAPL/trades/latest"): (200, {"trade": {"p": 190.25}}),
    })
    account = v.account()
    assert account.cash == 1000.5 and account.buying_power == 2001 and not account.trading_blocked
    assert v.last_price("AAPL") == 190.25
    assert session.calls[-1]["params"] == {"feed": "iex"}


def test_http_errors_raise_with_the_status():
    v, _ = venue({("GET", f"{PAPER}/v2/account"): (403, {"message": "forbidden"})})
    with pytest.raises(VenueError, match="HTTP 403"):
        v.account()


def test_missing_credentials_say_what_to_set(monkeypatch):
    for name in ("ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY", "APCA_API_KEY_ID", "APCA_API_SECRET_KEY",
                 "ALPACA_LIVE_API_KEY_ID", "ALPACA_LIVE_API_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(VenueError, match="ALPACA_API_KEY_ID"):
        credentials("paper")
    monkeypatch.setenv("ALPACA_API_KEY_ID", "paper-key")
    monkeypatch.setenv("ALPACA_API_SECRET_KEY", "paper-secret")
    monkeypatch.setenv("ALPACA_LIVE_API_KEY_ID", "live-key")
    monkeypatch.setenv("ALPACA_LIVE_API_SECRET_KEY", "live-secret")
    assert credentials("paper") == ("paper-key", "paper-secret")
    assert credentials("live") == ("live-key", "live-secret")
