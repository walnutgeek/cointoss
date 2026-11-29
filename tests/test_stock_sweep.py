"""The stock sweep, through `cointoss.stocks.sweep_stocks`, and the golden-file FIGI test.

Yahoo answers from the payloads recorded for #38: the technology sector and its semiconductors
industry, 47 distinct tickers; every other sector lists no industries and every other
technology industry names nobody. OpenFIGI answers each job from `openfigi_semiconductors.json`,
recorded live on 2026-11-29 one job per ticker; two of its tickers, QRVO and SKYT, it did not
know. `AsyncHTTPClient` is patched in `cointoss.sources.openfigi` and `YfData.get_raw_json` in
yfinance, so nothing touches the network.

`openfigi_golden.json` holds 19 tickers whose mapping is easy to get wrong -- share classes
Yahoo spells with a hyphen, the two Alphabet and Fox classes, ADRs, recent listings and a
ticker OpenFIGI does not know -- with the job sent and OpenFIGI's answer, recorded live from
one run.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cointoss import FrameData
from cointoss.ingest import figi_attempts, figi_job, pin_with_attempt
from cointoss.instrument import (
    ExternalReference,
    FigiResolution,
    InstrumentId,
    InstrumentType,
    Source,
)
from cointoss.series import ExposureSemantics
from cointoss.sources.openfigi import OpenFigiClient
from cointoss.stocks import YAHOO_INDUSTRIES, YAHOO_INDUSTRY, StockSweepReport, sweep_stocks
from cointoss.store import Store
from cointoss.universe import Listing, RuleKind, RunOutcome

DATA = Path(__file__).parent / "data"
FRIDAY = datetime(2026, 11, 27, 22, 30, tzinfo=UTC)
MONDAY = FRIDAY + timedelta(days=3)
NVDA = InstrumentId("stock.us.nvda")
QRVO = InstrumentId("stock.us.qrvo")
SKYT = InstrumentId("stock.us.skyt")
QRVO_RECORD = {
    "figi": "BBG000QRVO01",
    "name": "QORVO INC",
    "ticker": "QRVO",
    "exchCode": "US",
    "compositeFIGI": "BBG000QRVO01",
    "shareClassFIGI": "BBG001QRVO02",
    "securityType": "Common Stock",
    "marketSector": "Equity",
}


def yahoo(url: str, *_: object) -> dict[str, Any]:
    """Yahoo's sector or industry payload: recorded for technology and semiconductors."""
    kind, key = url.rstrip("/").split("/")[-2:]
    if (kind, key) == ("sectors", "technology"):
        return json.loads((DATA / "yahoo_sector_technology.json").read_text())
    if (kind, key) == ("industries", "semiconductors"):
        return json.loads((DATA / "yahoo_industry_semiconductors.json").read_text())
    if kind == "sectors":
        return {"data": {"industries": []}}
    return {"data": {"sectorKey": "technology", "topCompanies": [], "topGrowthCompanies": []}}


def recorded_figi() -> dict[str, Any]:
    return json.loads((DATA / "openfigi_semiconductors.json").read_text())["results"]


def figi_http(answers: dict[str, Any]) -> MagicMock:
    """An `AsyncHTTPClient` answering each mapping job by its `idValue`."""

    async def fetch(_url: str, **kwargs: Any) -> MagicMock:
        jobs = json.loads(kwargs["body"])
        response = MagicMock()
        response.body = json.dumps(
            [answers.get(j["idValue"], {"warning": "No identifier found."}) for j in jobs]
        ).encode()
        return response

    client = MagicMock()
    client.fetch = AsyncMock(side_effect=fetch)
    return client


def yahoo_bars(tickers: list[str], **_: object) -> dict[str, FrameData]:
    """`get_prices_batch` answering every ticker with two sessions of history."""
    columns = ["date", "Open", "High", "Low", "Close", "Adj Close", "Volume"]
    rows = [[d, 10.0, 11.0, 9.0, 10.5, 10.5, 1e6] for d in ("2026-11-26", "2026-11-27")]
    return {t: FrameData(columns=columns, data=rows) for t in tickers}


