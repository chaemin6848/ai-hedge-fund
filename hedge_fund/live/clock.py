"""NearCloseClock — a daily fund in the present, trading before the bell.

A paper fund executes "at the next close" by ticking after the close and
filling at the official closing print. A real account cannot fill at a
price that is already history, so a live daily fund runs *before* the close
(after LiveConfig.execute_after, e.g. 15:40 New York) and treats today's
prints at that moment as today's session:

- today is complete once the execution time has passed;
- today's marks are the latest prints, taken once and kept, and every one
  must be from today (a stale print raises — a halted name is not marked
  at yesterday's close and traded);
- any earlier session is marked at its exact daily close, as in paper.

Decide at T, execute at T+1 still holds: a decision assessed at today's
near-close prints is executed at tomorrow's.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Callable

from hedge_fund.data.models import PriceSnapshot
from hedge_fund.data.protocol import DataClient
from hedge_fund.data.sessions import NEW_YORK, previous_day
from hedge_fund.pipeline.clock import exact_marks, Marked, _positive


class NearCloseClock:
    def __init__(
        self, data: DataClient, execute_after_minutes: int,
        *, now: Callable[[], datetime] = lambda: datetime.now(NEW_YORK),
        ignore_cutoff: bool = False,
    ) -> None:
        self._data = data
        self._after = execute_after_minutes
        self._now = now
        self._ignore_cutoff = ignore_cutoff
        self._prints: dict[str, PriceSnapshot] = {}

    def today(self) -> str:
        return self._now().astimezone(NEW_YORK).date().isoformat()

    def is_complete(self, session: str) -> bool:
        today = self.today()
        if session < today:
            return True
        if session > today:
            return False
        if self._ignore_cutoff:
            return True
        moment = self._now().astimezone(NEW_YORK)
        return moment.hour * 60 + moment.minute >= self._after

    def previous(self, session: str) -> str:
        return previous_day(session)

    def session_date(self, session: str) -> str:
        return session

    def marks(self, tickers: list[str], session: str) -> Marked:
        if not self.is_complete(session):
            raise ValueError(f"{session}: not yet time to trade (after {self._after // 60:02d}:{self._after % 60:02d} ET)")
        if session < self.today():
            return Marked(prices=exact_marks(tickers, session, self._data))
        prints = self._observe(sorted(set(tickers)))
        for ticker, snapshot in prints.items():
            _positive(ticker, session, snapshot.price)
            day = datetime.fromisoformat(snapshot.time.replace("Z", "+00:00")).astimezone(NEW_YORK).date().isoformat()
            if day != session and not self._ignore_cutoff:
                raise ValueError(f"{ticker}: last print is from {day}, not {session}; is it halted?")
        return Marked(prices={t: s.price for t, s in prints.items()},
                      times={t: s.time for t, s in prints.items()})

    def _observe(self, tickers: list[str]) -> dict[str, PriceSnapshot]:
        missing = [t for t in tickers if t not in self._prints]
        if missing:
            with ThreadPoolExecutor(max_workers=min(8, len(missing))) as pool:
                for ticker, snapshot in zip(missing, pool.map(self._data.get_snapshot, missing)):
                    if snapshot is None:
                        raise ValueError(f"{ticker}: no quote; cannot value the book or execute")
                    self._prints[ticker] = snapshot
        return {t: self._prints[t] for t in tickers}
