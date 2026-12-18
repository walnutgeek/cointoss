"""History backfill (#26): fill every date with no stored bar, from CoinGecko and from Yahoo.

The daily sweep writes one CoinGecko bar per coin per day, and only within the bar window, so a
day the machine was down or swept late has no bar, and nothing before the first sweep has one.
`backfill` fills those dates for every coin that has ever been a member of any universe
(folded through Supersession), from two sources:

- CoinGecko `market_chart` over the last `days` days (90 to 365, the free tier's reach). Each
  date gets the bar the sweep would have written: the 00:00 UTC price, with volume and market
  cap. A day whose payload has no point at exactly 00:00 -- today, before CoinGecko publishes
  it -- is left alone rather than given a later price.
- Yahoo, for a coin paired with Yahoo: `get_prices(period="max")`, back to the pair's
  listing, for dates strictly before today UTC, so no Provisional Bar is written.

A coin is paired by trying its `YAHOO_PAIRS` entry, if it has one, then `{SYMBOL}-USD` (ADR-0009
amendment of 2026-10-30), then the tickers Yahoo search lists for the symbol with a numeric
suffix, such as `UNI7083-USD`; the first whose prices agree is the pair. A ticker is
accepted when Yahoo's close for session D and CoinGecko's bar stamped D+1, which closes D,
differ by less than `PAIR_TOLERANCE` in median over the last `PAIR_SESSIONS` sessions both hold.
An accepted pair is recorded through the Instrument Registry as an Observation from Yahoo
carrying the coin's CoinGecko id and a Yahoo provider id, which adds the Yahoo External
Reference and opens a Ticker History record at source `yahoo` without touching the display
symbol or the Price Sources. A refused ticker is logged; a coin none of whose tickers agree
stores nothing, and is tried again on the next backfill. A ticker whose Yahoo reference another
Instrument already holds is refused too: recording it would be read as evidence the two are one
coin, and supersede one of them.

Stocks are not filled here but by `cointoss.stock_bars` (#40), as the stock sweep fills them,
for the latest US session closed: a new stock's whole history, the rest from their latest stored
bar, and a whole history again after a split or dividend. Running it here too fills the bars of
a stock sweep that did not run, or ran before the bars were written.

A caller may name the Instruments instead, as `ensure_history` does for one: then only those
are filled, member or not, each folded to its Survivor, the coins here and the stocks through
`cointoss.stock_bars`.

For coins, only dates with no stored bar from the source are written, so no stored bar is
overwritten and no Restatement is filed. Membership is not backfilled: `record_membership` refuses a date
earlier than the latest Evaluation Run.

Network fetches run outside the sweep lock and each write inside it, through the `lock` the
caller passes: the store is read again for what is missing once the lock is held, so a sweep
that wrote today's bar meanwhile keeps it, and a sweep waiting for the lock is held up for one
coin's write rather than the whole backfill. CoinGecko is paced by its client's `rpm`, Yahoo by
`YAHOO_INTERVAL` between requests, searches included.
"""

from __future__ import annotations

import asyncio
import logging
import statistics
import time
from collections.abc import Callable, Collection, Mapping
from contextlib import AbstractAsyncContextManager, nullcontext
from datetime import date, datetime
from typing import ClassVar, ParamSpec, TypeVar

from pydantic import BaseModel, ConfigDict
from tornado.httpclient import HTTPClientError

from cointoss import FrameData
from cointoss.instrument import (
    ExternalReference,
    FigiResolution,
    Instrument,
    InstrumentId,
    InstrumentType,
    Observation,
    Outcome,
    Source,
)
from cointoss.prices import (
    Bar,
    CorporateAction,
    MalformedValue,
    PriceError,
    as_utc,
    bars_from_market_chart,
    bars_from_yahoo,
)
from cointoss.sources.coingecko import MARKET_CHART_MAX_DAYS, CoinGeckoClient, MarketChart
from cointoss.sources.yahoofinance import NoSuchTicker, get_prices, search_pairs
from cointoss.stock_bars import StockBarsReport, log_yahoo_caveats, stock_bars
from cointoss.stocks import session_date
from cointoss.store import Store

__all__ = [
    "COINGECKO_RPM",
    "DEFAULT_DAYS",
    "MIN_DAYS",
    "PAIR_SESSIONS",
    "PAIR_TOLERANCE",
    "YAHOO_INTERVAL",
    "YAHOO_PAIRS",
    "BackfillReport",
    "backfill",
    "median_disagreement",
]

