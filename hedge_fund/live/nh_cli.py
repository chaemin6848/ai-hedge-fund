"""`aihf nh …` — read an NH투자증권 account and let the fund's analysts review it.

    aihf nh accounts                         every account the app key can see
    aihf nh balance [--account N] [--market kr|us|jp|all]
    aihf nh review  [--account N] [--mandate m.yaml]

Read-only: nothing here can place an order (see hedge_fund.live.nh).

`review` points a mandate's analysts at the US stocks you actually hold at
NH, as of the latest completed close, and sets what the fund would hold
(its target weights, after its risk limits) beside what you hold. It is a
second opinion, not an instruction: nothing is traded, and Korean listings
are skipped because the fund's data provider covers US equities only.
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict
from pathlib import Path

from rich.console import Console
from rich.table import Table

from hedge_fund.data.sessions import completed_through
from hedge_fund.live.nh import Balance, NHError, NHPlugReader

DEFAULT_REVIEW_MANDATE = Path(__file__).resolve().parents[1] / "fund" / "live-example.yaml"


def add_nh_parser(commands) -> None:
    nh = commands.add_parser("nh", help="read an NH투자증권 account (PLUG Open API, read-only)")
    actions = nh.add_subparsers(dest="action", required=True)
    actions.add_parser("accounts", help="every account the app key can see")
    balance = actions.add_parser("balance", help="cash and holdings")
    balance.add_argument("--account", help="account number (default: NHPLUG_DEFAULT_ACCOUNT, or the only one)")
    balance.add_argument("--market", choices=["kr", "us", "jp", "all"], default="all")
    review = actions.add_parser("review", help="the fund's analysts on your NH US holdings; trades nothing")
    review.add_argument("--account")
    review.add_argument("--mandate", default=str(DEFAULT_REVIEW_MANDATE),
                        help="whose analysts and risk limits to use (default: the live example mandate)")


def run_nh(args, parser, console: Console, *, reader: NHPlugReader | None = None, data_client=None,
           build_fund=None) -> None:
    try:
        reader = reader or NHPlugReader()
        if args.action == "accounts":
            _accounts(reader, console)
        elif args.action == "balance":
            _balance(reader, args, console)
        else:
            _review(reader, args, parser, console, data_client, build_fund)
    except NHError as exc:
        console.print(f"[red]{exc}[/]")
        sys.exit(1)


def _accounts(reader: NHPlugReader, console: Console) -> None:
    accounts = reader.accounts()
    print(json.dumps([asdict(a) for a in accounts], ensure_ascii=False, indent=2))
    table = Table(title=f"NH accounts (calling the {reader.environment} server)")
    for column in ("account", "type", "usable here"):
        table.add_column(column)
    for account in accounts:
        usable = "yes" if account.environment == reader.environment else f"no ({account.environment})"
        table.add_row(account.number, f"{account.type} {account.description}", usable)
    console.print(table)


def _balance(reader: NHPlugReader, args, console: Console) -> None:
    account = reader.default_account(args.account)
    balances: list[Balance] = []
    if args.market in ("kr", "all"):
        balances.append(reader.domestic(account))
    for market in ("us", "jp"):
        if args.market == market:
            balances.append(reader.overseas(account, market))
        elif args.market == "all":
            try:
                balances.append(reader.overseas(account, market))
            except NHError as exc:   # one market refused must not hide the others
                console.print(f"[yellow]{market.upper()}: {exc}[/]")
    print(json.dumps({"account": account, "balances": [asdict(b) for b in balances]}, ensure_ascii=False, indent=2))
    for balance in balances:
        console.print(_balance_table(account, balance))
    us = next((b for b in balances if b.market == "us"), None)
    if us is not None and us.holdings:
        tickers = ",".join(h.ticker for h in us.holdings)
        console.print(f"[dim]as a fund universe: --universe {tickers}   ·   AI review: aihf nh review[/]")


def _balance_table(account: str, balance: Balance) -> Table:
    unit = {"KRW": "₩", "USD": "$", "JPY": "¥"}.get(balance.currency, balance.currency + " ")
    whole = balance.currency in ("KRW", "JPY")
    money = (lambda x: f"{unit}{x:,.0f}") if whole else (lambda x: f"{unit}{x:,.2f}")
    table = Table(title=f"{account} · {'국내' if balance.market == 'kr' else balance.market.upper()} · "
                        f"cash {money(balance.cash)} · holdings {money(balance.total_value)}")
    for column in ("ticker", "name", "qty", "price", "value", "weight", "P/L"):
        table.add_column(column, justify="left" if column in ("ticker", "name") else "right")
    weights = balance.weights()
    for h in sorted(balance.holdings, key=lambda h: -h.value):
        table.add_row(h.ticker, h.name, f"{h.quantity:,.0f}", money(h.price), money(h.value),
                      f"{weights.get(h.ticker, 0):.1%}", f"{h.profit_pct:+.2f}%")
    return table


def _review(reader: NHPlugReader, args, parser, console: Console, data_client, build_fund) -> None:
    from hedge_fund.fund import Fund, load_spec
    from hedge_fund.pipeline.stages import assess_fund

    try:
        spec = load_spec(args.mandate)
    except ValueError as exc:
        parser.error(str(exc))
    account = reader.default_account(args.account)
    balance = reader.overseas(account, "us")
    if not balance.holdings:
        console.print(f"[dim]{account} holds no US stocks; nothing to review[/]")
        return
    held = balance.weights()
    universe = sorted(held)
    as_of = completed_through()
    fund = (build_fund or (lambda s: Fund(s)))(spec)
    if data_client is None:
        from hedge_fund.data import CachedDataClient, FDClient
        with FDClient() as raw, console.status(
                f"[cyan]{spec.name}: {len(universe)} analysts' views on your holdings as of {as_of}…"):
            decision = assess_fund(fund, as_of, CachedDataClient(raw), universe)
    else:
        decision = assess_fund(fund, as_of, data_client, universe)

    rows = []
    for ticker in universe:
        signals = {s.model_name: s.value for record in decision.strategies for s in record.signals
                   if s.ticker == ticker}
        rows.append({"ticker": ticker, "held_weight": held[ticker],
                     "target_weight": decision.final_weights.get(ticker, 0.0), "signals": signals,
                     "skipped": next((s.reason for s in decision.skipped if s.ticker == ticker), None)})
    print(json.dumps({"account": account, "mandate": spec.name, "as_of": as_of, "holdings": rows},
                     ensure_ascii=False, indent=2))

    table = Table(title=f"{spec.name} on your NH US holdings · as of {as_of} · nothing is traded")
    for column in ("ticker", "you hold", "fund would hold", "views", "read"):
        table.add_column(column, justify="right" if "hold" in column else "left")
    for row in rows:
        views = ", ".join(f"{m} {v:+.2f}" for m, v in sorted(row["signals"].items())) or row["skipped"] or "-"
        table.add_row(row["ticker"], f"{row['held_weight']:.1%}", f"{row['target_weight']:.1%}", views,
                      _read(row["held_weight"], row["target_weight"]))
    console.print(table)
    console.print("[dim]A second opinion from the mandate's analysts and risk limits, not advice. "
                  "Korean listings are not covered by the fund's data.[/]")


def _read(held: float, target: float) -> str:
    gap = target - held
    if target == 0 and held > 0:
        return "analysts would not hold it"
    if abs(gap) < 0.02:
        return "about right"
    return "fund would hold more" if gap > 0 else "fund would hold less"
