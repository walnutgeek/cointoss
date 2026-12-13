"""Instrument Candidates for a query: `cointoss.search` and the `search` node.

Yahoo is answered from lookups recorded on 2026-12-13 by patching `yf.Lookup` beneath
`cointoss.sources.yahoofinance.lookup`, and CoinGecko's `/coins/list` from the coins of the
recorded `markets` listing by patching `AsyncHTTPClient`, so nothing touches the network.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest
from lythonic.compose.namespace import Namespace

from cointoss.app import BadRequest, NotInitialized, fragment_entry
from cointoss.instrument import (
    ExternalReference,
    FigiResolution,
    InstrumentId,
    InstrumentType,
    Observation,
    Source,
)
from cointoss.prices import Bar
from cointoss.search import CoinList, InstrumentCandidate, search
from cointoss.store import Store

DATA = Path(__file__).parent / "data"
TODAY = date(2026, 12, 13)
NVDA = InstrumentId("stock.us.nvda")


def recorded_lookup(query: str) -> MagicMock:
    """`yf.Lookup(query)`, whose `all` is the recorded answer, or nothing for another query."""
    rows = json.loads((DATA / "yahoo_lookup.json").read_text())["queries"].get(query, [])
    found = MagicMock()
    found.all = pd.DataFrame(rows).set_index("symbol") if rows else pd.DataFrame()
    return found


def coin_list_http() -> MagicMock:
    """An `AsyncHTTPClient` answering `/coins/list` with the recorded listing's coins."""
    pages = json.loads((DATA / "coingecko_markets_top250.json").read_text())["pages"]
    coins = [{"id": c["id"], "symbol": c["symbol"], "name": c["name"]} for p in pages for c in p]

    async def fetch(url: str) -> MagicMock:
        assert "/coins/list" in url
        response = MagicMock()
        response.body = json.dumps(coins).encode()
        return response

    client = MagicMock()
    client.fetch = AsyncMock(side_effect=fetch)
    return client


@contextmanager
def sources() -> Iterator[MagicMock]:
    """Yahoo and CoinGecko answered offline; yields the `yf.Lookup` mock."""
    with (
        patch("cointoss.sources.yahoofinance.yf.Lookup", side_effect=recorded_lookup) as yahoo,
        patch("cointoss.sources.coingecko.AsyncHTTPClient", return_value=coin_list_http()),
    ):
        yield yahoo


@pytest.fixture
def store() -> Iterator[Store]:
    with TemporaryDirectory() as tmp, Store(Path(tmp) / "cointoss.db") as opened:
        yield opened


def mint(
    store: Store,
    type: InstrumentType,
    symbol: str,
    source: Source,
    name: str,
    references: tuple[ExternalReference, ...] = (),
) -> InstrumentId:
    registry = store.load_registry()
    result = registry.observe(
        Observation(
            type=type,
            symbol=symbol,
            scope="us" if type is InstrumentType.STOCK else "native",
            observed_at=date(2026, 10, 1),
            source=source,
            name=name,
            references=references,
            figi_resolution=FigiResolution.NOT_FOUND,
        )
    )
    assert result.instrument is not None
    store.save_instruments(registry.instruments())
    return result.instrument.id


def nvda(store: Store) -> InstrumentId:
    """NVIDIA, stored with two Yahoo bars from 2026-12-10."""
    stored = mint(store, InstrumentType.STOCK, "NVDA", Source.YAHOO, "NVIDIA Corp")
    store.upsert_bars(
        Bar(
            instrument_id=stored,
            source=Source.YAHOO,
            bar_date=day,
            close=180.0,
            fetched_at=datetime(2026, 12, 12, tzinfo=UTC),
        )
        for day in (date(2026, 12, 10), date(2026, 12, 11))
    )
    return stored


async def found(store: Store, query: str, **kwargs: Any) -> list[InstrumentCandidate]:
    with sources():
        return await search(store, query, today=TODAY, coin_list=CoinList(), **kwargs)


async def test_a_stored_instrument_comes_first_then_yahoos_candidates(store: Store):
    stored = nvda(store)

    candidates = await found(store, "NVDA", source=Source.YAHOO)

    first, *rest = candidates
    assert first == InstrumentCandidate(
        source=Source.YAHOO,
        symbol="NVDA",
        name="NVIDIA Corp",
        kind="stock",
        instrument_id=stored,
        has_bars=True,
        first_bar=date(2026, 12, 10),
    )
    assert [(c.symbol, c.kind, c.exchange) for c in rest[:3]] == [
        ("NVDL", "etf", "NGM"),
        ("NVD", "etf", "NGM"),
        ("NVDA.TO", "stock", "TOR"),
    ]
    assert all(c.instrument_id is None and not c.has_bars for c in rest)
    assert "NVDA" not in {c.symbol for c in rest}


async def test_a_coin_query_returns_coingecko_candidates_with_their_ids(store: Store):
    candidates = await found(store, "bitcoin", source=Source.COINGECKO)

    assert [(c.symbol, c.coingecko_id) for c in candidates] == [
        ("btc", "bitcoin"),
        ("bch", "bitcoin-cash"),
        ("bsv", "bitcoin-cash-sv"),
        ("dog", "dog-go-to-the-moon-rune"),
    ]
    assert {(c.source, c.kind, c.instrument_id) for c in candidates} == {
        (Source.COINGECKO, "crypto", None)
    }


