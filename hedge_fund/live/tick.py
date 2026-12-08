"""Live tick — advance a live fund by today's session, against a real account.

    aihf live preview <name>     what today's session would do; sends nothing
    aihf live tick <name>        run today's session: real orders
    aihf live run <name>         stay up; tick once per trading day in the window
    aihf live liquidate <name>   emergency flatten and retire the fund

The sequence is the engine's own `advance` — reconcile, execute the pending
decision, mark, assess — with three things swapped in:

- the clock is the NearCloseClock: today's session happens at the near-close
  prints, after LiveConfig.execute_after, while the market is still open;
- the broker is the LiveBroker: the fund's own book, filled by the venue;
- before anything, the real account is checked to still hold the fund's book.

Gates, in the order they are checked: real money needs AIHF_REAL_MONEY=yes
in the environment; a halted fund does not trade; the venue's clock must say
open, past the execution time and not within stop_before_close_minutes of
the close; the fund must not have traded today. Any failure after the gates
halts the fund, exactly like a paper tick, and a human decides what next.

A session that was missed (the machine was off at 15:40) cannot be made up:
yesterday's close is gone. The gap is logged as an event and the fund
carries its pending decision into today, where `execute_decision` refreshes
the views at the day before (the same rule a paper fund applies across a
weekend).
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from hedge_fund.brokers.models import Fill, Order
from hedge_fund.brokers.sim import SimBroker
from hedge_fund.data.protocol import DataClient
from hedge_fund.data.sessions import completed_through, NEW_YORK, session_closes
from hedge_fund.fund import Fund, FundSpec
from hedge_fund.live.alpaca import AlpacaVenue
from hedge_fund.live.broker import LiveBroker, unsettled_intents
from hedge_fund.live.clock import NearCloseClock
from hedge_fund.live.notify import notify
from hedge_fund.live.venue import ExecutionVenue
from hedge_fund.paper.deployed import BROKER_FILE, DeployedFund, load_deployed
from hedge_fund.paper.ledger import Ledger
from hedge_fund.paper.tick import NothingDue
from hedge_fund.pipeline.session import advance, FundHalted, is_rebalance_session, SessionRecord
from hedge_fund.scorecard import current_allocation

REAL_MONEY_ENV = "AIHF_REAL_MONEY"
LIQUIDATED = "liquidated"


class RealMoneyLocked(RuntimeError):
    """A real-money fund was asked to trade without the second key."""


def load_live(directory: str | Path) -> DeployedFund:
    deployed = load_deployed(directory)
    if deployed.broker != "live" or deployed.live is None:
        raise ValueError(f"{deployed.name} is a paper fund; use `aihf paper`")
    return deployed


def make_venue(deployed: DeployedFund) -> ExecutionVenue:
    config = deployed.live
    if config.venue == "alpaca":
        return AlpacaVenue(config.account, data_feed=config.data_feed)
    raise ValueError(f"unknown venue {config.venue!r}")


def require_real_money_key(venue: ExecutionVenue) -> None:
    if venue.is_real_money and os.environ.get(REAL_MONEY_ENV) != "yes":
        raise RealMoneyLocked(
            f"{venue.name} trades real money; set {REAL_MONEY_ENV}=yes in the environment of the "
            "process that runs it (the fund's own setting is the first key, this is the second)"
        )


def live_tick(
    directory: str | Path,
    data_client: DataClient,
    venue: ExecutionVenue | None = None,
    *,
    build_fund: Callable[[FundSpec], Fund] | None = None,
    now: Callable[[], datetime] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> SessionRecord:
    """Run today's session of the live fund in *directory* and record it.
    Raises NothingDue when no session can trade now, FundHalted when the
    kill switch is set, RealMoneyLocked without the second key."""
    directory = Path(directory)
    deployed = load_live(directory)
    spec, config = deployed.spec, deployed.live
    venue = venue or make_venue(deployed)
    require_real_money_key(venue)
    ledger = Ledger(directory)
    state = ledger.replay(spec.capital)
    if state.halted is not None:
        raise FundHalted(f"{deployed.name} is halted: {state.halted}")

    market = venue.clock()
    moment = market.now.astimezone(NEW_YORK)
    session = moment.date().isoformat()
    if not market.is_open:
        raise NothingDue(f"{deployed.name}: the market is closed; next open "
                         f"{market.next_open.astimezone(NEW_YORK):%a %Y-%m-%d %H:%M} ET")
    if state.last_session is not None and state.last_session >= session:
        raise NothingDue(f"{deployed.name}: already traded {session}")
    start = window_start(config, market)
    if moment.hour * 60 + moment.minute < start:
        raise NothingDue(f"{deployed.name}: trades after {start // 60:02d}:{start % 60:02d} ET today")
    if market.next_close - market.now < timedelta(minutes=config.stop_before_close_minutes):
        raise NothingDue(f"{deployed.name}: too close to the close to trade {session}; the session is missed")

    if state.last_session is not None:
        missed = _missed_sessions(data_client, spec.benchmark, state.last_session, session)
        if missed:
            ledger.log_event("sessions_missed", sessions=missed)

    clock = NearCloseClock(data_client, start, now=now or (lambda: datetime.now(NEW_YORK)))
    broker = LiveBroker(directory, BROKER_FILE, venue, config, fund=deployed.name, session=session,
                        sleep=sleep, monotonic=monotonic)
    fund = (build_fund or Fund)(spec)
    try:
        broker.verify_account()
        allocation = (current_allocation(spec, state, session, ledger.records)
                      if is_rebalance_session(session, state.last_session, spec.rebalance) else None)
        record = advance(fund, state, session, broker, data_client, deployed.universe, clock, allocation)
        ledger.append(record)
    except Exception as exc:
        reason = f"live tick {session} failed: {type(exc).__name__}: {exc}"
        ledger.log_event("tick_failed", session=session, error=f"{type(exc).__name__}: {exc}")
        ledger.halt(reason)
        _notify(ledger, f":rotating_light: {deployed.name} ({venue.name}) HALTED — {reason}")
        raise
    ledger.log_event("tick", session=session, nav=record.nav, venue=venue.name,
                     executed=record.executed is not None, decided=record.decision is not None)
    _notify(ledger, summary(deployed.name, venue.name, record))
    return record


def window_start(config, market) -> int:
    """Minutes after New York midnight from which today's session may trade:
    the configured time, or earlier on a half day, so that a 13:00 close
    still leaves a window before stop_before_close_minutes."""
    start = config.execute_after_minutes
    close = market.next_close.astimezone(NEW_YORK)
    if close.date() == market.now.astimezone(NEW_YORK).date():
        start = min(start, close.hour * 60 + close.minute - config.stop_before_close_minutes - 15)
    return start


def preview(
    directory: str | Path,
    data_client: DataClient,
    *,
    build_fund: Callable[[FundSpec], Fund] | None = None,
    now: Callable[[], datetime] | None = None,
) -> SessionRecord:
    """Today's session as `live_tick` would run it right now, against a
    simulated copy of the fund's book: the orders it would send and the
    decision it would leave pending. Records nothing, sends nothing, needs
    no venue keys. Prices are the latest prints, whatever the time."""
    directory = Path(directory)
    deployed = load_live(directory)
    spec = deployed.spec
    ledger = Ledger(directory)
    state = ledger.replay(spec.capital)
    if state.halted is not None:
        raise FundHalted(f"{deployed.name} is halted: {state.halted}")
    clock = NearCloseClock(data_client, deployed.live.execute_after_minutes,
                           now=now or (lambda: datetime.now(NEW_YORK)), ignore_cutoff=True)
    session = clock.today()
    if state.last_session is not None and state.last_session >= session:
        raise NothingDue(f"{deployed.name}: already traded {session}")
    book = LiveBroker(directory, BROKER_FILE, _NoVenue(), deployed.live, fund=deployed.name, session=session)
    sim = SimBroker(cash=book.cash(), costs=spec.costs)
    for ticker, position in book.positions().items():
        sim._shares[ticker] = position.shares
    fund = (build_fund or Fund)(spec)
    allocation = (current_allocation(spec, state, session, ledger.records)
                  if is_rebalance_session(session, state.last_session, spec.rebalance) else None)
    return advance(fund, state, session, sim, data_client, deployed.universe, clock, allocation)


def liquidate(
    directory: str | Path,
    reason: str,
    venue: ExecutionVenue | None = None,
    *,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> list[Fill]:
    """Emergency exit: settle any order a dead run left in flight, sell (or
    cover) everything in the fund's book at market, and retire the fund.
    Size and cash limits do not apply — this only reduces positions — but
    the market must be open. A retired fund cannot be resumed: its book no
    longer matches its ledger. Deploy a new fund to start again."""
    directory = Path(directory)
    deployed = load_live(directory)
    venue = venue or make_venue(deployed)
    require_real_money_key(venue)
    ledger = Ledger(directory)
    if not ledger.halted():
        ledger.halt(f"liquidating: {reason}")
    stamp = venue.clock().now.astimezone(NEW_YORK).strftime("%Y-%m-%dT%H:%M:%S")
    broker = LiveBroker(directory, BROKER_FILE, venue, deployed.live, fund=deployed.name,
                        session=f"liquidate-{stamp}", sleep=sleep, monotonic=monotonic, flatten=True)
    for intent in unsettled_intents(directory):
        broker.resolve(intent)
    fills: list[Fill] = []
    failures: list[str] = []
    for ticker, position in sorted(broker.positions().items()):
        price = venue.last_price(ticker) or 0.0
        order = Order(ticker=ticker, side="sell" if position.shares > 0 else "buy",
                      quantity=abs(position.shares), price=price)
        try:
            fills.append(broker.place_order(order))
        except Exception as exc:  # keep flattening the rest; report every failure
            failures.append(f"{ticker}: {type(exc).__name__}: {exc}")
    ledger.log_event(LIQUIDATED, reason=reason, fills=[f.model_dump() for f in fills], failures=failures,
                     cash=broker.cash(), remaining={t: p.shares for t, p in broker.positions().items()})
    if failures:
        ledger.halt(f"liquidation incomplete ({reason}): " + "; ".join(failures))
        _notify(ledger, f":rotating_light: {deployed.name} liquidation INCOMPLETE — " + "; ".join(failures))
        raise RuntimeError(f"{deployed.name}: liquidation incomplete — " + "; ".join(failures))
    ledger.halt(f"{LIQUIDATED}: {reason}")
    _notify(ledger, f"{deployed.name} liquidated ({reason}): {len(fills)} orders, cash ${broker.cash():,.2f}")
    return fills


def is_retired(ledger: Ledger) -> bool:
    halted = ledger.halted() or ""
    return halted.startswith(LIQUIDATED) or halted.startswith("liquidating") or halted.startswith("liquidation")


def serve(
    directory: str | Path,
    data_client: DataClient,
    venue: ExecutionVenue | None = None,
    *,
    on_record: Callable[[SessionRecord], None] = lambda record: None,
    on_message: Callable[[str], None] = lambda text: None,
    poll_seconds: float = 60.0,
    sleep: Callable[[float], None] = time.sleep,
    should_stop: Callable[[], bool] = lambda: False,
) -> None:
    """Stay up and run `live_tick` once per trading day, inside the window.
    Stops on halt (a human must look) or when *should_stop* says so."""
    directory = Path(directory)
    deployed = load_live(directory)
    venue = venue or make_venue(deployed)
    last_message = ""
    while not should_stop():
        try:
            record = live_tick(directory, data_client, venue)
            on_record(record)
        except NothingDue as exc:
            if str(exc) != last_message:
                on_message(str(exc))
                last_message = str(exc)
        except (FundHalted, RealMoneyLocked) as exc:
            on_message(str(exc))
            return
        except Exception as exc:  # live_tick halted the fund already
            on_message(f"{type(exc).__name__}: {exc}")
            return
        sleep(poll_seconds)


def summary(name: str, venue: str, record: SessionRecord) -> str:
    parts = [f"{name} ({venue}) · {record.session} · NAV ${record.nav:,.2f}"]
    if record.executed is not None:
        trades = ", ".join(f"{f.side} {f.quantity} {f.ticker} @ {f.price:,.2f}" for f in record.executed.fills)
        parts.append(f"executed: {trades or 'no orders'}")
    if record.decision is not None and record.decision.is_stopped_out:
        parts.append("STOPPED OUT: sells everything next session")
    elif record.decision is not None:
        targets = ", ".join(f"{t} {w:+.1%}" for t, w in sorted(record.decision.final_weights.items()) if w)
        parts.append(f"next targets: {targets or 'all cash'}")
    return " · ".join(parts)


def _missed_sessions(data: DataClient, benchmark: str, last: str, today: str) -> list[str]:
    start = (datetime.fromisoformat(last[:10]) + timedelta(days=1)).date().isoformat()
    end = min(completed_through(), (datetime.fromisoformat(today) - timedelta(days=1)).date().isoformat())
    if start > end:
        return []
    return sorted(session_closes(data, benchmark, start, end))


def _notify(ledger: Ledger, text: str) -> None:
    problem = notify(text)
    if problem is not None:
        ledger.log_event("notify_failed", error=problem)


class _NoVenue:
    """Preview reads the fund's book and never trades: any venue call is a bug."""

    name = "none"
    is_real_money = False

    def __getattr__(self, attribute):
        raise RuntimeError(f"preview must not touch the venue ({attribute})")
