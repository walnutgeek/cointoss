"""A stock traded into `portfolio-held` (#41): held, priced by the stock sweep, valued at its close.

Through the cointoss namespace, as `tests/test_app_portfolio.py` drives it. BRK-B is traded by
its Yahoo ticker on Friday 2026-11-27 before the US close; it is in none of Yahoo's recorded
lists, which name the semiconductors industry only. OpenFIGI answers BRK/B from
`openfigi_golden.json` and the semiconductors tickers from their recording, Yahoo's lists and
daily history are `tests/test_stock_sweep.py`'s, and CoinGecko is
`tests/test_app_portfolio.py`'s recorded listing. Nothing touches the network.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml
from lythonic.compose.namespace import Namespace

from cointoss.app import fragment_entry
from cointoss.instrument import InstrumentId, InstrumentType, Source
from cointoss.portfolio import PORTFOLIO_HELD
from cointoss.sources.openfigi import API_KEY_ENV
from cointoss.stocks import YAHOO_INDUSTRIES
from cointoss.store import Store
from tests.test_app_portfolio import ALICE, CONFIG, acting_as, coingecko, create
from tests.test_datasets import pick
from tests.test_datasets_portfolio import frame
from tests.test_stock_sweep import DATA, figi_http, recorded_figi, unpaced, yahoo, yahoo_bars

TRADED_AT = datetime(2026, 11, 27, 15, 0, tzinfo=UTC)
STOCK_SWEEP_AT = datetime(2026, 11, 27, 22, 30, tzinfo=UTC)
COIN_SWEEP_AT = datetime(2026, 11, 28, 0, 5, tzinfo=UTC)
SESSION = date(2026, 11, 27)


def figi_answers() -> dict[str, Any]:
    golden = json.loads((DATA / "openfigi_golden.json").read_text())["cases"]
    brk = next(case for case in golden if case["ticker"] == "BRK-B")
    return {**recorded_figi(), brk["job"]["idValue"]: brk["result"]}


@contextmanager
def markets(at: datetime) -> Iterator[tuple[MagicMock, MagicMock]]:
    """Every source answering from recordings, the clock at `at`; yields CoinGecko and Yahoo."""
    gecko = coingecko()
    with (
        patch("cointoss.sources.coingecko.AsyncHTTPClient", return_value=gecko),
        patch("cointoss.sources.openfigi.AsyncHTTPClient", return_value=figi_http(figi_answers())),
        patch("cointoss.stocks.OpenFigiClient", side_effect=unpaced),
        patch("yfinance.data.YfData.get_raw_json", side_effect=yahoo),
        patch("cointoss.stock_bars.get_prices_batch", side_effect=yahoo_bars) as history,
        patch("cointoss.stock_bars.YAHOO_INTERVAL", 0.0),
        patch("cointoss.app.utcnow", return_value=at),
    ):
        yield gecko, history


@pytest.fixture(autouse=True)
def anonymous_openfigi(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(API_KEY_ENV, raising=False)


@pytest.fixture
def data_dir() -> Iterator[Path]:
    with TemporaryDirectory() as tmp:
        home = Path(tmp)
        (home / "cointoss.yaml").write_text(yaml.safe_dump(CONFIG))
        Store(home / "cointoss.db").close()
        yield home


@pytest.fixture
def ns(data_dir: Path) -> Namespace:
    return Namespace.from_dict([fragment_entry(data_dir=data_dir)])


async def trade_brk(ns: Namespace) -> InstrumentId:
    portfolio = create(ns, ALICE, kind="paper")
    with markets(TRADED_AT), acting_as(ALICE):
        trade = await ns.get("data:add_trade")(
            portfolio_id=portfolio.id, instrument="BRK-B", quantity=3.0, source="yahoo"
        )
    return trade.instrument_id


async def test_a_traded_stock_is_held_and_the_next_stock_sweep_gives_it_full_history(
    ns: Namespace, data_dir: Path
):
    brk = await trade_brk(ns)

    with Store(data_dir / "cointoss.db") as store:
        instrument = store.load_instrument(brk)
        assert instrument is not None
        assert (instrument.type, instrument.price_sources) == (
            InstrumentType.STOCK,
            (Source.YAHOO,),
        )
        assert instrument.is_resolved
        assert store.require_universe(PORTFOLIO_HELD).parameters.inclusions == {brk}

    with markets(STOCK_SWEEP_AT) as (_, history):
        report = await ns.get("data:stock_sweep")()

    assert report.bars is not None and brk in report.bars.full
    full_calls = [c for c in history.call_args_list if c.kwargs.get("period") == "max"]
    assert any("BRK-B" in c.args[0] for c in full_calls)
    with Store(data_dir / "cointoss.db") as store:
        stored = store.bars_for(brk, date.min, date.max, source=Source.YAHOO)
        assert [b.bar_date for b in stored] == [SESSION - timedelta(days=1), SESSION]
        assert brk not in store.members_at(YAHOO_INDUSTRIES, SESSION)


async def test_the_coin_sweep_makes_no_call_for_a_stock_inclusion(ns: Namespace, data_dir: Path):
    brk = await trade_brk(ns)

    with markets(COIN_SWEEP_AT) as (gecko, _):
        outcome = await ns.get("data:sweep")()

    assert outcome.report.unlisted == 0
    asked = [c.args[0] for c in gecko.fetch.call_args_list]
    assert asked and not any("ids=" in url or "brk" in url.lower() for url in asked)
    with Store(data_dir / "cointoss.db") as store:
        assert store.bars_for(brk, date.min, date.max, source=Source.COINGECKO) == []


async def test_a_stock_position_is_valued_at_its_yahoo_close(ns: Namespace):
    brk = await trade_brk(ns)
    with markets(STOCK_SWEEP_AT):
        await ns.get("data:stock_sweep")()

    rows = frame(ns, ALICE, "positions", date=SESSION.isoformat())
    assert pick(rows, "instrument_id", "quantity", "close", "value", "source") == [
        (brk, 3.0, 10.5, 31.5, "yahoo")
    ]
    value = frame(ns, ALICE, "portfolio_value", start=SESSION.isoformat(), end=SESSION.isoformat())
    assert pick(value, "date", "value", "unpriced") == [(SESSION.isoformat(), 31.5, 0)]
