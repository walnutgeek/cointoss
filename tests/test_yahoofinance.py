"""`cointoss.sources.yahoofinance` over stubbed yfinance calls; nothing touches the network."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

from cointoss import FrameData
from cointoss.sources.yahoofinance import (
    IndustryList,
    IndustryListing,
    NoSuchTicker,
    get_prices,
    get_prices_batch,
    industry_companies,
    industry_listings,
    search_pairs,
    sector_industries,
)


def test_an_empty_history_raises_no_such_ticker():
    with patch("cointoss.sources.yahoofinance.yf.Ticker") as ticker:
        ticker.return_value.history.return_value = pd.DataFrame()
        with pytest.raises(NoSuchTicker, match="no such ticker") as raised:
            get_prices("NOSUCH-USD")
    assert raised.value.ticker == "NOSUCH-USD"


def test_a_history_gets_its_session_dates_as_the_first_column():
    index = pd.DatetimeIndex(["2026-10-29", "2026-10-30"], tz="America/New_York")
    frame = pd.DataFrame({"Close": [1.0, 2.0]}, index=index)
    with patch("cointoss.sources.yahoofinance.yf.Ticker") as ticker:
        ticker.return_value.history.return_value = frame
        prices = get_prices("BTC-USD")
    assert prices.columns[0] == "date"
    assert [row[0] for row in prices.data] == ["2026-10-29", "2026-10-30"]


def test_search_keeps_the_crypto_usd_tickers_of_the_symbol_with_any_numeric_suffix():
    quotes = [
        {"symbol": "PEPE24478-USD", "quoteType": "CRYPTOCURRENCY"},
        {"symbol": "PEP-USD", "quoteType": "CRYPTOCURRENCY"},
        {"symbol": "PEPECOIN-USD", "quoteType": "CRYPTOCURRENCY"},
        {"symbol": "PEPE24478-EUR", "quoteType": "CRYPTOCURRENCY"},
        {"symbol": "PEPE-USD", "quoteType": "ETF"},
        {"quoteType": "CRYPTOCURRENCY"},
        {"symbol": "pepe-usd", "quoteType": "CRYPTOCURRENCY"},
    ]
    with patch("cointoss.sources.yahoofinance.yf.Search") as search:
        search.return_value.quotes = quotes
        found = search_pairs("pepe")
    assert search.call_args.args == ("pepe USD",)
    assert found == ["PEPE24478-USD", "pepe-usd"]


# -- Industry lists, against payloads recorded from Yahoo on 2026-11-28 --

DATA = Path(__file__).parent / "data"


def recorded(url: str, *_: object) -> dict[str, object]:
    """Yahoo's answer to a sector or industry query, from the recorded payloads."""
    kind, key = url.rstrip("/").split("/")[-2:]
    fixture = {
        ("sectors", "technology"): "yahoo_sector_technology.json",
        ("industries", "semiconductors"): "yahoo_industry_semiconductors.json",
    }[(kind, key)]
    return json.loads((DATA / fixture).read_text())


def test_a_sector_names_its_industries_and_skips_the_all_industries_row():
    with patch("yfinance.data.YfData.get_raw_json", side_effect=recorded):
        industries = sector_industries("technology")
    assert len(industries) == 12
    assert industries[:2] == ["semiconductors", "software-infrastructure"]


def test_an_industry_names_its_top_and_growth_companies_with_sector_and_industry():
    with patch("yfinance.data.YfData.get_raw_json", side_effect=recorded):
        listed = industry_companies("semiconductors")
    top = [r.ticker for r in listed if r.named_by is IndustryList.TOP]
    growth = [r.ticker for r in listed if r.named_by is IndustryList.GROWTH]
    assert len(top) == 47
    assert top[0] == "NVDA"
    assert growth == ["MU", "SMTC", "SITM", "CRDO", "CEVA"]
    assert {(r.sector, r.industry) for r in listed} == {("technology", "semiconductors")}


