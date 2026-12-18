"""Stock bars (#40): Yahoo daily history for every stock a universe holds or recently held.

ADR-0009 amendment of 2026-11-28. Stock bars are Yahoo's, and a Yahoo re-fetch is a new vintage
of the same history, so unlike CoinGecko's they are overwritten. For one US session:

- A stock with no stored Yahoo bar gets its whole history, `period="max"`.
- Any other gets a trailing window of `WINDOW_DAYS` calendar days, reaching back further to
  its latest stored bar when that is older, and the sessions in it not yet stored are written.
  The sessions Yahoo returns are the calendar; none is kept here. Reaching back to the latest
  bar means a machine down longer than the window leaves no gap, whichever of the stock sweep
  and `cointoss backfill` runs first.
- When the window shows a split or a dividend not yet stored, the stock's whole history is
  fetched again and overwritten, with its Corporate Actions: Yahoo has rescaled every earlier
  OHLC for a split, or every earlier `adj_close` for a dividend, so appending the window alone
  would put a false return into stored history. `Store.upsert_bars` files a Restatement for
  any change the actions do not explain. Should that fetch fail, the window is not written
  either, and the next run sees the action again.

The stocks covered are the current members, on the session, of every universe, the standing
Inclusions of every universe, such as a stock traded into `portfolio-held` (#41), and each former
member with a stored Yahoo bar in the last `FORMER_MEMBER_DAYS` days, so one that leaves a
universe but still trades keeps its bars, and a delisted one, which Yahoo answers with no
history, drops out 30 days after its last bar. A stock is fetched by the symbol its Ticker
History at `yahoo` names on the session, else its latest there; one with none is skipped.

No bar or action dated after the session is written, so a run before the close never stores
the session still trading. Tickers are fetched `BATCH_SIZE` at a time through one
`yf.download`, `YAHOO_INTERVAL` between batches. Every fetch happens outside the `lock` and
each batch's writes inside it, reading the store again once it is held.

A caller may name the stocks instead, as `ensure_history` does for one Instrument: then only
those are covered, member or not, each folded to its Survivor.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import ClassVar

from pydantic import BaseModel, ConfigDict

from cointoss import FrameData
from cointoss.instrument import (
    Instrument,
    InstrumentId,
    InstrumentRegistry,
    InstrumentType,
    Source,
)
from cointoss.prices import (
    Bar,
    CorporateAction,
    PriceError,
    YahooHistory,
    as_utc,
    bars_from_yahoo,
)
from cointoss.sources.yahoofinance import NoSuchTicker, get_prices_batch
from cointoss.store import Store

__all__ = [
    "BATCH_SIZE",
    "FORMER_MEMBER_DAYS",
    "WINDOW_DAYS",
    "YAHOO_INTERVAL",
    "StockBarsReport",
    "log_yahoo_caveats",
    "stock_bars",
]

log = logging.getLogger(__name__)

WINDOW_DAYS = 10
"""Calendar days of trailing window a daily run fetches: two trading weeks, a holiday or two."""

FORMER_MEMBER_DAYS = 30
"""How recent a former member's latest bar must be for it to stay fetched."""

BATCH_SIZE = 50
"""Tickers per `yf.download`."""

YAHOO_INTERVAL = 2.0
"""Seconds between Yahoo batches, as `cointoss.backfill` paces its requests."""

WriteLock = Callable[[], AbstractAsyncContextManager[None]]