def sent(client: MagicMock) -> list[str]:
    return [j["idValue"] for c in client.fetch.call_args_list for j in json.loads(c.kwargs["body"])]


def unpaced(*, rate_limit_retries: int = 0) -> OpenFigiClient:
    return OpenFigiClient(interval=0, rate_limit_retries=rate_limit_retries)


@contextmanager
def sources(answers: dict[str, Any] | None = None) -> Iterator[tuple[MagicMock, MagicMock]]:
    """Yahoo and OpenFIGI answering from the recordings; yields both mocks.

    Yahoo's daily history is `yahoo_bars`, two sessions for every ticker.

    The sweep's own OpenFIGI client is built unpaced, so a test does not wait out the rate limit.
    """
    client = figi_http(recorded_figi() if answers is None else answers)
    with (
        patch("yfinance.data.YfData.get_raw_json", side_effect=yahoo) as listings,
        patch("cointoss.sources.openfigi.AsyncHTTPClient", return_value=client),
        patch("cointoss.stocks.OpenFigiClient", side_effect=unpaced),
        patch("cointoss.stock_bars.get_prices_batch", side_effect=yahoo_bars),
        patch("cointoss.stock_bars.YAHOO_INTERVAL", 0.0),
    ):
        yield listings, client


@pytest.fixture
def store() -> Iterator[Store]:
    with TemporaryDirectory() as tmp, Store(Path(tmp) / "cointoss.db") as opened:
        yield opened


async def run(store: Store, at: datetime, **kwargs: Any) -> StockSweepReport:
    return await sweep_stocks(store, at, figi=OpenFigiClient(interval=0), **kwargs)


def table_counts(store: Store) -> dict[str, int]:
    tables = [
        "Instrument",
        "TickerRecord",
        "UniverseMembership",
        "UniverseEntry",
        "EvaluationRun",
        "Bar",
    ]
    return {t: store.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}


async def test_a_first_run_mints_the_listed_stocks_and_records_one_run(store: Store):
    with sources() as (_, figi):
        report = await run(store, FRIDAY)

    session = date(2026, 11, 27)
    assert report.session == session
    assert (report.listed, report.held, report.resolved, report.unresolved) == (47, 0, 45, 2)
    assert report.skipped == {}
    assert len(sent(figi)) == 47
    assert "BRK/B" not in sent(figi)
    assert figi.fetch.call_count == 5

    definition = store.require_universe(YAHOO_INDUSTRIES)
    assert definition.parameters.rule_kind is RuleKind.LISTING
    assert definition.parameters.listings == {
        Listing.YAHOO_INDUSTRY_TOP,
        Listing.YAHOO_INDUSTRY_GROWTH,
    }
    (run_,) = store.load_evaluation_runs(YAHOO_INDUSTRIES)
    assert run_ == report.run
    assert (run_.source_asof, run_.run_at, run_.outcome) == (session, FRIDAY, RunOutcome.CHANGED)
    assert run_.n_admitted == 47
    members = store.members_at(YAHOO_INDUSTRIES, session)
    assert len(members) == 47 and NVDA in members and QRVO in members

    nvda = store.load_instrument(NVDA)
    assert nvda is not None and nvda.is_resolved
    assert ExternalReference.composite_figi("BBG000BBJQV0") in nvda.references
    assert [(r.source, r.symbol, r.valid_from) for r in nvda.ticker_history] == [
        (Source.YAHOO, "NVDA", session)
    ]
    assert report.bars is not None
    assert (report.bars.targets, len(report.bars.full), report.bars.bars) == (47, 47, 94)
    assert [b.bar_date for b in store.bars_for(NVDA, date.min, date.max)] == [
        date(2026, 11, 26),
        session,
    ]
    for waiting in (QRVO, SKYT):
        instrument = store.load_instrument(waiting)
        assert instrument is not None
        assert instrument.figi_resolution is FigiResolution.NOT_FOUND


