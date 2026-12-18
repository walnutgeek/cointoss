"""History backfill (#26), through `cointoss.backfill.backfill`.

CoinGecko is answered by patching `AsyncHTTPClient` in `cointoss.sources.coingecko`, as
`tests/test_sweep.py` does, with a synthetic 365-day `market_chart`: one point at each 00:00
UTC from `TODAY - 365` to `TODAY`, plus the trailing point the API appends at the fetch time.
Yahoo is answered by patching `get_prices` and `search_pairs` where `cointoss.backfill` calls
them, with daily frames back to 2025 that include today's still-running session, and search
results from `SEARCH`. Nothing touches the network.

Prices are synthetic and say which source and date they belong to. CoinGecko's bar stamped D+1
is `cg(coin, D+1)`, and Yahoo's close for session D is that price within 0.3%, so the major
coins agree with their Yahoo pairs. `BEAM-USD` is a different, older asset than CoinGecko's
`beam-2` (a real collision) and is quoted at seven times its price.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlparse

import pandas as pd
import pytest

from cointoss import FrameData
from cointoss.backfill import BackfillReport, backfill
from cointoss.instrument import (
    ExternalReference,
    FigiResolution,
    InstrumentId,
    InstrumentType,
    Observation,
    Source,
    TickerRecord,
)
from cointoss.prices import Bar
from cointoss.sources.coingecko import CoinGeckoClient
from cointoss.store import Store
from cointoss.universe import UniverseDefinition, UniverseParameters

CG, YH = Source.COINGECKO, Source.YAHOO
TODAY = date(2026, 10, 30)
AT = datetime.combine(TODAY, time(1, 0), UTC)
WINDOW_START = TODAY - timedelta(days=365)
YAHOO_START = date(2025, 1, 1)

# CoinGecko id -> symbol and price level.
COINS: dict[str, tuple[str, float]] = {
    "bitcoin": ("btc", 60000.0),
    "ethereum": ("eth", 3000.0),
    "solana": ("sol", 150.0),
    "beam-2": ("beam", 0.006),
}
BTC = InstrumentId("crypto.native.btc")
ETH = InstrumentId("crypto.native.eth")
SOL = InstrumentId("crypto.native.sol")
BEAM = InstrumentId("crypto.native.beam")
MAJORS = (BTC, ETH, SOL)


def cg(coin_id: str, stamped: date) -> float:
    """CoinGecko's 00:00 UTC price of `coin_id` on `stamped`."""
    return COINS[coin_id][1] * (1 + 0.2 * math.sin(stamped.toordinal() / 9))


def midnight_ms(day: date) -> int:
    return int(datetime.combine(day, time(), UTC).timestamp() * 1000)


def market_chart(coin_id: str) -> dict[str, Any]:
    days = [WINDOW_START + timedelta(days=n) for n in range((TODAY - WINDOW_START).days + 1)]
    prices = [[midnight_ms(d), cg(coin_id, d)] for d in days]
    prices.append([int(AT.timestamp() * 1000), cg(coin_id, TODAY) * 1.01])
    return {
        "prices": prices,
        "market_caps": [[t, p * 1e7] for t, p in prices],
        "total_volumes": [[t, p * 1e3] for t, p in prices],
    }


def coingecko_http() -> MagicMock:
    """An `AsyncHTTPClient` answering `/coins/{id}/market_chart` for the coins in `COINS`."""

    async def fetch(url: str) -> MagicMock:
        coin_id = urlparse(url).path.split("/")[-2]
        response = MagicMock()
        response.body = json.dumps(market_chart(coin_id)).encode()
        return response

    client = MagicMock()
    client.fetch = AsyncMock(side_effect=fetch)
    return client


def yahoo_frame(close: dict[date, float]) -> FrameData:
    columns = ["date", "Open", "High", "Low", "Close", "Adj Close", "Volume"]
    columns += ["Dividends", "Stock Splits"]
    return FrameData(
        columns=columns,
        data=[
            [d.isoformat(), c * 0.99, c * 1.02, c * 0.97, c, c, c * 1e4, 0.0, 0.0]
            for d, c in sorted(close.items())
        ],
    )


def yahoo_pair(coin_id: str, factor: float) -> FrameData:
    days = (TODAY - YAHOO_START).days + 1
    sessions = [YAHOO_START + timedelta(days=n) for n in range(days)]
    return yahoo_frame(
        {
            d: cg(coin_id, d + timedelta(days=1)) * factor * (1.003 if d.day % 2 else 0.997)
            for d in sessions
        }
    )