class StockBarsReport(BaseModel):
    """What one run of stock bars did, for a caller to log or report.

    `targets` counts the stocks covered. `full` are those whose whole history was written, new
    or after a split or dividend; `bars` counts bars written, overwritten ones included, and
    `actions` the Corporate Actions newly stored. `failed` maps a stock Yahoo gave no history,
    an unreadable one or one with no valid session this run to why; `skipped` maps one with no
    Yahoo ticker to why. `invalid_bars` counts each stock's sessions skipped as invalid, such as
    a negative close; a negative `adj_close` alone is read as absent, not counted.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    session: date
    targets: int = 0
    full: list[InstrumentId] = []
    bars: int = 0
    actions: int = 0
    restatements: int = 0
    failed: dict[InstrumentId, str] = {}
    skipped: dict[InstrumentId, str] = {}
    invalid_bars: dict[InstrumentId, int] = {}


@dataclass(frozen=True)
class _Target:
    instrument_id: InstrumentId
    ticker: str
    last_bar: date | None


async def stock_bars(
    store: Store,
    at: datetime,
    session: date,
    *,
    lock: WriteLock | None = None,
    instruments: Collection[InstrumentId] | None = None,
) -> StockBarsReport:
    """Fetch and write the bars of every stock covered, through `session`. See the module.

    `at` is the moment of the run and stamps the bars' `fetched_at`. `instruments`, if given,
    are the stocks covered instead of the universes' members and Inclusions; any not a stock
    is ignored.
    """
    run = _Run(store, as_utc(at), session, lock or nullcontext)
    targets, skipped = _targets(store, session, instruments)
    window_start = session - timedelta(days=WINDOW_DAYS)
    starts = {
        t.instrument_id: min(window_start, t.last_bar) for t in targets if t.last_bar is not None
    }
    await run.full([t for t in targets if t.last_bar is None])
    rescaled: list[_Target] = []
    # Ordered by start and asked from each batch's earliest, so differing starts after a
    # downtime still batch; a window reaching back further than needed writes nothing extra.
    held = sorted(
        (t for t in targets if t.instrument_id in starts), key=lambda t: starts[t.instrument_id]
    )
    for batch in _batches(held):
        frames = await run.fetch(batch, start=starts[batch[0].instrument_id])
        rescaled += await run.window(batch, frames)
    await run.full(rescaled)

    report = StockBarsReport(
        session=session,
        targets=len(targets),
        full=run.written_full,
        bars=run.bars,
        actions=run.actions,
        restatements=run.restatements,
        failed=run.failed,
        skipped=skipped,
        invalid_bars=run.invalid_bars,
    )
    log.info(
        "stock bars %s: %d targets, %d full, %d bars, %d actions, %d restatements, "
        "failed %d, skipped %d",
        session,
        report.targets,
        len(report.full),
        report.bars,
        report.actions,
        report.restatements,
        len(report.failed),
        len(report.skipped),
    )
    return report


def log_yahoo_caveats(who: str, instrument_id: InstrumentId, read: YahooHistory) -> None:
    """Log what `bars_from_yahoo` read with a caveat: nulled `adj_close`, skipped sessions."""
    if read.nulled_adj_close:
        log.info(
            "%s: %s: negative adj_close read as absent on %d sessions, %s to %s",
            who,
            instrument_id,
            len(read.nulled_adj_close),
            min(read.nulled_adj_close),
            max(read.nulled_adj_close),
        )
    for day, why in sorted(read.invalid.items()):
        log.warning("%s: %s: %s skipped: %s", who, instrument_id, day, why)


def _targets(
    store: Store, session: date, named: Collection[InstrumentId] | None = None
) -> tuple[list[_Target], dict[InstrumentId, str]]:
    """The stocks covered on `session`, in mint order, and those skipped with why.

    Each standing Inclusion of every Definition is covered as well as the members, so a stock
    traded into `portfolio-held` is priced by the next run, before any sweep has recorded it
    as a member. `named` replaces both.
    """
    latest = store.latest_bar_dates(Source.YAHOO)
    registry = store.load_registry()
    if named is not None:
        covered = {registry.survivor(i).id for i in named}
    else:
        covered = _covered(store, session, latest, registry)
    stocks = sorted(
        (i for i in map(registry.get, covered) if i.type is InstrumentType.STOCK),
        key=lambda i: i.mint_seq,
    )
    targets: list[_Target] = []
    skipped: dict[InstrumentId, str] = {}
    for instrument in stocks:
        ticker = _ticker(instrument, session)
        if ticker is None:
            skipped[instrument.id] = "no Yahoo ticker"
            continue
        targets.append(_Target(instrument.id, ticker, latest.get(instrument.id)))
    return targets, skipped


def _covered(
    store: Store, session: date, latest: dict[InstrumentId, date], registry: InstrumentRegistry
) -> set[InstrumentId]:
    """The universes' current members, recent former members and standing Inclusions."""
    recent = session - timedelta(days=FORMER_MEMBER_DAYS)
    covered: set[InstrumentId] = set()
    for interval in store.membership_intervals(date.min, date.max):
        current = interval.valid_to is None or interval.valid_to > session
        last = latest.get(interval.instrument_id)
        if current or (last is not None and last >= recent):
            covered.add(interval.instrument_id)
    for name in store.universe_names():
        parameters = store.require_universe(name).parameters
        covered.update(
            registry.survivor(i).id for i in parameters.inclusions - parameters.exclusions
        )
    return covered


def _ticker(instrument: Instrument, session: date) -> str | None:
    """The Yahoo symbol on `session`, else the latest Yahoo has used."""
    records = instrument.ticker_history_from(Source.YAHOO)
    current = [r for r in records if r.covers(session)]
    chosen = current[-1] if current else (records[-1] if records else None)
    return None if chosen is None else chosen.symbol


def _batches(targets: Sequence[_Target]) -> Iterator[list[_Target]]:
    for at in range(0, len(targets), BATCH_SIZE):
        yield list(targets[at : at + BATCH_SIZE])


def _action_key(action: CorporateAction) -> tuple[Source, date, str]:
    return (action.source, action.action_date, action.kind)