log = logging.getLogger(__name__)

DEFAULT_DAYS = MARKET_CHART_MAX_DAYS
"""The CoinGecko window asked for by default: all the free tier serves."""

MIN_DAYS = 90
"""The shortest CoinGecko window: below it the API spaces points hourly, off 00:00 UTC."""

PAIR_SESSIONS = 30
"""How many of the latest sessions both sources hold a Yahoo pair is checked over."""

PAIR_TOLERANCE = 0.03
"""The median relative difference under which a Yahoo pair is the coin CoinGecko names.

3% rather than 2% admits SHIB-USD, which differs by 2.7%; the coins that collide with an
unrelated Yahoo asset differ by far more.
"""

COINGECKO_RPM = 10.0
"""Requests per minute to CoinGecko's free tier, which throttles a second immediate call."""

YAHOO_INTERVAL = 2.0
"""Seconds between Yahoo requests. yfinance has no limiter of its own."""

YAHOO_PAIRS: dict[str, str] = {
    "blockstack": "STX4847-USD",
    "bittensor": "TAO22974-USD",
    "layerzero": "ZRO26997-USD",
    "ondo-us-dollar-yield": "USDY29256-USD",
    "polygon-ecosystem-token": "POL28321-USD",
    "quack-ai": "Q38236-USD",
    "united-stables": "U39120-USD",
    "usd1-wlfi": "USD136148-USD",
    "venice-token": "VVV35509-USD",
}
"""CoinGecko id -> Yahoo ticker, for coins Yahoo lists that neither the guess nor search finds.

Tried before the guess, and accepted only when its prices agree, as any other ticker.
"""

_DAY_MS = 86_400_000

WriteLock = Callable[[], AbstractAsyncContextManager[None]]

_P = ParamSpec("_P")
_T = TypeVar("_T")