YAHOO: dict[str, FrameData] = {
    "BTC-USD": yahoo_pair("bitcoin", 1.0),
    "ETH-USD": yahoo_pair("ethereum", 1.0),
    "SOL-USD": yahoo_pair("solana", 1.0),
    "BEAM-USD": yahoo_pair("beam-2", 7.0),
}


# Symbol -> the tickers Yahoo search lists for it; none for a symbol not here.
SEARCH: dict[str, list[str]] = {}


class FakeYahoo:
    """`get_prices` over `YAHOO` and `search_pairs` over `SEARCH`, recording each request."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.searched: list[str] = []

    def __call__(self, ticker: str, period: str = "max") -> FrameData:
        assert period == "max"
        self.asked.append(ticker)
        if ticker not in YAHOO:
            raise ValueError(f"{ticker}: no data found, symbol may be delisted")
        return YAHOO[ticker]

    def search(self, symbol: str) -> list[str]:
        self.searched.append(symbol)
        return SEARCH.get(symbol, [])


@pytest.fixture
def store() -> Iterator[Store]:
    with TemporaryDirectory() as tmp, Store(Path(tmp) / "cointoss.db") as opened:
        yield opened


@pytest.fixture(autouse=True)
def no_pacing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("cointoss.backfill.YAHOO_INTERVAL", 0.0)


def mint(store: Store, coin_id: str, symbol: str | None = None) -> InstrumentId:
    registry = store.load_registry()
    result = registry.observe(
        Observation(
            type=InstrumentType.CRYPTO,
            symbol=symbol or COINS[coin_id][0],
            scope="native",
            observed_at=date(2026, 10, 1),
            source=CG,
            references=(ExternalReference.provider_id("coingecko", coin_id),),
            figi_resolution=FigiResolution.NOT_ATTEMPTED,
        )
    )
    assert result.instrument is not None
    store.save_instruments(registry.instruments())
    return result.instrument.id


def seed(store: Store, coin_ids: tuple[str, ...] | None = None) -> list[InstrumentId]:
    """The coins, all of `COINS` by default, as members of one universe since 2026-10-01."""
    ids = [mint(store, coin_id) for coin_id in coin_ids or tuple(COINS)]
    store.save_universe(
        UniverseDefinition.create(
            "cg-top-100", UniverseParameters(enter_rank=100, exit_rank=120), date(2026, 1, 1)
        )
    )
    store.record_membership("cg-top-100", date(2026, 10, 1), ids, run_at=AT)
    return ids


def swept(instrument_id: InstrumentId, coin_id: str, stamped: date) -> Bar:
    """The bar a sweep stored, at a price slightly off the chart's 00:00 point."""
    return Bar(
        instrument_id=instrument_id,
        source=CG,
        bar_date=stamped,
        close=cg(coin_id, stamped) * 1.001,
        market_cap=1.0,
        fetched_at=datetime.combine(stamped, time(0, 5), UTC),
    )


@contextmanager
def sources() -> Iterator[FakeYahoo]:
    yahoo = FakeYahoo()
    with (
        patch("cointoss.sources.coingecko.AsyncHTTPClient", return_value=coingecko_http()),
        patch("cointoss.backfill.get_prices", side_effect=yahoo),
        patch("cointoss.backfill.search_pairs", side_effect=yahoo.search),
    ):
        yield yahoo


async def run(store: Store, at: datetime = AT, **kwargs: Any) -> BackfillReport:
    return await backfill(store, at, coingecko=CoinGeckoClient(), **kwargs)


def stamped(store: Store, instrument_id: InstrumentId, source: Source) -> list[date]:
    return [b.bar_date for b in store.bars_for(instrument_id, date.min, date.max, source=source)]