def test_an_industry_with_no_lists_names_nobody():
    empty = {"data": {"key": "shell-companies", "sectorKey": "financial-services"}}
    with patch("yfinance.data.YfData.get_raw_json", return_value=empty):
        assert industry_companies("shell-companies") == []


def test_the_listings_walk_every_sector_and_each_of_its_industries():
    def industries(sector: str) -> list[str]:
        return [f"{sector}-a", f"{sector}-b"] if sector in ("energy", "utilities") else []

    def companies(industry: str) -> list[IndustryListing]:
        sector = industry.rsplit("-", 1)[0]
        return [
            IndustryListing(ticker="X", sector=sector, industry=industry, named_by=IndustryList.TOP)
        ]

    with (
        patch("cointoss.sources.yahoofinance.sector_industries", side_effect=industries) as s,
        patch("cointoss.sources.yahoofinance.industry_companies", side_effect=companies),
    ):
        listed = industry_listings()
    assert s.call_count == 11
    assert [r.industry for r in listed] == ["energy-a", "energy-b", "utilities-a", "utilities-b"]


def test_an_industry_that_fails_to_load_raises_rather_than_naming_nobody():
    with (
        patch("yfinance.data.YfData.get_raw_json", side_effect=ConnectionError("502 Bad Gateway")),
        pytest.raises(ConnectionError),
    ):
        industry_companies("semiconductors")
    with (
        patch("yfinance.data.YfData.get_raw_json", return_value={"finance": {"error": "x"}}),
        pytest.raises(LookupError, match="no data"),
    ):
        industry_companies("semiconductors")


# -- Batched daily history, against a `yf.download` recorded on 2026-11-29 --


def recorded_download() -> pd.DataFrame:
    """The recorded batch: NVDA, AAPL (a dividend on 2026-11-12) and ZZQXV, which Yahoo lacks."""
    raw = json.loads((DATA / "yahoo_download_batch.json").read_text())
    return pd.DataFrame(
        raw["data"],
        index=pd.DatetimeIndex(raw["index"], name="Date"),
        columns=pd.MultiIndex.from_tuples([tuple(c) for c in raw["columns"]]),
    )


def test_a_batch_splits_into_one_frame_per_ticker_and_no_such_ticker_for_one_without_history():
    with patch("cointoss.sources.yahoofinance.yf.download", return_value=recorded_download()) as d:
        frames = get_prices_batch(["NVDA", "AAPL", "ZZQXV"], start=date(2026, 11, 3))
    assert d.call_args.args == (["NVDA", "AAPL", "ZZQXV"],)
    assert d.call_args.kwargs["start"] == "2026-11-03"
    assert d.call_args.kwargs["auto_adjust"] is False and d.call_args.kwargs["actions"] is True
    assert list(frames) == ["NVDA", "AAPL", "ZZQXV"]
    missing = frames["ZZQXV"]
    assert isinstance(missing, NoSuchTicker) and missing.ticker == "ZZQXV"
    aapl = frames["AAPL"]
    assert isinstance(aapl, FrameData)
    assert aapl.columns[:2] == ["date", "Open"] and "Dividends" in aapl.columns
    dividends = aapl.columns.index("Dividends")
    assert [(r[0], r[dividends]) for r in aapl.data if r[dividends]] == [("2026-11-12", 0.27)]
    assert aapl.data[0][0] == "2026-11-03"


def test_a_batch_drops_the_sessions_a_ticker_has_no_close_for():
    frame = recorded_download()
    frame.loc[frame.index[0], ("NVDA", "Close")] = float("nan")
    with patch("cointoss.sources.yahoofinance.yf.download", return_value=frame):
        nvda = get_prices_batch(["NVDA"], period="max")["NVDA"]
    assert isinstance(nvda, FrameData)
    assert nvda.data[0][0] == "2026-11-04"


def test_a_batch_asks_for_a_period_or_a_start_and_not_both():
    with pytest.raises(ValueError, match="period or start"):
        get_prices_batch(["NVDA"], period="max", start=date(2026, 11, 3))
    with pytest.raises(ValueError, match="period or start"):
        get_prices_batch(["NVDA"])