async def test_a_second_run_in_the_same_session_fetches_and_writes_nothing(store: Store):
    with sources():
        await run(store, FRIDAY)
    before = table_counts(store)

    # Saturday evening in New York still follows Friday's close.
    with sources() as (listings, figi):
        again = await run(store, FRIDAY + timedelta(days=1))

    assert again.already_swept
    assert again.session == date(2026, 11, 27)
    assert listings.call_count == 0 and figi.fetch.call_count == 0
    assert table_counts(store) == before


async def test_a_forced_run_resolves_again_but_keeps_the_sessions_run(store: Store):
    with sources():
        first = await run(store, FRIDAY)
    with sources() as (_, figi):
        forced = await run(store, FRIDAY + timedelta(hours=1), force=True)
    assert not forced.already_swept
    assert forced.run == first.run
    assert forced.held == 47
    assert sorted(sent(figi)) == ["QRVO", "SKYT"]
    assert len(store.load_evaluation_runs(YAHOO_INDUSTRIES)) == 1


async def test_a_stock_missing_from_openfigi_is_anchored_by_a_later_retry(store: Store):
    with sources():
        await run(store, FRIDAY)

    answers = {**recorded_figi(), "QRVO": {"data": [QRVO_RECORD]}}
    with sources(answers) as (_, figi):
        later = await run(store, MONDAY)

    # Every listed ticker is held now; only the two unresolved are asked for, as retries.
    assert (later.held, later.resolved, later.unresolved) == (47, 0, 0)
    assert sorted(sent(figi)) == ["QRVO", "SKYT"]
    assert later.retried == 2
    assert later.anchored == [QRVO]
    qorvo = store.load_instrument(QRVO)
    assert qorvo is not None and qorvo.is_resolved
    assert ExternalReference.composite_figi("BBG000QRVO01") in qorvo.references
    assert QRVO in store.members_at(YAHOO_INDUSTRIES, MONDAY.date())
    skywater = store.load_instrument(SKYT)
    assert skywater is not None and skywater.is_unresolved
    assert later.run is not None and later.run.outcome is RunOutcome.UNCHANGED


async def test_a_ticker_dropped_from_every_list_leaves_at_the_next_session(store: Store):
    with sources():
        await run(store, FRIDAY)

    def without_pxlw(url: str, *args: object) -> dict[str, Any]:
        payload = yahoo(url, *args)
        data = payload["data"]
        for field in ("topCompanies", "topGrowthCompanies"):
            if field in data:
                data[field] = [c for c in data[field] if c["symbol"] != "PXLW"]
        return payload

    with sources(), patch("yfinance.data.YfData.get_raw_json", side_effect=without_pxlw):
        later = await run(store, MONDAY)
    assert later.run is not None and (later.run.n_admitted, later.run.n_dropped) == (0, 1)
    assert InstrumentId("stock.us.pxlw") not in store.members_at(YAHOO_INDUSTRIES, MONDAY.date())


async def test_every_fetch_happens_before_the_lock_and_every_write_inside_it(store: Store):
    entered: list[dict[str, int]] = []

    with sources() as (listings, figi):

        @asynccontextmanager
        async def lock() -> AsyncIterator[None]:
            entered.append(table_counts(store))
            assert listings.call_count > 0
            assert len(sent(figi)) == 47
            yield

        await run(store, FRIDAY, lock=lock)
    # The membership's writes, then the one batch of bars, each after its fetches.
    assert len(entered) == 2
    assert entered[0] == dict.fromkeys(entered[0], 0)
    assert store.conn.execute("SELECT COUNT(*) FROM Bar").fetchone()[0] == 94


# -- The yahoo-industry Exposure Series --

SEMIS = "technology/semiconductors"
SOFTWARE = "technology/software-infrastructure"