async def test_fills_every_missing_coingecko_date_and_leaves_stored_bars_unchanged(store: Store):
    btc, *_ = seed(store)
    kept = [swept(btc, "bitcoin", TODAY - timedelta(days=n)) for n in (0, 1, 2, 40)]
    store.upsert_bars(kept)

    with sources():
        report = await run(store)

    window = [WINDOW_START + timedelta(days=n) for n in range(366)]
    for instrument_id in (btc, ETH, SOL, BEAM):
        assert stamped(store, instrument_id, CG) == window
    by_date = {b.bar_date: b for b in store.bars_for(btc, date.min, date.max, source=CG)}
    for bar in kept:
        assert by_date[bar.bar_date] == bar
    assert store.restatements_for(btc) == []
    assert report.coingecko_bars == 4 * 366 - len(kept)
    # Shaped as the sweep writes: the 00:00 close, its volume and market cap, final.
    first = by_date[WINDOW_START]
    assert first.close == cg("bitcoin", WINDOW_START)
    assert first.volume is not None and first.market_cap is not None
    assert first.open is None and first.adj_close is None
    assert first.fetched_at == AT


async def test_major_coins_pair_with_yahoo_and_get_history_past_365_days(store: Store):
    seed(store)
    with sources():
        report = await run(store)

    assert sorted(report.paired) == sorted(MAJORS)
    for instrument_id in MAJORS:
        instrument = store.load_instrument(instrument_id)
        assert instrument is not None
        ticker = f"{instrument.symbol}-USD"
        assert ExternalReference.provider_id("yahoo", ticker) in instrument.references
        assert instrument.ticker_history_from(YH) == [TickerRecord(YH, ticker, "native", TODAY)]
        assert instrument.price_sources == (YH, CG)
        dates = stamped(store, instrument_id, YH)
        assert dates[0] == YAHOO_START < WINDOW_START
        assert len(dates) == (TODAY - YAHOO_START).days
    # Resolved reads now prefer Yahoo, and fall back to CoinGecko nowhere in Yahoo's span.
    resolved = store.bars_for(BTC, WINDOW_START, TODAY - timedelta(days=1))
    assert {b.source for b in resolved} == {YH}


async def test_a_yahoo_pair_that_is_a_different_asset_is_rejected_and_logged(
    store: Store, caplog: pytest.LogCaptureFixture
):
    seed(store)
    with sources(), caplog.at_level(logging.WARNING, logger="cointoss.backfill"):
        report = await run(store)

    assert BEAM in report.rejected
    assert "BEAM-USD" in report.rejected[BEAM]
    assert any("BEAM-USD" in r.getMessage() for r in caplog.records)
    beam = store.load_instrument(BEAM)
    assert beam is not None
    assert all(r.qualifier != "yahoo" for r in beam.references)
    assert beam.ticker_history_from(YH) == []
    assert stamped(store, BEAM, YH) == []


async def test_no_yahoo_bar_is_written_for_todays_utc_date(store: Store):
    seed(store)
    with sources():
        await run(store)
    for instrument_id in MAJORS:
        assert stamped(store, instrument_id, YH)[-1] == TODAY - timedelta(days=1)


async def test_a_second_run_writes_nothing_and_does_not_pair_again(store: Store):
    seed(store)
    with sources():
        await run(store)
    held = {i: (stamped(store, i, CG), stamped(store, i, YH)) for i in (*MAJORS, BEAM)}

    with sources() as yahoo:
        again = await run(store, AT + timedelta(hours=2))

    assert again.coingecko_bars == again.yahoo_bars == 0
    assert again.paired == []
    assert set(again.rejected) == {BEAM}
    # One request each: the accepted pairs' history, and the rejected pair tried again.
    assert sorted(yahoo.asked) == ["BEAM-USD", "BTC-USD", "ETH-USD", "SOL-USD"]
    assert {i: (stamped(store, i, CG), stamped(store, i, YH)) for i in held} == held
    for instrument_id in MAJORS:
        instrument = store.load_instrument(instrument_id)
        assert instrument is not None
        assert len(instrument.ticker_history_from(YH)) == 1


async def test_a_yahoo_pair_another_instrument_holds_is_not_paired_twice(store: Store):
    # A second coin under the same symbol and, here, the same prices: pairing it too would
    # make the shared reference a Supersession of two different coins.
    COINS["bitcoin-2"] = ("btc", 60000.0)
    try:
        _, twin = seed(store, ("bitcoin", "bitcoin-2"))
        with sources():
            report = await run(store)
    finally:
        del COINS["bitcoin-2"]

    assert report.paired == [BTC]
    assert "BTC-USD" in report.rejected[twin]
    survivor = store.load_instrument(twin)
    assert survivor is not None and survivor.superseded_by is None
    assert stamped(store, twin, YH) == []


