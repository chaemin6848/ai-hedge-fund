"""`aihf live …` — deploy and run a fund against a real brokerage account.

    aihf live create alpha --mandate m.yaml --universe AAPL,MSFT [--account paper|live]
    aihf live preview alpha          what today's session would send; sends nothing
    aihf live tick alpha [--yes]     run today's session now (inside the window)
    aihf live run alpha [--yes]      stay up; trade once per day inside the window
    aihf live status alpha | list
    aihf live halt alpha --reason "..." | resume alpha
    aihf live liquidate alpha --reason "..." [--yes]   flatten and retire

Funds live in ~/.hedge-fund/live/<name>/. A fund deployed with
`--account live` trades real money and additionally needs AIHF_REAL_MONEY=yes
in the environment of whatever runs it.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from rich.console import Console

from hedge_fund.data import CachedDataClient, FDClient
from hedge_fund.fund import load_spec, normalize_universe
from hedge_fund.live.broker import LiveBroker, read_audit, unsettled_intents
from hedge_fund.live.config import check_live_mandate, LiveConfig
from hedge_fund.live.tick import (
    is_retired, liquidate, live_tick, load_live, make_venue, preview, REAL_MONEY_ENV, RealMoneyLocked, serve,
    summary,
)
from hedge_fund.live.venue import VenueError
from hedge_fund.paper import deploy, Ledger, list_deployed, validate_fund_name
from hedge_fund.paper.deployed import BROKER_FILE
from hedge_fund.paths import LIVE_DIR


def add_live_parser(commands) -> None:
    live = commands.add_parser("live", help="trade a fund through a real brokerage account (Alpaca)")
    actions = live.add_subparsers(dest="action", required=True)

    create = actions.add_parser("create", help="deploy a mandate as a live fund")
    create.add_argument("name", help="fund name; becomes ~/.hedge-fund/live/<name>/")
    create.add_argument("--mandate", required=True)
    create.add_argument("--universe", required=True, help="tickers, comma or space separated")
    create.add_argument("--account", choices=["paper", "live"], default="paper",
                        help="the broker's paper account (default) or the real-money account")
    create.add_argument("--execute-after", default="15:40", help="New York time the daily session trades after")
    create.add_argument("--max-order", type=float, help="refuse any single order worth more than this ($)")
    create.add_argument("--max-session", type=float, help="refuse orders once a session traded this much ($)")
    create.add_argument("--max-price-deviation", type=float, default=0.03,
                        help="refuse an order whose venue price is this far from the engine's mark (0.03 = 3%%)")
    create.add_argument("--allow-short", action="store_true", help="let the fund sell past zero (margin account)")

    for verb, text in [("preview", "what today's session would do; sends nothing"),
                       ("tick", "run today's session now: real orders"),
                       ("run", "stay up and trade once per trading day inside the window"),
                       ("status", "book, pending decision, account check, recent orders")]:
        parser = actions.add_parser(verb, help=text)
        parser.add_argument("name")
        if verb in ("tick", "run"):
            parser.add_argument("--yes", action="store_true", help="do not ask for confirmation (cron)")
    actions.add_parser("list", help="every live fund")
    halt = actions.add_parser("halt", help="set the kill switch")
    halt.add_argument("name")
    halt.add_argument("--reason", required=True)
    resume = actions.add_parser("resume", help="clear the kill switch")
    resume.add_argument("name")
    flatten = actions.add_parser("liquidate", help="sell everything the fund holds at market and retire it")
    flatten.add_argument("name")
    flatten.add_argument("--reason", required=True)
    flatten.add_argument("--yes", action="store_true")


def run_live(args, parser: argparse.ArgumentParser, console: Console) -> None:
    try:
        _dispatch(args, parser, console)
    except (RealMoneyLocked, VenueError) as exc:
        console.print(f"[red]{exc}[/]")
        sys.exit(1)


def _dispatch(args, parser, console: Console) -> None:
    if args.action == "create":
        _create(args, parser, console)
        return
    if args.action == "list":
        for directory in list_deployed(LIVE_DIR):
            print(_status_line(directory))
        return

    directory = _fund_dir(args.name, parser)
    deployed = load_live(directory)
    ledger = Ledger(directory)

    if args.action == "preview":
        with FDClient() as raw, console.status(f"[cyan]{deployed.name}: previewing today's session…"):
            record = preview(directory, CachedDataClient(raw, live=True))
        print(record.model_dump_json(indent=2))
        orders = record.executed.orders if record.executed is not None else []
        console.print(f"[bold]{deployed.name}[/] preview at the latest prints — nothing was sent")
        for order in orders:
            console.print(f"  would {order.side} {order.quantity} {order.ticker} @ ~{order.price:,.2f} "
                          f"(${order.quantity * order.price:,.2f})")
        if not orders:
            console.print("  no orders")
        console.print(summary(deployed.name, "preview", record))
        return

    if args.action in ("tick", "run"):
        _confirm(deployed, args.yes, console, "send real orders" if deployed.live.account == "live"
                 else "send orders to the broker's paper account")
        with FDClient() as raw:
            data = CachedDataClient(raw, live=True)
            if args.action == "tick":
                with console.status(f"[cyan]{deployed.name}: running today's session…"):
                    record = live_tick(directory, data)
                print(record.model_dump_json(indent=2))
                console.print(summary(deployed.name, deployed.live.account, record))
            else:
                console.print(f"[bold]{deployed.name}[/] waiting for the window after "
                              f"{deployed.live.execute_after} ET each trading day · Ctrl-C to stop")
                try:
                    serve(directory, data,
                          on_record=lambda r: console.print(summary(deployed.name, deployed.live.account, r)),
                          on_message=lambda text: console.print(f"[dim]{text}[/]"))
                except KeyboardInterrupt:
                    console.print(f"[dim]{deployed.name} stopped[/]")
        return

    if args.action == "status":
        print(_status_line(directory))
        latest = ledger.latest()
        if latest is not None and latest.decision is not None:
            print("  pending decision, to execute at the next session:")
            for ticker, weight in sorted(latest.decision.final_weights.items()):
                print(f"    {ticker}: {weight:+.2%}")
        book = LiveBroker(directory, BROKER_FILE, None, deployed.live, fund=deployed.name, session="status")
        print(f"  book: cash ${book.cash():,.2f}")
        for ticker, position in sorted(book.positions().items()):
            print(f"    {ticker}: {position.shares:+d}")
        for intent in unsettled_intents(directory):
            print(f"  UNSETTLED ORDER: {intent['client_order_id']} {intent.get('side')} "
                  f"{intent.get('quantity')} {intent.get('ticker')}")
        try:
            held = make_venue(deployed).positions()
            short = [f"{t} fund {p.shares:+d} account {held.get(t, 0):+d}"
                     for t, p in book.positions().items()
                     if held.get(t, 0) * p.shares <= 0 or abs(held.get(t, 0)) < abs(p.shares)]
            print("  account check: " + ("OK" if not short else "MISMATCH — " + "; ".join(short)))
        except VenueError as exc:
            print(f"  account check skipped: {exc}")
        recent = [line for line in read_audit(directory) if line["event"] != "intent"][-5:]
        if recent:
            print("  recent orders:")
            for line in recent:
                print(f"    {line.get('at')} {line['event']} {line.get('status', line.get('outcome', ''))} "
                      f"filled {line.get('filled', 0)} @ {line.get('average_price')}")
        return

    if args.action == "halt":
        ledger.halt(args.reason)
        console.print(f"[red]{args.name} halted:[/] {args.reason}")
    elif args.action == "resume":
        if is_retired(ledger):
            parser.error(f"{args.name} was liquidated and is retired; deploy a new fund to trade again")
        ledger.resume()
        console.print(f"[green]{args.name} resumed[/]")
    elif args.action == "liquidate":
        _confirm(deployed, args.yes, console, "SELL EVERYTHING this fund holds at market")
        fills = liquidate(directory, args.reason)
        for fill in fills:
            console.print(f"  {fill.side} {fill.quantity} {fill.ticker} @ {fill.price:,.2f}")
        console.print(f"[red]{args.name} liquidated and retired[/]")


def _create(args, parser, console: Console) -> None:
    try:
        validate_fund_name(args.name)
        spec = load_spec(args.mandate)
        universe = normalize_universe(args.universe.replace(",", " ").split())
        config = LiveConfig(account=args.account, execute_after=args.execute_after,
                            max_order_notional=args.max_order, max_session_notional=args.max_session,
                            max_price_deviation_pct=args.max_price_deviation, allow_short=args.allow_short)
        check_live_mandate(spec, config)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        from hedge_fund.live.alpaca import AlpacaVenue
        account = AlpacaVenue(config.account, data_feed=config.data_feed).account()
        if account.cash < spec.capital:
            parser.error(f"the {config.account} account holds ${account.cash:,.2f} cash, less than the "
                         f"mandate's capital ${spec.capital:,.2f}; lower `capital:` in the mandate")
        console.print(f"[dim]alpaca {config.account} account: cash ${account.cash:,.2f}[/]")
    except VenueError as exc:
        console.print(f"[yellow]could not check the account yet: {exc}[/]")
    try:
        directory = deploy(args.name, spec, universe, root=LIVE_DIR, live=config)
    except (ValueError, FileExistsError) as exc:
        parser.error(str(exc))
    console.print(f"[bold]{args.name}[/] deployed at {directory}  ·  {spec.name}  ·  {', '.join(universe)}  ·  "
                  f"${spec.capital:,.0f}  ·  alpaca {config.account} account  ·  trades after "
                  f"{config.execute_after} ET")
    if config.account == "live":
        console.print(f"[bold red]REAL MONEY.[/] Ticks also need {REAL_MONEY_ENV}=yes in their environment.")
    console.print(f"[dim]next: `aihf live preview {args.name}`, then `aihf live tick {args.name}` "
                  "after the execution time[/]")


def _confirm(deployed, yes: bool, console: Console, what: str) -> None:
    if yes:
        return
    if not sys.stdin.isatty():
        console.print("[red]not a terminal: pass --yes to run unattended[/]")
        sys.exit(1)
    console.print(f"[bold]{deployed.name}[/] will {what} ({deployed.live.venue} {deployed.live.account} account).")
    answer = input(f"type the fund name ({deployed.name}) to continue: ").strip()
    if answer != deployed.name:
        console.print("[dim]cancelled[/]")
        sys.exit(1)


def _fund_dir(name: str, parser) -> Path:
    try:
        validate_fund_name(name)
    except ValueError as exc:
        parser.error(str(exc))
    directory = LIVE_DIR / name
    if not directory.is_dir():
        parser.error(f"no live fund named {name!r} under {LIVE_DIR} (see `aihf live list`)")
    return directory


def _status_line(directory: Path) -> str:
    try:
        deployed = load_live(directory)
    except ValueError as exc:
        return f"{directory.name:<18} unavailable: {exc}"
    ledger = Ledger(directory)
    latest = ledger.latest()
    halted = ledger.halted()
    if latest is None:
        state = f"not started  ·  ${deployed.spec.capital:,.0f}"
    else:
        ret = latest.nav / deployed.spec.capital - 1
        state = f"{len(ledger.sessions())} sessions  ·  last {latest.session}  ·  NAV ${latest.nav:,.2f} ({ret:+.2%})"
    flag = f"  ·  HALTED: {halted}" if halted else ""
    money = "REAL MONEY" if deployed.live.account == "live" else "broker paper"
    return (f"{deployed.name:<18} {deployed.spec.name}  ·  {money}  ·  {' '.join(deployed.universe)}  ·  "
            f"{deployed.spec.cadence_label}  ·  {state}{flag}")
