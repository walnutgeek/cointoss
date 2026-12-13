"""Search: Instrument Candidates for a query, stored or not (#48).

A read. It pins and mints nothing, and makes no FIGI call, which is slow and rate-limited;
an Instrument Candidate becomes an Instrument only when pinned, by `ensure_history` or at
import. Candidates come from three places, in this order:

- Stored Instruments whose Ticker History held the query as a symbol at any source, then
  those whose name contains it, each folded to its Survivor.
- Yahoo's `lookup`, in Yahoo's order. A ticker the Ticker History holds at `yahoo` today
  carries its Instrument.
- CoinGecko's coin list: coins whose symbol is the query, then whose name is, starts with,
  or contains it. A coin with a stored CoinGecko External Reference carries its Instrument.

An Instrument reached two ways is listed once, where it is first reached. The coin list is
about 17,000 coins in one request, so it is kept in process for `COIN_LIST_TTL` rather than
fetched for every search.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import math
import time
from collections.abc import Iterable, Iterator
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict

from cointoss.instrument import AmbiguousSymbol, Instrument, InstrumentId, Source, normalize_symbol
from cointoss.sources.coingecko import CoinGeckoClient, CoinListItem
from cointoss.sources.yahoofinance import lookup
from cointoss.store import Store

__all__ = [
    "COIN_LIST",
    "COIN_LIST_TTL",
    "DEFAULT_LIMIT",
    "CoinList",
    "InstrumentCandidate",
    "search",
]

DEFAULT_LIMIT = 20
COIN_LIST_TTL = 6 * 3600.0
"""Seconds a fetched CoinGecko coin list is searched before it is fetched again."""

# Yahoo's `quoteType`s with a name cointoss already uses; any other is passed through.
_YAHOO_KIND = {"equity": "stock", "cryptocurrency": "crypto"}


class InstrumentCandidate(BaseModel):
    """A symbol at a source that may name an Instrument, with the one it is when stored.

    `kind` is `stock` or `crypto` for a stored Instrument or a coin, and Yahoo's own quote
    type otherwise (`etf`, `mutualfund`, `index`, `future`, `currency`). `has_bars` and
    `first_bar` describe the stored Instrument's bars, dated by session, so a caller can tell
    whether `ensure_history` is needed; an unstored candidate has none.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    source: Source
    symbol: str
    name: str | None = None
    kind: str
    exchange: str | None = None
    coingecko_id: str | None = None
    instrument_id: InstrumentId | None = None
    has_bars: bool = False
    first_bar: dt.date | None = None


class CoinList:
    """CoinGecko's `/coins/list`, fetched at most once per `ttl` seconds."""

    ttl: float
    _coins: list[CoinListItem] | None
    _fetched: float

    def __init__(self, ttl: float = COIN_LIST_TTL) -> None:
        self.ttl = ttl
        self._coins = None
        self._fetched = 0.0

    async def coins(self, client: CoinGeckoClient) -> list[CoinListItem]:
        if self._coins is None or time.monotonic() - self._fetched > self.ttl:
            self._coins = await client.fetch_coin_list()
            self._fetched = time.monotonic()
        return self._coins


COIN_LIST = CoinList()
"""The process's coin list, shared by every search."""


async def search(
    store: Store,
    query: str,
    *,
    today: dt.date,
    source: Source | None = None,
    limit: int = DEFAULT_LIMIT,
    coingecko: CoinGeckoClient | None = None,
    coin_list: CoinList | None = None,
) -> list[InstrumentCandidate]:
    """The Instrument Candidates `query` names, stored ones first; see the module docstring.

    `source` keeps only candidates at that source: a stored Instrument is listed under it when
    its Ticker History holds a symbol there. `limit` caps the candidates from each of the
    stored Instruments, Yahoo and CoinGecko, so a long Yahoo answer cannot crowd out the coins.
    Yahoo's ticker history is consulted as of `today`. `coin_list` defaults to the process-wide
    `COIN_LIST`, looked up per call so a test can replace it.
    """
    query = query.strip()
    listed: set[InstrumentId] = set()
    candidates = _capped(_stored(store, query, source), listed, limit)
    if source in (None, Source.YAHOO):
        rows = await asyncio.to_thread(_yahoo_rows, query)
        candidates += _capped(_yahoo(store, rows, today), listed, limit)
    if source in (None, Source.COINGECKO):
        coins = await (coin_list or COIN_LIST).coins(coingecko or CoinGeckoClient())
        candidates += _capped(_coingecko(store, query, coins), listed, limit)
    return candidates


def _capped(
    found: Iterable[InstrumentCandidate], listed: set[InstrumentId], limit: int
) -> list[InstrumentCandidate]:
    """Up to `limit` of `found`, skipping an Instrument already `listed`, which it extends.

    `found` is consumed lazily, so a source is only read as far as the cap needs.
    """
    kept: list[InstrumentCandidate] = []
    for candidate in found:
        if len(kept) >= limit:
            break
        if candidate.instrument_id is not None:
            if candidate.instrument_id in listed:
                continue
            listed.add(candidate.instrument_id)
        kept.append(candidate)
    return kept