class BackfillReport(BaseModel):
    """What one backfill did, for a caller to log or report.

    `paired` are the Instruments whose Yahoo pair was accepted this run; `rejected` maps an
    Instrument whose pair was tried and refused, or has no Yahoo history, to why. `failed` maps
    an Instrument to each source whose fetch failed and why, which leaves its dates for the
    next run. `skipped` maps a coin that cannot be backfilled, with no CoinGecko id, to why.
    `invalid_bars` counts each coin's Yahoo sessions skipped as invalid, such as a negative
    close. `targets` counts the coins; `stocks` is what the stock path did.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    at: datetime
    days: int
    targets: int
    coingecko_bars: int
    yahoo_bars: int
    paired: list[InstrumentId]
    rejected: dict[InstrumentId, str]
    failed: dict[InstrumentId, dict[Source, str]]
    skipped: dict[InstrumentId, str]
    invalid_bars: dict[InstrumentId, int] = {}
    stocks: StockBarsReport


def median_disagreement(
    yahoo: Mapping[date, float],
    coingecko: Mapping[date, float],
    sessions: int = PAIR_SESSIONS,
) -> float | None:
    """Median relative difference of two close series over the last `sessions` both hold.

    Both are keyed by the session closed, so a CoinGecko close is keyed by its stamped date
    less its Session Offset. Relative to CoinGecko's close. None when fewer sessions overlap.

    >>> d = [date(2026, 10, n) for n in range(1, 5)]
    >>> median_disagreement({d[0]: 99.0, d[1]: 110.0, d[2]: 200.0}, {d[0]: 100.0, d[1]: 100.0, d[2]: 100.0}, 3)
    0.1
    >>> median_disagreement({d[0]: 1.0}, {d[0]: 1.0, d[1]: 1.0}, 2) is None
    True
    """
    both = sorted(set(yahoo) & set(coingecko))[-sessions:]
    if len(both) < sessions:
        return None
    return statistics.median(abs(yahoo[d] - coingecko[d]) / coingecko[d] for d in both)


async def backfill(
    store: Store,
    at: datetime,
    *,
    days: int = DEFAULT_DAYS,
    coingecko: CoinGeckoClient | None = None,
    lock: WriteLock | None = None,
    instruments: Collection[InstrumentId] | None = None,
) -> BackfillReport:
    """Fill every missing CoinGecko and Yahoo date for every coin ever a member, then stock bars.

    `at` is the moment of the run: its UTC date is today, the first date no Yahoo bar is written
    for a coin, and it stamps the bars' `fetched_at`. `lock` is entered around each write.
    `instruments`, if given, are filled instead of every member. Raises `ValueError` for a
    `days` outside `MIN_DAYS` to `MARKET_CHART_MAX_DAYS`, before anything is fetched. See the
    module docstring for what is written and how a coin is paired.
    """
    if not MIN_DAYS <= days <= MARKET_CHART_MAX_DAYS:
        raise ValueError(f"days={days} is outside {MIN_DAYS}..{MARKET_CHART_MAX_DAYS}")
    moment = as_utc(at)
    run = _Run(
        store,
        moment,
        coingecko or CoinGeckoClient(rpm=COINGECKO_RPM),
        lock or nullcontext,
    )
    targets = _targets(store, instruments)
    for instrument in targets:
        await run.instrument(instrument, days)
    stocks = await stock_bars(
        store, moment, session_date(moment), lock=run.lock, instruments=instruments
    )
    log.info(
        "backfill %s: %d targets, %d CoinGecko bars, %d Yahoo bars, paired %s, rejected %d",
        moment.date(),
        len(targets),
        run.coingecko_bars,
        run.yahoo_bars,
        sorted(run.paired) or "none",
        len(run.rejected),
    )
    return BackfillReport(
        at=moment,
        days=days,
        targets=len(targets),
        coingecko_bars=run.coingecko_bars,
        yahoo_bars=run.yahoo_bars,
        paired=run.paired,
        rejected=run.rejected,
        failed=run.failed,
        skipped=run.skipped,
        invalid_bars=run.invalid_bars,
        stocks=stocks,
    )


def _targets(store: Store, named: Collection[InstrumentId] | None = None) -> list[Instrument]:
    """Every coin survivor that has ever been a member of any universe, in mint order.

    `named`, if given, replaces the members, each folded to its Survivor.
    """
    if named is None:
        ever = {i.instrument_id for i in store.membership_intervals(date.min, date.max)}
        loaded = [store.load_instrument(i) for i in ever]
    else:
        registry = store.load_registry()
        loaded = list({registry.survivor(i).id: registry.survivor(i) for i in named}.values())
    coins = (i for i in loaded if i is not None and i.type is InstrumentType.CRYPTO)
    return sorted(coins, key=lambda i: i.mint_seq)


def _reason(exc: Exception) -> str:
    return str(exc) or type(exc).__name__


def _midnight_days(chart: MarketChart) -> set[date]:
    """The UTC days with a price point at exactly 00:00, which is then the day's bar."""
    return {p.dt.date() for p in chart.prices if p.timestamp % _DAY_MS == 0}


