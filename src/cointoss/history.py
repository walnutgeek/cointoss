"""One Instrument's whole history, fetched now (#49), for `ensure_history`.

A notebook naming an Instrument no universe holds wants its bars at once, not after the next
sweep. `ensure_history` runs the daily backfill (`cointoss.backfill`) for that one Instrument:

- a stock gets Yahoo `period="max"` if it has no bar, else the trailing window
  `cointoss.stock_bars` uses, through the latest US session closed;
- a coin gets CoinGecko `market_chart` for the backfill's window, then its Yahoo pair tried and
  accepted on price agreement, giving years of history rather than 365 days.

Only missing dates are written, by the backfill's own rules, so a second call writes nothing.
The backfill fetches before it knows what is missing, rate-limited, so an Instrument with any
resolved bar is not fetched at all unless `refresh` is asked for (#53): its stored bars are
returned as they are, however stale.
The Instrument is not held in `portfolio-held`: holding is what recording a Trade does, so the
bars of an Instrument never traded go stale, which is accepted.
"""

from __future__ import annotations

from datetime import date, datetime

from cointoss.backfill import BackfillReport, WriteLock, backfill
from cointoss.history_model import HistoryOutcome
from cointoss.instrument import InstrumentId, Source
from cointoss.prices import as_utc
from cointoss.store import Store

__all__ = ["HistoryOutcome", "ensure_history"]


async def ensure_history(
    store: Store,
    instrument_id: InstrumentId,
    at: datetime,
    *,
    minted: bool = False,
    refresh: bool = False,
    lock: WriteLock | None = None,
) -> HistoryOutcome:
    """Fill every missing date of one stored Instrument's history, as of `at`. See the module.

    With `refresh` False an Instrument holding any resolved bar is returned as stored, unfetched.
    `lock` is entered around each write, as the backfill enters it.
    """
    survivor = store.load_registry().survivor(instrument_id).id
    # No resolved bar closes a session after today; `date.max` would overflow the offset.
    last = as_utc(at).date()
    bars = store.bars_for(survivor, date.min, last)
    fetched = refresh or not bars
    written, failed = 0, {}
    if fetched:
        report = await backfill(store, at, lock=lock, instruments=[survivor])
        written = report.coingecko_bars + report.yahoo_bars + report.stocks.bars
        failed = _failed(report, survivor)
        bars = store.bars_for(survivor, date.min, last)
    return HistoryOutcome(
        instrument_id=survivor,
        minted=minted,
        fetched=fetched,
        bars_written=written,
        first_date=bars[0].bar_date if bars else None,
        last_date=bars[-1].bar_date if bars else None,
        failed=failed,
    )


def _failed(report: BackfillReport, instrument_id: InstrumentId) -> dict[Source, str]:
    failed: dict[Source, str] = {}
    if why := report.skipped.get(instrument_id):
        failed[Source.COINGECKO] = why
    if why := report.rejected.get(instrument_id):
        failed[Source.YAHOO] = why
    failed.update(report.failed.get(instrument_id, {}))
    for why_by_id in (report.stocks.skipped, report.stocks.failed):
        if why := why_by_id.get(instrument_id):
            failed[Source.YAHOO] = why
    return failed