def _stored(store: Store, query: str, source: Source | None) -> Iterator[InstrumentCandidate]:
    for instrument_id in store.instruments_matching(query):
        instrument = store.load_instrument(instrument_id)
        assert instrument is not None, "instruments_matching answers stored survivors"
        at = source or instrument.identity_source
        symbol = _ticker(instrument, at)
        if symbol is None:
            continue
        yield _with_bars(
            store,
            InstrumentCandidate(
                source=at,
                symbol=symbol,
                name=instrument.name,
                kind=instrument.type.value,
                coingecko_id=instrument.provider_id(Source.COINGECKO),
                instrument_id=instrument.id,
            ),
        )


def _ticker(instrument: Instrument, source: Source) -> str | None:
    """The symbol `source` last reported for `instrument`; its own at its Identity Source."""
    records = instrument.ticker_history_from(source)
    if records:
        return records[-1].symbol
    return instrument.symbol if source is instrument.identity_source else None


def _yahoo_rows(query: str) -> list[dict[str, Any]]:
    frame = lookup(query)
    return [dict(zip(frame.columns, row, strict=True)) for row in frame.data]


def _yahoo(
    store: Store, rows: list[dict[str, Any]], today: dt.date
) -> Iterator[InstrumentCandidate]:
    for row in rows:
        symbol = _text(row.get("ticker"))
        if symbol is None:
            continue
        quote_type = (_text(row.get("quoteType")) or "unknown").lower()
        yield _with_bars(
            store,
            InstrumentCandidate(
                source=Source.YAHOO,
                symbol=symbol,
                name=_text(row.get("shortName")),
                kind=_YAHOO_KIND.get(quote_type, quote_type),
                exchange=_text(row.get("exchange")),
                instrument_id=_held(store, symbol, today),
            ),
        )


def _held(store: Store, symbol: str, today: dt.date) -> InstrumentId | None:
    try:
        return store.resolve_symbol(Source.YAHOO, symbol, today)
    except AmbiguousSymbol:
        return None


def _coingecko(
    store: Store, query: str, coins: list[CoinListItem]
) -> Iterator[InstrumentCandidate]:
    for coin in _coins_matching(query, coins):
        instrument_id = store.instrument_by_provider_id(Source.COINGECKO, coin.id)
        yield _with_bars(
            store,
            InstrumentCandidate(
                source=Source.COINGECKO,
                symbol=coin.symbol,
                name=coin.name,
                kind="crypto",
                coingecko_id=coin.id,
                instrument_id=instrument_id,
            ),
        )


def _coins_matching(query: str, coins: list[CoinListItem]) -> list[CoinListItem]:
    """The coins `query` names, best first: by symbol, then name equal, prefix, contained.

    >>> coins = [
    ...     CoinListItem(id="wrapped-bitcoin", symbol="wbtc", name="Wrapped Bitcoin"),
    ...     CoinListItem(id="bitcoin-cash", symbol="bch", name="Bitcoin Cash"),
    ...     CoinListItem(id="bitcoin", symbol="btc", name="Bitcoin"),
    ...     CoinListItem(id="ethereum", symbol="eth", name="Ethereum"),
    ... ]
    >>> [c.id for c in _coins_matching("bitcoin", coins)]
    ['bitcoin', 'bitcoin-cash', 'wrapped-bitcoin']
    >>> [c.id for c in _coins_matching("BTC", coins)]
    ['bitcoin']
    """
    symbol, name = normalize_symbol(query), query.casefold()
    tiers: list[tuple[int, int, CoinListItem]] = []
    for n, coin in enumerate(coins):
        coin_name = coin.name.casefold()
        if normalize_symbol(coin.symbol) == symbol:
            tier = 0
        elif coin_name == name:
            tier = 1
        elif coin_name.startswith(name):
            tier = 2
        elif name in coin_name:
            tier = 3
        else:
            continue
        tiers.append((tier, n, coin))
    return [coin for *_, coin in sorted(tiers, key=lambda t: t[:2])]


def _with_bars(store: Store, candidate: InstrumentCandidate) -> InstrumentCandidate:
    if candidate.instrument_id is None:
        return candidate
    first = store.first_bar_date(candidate.instrument_id)
    return candidate.model_copy(update={"has_bars": first is not None, "first_bar": first})


def _text(value: Any) -> str | None:
    """A non-empty string from a frame cell, which holds NaN where Yahoo gave nothing.

    >>> _text(float("nan")) is None, _text(" NVDA "), _text("") is None
    (True, 'NVDA', True)
    """
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    text = str(value).strip()
    return text or None