class _Run:
    """One backfill's clients, clock and running totals."""

    store: Store
    moment: datetime
    today: date
    coingecko: CoinGeckoClient
    lock: WriteLock
    coingecko_bars: int
    yahoo_bars: int
    paired: list[InstrumentId]
    rejected: dict[InstrumentId, str]
    failed: dict[InstrumentId, dict[Source, str]]
    skipped: dict[InstrumentId, str]
    invalid_bars: dict[InstrumentId, int]
    _last_yahoo: float

    def __init__(
        self, store: Store, moment: datetime, coingecko: CoinGeckoClient, lock: WriteLock
    ) -> None:
        self.store = store
        self.moment = moment
        self.today = moment.date()
        self.coingecko = coingecko
        self.lock = lock
        self.coingecko_bars = 0
        self.yahoo_bars = 0
        self.paired = []
        self.rejected = {}
        self.failed = {}
        self.skipped = {}
        self.invalid_bars = {}
        self._last_yahoo = float("-inf")

    def _fail(self, instrument_id: InstrumentId, source: Source, why: str) -> None:
        self.failed.setdefault(instrument_id, {})[source] = why

    async def instrument(self, instrument: Instrument, days: int) -> None:
        coin_id = instrument.provider_id(Source.COINGECKO)
        if coin_id is None:
            log.warning("backfill: %s has no CoinGecko id; skipped", instrument.id)
            self.skipped[instrument.id] = "no CoinGecko id"
            return
        await self._coingecko(instrument.id, coin_id, days)
        known = instrument.provider_id(Source.YAHOO)
        if known is None:
            frame = await self._find_pair(instrument, coin_id)
        else:
            frame = await self._yahoo(known)
            if isinstance(frame, Exception):
                why = _reason(frame)
                log.warning("backfill: Yahoo %s for %s failed: %s", known, instrument.id, why)
                self._fail(instrument.id, Source.YAHOO, f"Yahoo {known}: {why}")
                return
        if frame is not None:
            await self._write_yahoo(instrument.id, frame)

    async def _find_pair(self, instrument: Instrument, coin_id: str) -> FrameData | None:
        """The frame of the first ticker recorded as the coin's Yahoo pair, or None.

        Search is asked only once the hand-kept ticker and the guess are refused. A coin left
        unpaired is rejected with why each ticker was refused.
        """
        refused: dict[str, str] = {}
        first = (YAHOO_PAIRS.get(coin_id), f"{instrument.symbol}-USD")
        for ticker in dict.fromkeys(t for t in first if t is not None):
            frame = await self._try_pair(instrument, coin_id, ticker, refused)
            if frame is not None:
                return frame
        found = await self._paced(search_pairs, instrument.symbol)
        if isinstance(found, Exception):
            searched = f"Yahoo search failed: {_reason(found)}"
        else:
            others = [t for t in dict.fromkeys(found) if t not in refused]
            for ticker in others:
                frame = await self._try_pair(instrument, coin_id, ticker, refused)
                if frame is not None:
                    return frame
            searched = (
                "no Yahoo search candidate agreed"
                if others
                else "Yahoo search found no other ticker"
            )
        tickers = "; ".join(f"{t}: {why}" for t, why in refused.items())
        self.rejected[instrument.id] = f"{tickers}; {searched}"
        return None

    async def _try_pair(
        self, instrument: Instrument, coin_id: str, ticker: str, refused: dict[str, str]
    ) -> FrameData | None:
        """`ticker`'s frame once recorded as the coin's pair; else None, with why in `refused`."""
        frame = await self._yahoo(ticker)
        if isinstance(frame, Exception):
            why = _reason(frame)
            if not isinstance(frame, NoSuchTicker):
                why = f"no Yahoo history: {why}"
        else:
            why = await self._pair(instrument, coin_id, ticker, frame)
            if why is None:
                return frame
        log.warning("backfill: Yahoo %s rejected for %s: %s", ticker, instrument.id, why)
        refused[ticker] = why
        return None

    async def _coingecko(self, instrument_id: InstrumentId, coin_id: str, days: int) -> None:
        try:
            chart = await self.coingecko.fetch_market_chart(coin_id, days=days)
        except (HTTPClientError, OSError) as exc:
            log.warning("backfill: %s market_chart failed: %s", coin_id, exc)
            self._fail(instrument_id, Source.COINGECKO, f"CoinGecko market_chart {coin_id}: {exc}")
            return
        midnights = _midnight_days(chart)
        try:
            charted = bars_from_market_chart(instrument_id, chart, self.moment)
        except PriceError as exc:
            log.warning("backfill: %s market_chart unreadable: %s", coin_id, exc)
            self._fail(instrument_id, Source.COINGECKO, f"CoinGecko market_chart {coin_id}: {exc}")
            return
        bars = [b for b in charted if b.bar_date in midnights]
        if not bars:
            return
        async with self.lock():
            held = self._stamped(instrument_id, Source.COINGECKO, bars)
            missing = [b for b in bars if b.bar_date not in held]
            self.store.upsert_bars(missing)
        self.coingecko_bars += len(missing)

    async def _yahoo(self, ticker: str) -> FrameData | Exception:
        """Yahoo's whole daily history for `ticker`, or why there is none."""
        return await self._paced(get_prices, ticker, period="max")

    async def _paced(
        self, call: Callable[_P, _T], *args: _P.args, **kwargs: _P.kwargs
    ) -> _T | Exception:
        """`call` in a thread, `YAHOO_INTERVAL` after the last Yahoo request, or what it raised."""
        wait = self._last_yahoo + YAHOO_INTERVAL - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            # yfinance blocks, and raises an assortment of types for a ticker it does not know.
            return await asyncio.to_thread(call, *args, **kwargs)
        except Exception as exc:
            return exc
        finally:
            self._last_yahoo = time.monotonic()

    def _settled(
        self, instrument_id: InstrumentId, frame: FrameData
    ) -> tuple[list[Bar], list[CorporateAction]]:
        """The frame's bars and actions for sessions before today, which have closed.

        Sessions skipped as invalid are counted; with no valid session it raises `PriceError`.
        """
        read = bars_from_yahoo(instrument_id, frame, self.moment)
        log_yahoo_caveats("backfill", instrument_id, read)
        if read.invalid:
            self.invalid_bars[instrument_id] = len(read.invalid)
            if not read.bars:
                raise MalformedValue(f"no valid session in {len(read.invalid)}")
        return (
            [b for b in read.bars if b.bar_date < self.today],
            [a for a in read.actions if a.action_date < self.today],
        )

    async def _pair(
        self, instrument: Instrument, coin_id: str, ticker: str, frame: FrameData
    ) -> str | None:
        """Record `ticker` as the coin's Yahoo pair if its prices agree; why not, or None."""
        try:
            bars, _ = self._settled(instrument.id, frame)
        except PriceError as exc:
            return f"unreadable frame: {exc}"
        yahoo = {b.bar_date: b.close for b in bars}
        coingecko = {
            Source.COINGECKO.session_of(b.bar_date): b.close
            for b in self.store.bars_for(instrument.id, date.min, date.max, source=Source.COINGECKO)
        }
        disagreement = median_disagreement(yahoo, coingecko)
        if disagreement is None:
            return f"fewer than {PAIR_SESSIONS} sessions overlap CoinGecko"
        if disagreement >= PAIR_TOLERANCE:
            return f"median difference {disagreement:.1%} from CoinGecko"
        async with self.lock():
            review = self._record_pair(instrument.id, coin_id, ticker)
        if review is not None:
            return review
        log.info(
            "backfill: %s paired with Yahoo %s (median %.2f%%)",
            instrument.id,
            ticker,
            disagreement * 100,
        )
        self.paired.append(instrument.id)
        return None

    def _record_pair(self, instrument_id: InstrumentId, coin_id: str, ticker: str) -> str | None:
        """Add the Yahoo reference and Ticker History; why not, or None once it is stored.

        Read from the store again under the lock, so a pair another run recorded meanwhile is
        found rather than recorded twice.
        """
        registry = self.store.load_registry()
        target = registry.survivor(instrument_id)
        pair = ExternalReference.provider_id(Source.YAHOO, ticker)
        held_by = {
            registry.survivor(i.id).id for i in registry.instruments() if pair in i.references
        }
        if held_by == {target.id}:
            return None
        if held_by:
            return f"already the Yahoo pair of {sorted(held_by)}"
        result = registry.observe(
            Observation(
                type=target.type,
                symbol=ticker,
                scope=str(target.scope),
                observed_at=self.today,
                source=Source.YAHOO,
                references=(ExternalReference.provider_id(Source.COINGECKO, coin_id), pair),
                figi_resolution=FigiResolution.NOT_ATTEMPTED,
            )
        )
        if result.outcome is not Outcome.MATCHED or result.instrument is not target:
            return result.review or f"{result.outcome} rather than matched to {target.id}"
        self.store.save_instrument(target)
        return None

    async def _write_yahoo(self, instrument_id: InstrumentId, frame: FrameData) -> None:
        try:
            bars, actions = self._settled(instrument_id, frame)
        except PriceError as exc:
            log.warning("backfill: Yahoo frame for %s unreadable: %s", instrument_id, exc)
            self._fail(instrument_id, Source.YAHOO, f"Yahoo frame: {exc}")
            return
        if not bars:
            return
        async with self.lock():
            held = self._stamped(instrument_id, Source.YAHOO, bars)
            missing = [b for b in bars if b.bar_date not in held]
            stored = {
                (a.source, a.action_date, a.kind)
                for a in self.store.corporate_actions_for(instrument_id, date.min, date.max)
            }
            new_actions = [a for a in actions if (a.source, a.action_date, a.kind) not in stored]
            self.store.upsert_bars(missing, new_actions)
        self.yahoo_bars += len(missing)

    def _stamped(self, instrument_id: InstrumentId, source: Source, bars: list[Bar]) -> set[date]:
        """The dates `source` already holds a bar for, as stamped, over the span of `bars`."""
        first = min(b.bar_date for b in bars)
        last = max(b.bar_date for b in bars)
        return {b.bar_date for b in self.store.bars_for(instrument_id, first, last, source=source)}