def relisted(move: str | None = None, drop: str | None = None) -> Any:
    """Yahoo's payloads with `move` listed under software-infrastructure instead, `drop` nowhere."""

    def answer(url: str, *args: object) -> dict[str, Any]:
        payload = yahoo(url, *args)
        data = payload["data"]
        for field in ("topCompanies", "topGrowthCompanies"):
            if field in data:
                data[field] = [c for c in data[field] if c["symbol"] not in (move, drop)]
        if url.endswith("industries/software-infrastructure"):
            semis = json.loads((DATA / "yahoo_industry_semiconductors.json").read_text())
            data["topCompanies"] = [c for c in semis["data"]["topCompanies"] if c["symbol"] == move]
        return payload

    return patch("yfinance.data.YfData.get_raw_json", side_effect=answer)


async def test_the_first_run_appends_one_industry_entry(store: Store):
    with sources():
        report = await run(store, FRIDAY)

    assert report.industries_changed
    series = store.load_exposure_series(YAHOO_INDUSTRY)
    assert series is not None and series.dates() == (date(2026, 11, 27),)
    assert series.semantics is ExposureSemantics.SCORE
    # The axis is every industry Yahoo lists, named or not.
    assert len(series.targets) == 12 and SEMIS in series.targets and SOFTWARE in series.targets
    matrix = series.as_of(date(2026, 11, 27))
    assert len(matrix.subjects) == 47
    assert matrix.exposures_of(str(NVDA)) == {SEMIS: 1.0}
    assert matrix.exposures_to(SOFTWARE) == {}


async def test_an_unchanged_run_appends_no_industry_entry(store: Store):
    with sources():
        await run(store, FRIDAY)
    with sources():
        later = await run(store, MONDAY)
    assert not later.industries_changed
    series = store.load_exposure_series(YAHOO_INDUSTRY)
    assert series is not None and series.dates() == (date(2026, 11, 27),)


async def test_a_forced_run_appends_no_second_entry_for_its_session(store: Store):
    with sources():
        await run(store, FRIDAY)
    with sources(), relisted(move="NVDA"):
        forced = await run(store, FRIDAY + timedelta(hours=1), force=True)
    assert not forced.industries_changed
    series = store.load_exposure_series(YAHOO_INDUSTRY)
    assert series is not None and len(series.dates()) == 1


async def test_a_company_moving_industry_appends_one_entry(store: Store):
    with sources():
        await run(store, FRIDAY)
    with sources(), relisted(move="NVDA"):
        moved = await run(store, MONDAY)
    with sources(), relisted(move="NVDA"):
        again = await run(store, MONDAY + timedelta(days=1))

    assert moved.industries_changed and not again.industries_changed
    series = store.load_exposure_series(YAHOO_INDUSTRY)
    assert series is not None
    assert series.dates() == (date(2026, 11, 27), date(2026, 11, 30))
    assert series.trace(str(NVDA), SOFTWARE) == {
        date(2026, 11, 27): 0.0,
        date(2026, 11, 30): 1.0,
    }
    assert [(c.subject, c.target) for c in series.change(FRIDAY.date(), MONDAY.date())] == [
        (str(NVDA), SEMIS),
        (str(NVDA), SOFTWARE),
    ]


async def test_a_company_no_longer_listed_keeps_its_industry(store: Store):
    with sources():
        await run(store, FRIDAY)
    with sources(), relisted(drop="PXLW"):
        later = await run(store, MONDAY)
    assert later.run is not None and later.run.n_dropped == 1
    assert not later.industries_changed
    latest = store.exposure_series_at(YAHOO_INDUSTRY)
    assert latest is not None
    assert latest.as_of(MONDAY.date()).exposures_of("stock.us.pxlw") == {SEMIS: 1.0}