class _Run:
    """One run's clock, lock, pacing and running totals."""

    store: Store
    moment: datetime
    session: date
    lock: WriteLock
    written_full: list[InstrumentId]
    bars: int
    actions: int
    restatements: int
    failed: dict[InstrumentId, str]
    invalid_bars: dict[InstrumentId, int]
    _last_yahoo: float

    def __init__(self, store: Store, moment: datetime, session: date, lock: WriteLock) -> None:
        self.store = store
        self.moment = moment
        self.session = session
        self.lock = lock
        self.written_full = []
        self.bars = 0
        self.actions = 0
        self.restatements = 0
        self.failed = {}
        self.invalid_bars = {}
        self._last_yahoo = float("-inf")

    async def fetch(
        self, batch: list[_Target], *, start: date | None = None
    ) -> dict[InstrumentId, FrameData]:
        """Each target's frame, whole or from `start`; a target with none goes to `failed`."""
        wait = self._last_yahoo + YAHOO_INTERVAL - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        tickers = list(dict.fromkeys(t.ticker for t in batch))
        try:
            if start is None:
                answered = await asyncio.to_thread(get_prices_batch, tickers, period="max")
            else:
                answered = await asyncio.to_thread(get_prices_batch, tickers, start=start)
        except Exception as exc:
            # yfinance raises an assortment of types; one bad batch must not stop the rest.
            log.warning("stock bars: Yahoo batch of %d failed: %s", len(tickers), exc)
            answered = {t: exc for t in tickers}
        finally:
            self._last_yahoo = time.monotonic()
        frames: dict[InstrumentId, FrameData] = {}
        for target in batch:
            frame = answered.get(target.ticker, NoSuchTicker(target.ticker))
            if isinstance(frame, FrameData):
                frames[target.instrument_id] = frame
            else:
                why = str(frame) or type(frame).__name__
                self.failed[target.instrument_id] = f"Yahoo {target.ticker}: {why}"
        return frames

    def _settled(
        self, instrument_id: InstrumentId, frame: FrameData
    ) -> tuple[list[Bar], list[CorporateAction]] | None:
        """The frame's bars and actions through the session; None, logged, if unreadable.

        Sessions skipped as invalid are counted, and a frame with no valid session is a failure.
        """
        try:
            read = bars_from_yahoo(instrument_id, frame, self.moment)
        except PriceError as exc:
            log.warning("stock bars: Yahoo frame for %s unreadable: %s", instrument_id, exc)
            self.failed[instrument_id] = f"Yahoo frame: {exc}"
            return None
        log_yahoo_caveats("stock bars", instrument_id, read)
        if read.invalid:
            self.invalid_bars[instrument_id] = len(read.invalid)
        if read.invalid and not read.bars:
            self.failed[instrument_id] = f"Yahoo frame: no valid session in {len(read.invalid)}"
            return None
        return (
            [b for b in read.bars if b.bar_date <= self.session],
            [a for a in read.actions if a.action_date <= self.session],
        )

    def _stored_actions(self, instrument_id: InstrumentId) -> set[tuple[Source, date, str]]:
        held = self.store.corporate_actions_for(instrument_id, date.min, date.max)
        return {_action_key(a) for a in held}

    async def full(self, targets: list[_Target]) -> None:
        """Fetch and write each target's whole history, overwriting what is stored."""
        for batch in _batches(targets):
            frames = await self.fetch(batch)
            settled = {i: s for i, f in frames.items() if (s := self._settled(i, f)) is not None}
            async with self.lock():
                for instrument_id, (bars, actions) in settled.items():
                    if not bars:
                        continue
                    stored = self._stored_actions(instrument_id)
                    restated = self.store.upsert_bars(bars, actions)
                    self.bars += len(bars)
                    self.actions += sum(1 for a in actions if _action_key(a) not in stored)
                    self.restatements += len(restated)
                    self.written_full.append(instrument_id)

    async def window(
        self, batch: list[_Target], frames: dict[InstrumentId, FrameData]
    ) -> list[_Target]:
        """Write each window's sessions not yet stored; the targets a new action rescaled."""
        rescaled: list[_Target] = []
        missing: list[Bar] = []
        async with self.lock():
            for target in batch:
                frame = frames.get(target.instrument_id)
                settled = None if frame is None else self._settled(target.instrument_id, frame)
                if settled is None:
                    continue
                bars, actions = settled
                stored = self._stored_actions(target.instrument_id)
                if any(_action_key(a) not in stored for a in actions):
                    rescaled.append(target)
                    continue
                if not bars:
                    continue
                first = min(b.bar_date for b in bars)
                held = {
                    b.bar_date
                    for b in self.store.bars_for(
                        target.instrument_id, first, self.session, source=Source.YAHOO
                    )
                }
                missing += [b for b in bars if b.bar_date not in held]
            # Only sessions not stored are written, so nothing is compared and none restated.
            if missing:
                self.store.upsert_bars(missing)
        self.bars += len(missing)
        for target in rescaled:
            log.info("stock bars: %s has a new corporate action; refetching", target.instrument_id)
        return rescaled