async def test_a_coin_with_a_malformed_bar_fails_alone(store: Store):
    """A negative close from CoinGecko fails that coin's run; the coins after it still fill."""
    btc, *_ = seed(store)
    with sources(), patch.dict(COINS, {"bitcoin": ("btc", -60000.0)}):
        report = await run(store)

    assert "is negative" in report.failed[btc][CG]
    assert stamped(store, btc, CG) == []
    window = [WINDOW_START + timedelta(days=n) for n in range(366)]
    for instrument_id in (ETH, SOL, BEAM):
        assert stamped(store, instrument_id, CG) == window


async def test_a_window_shorter_than_90_days_is_refused(store: Store):
    seed(store)
    with sources(), pytest.raises(ValueError, match="90"):
        await run(store, days=30)


async def test_a_ticker_yahoo_does_not_know_is_rejected_as_no_such_ticker(store: Store):
    """yfinance answers an unknown ticker with an empty frame, read here by the real `get_prices`."""
    with patch.dict(COINS, {"uniswap": ("uni", 6.0)}):
        (uni,) = seed(store, ("uniswap",))
        with (
            patch("cointoss.sources.coingecko.AsyncHTTPClient", return_value=coingecko_http()),
            patch("cointoss.sources.yahoofinance.yf.Ticker") as ticker,
            patch("cointoss.sources.yahoofinance.yf.Search") as search,
        ):
            ticker.return_value.history.return_value = pd.DataFrame()
            search.return_value.quotes = []
            report = await run(store)

    ticker.assert_called_once_with("UNI-USD")
    assert report.rejected == {uni: "UNI-USD: no such ticker; Yahoo search found no other ticker"}
    assert report.failed == {}


async def test_a_coin_whose_guess_yahoo_lacks_pairs_with_a_suffixed_ticker_search_finds(
    store: Store,
):
    with (
        patch.dict(COINS, {"uniswap": ("uni", 6.0)}),
        patch.dict(YAHOO, {"UNI7083-USD": yahoo_pair("uniswap", 1.0)}),
        patch.dict(SEARCH, {"UNI": ["UNI7083-USD"]}),
    ):
        (uni,) = seed(store, ("uniswap",))
        with sources() as yahoo:
            report = await run(store)

    assert yahoo.asked == ["UNI-USD", "UNI7083-USD"]
    assert yahoo.searched == ["UNI"]
    assert report.paired == [uni]
    assert report.rejected == {}
    instrument = store.load_instrument(uni)
    assert instrument is not None
    assert ExternalReference.provider_id("yahoo", "UNI7083-USD") in instrument.references
    assert instrument.ticker_history_from(YH) == [TickerRecord(YH, "UNI7083-USD", "native", TODAY)]
    assert stamped(store, uni, YH)[0] == YAHOO_START


async def test_search_candidates_that_disagree_are_refused_and_the_first_that_agrees_wins(
    store: Store,
):
    with patch.dict(
        YAHOO,
        {
            "BEAM1-USD": yahoo_pair("beam-2", 3.0),
            "BEAM2-USD": yahoo_pair("beam-2", 1.0),
            "BEAM3-USD": yahoo_pair("beam-2", 1.0),
        },
    ):
        (beam,) = seed(store, ("beam-2",))
        with patch.dict(SEARCH, {"BEAM": ["BEAM1-USD"]}), sources():
            refused = await run(store)
        assert refused.paired == []
        why = refused.rejected[beam]
        assert why.startswith("BEAM-USD: median difference ")
        assert "BEAM1-USD: median difference " in why
        assert why.endswith("no Yahoo search candidate agreed")
        assert stamped(store, beam, YH) == []

        with (
            patch.dict(SEARCH, {"BEAM": ["BEAM1-USD", "BEAM2-USD", "BEAM3-USD"]}),
            sources() as yahoo,
        ):
            paired = await run(store)

    assert paired.paired == [beam]
    assert yahoo.asked == ["BEAM-USD", "BEAM1-USD", "BEAM2-USD"]
    instrument = store.load_instrument(beam)
    assert instrument is not None
    assert ExternalReference.provider_id("yahoo", "BEAM2-USD") in instrument.references