async def test_a_listing_under_an_industry_outside_the_axis_is_left_out(
    store: Store, caplog: pytest.LogCaptureFixture
):
    with sources():
        await run(store, FRIDAY)

    def renamed(url: str, *args: object) -> dict[str, Any]:
        payload = yahoo(url, *args)
        if url.endswith("sectors/technology"):
            payload["data"]["industries"].append({"key": "quantum", "name": "Quantum"})
        if url.endswith("industries/quantum"):
            payload["data"]["topCompanies"] = [{"symbol": "NVDA"}]
        return payload

    with sources(), patch("yfinance.data.YfData.get_raw_json", side_effect=renamed):
        later = await run(store, MONDAY)
    assert not later.industries_changed
    assert "technology/quantum" in caplog.text


# -- The golden file --

GOLDEN: dict[str, tuple[str, str | None]] = {
    "BRK-B": ("stock.us.brk-b", "BBG000DWG505"),
    "BRK-A": ("stock.us.brk-a", "BBG000DWCFL4"),
    "BF-B": ("stock.us.bf-b", "BBG000BD2NY8"),
    "GOOG": ("stock.us.goog", "BBG009S3NB30"),
    "GOOGL": ("stock.us.googl", "BBG009S39JX6"),
    "META": ("stock.us.meta", "BBG000MM2P62"),
    "TSM": ("stock.us.tsm", "BBG000BD8ZK0"),
    "NVDA": ("stock.us.nvda", "BBG000BBJQV0"),
    "LEN-B": ("stock.us.len-b", "BBG000KKVD81"),
    "HEI-A": ("stock.us.hei-a", "BBG000F0CD91"),
    "MOG-A": ("stock.us.mog-a", "BBG000BP7RH6"),
    "FOXA": ("stock.us.foxa", "BBG00JHNJW99"),
    "FOX": ("stock.us.fox", "BBG00JHNKJY8"),
    "SKHY": ("stock.us.skhy", "BBG0238L5JS9"),
    "CBRS": ("stock.us.cbrs", "BBG00FNFPQH4"),
    "AMBQ": ("stock.us.ambq", "BBG0026ZDH90"),
    "ALMU": ("stock.us.almu", "BBG013BHY3G1"),
    "GUER": ("stock.us.guer", "BBG011YP8X02"),
    "ZZQXV": ("stock.us.zzqxv", None),
}
"""Ticker -> the Instrument it mints and the composite FIGI anchoring it, None for none."""


def golden() -> list[dict[str, Any]]:
    return json.loads((DATA / "openfigi_golden.json").read_text())["cases"]


def test_the_golden_jobs_are_the_ones_cointoss_sends():
    cases = golden()
    assert [c["ticker"] for c in cases] == list(GOLDEN)
    for case in cases:
        job = figi_job(Source.YAHOO, case["ticker"])
        assert job is not None
        assert job.payload() == case["job"]


async def test_the_golden_file_replays_into_the_expected_instruments(store: Store):
    cases = golden()
    client = figi_http({c["job"]["idValue"]: c["result"] for c in cases})
    with patch("cointoss.sources.openfigi.AsyncHTTPClient", return_value=client):
        attempts = await figi_attempts(
            OpenFigiClient(interval=0),
            [(InstrumentType.STOCK, figi_job(Source.YAHOO, c["ticker"])) for c in cases],
        )
    assert client.fetch.call_count == 2

    day = date(2026, 11, 27)
    minted: dict[str, tuple[str, str | None]] = {}
    for case, attempt in zip(cases, attempts, strict=True):
        instrument_id = pin_with_attempt(store, Source.YAHOO, case["ticker"], day, attempt)
        assert instrument_id is not None
        instrument = store.load_instrument(instrument_id)
        assert instrument is not None
        anchors = [r.value for r in instrument.references if r.is_anchor_figi]
        minted[case["ticker"]] = (str(instrument_id), anchors[0] if anchors else None)
    assert minted == GOLDEN
    unknown = store.load_instrument("stock.us.zzqxv")
    assert unknown is not None and unknown.figi_resolution is FigiResolution.NOT_FOUND