def bitcoin(store: Store) -> InstrumentId:
    """Bitcoin, minted by a sweep and paired with `BTC-USD` at Yahoo as a backfill pairs it."""
    reference = ExternalReference.provider_id("coingecko", "bitcoin")
    btc = mint(store, InstrumentType.CRYPTO, "BTC", Source.COINGECKO, "Bitcoin", (reference,))
    registry = store.load_registry()
    registry.observe(
        Observation(
            type=InstrumentType.CRYPTO,
            symbol="BTC-USD",
            scope="native",
            observed_at=date(2026, 10, 2),
            source=Source.YAHOO,
            references=(reference,),
        )
    )
    store.save_instruments(registry.instruments())
    return btc


async def test_an_instrument_reached_by_several_sources_is_listed_once_where_stored(store: Store):
    btc = bitcoin(store)

    candidates = await found(store, "bitcoin")

    first, *rest = candidates
    assert (first.instrument_id, first.source, first.symbol, first.coingecko_id) == (
        btc,
        Source.COINGECKO,
        "BTC",
        "bitcoin",
    )
    assert not first.has_bars and first.first_bar is None
    assert btc not in {c.instrument_id for c in rest}
    assert "BTC-USD" not in {c.symbol for c in rest}
    assert "bitcoin" not in {c.coingecko_id for c in rest}
    # Yahoo's candidates, then CoinGecko's.
    by_source = [c.source for c in rest]
    assert by_source == sorted(by_source, key=[Source.YAHOO, Source.COINGECKO].index)
    assert {Source.YAHOO, Source.COINGECKO} <= set(by_source)


async def test_a_source_lists_a_stored_instrument_by_its_symbol_there(store: Store):
    btc = bitcoin(store)
    nvda(store)

    with sources() as yahoo:
        at_yahoo = await search(
            store, "BTC", today=TODAY, source=Source.YAHOO, coin_list=CoinList()
        )
        coins = await search(
            store, "NVDA", today=TODAY, source=Source.COINGECKO, coin_list=CoinList()
        )

    assert [(c.source, c.symbol, c.instrument_id) for c in at_yahoo] == [
        (Source.YAHOO, "BTC-USD", btc)
    ]
    assert [call.args for call in yahoo.call_args_list] == [("BTC",)]
    assert all(c.source is Source.COINGECKO and c.instrument_id is None for c in coins)


async def test_limit_caps_each_sources_candidates(store: Store):
    candidates = await found(store, "bitcoin", limit=2)

    assert [(c.source, c.symbol) for c in candidates] == [
        (Source.YAHOO, "BTC-USD"),
        (Source.YAHOO, "BTCC-B.TO"),
        (Source.COINGECKO, "btc"),
        (Source.COINGECKO, "bch"),
    ]


async def test_a_superseded_instrument_is_found_as_its_survivor_with_its_bars(store: Store):
    survivor = mint(store, InstrumentType.CRYPTO, "BTC", Source.COINGECKO, "Bitcoin")
    merged = mint(store, InstrumentType.CRYPTO, "XBT", Source.COINGECKO, "Old Bitcoin")
    instrument = store.load_instrument(merged)
    assert instrument is not None
    instrument.superseded_by = survivor
    store.save_instrument(instrument)
    # CoinGecko's bar stamped 2026-12-02 closes the session of 2026-12-01.
    store.upsert_bars(
        [
            Bar(
                instrument_id=merged,
                source=Source.COINGECKO,
                bar_date=date(2026, 12, 2),
                close=90000.0,
                fetched_at=datetime(2026, 12, 2, 0, 5, tzinfo=UTC),
            )
        ]
    )

    (candidate,) = await found(store, "XBT", source=Source.COINGECKO)

    assert (candidate.instrument_id, candidate.symbol, candidate.has_bars, candidate.first_bar) == (
        survivor,
        "BTC",
        True,
        date(2026, 12, 1),
    )


# -- the `search` node --


def row_counts(store: Store) -> dict[str, int]:
    cursor = store.conn.cursor()
    tables = [
        name for (name,) in cursor.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    ]
    return {t: cursor.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}


@pytest.fixture
def data_dir() -> Iterator[Path]:
    with TemporaryDirectory() as tmp:
        yield Path(tmp)


@pytest.fixture(autouse=True)
def fresh_coin_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("cointoss.search.COIN_LIST", CoinList())


async def test_the_node_answers_typed_candidates_and_writes_nothing(data_dir: Path):
    with Store(data_dir / "cointoss.db") as store:
        stored = nvda(store)
        before = row_counts(store)
    node = Namespace.from_dict([fragment_entry(data_dir=data_dir)]).get("data:search")
    assert "api" in node.tags

    with sources(), patch("cointoss.app.utcnow", return_value=datetime(2026, 12, 13, tzinfo=UTC)):
        candidates = await node(query="NVDA")

    assert all(isinstance(c, InstrumentCandidate) for c in candidates)
    assert (candidates[0].instrument_id, candidates[0].source) == (stored, Source.YAHOO)
    assert candidates[1].source is Source.YAHOO and candidates[1].instrument_id is None
    with Store(data_dir / "cointoss.db") as store:
        assert row_counts(store) == before


async def test_the_node_refuses_a_malformed_request(data_dir: Path):
    node = Namespace.from_dict([fragment_entry(data_dir=data_dir)]).get("data:search")
    with pytest.raises(NotInitialized):
        await node(query="NVDA")
    Store(data_dir / "cointoss.db").close()

    for kwargs, match in (
        ({"query": " "}, "query"),
        ({"query": "NVDA", "limit": 0}, "limit"),
        ({"query": "NVDA", "source": "binance"}, "source"),
    ):
        with pytest.raises(BadRequest, match=match):
            await node(**kwargs)
