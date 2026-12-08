"""LiveConfig — how a deployed fund reaches a real account, and the hard
pre-trade limits every order must pass before it is sent.

These limits sit *below* the mandate's risk limits. The mandate says what
the book may look like; these say what a single order, or a single session,
may do to a real account — the last line against a bad price feed, a
runaway LLM view, or a fat finger in a mandate.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from hedge_fund.fund import FundSpec


class LiveConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    venue: Literal["alpaca"] = "alpaca"
    account: Literal["paper", "live"] = Field(
        default="paper",
        description="the venue's paper account (fake money, real order flow) or the real-money account",
    )
    data_feed: str = Field(default="iex", description="the venue's market-data feed for the price collar")
    execute_after: str = Field(
        default="15:40",
        description="New York time after which a session may trade; a daily fund trades near the close",
    )
    stop_before_close_minutes: int = Field(
        default=5, ge=1, le=120, description="no order is sent this close to the venue's close",
    )
    max_order_notional: float | None = Field(
        default=None, gt=0, description="refuse any single order worth more than this, in dollars",
    )
    max_session_notional: float | None = Field(
        default=None, gt=0, description="refuse orders once a session has traded this much, in dollars",
    )
    max_price_deviation_pct: float = Field(
        default=0.03, gt=0, lt=1,
        description="refuse an order when the venue's last trade is this far from the engine's mark",
    )
    fill_timeout_seconds: float = Field(
        default=120, gt=0, le=3600, description="cancel a market order not filled within this long",
    )
    allow_short: bool = Field(default=False, description="let the fund sell past zero")

    @field_validator("execute_after")
    @classmethod
    def _hhmm(cls, value: str) -> str:
        hour, _, minute = value.partition(":")
        if not (hour.isdigit() and minute.isdigit() and len(minute) == 2
                and 9 <= int(hour) <= 15 and 0 <= int(minute) < 60):
            raise ValueError("execute_after must be HH:MM New York time within the regular session")
        if (int(hour), int(minute)) < (9, 35):
            raise ValueError("execute_after must leave the opening auction alone (09:35 or later)")
        return value

    @property
    def execute_after_minutes(self) -> int:
        hour, minute = self.execute_after.split(":")
        return int(hour) * 60 + int(minute)


# The live gross ceiling: a fully invested long book fills a little above its
# marks, and a cash account rejects a buy it cannot pay for. A few percent of
# cash absorbs the gap between the engine's mark and the venue's fill.
MAX_LIVE_GROSS = 0.98


def check_live_mandate(spec: FundSpec, config: LiveConfig) -> None:
    """Refuse a mandate that is not fit to trade a real account. Raises
    ValueError naming every problem at once."""
    problems: list[str] = []
    if spec.is_intraday:
        problems.append("minute funds are paper-only; deploy a daily, weekly or monthly mandate")
    if spec.risk.max_drawdown_pct is None:
        problems.append("risk.max_drawdown_pct is required for a live fund (the automatic stop-out)")
    if spec.risk.max_gross_exposure > MAX_LIVE_GROSS:
        problems.append(f"risk.max_gross_exposure must be at most {MAX_LIVE_GROSS} for a live fund "
                        "so fills above the mark never need margin")
    if not config.allow_short:
        shorting = sorted(s.name for s in spec.strategies if s.blend.mode != "long_only")
        if shorting:
            problems.append(f"strategies {', '.join(shorting)} can short; use long_only blends "
                            "or deploy with --allow-short on a margin account")
    if problems:
        raise ValueError(f"{spec.name} cannot go live: " + "; ".join(problems))