async def test_a_hand_kept_ticker_is_tried_before_the_guess_and_still_price_checked(store: Store):
    with (
        patch.dict(COINS, {"bittensor": ("tao", 300.0), "blockstack": ("stx", 0.3)}),
        patch.dict(
            YAHOO,
            {
                "TAO22974-USD": yahoo_pair("bittensor", 1.0),
                "STX4847-USD": yahoo_pair("blockstack", 2.0),
            },
        ),
    ):
        tao, stx = seed(store, ("bittensor", "blockstack"))
        with sources() as yahoo:
            report = await run(store)

    assert report.paired == [tao]
    assert yahoo.asked == ["TAO22974-USD", "STX4847-USD", "STX-USD"]
    assert yahoo.searched == ["STX"]
    assert report.rejected[stx].startswith("STX4847-USD: median difference ")
    instrument = store.load_instrument(tao)
    assert instrument is not None
    assert ExternalReference.provider_id("yahoo", "TAO22974-USD") in instrument.references


async def test_named_instruments_are_the_only_coins_filled_member_or_not(store: Store):
    (btc,) = seed(store, ("bitcoin",))
    eth = mint(store, "ethereum")

    with sources() as yahoo:
        report = await run(store, instruments=[eth])

    assert report.targets == 1
    assert report.paired == [eth]
    assert yahoo.asked == ["ETH-USD"]
    assert stamped(store, btc, CG) == []
    assert stamped(store, eth, YH)[0] == YAHOO_START


async def test_a_failure_at_each_source_is_reported_under_each(store: Store):
    (btc,) = seed(store, ("bitcoin",))
    with sources():
        await run(store)

    with (
        sources(),
        patch.dict(COINS, {"bitcoin": ("btc", -60000.0)}),
        patch.dict(YAHOO, {"BTC-USD": FrameData(columns=["date"], data=[])}),
    ):
        report = await run(store, AT + timedelta(hours=2))

    assert set(report.failed[btc]) == {CG, YH}
    assert "is negative" in report.failed[btc][CG]


def broken(frame: FrameData, rows: slice) -> FrameData:
    """`frame` with a negative close on `rows`."""
    data = [list(row) for row in frame.data]
    for row in data[rows]:
        row[frame.columns.index("Close")] = -1.0
    return FrameData(columns=frame.columns, data=data)


async def test_an_invalid_yahoo_session_is_skipped_and_counted_and_the_pair_kept(
    store: Store, monkeypatch: pytest.MonkeyPatch
):
    seed(store)
    monkeypatch.setitem(YAHOO, "BTC-USD", broken(YAHOO["BTC-USD"], slice(0, 1)))
    with sources():
        report = await run(store)

    assert BTC in report.paired and BTC not in report.failed
    assert report.invalid_bars == {BTC: 1}
    dates = stamped(store, BTC, YH)
    assert dates[0] == YAHOO_START + timedelta(days=1)
    assert len(dates) == (TODAY - YAHOO_START).days - 1


async def test_a_paired_coins_yahoo_history_with_no_valid_session_fails(
    store: Store, monkeypatch: pytest.MonkeyPatch
):
    seed(store)
    with sources():
        await run(store)
    monkeypatch.setitem(YAHOO, "BTC-USD", broken(YAHOO["BTC-USD"], slice(None)))
    with sources():
        report = await run(store, AT + timedelta(days=1))

    assert "no valid session" in report.failed[BTC][YH]


async def test_a_negative_yahoo_adj_close_is_written_as_absent_and_not_counted(
    store: Store, monkeypatch: pytest.MonkeyPatch
):
    seed(store)
    frame = YAHOO["BTC-USD"]
    data = [list(row) for row in frame.data]
    data[0][frame.columns.index("Adj Close")] = -1.0
    monkeypatch.setitem(YAHOO, "BTC-USD", FrameData(columns=frame.columns, data=data))
    with sources():
        report = await run(store)

    assert BTC in report.paired and report.invalid_bars == {}
    first = store.bars_for(BTC, YAHOO_START, YAHOO_START, source=YH)
    assert [(b.close, b.adj_close) for b in first] == [(data[0][4], None)]


async def test_a_refused_candidates_invalid_sessions_are_not_counted(
    store: Store, monkeypatch: pytest.MonkeyPatch
):
    """BEAM's guess is a different asset with a bad session; it is refused and writes nothing."""
    seed(store)
    monkeypatch.setitem(YAHOO, "BEAM-USD", broken(YAHOO["BEAM-USD"], slice(0, 1)))
    with sources():
        report = await run(store)

    assert BEAM in report.rejected
    assert BEAM not in report.invalid_bars
