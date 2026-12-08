"""Live trading — a fake venue behind the real LiveBroker, NearCloseClock and live_tick."""

import json
from datetime import datetime, timezone

import pytest
import yaml

from hedge_fund.backtesting.test_fund import FakeAnalyst, FakeDataClient, SERIES
from hedge_fund.brokers.models import Order
from hedge_fund.data import sessions
from hedge_fund.data.models import PriceSnapshot
from hedge_fund.data.sessions import NEW_YORK
from hedge_fund.fund import Fund, FundSpec
from hedge_fund.live.broker import (
    client_order_id, GuardViolation, LiveBroker, PartialFill, read_audit, UnsettledOrders, unsettled_intents,
)
from hedge_fund.live.config import LiveConfig
from hedge_fund.live.tick import is_retired, liquidate, live_tick, preview, REAL_MONEY_ENV, RealMoneyLocked
from hedge_fund.live.venue import Account, Asset, MarketClock, VenueOrder
from hedge_fund.paper import deploy, Ledger, load_deployed, NothingDue
from hedge_fund.pipeline.session import BookMismatch, FundHalted


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeVenue:
    """An account that fills market orders at its last price, unless told
    to fill part of an order, reject it, or leave it working."""

    def __init__(self, now, *, cash=1_000_000.0, last=None, real_money=False):
        self.name = "fake-live" if real_money else "fake-paper"
        self.is_real_money = real_money
        self.now = now
        self.open = True
        self.cash = cash
        self.held: dict[str, int] = {}
        self.last = dict(last or {})
        self.orders: dict[str, VenueOrder] = {}
        self.submitted: list[VenueOrder] = []
        self.behaviour = "fill"  # fill | partial | reject
        self.canceled: list[str] = []

    close_at = (16, 0)

    def clock(self):
        close = self.now.replace(hour=self.close_at[0], minute=self.close_at[1], second=0)
        return MarketClock(is_open=self.open, now=self.now, next_open=self.now, next_close=close)

    def account(self):
        return Account(cash=self.cash, buying_power=self.cash)

    def positions(self):
        return {t: s for t, s in self.held.items() if s}

    def asset(self, ticker):
        return Asset(ticker=ticker, tradable=True, shortable=True)

    def last_price(self, ticker):
        return self.last.get(ticker)

    def submit_market_order(self, ticker, side, quantity, client_order_id):
        order = VenueOrder(id=f"v{len(self.orders) + 1}", client_order_id=client_order_id, ticker=ticker,
                           side=side, quantity=quantity, status="open", raw_status="new")
        self.orders[order.id] = order
        self.submitted.append(order)
        if self.behaviour == "fill":
            self._fill(order.id, quantity, "filled")
        elif self.behaviour == "partial":
            self._fill(order.id, quantity // 2, "open")
        elif self.behaviour == "reject":
            self.orders[order.id] = order.model_copy(update={"status": "rejected", "raw_status": "rejected"})
        return self.orders[order.id]

    def _fill(self, order_id, quantity, status):
        order = self.orders[order_id]
        price = self.last[order.ticker]
        signed = quantity if order.side == "buy" else -quantity
        self.held[order.ticker] = self.held.get(order.ticker, 0) + signed
        self.cash -= signed * price
        self.orders[order_id] = order.model_copy(update={
            "status": status, "raw_status": "filled" if status == "filled" else "partially_filled",
            "filled_quantity": quantity, "average_price": price})

    def get_order(self, order_id):
        return self.orders[order_id]

    def find_order(self, coid):
        return next((o for o in self.orders.values() if o.client_order_id == coid), None)

    def cancel_order(self, order_id):
        self.canceled.append(order_id)
        self.orders[order_id] = self.orders[order_id].model_copy(update={"status": "canceled", "raw_status": "canceled"})


class SnapshotData(FakeDataClient):
    """Daily closes, plus a 'live' print of each name at *now*'s close in SERIES."""

    def __init__(self, series, now):
        super().__init__(series)
        self.now = now

    def get_snapshot(self, ticker):
        day = self.now.date().isoformat()
        price = self._series.get(ticker, {}).get(day)
        if price is None:
            return None
        return PriceSnapshot(ticker=ticker, price=price,
                             time=self.now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"))


def at(day, hhmm="15:45"):
    hour, minute = map(int, hhmm.split(":"))
    return datetime.fromisoformat(day).replace(hour=hour, minute=minute, tzinfo=NEW_YORK)


@pytest.fixture(autouse=True)
def registered_fakes(monkeypatch):
    from hedge_fund.signals import ALPHA_MODEL_REGISTRY
    monkeypatch.setitem(ALPHA_MODEL_REGISTRY, "a", FakeAnalyst)


@pytest.fixture
def world(monkeypatch):
    """One clock for everything: the venue, the data's prints, the engine's
    'completed through', and the NearCloseClock."""
    state = {}
    venue = FakeVenue(at("2024-06-03"), last={"AAPL": 200.0, "SPY": 100.0})
    data = SnapshotData(SERIES, at("2024-06-03"))

    def set_now(moment):
        state["now"] = moment
        venue.now = moment
        data.now = moment

        class Clock:
            @staticmethod
            def now(tz):
                return moment.astimezone(tz)
        monkeypatch.setattr(sessions, "datetime", Clock)

    set_now(at("2024-06-03"))

    class World:
        pass
    world = World()
    world.venue, world.data, world.set_now = venue, data, set_now
    world.now = lambda: state["now"]
    return world


def live_spec(**risk):
    return FundSpec(schema_version=2, name="live-fund",
                    strategies=[{"name": "solo", "models": [{"name": "a"}], "blend": {"mode": "long_only"}}],
                    risk={"max_position_pct": 1, "max_gross_exposure": 0.98, "max_drawdown_pct": 0.2, **risk},
                    capital=100_000, costs={"spread_bps": 0, "commission_per_share": 0})


def build_fund(spec):
    return Fund(spec, models={"solo": [FakeAnalyst("a", {"AAPL": 1})]})


class FakeTime:
    """sleep() moves monotonic() forward, so a fill timeout passes instantly."""

    def __init__(self):
        self.t = 0.0

    def sleep(self, seconds):
        self.t += seconds

    def monotonic(self):
        return self.t


def run(directory, world, venue=None):
    time = FakeTime()
    return live_tick(directory, world.data, venue or world.venue, build_fund=build_fund, now=world.now,
                     sleep=time.sleep, monotonic=time.monotonic)


@pytest.fixture
def fund(tmp_path):
    return deploy("alpha", live_spec(), ["AAPL"], root=tmp_path, live=LiveConfig())


# ---------------------------------------------------------------------------
# deploy
# ---------------------------------------------------------------------------

def test_a_live_fund_records_its_venue_and_a_paper_fund_writes_no_live_key(tmp_path, fund):
    deployed = load_deployed(fund)
    assert deployed.broker == "live" and deployed.live.account == "paper"
    assert yaml.safe_load((fund / "fund.yaml").read_text())["live"]["venue"] == "alpaca"
    assert json.loads((fund / "broker.json").read_text()) == {"cash": 100_000, "shares": {}}
    paper = deploy("beta", live_spec(), ["AAPL"], root=tmp_path / "paper")
    assert "live" not in yaml.safe_load((paper / "fund.yaml").read_text())


@pytest.mark.parametrize("change, problem", [
    ({"risk": {"max_position_pct": 1, "max_gross_exposure": 1.0, "max_drawdown_pct": 0.2}}, "max_gross_exposure"),
    ({"risk": {"max_position_pct": 1, "max_gross_exposure": 0.9}}, "max_drawdown_pct is required"),
    ({"strategies": [{"name": "solo", "models": [{"name": "a"}], "blend": {"mode": "long_short"}}]}, "can short"),
])
def test_a_mandate_unfit_for_a_real_account_is_refused(tmp_path, change, problem):
    spec = FundSpec(**{**live_spec().model_dump(), **change})
    with pytest.raises(ValueError, match=problem):
        deploy("alpha", spec, ["AAPL"], root=tmp_path, live=LiveConfig())
    assert not (tmp_path / "alpha").exists()


def test_execute_after_must_be_inside_the_session():
    with pytest.raises(ValueError):
        LiveConfig(execute_after="09:31")
    with pytest.raises(ValueError):
        LiveConfig(execute_after="16:10")
    assert LiveConfig(execute_after="15:50").execute_after_minutes == 15 * 60 + 50


# ---------------------------------------------------------------------------
# live_tick
# ---------------------------------------------------------------------------

def test_decide_today_execute_tomorrow_at_the_venues_fills(fund, world):
    monday = run(fund, world)
    assert monday.session == "2024-06-03" and monday.decision is not None and monday.executed is None
    assert world.venue.submitted == []
    with pytest.raises(NothingDue, match="already traded 2024-06-03"):
        run(fund, world)

    world.set_now(at("2024-06-04"))
    world.venue.last["AAPL"] = 200.5          # the venue fills a little above the engine's mark
    tuesday = run(fund, world)
    assert [(o.ticker, o.side, o.quantity) for o in world.venue.submitted] == [("AAPL", "buy", 490)]
    assert tuesday.executed.fills[0].price == 200.5
    assert tuesday.positions == {"AAPL": 490}
    assert tuesday.cash == pytest.approx(100_000 - 490 * 200.5)
    assert tuesday.executed.slippage == pytest.approx(490 * 0.5)
    book = json.loads((fund / "broker.json").read_text())
    assert book["shares"] == {"AAPL": 490}
    assert [line["event"] for line in read_audit(fund)] == ["intent", "settled"]
    assert unsettled_intents(fund) == []
    assert [e["kind"] for e in Ledger(fund).events()] == ["tick", "tick"]


@pytest.mark.parametrize("moment, is_open, message", [
    (at("2024-06-03", "15:00"), True, "trades after 15:40"),
    (at("2024-06-03", "15:57"), True, "too close to the close"),
    (at("2024-06-03", "15:45"), False, "market is closed"),
])
def test_nothing_trades_outside_the_window(fund, world, moment, is_open, message):
    world.set_now(moment)
    world.venue.open = is_open
    with pytest.raises(NothingDue, match=message):
        run(fund, world)
    assert Ledger(fund).sessions() == [] and Ledger(fund).halted() is None


def test_a_half_day_moves_the_window_before_its_early_close(fund, world):
    world.venue.close_at = (13, 0)
    world.set_now(at("2024-06-03", "12:30"))
    with pytest.raises(NothingDue, match="trades after 12:40"):
        run(fund, world)
    world.set_now(at("2024-06-03", "12:41"))
    assert run(fund, world).session == "2024-06-03"


def test_real_money_needs_the_second_key(fund, world, monkeypatch):
    world.venue.is_real_money = True
    monkeypatch.delenv(REAL_MONEY_ENV, raising=False)
    with pytest.raises(RealMoneyLocked):
        run(fund, world)
    assert Ledger(fund).sessions() == []
    monkeypatch.setenv(REAL_MONEY_ENV, "yes")
    assert run(fund, world).session == "2024-06-03"


def test_a_price_far_from_the_mark_halts_before_anything_is_sent(fund, world):
    run(fund, world)
    world.set_now(at("2024-06-04"))
    world.venue.last["AAPL"] = 230.0          # 15% away: stale feed or a gap
    with pytest.raises(GuardViolation, match="from the engine's mark"):
        run(fund, world)
    assert world.venue.submitted == []
    assert "GuardViolation" in Ledger(fund).halted()
    with pytest.raises(FundHalted):
        run(fund, world)


def test_order_size_limit(tmp_path, world):
    directory = deploy("capped", live_spec(), ["AAPL"], root=tmp_path,
                       live=LiveConfig(max_order_notional=50_000))
    run(directory, world)
    world.set_now(at("2024-06-04"))
    with pytest.raises(GuardViolation, match="max_order_notional"):
        run(directory, world)
    assert world.venue.submitted == []


def test_a_partial_fill_books_what_filled_and_halts(fund, world):
    run(fund, world)
    world.set_now(at("2024-06-04"))
    world.venue.behaviour = "partial"
    with pytest.raises(PartialFill, match="245 of 490"):
        run(fund, world)
    assert world.venue.canceled == ["v1"]
    assert json.loads((fund / "broker.json").read_text())["shares"] == {"AAPL": 245}
    assert Ledger(fund).halted().startswith("live tick 2024-06-04 failed: PartialFill")


def test_an_order_already_at_the_venue_is_watched_not_sent_twice(fund, world):
    venue = world.venue
    broker = LiveBroker(fund, "broker.json", venue, LiveConfig(), fund="alpha", session="2024-06-03",
                        sleep=lambda s: None)
    order = Order(ticker="AAPL", side="buy", quantity=10, price=200.0)
    venue.submit_market_order("AAPL", "buy", 10, client_order_id("alpha", "2024-06-03", order))
    fill = broker.place_order(order)
    assert fill.quantity == 10 and len(venue.submitted) == 1
    assert broker.positions()["AAPL"].shares == 10


def test_an_unsettled_order_from_a_dead_run_blocks_the_next_one(fund, world):
    with (fund / "orders.jsonl").open("a") as fh:
        fh.write(json.dumps({"event": "intent", "client_order_id": "aihf-x", "ticker": "AAPL"}) + "\n")
    with pytest.raises(UnsettledOrders, match="aihf-x"):
        run(fund, world)
    assert Ledger(fund).halted() is not None


def test_shares_sold_by_hand_are_caught_before_trading(fund, world):
    run(fund, world)
    world.set_now(at("2024-06-04"))
    run(fund, world)
    world.venue.held["AAPL"] = 100            # someone sold 390 shares in the broker's app
    world.set_now(at("2024-06-05"))
    with pytest.raises(BookMismatch, match="AAPL: fund \\+490, account \\+100"):
        run(fund, world)


def test_the_account_may_hold_more_than_the_fund(fund, world):
    world.venue.held = {"AAPL": 1_000, "MSFT": 5}   # the owner's own shares
    run(fund, world)
    world.set_now(at("2024-06-04"))
    assert run(fund, world).positions == {"AAPL": 490}


# ---------------------------------------------------------------------------
# preview and liquidate
# ---------------------------------------------------------------------------

def test_preview_shows_the_orders_and_changes_nothing(fund, world):
    run(fund, world)
    world.set_now(at("2024-06-04", "11:00"))   # any time of day
    before = (fund / "broker.json").read_text()
    record = preview(fund, world.data, build_fund=build_fund, now=world.now)
    assert [(o.side, o.quantity) for o in record.executed.orders] == [("buy", 490)]
    assert (fund / "broker.json").read_text() == before
    assert Ledger(fund).sessions() == ["2024-06-03"] and world.venue.submitted == []


def test_liquidate_flattens_the_book_and_retires_the_fund(fund, world):
    run(fund, world)
    world.set_now(at("2024-06-04"))
    run(fund, world)
    world.set_now(at("2024-06-05", "10:30"))
    fills = liquidate(fund, "manual test", world.venue, sleep=lambda s: None)
    assert [(f.side, f.quantity) for f in fills] == [("sell", 490)]
    assert json.loads((fund / "broker.json").read_text())["shares"] == {}
    assert world.venue.positions() == {}
    ledger = Ledger(fund)
    assert is_retired(ledger) and ledger.halted() == "liquidated: manual test"
    with pytest.raises(FundHalted):
        run(fund, world)


def test_liquidate_settles_an_order_a_dead_run_left_in_flight(fund, world):
    broker = LiveBroker(fund, "broker.json", world.venue, LiveConfig(), fund="alpha", session="2024-06-03")
    order = Order(ticker="AAPL", side="buy", quantity=10, price=200.0)
    coid = client_order_id("alpha", "2024-06-03", order)
    broker._log("intent", client_order_id=coid, ticker="AAPL", side="buy", quantity=10, reference=200.0)
    world.venue.submit_market_order("AAPL", "buy", 10, coid)   # it reached the venue; the run died
    fills = liquidate(fund, "recover", world.venue, sleep=lambda s: None)
    assert [(f.side, f.quantity) for f in fills] == [("sell", 10)]
    assert unsettled_intents(fund) == [] and world.venue.positions() == {}
