"""`ensure_history` (#49): pin an Instrument and fetch its whole history now.

Through the cointoss namespace, as `tests/test_app_portfolio.py` drives it. A stock is pinned
by its Yahoo ticker with `tests/test_portfolio_stocks.py`'s recordings, BRK-B answered from
`openfigi_golden.json` and its history being two sessions; a coin is named by its Instrument
Id and filled from `tests/test_backfill.py`'s synthetic CoinGecko and Yahoo. Nothing touches
the network.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

import pytest
import tornado.testing
import yaml
from lythonic.compose.namespace import Namespace
from typing_extensions import override
from woodglue.access import resolve_roles
from woodglue.apps.server import create_app
from woodglue.auth_store import AuthStore
from woodglue.cli import load_namespaces
from woodglue.config import AuthConfig, NamespaceEntry, WoodglueConfig

from cointoss.app import (
    PORTFOLIO_GRANTS,
    PORTFOLIO_ROLE,
    SweepInProgress,
    fragment_entry,
    sweep_lock,
)
from cointoss.instrument import InstrumentId, Source
from cointoss.portfolio import PORTFOLIO_HELD
from cointoss.sources.openfigi import API_KEY_ENV
from cointoss.store import Store
from tests.test_app_portfolio import CONFIG
from tests.test_backfill import AT, TODAY, WINDOW_START, YAHOO_START, mint, swept
from tests.test_backfill import sources as coin_sources
from tests.test_portfolio_stocks import SESSION, STOCK_SWEEP_AT, markets

BRK = InstrumentId("stock.us.brk-b")
CG, YH = Source.COINGECKO, Source.YAHOO


@pytest.fixture(autouse=True)
def anonymous_openfigi(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(API_KEY_ENV, raising=False)


@pytest.fixture(autouse=True)
def no_pacing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("cointoss.backfill.YAHOO_INTERVAL", 0.0)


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


def stored(data_dir: Path) -> Store:
    return Store(data_dir / "cointoss.db")


async def ensure_stock(ns: Namespace, symbol: str = "BRK-B", *, refresh: bool = False) -> Any:
    with markets(STOCK_SWEEP_AT) as (_, history):
        outcome = await ns.get("data:ensure_history")(
            instrument=symbol, source="yahoo", refresh=refresh
        )
    return outcome, history


async def ensure_coin(ns: Namespace, instrument: str, *, refresh: bool = False) -> Any:
    with coin_sources(), patch("cointoss.app.utcnow", return_value=AT):
        return await ns.get("data:ensure_history")(instrument=instrument, refresh=refresh)


async def test_a_new_stock_symbol_is_pinned_and_gets_its_whole_yahoo_history(
    ns: Namespace, data_dir: Path
):
    outcome, history = await ensure_stock(ns)

    assert (outcome.instrument_id, outcome.minted, outcome.fetched) == (BRK, True, True)
    assert [c.kwargs.get("period") for c in history.call_args_list] == ["max"]
    assert history.call_args_list[0].args[0] == ["BRK-B"]
    assert outcome.bars_written == 2
    assert (outcome.first_date, outcome.last_date) == (SESSION - timedelta(days=1), SESSION)
    assert outcome.failed == {}
    with stored(data_dir) as store:
        instrument = store.load_instrument(BRK)
        assert instrument is not None and instrument.is_resolved
        assert len(store.bars_for(BRK, date.min, date.max, source=YH)) == 2
        assert store.load_universe(PORTFOLIO_HELD) is None


async def test_a_second_call_returns_the_stored_bars_without_fetching(ns: Namespace):
    await ensure_stock(ns)
    again, history = await ensure_stock(ns)

    assert (again.instrument_id, again.minted, again.fetched) == (BRK, False, False)
    assert (again.bars_written, again.failed) == (0, {})
    assert history.call_args_list == []
    assert (again.first_date, again.last_date) == (SESSION - timedelta(days=1), SESSION)


async def test_a_refresh_fetches_again_and_writes_nothing_already_stored(ns: Namespace):
    await ensure_stock(ns)
    again, history = await ensure_stock(ns, refresh=True)

    assert (again.instrument_id, again.fetched, again.bars_written) == (BRK, True, 0)
    assert [c.kwargs.get("period") for c in history.call_args_list] == [None]
    assert (again.first_date, again.last_date) == (SESSION - timedelta(days=1), SESSION)


async def test_a_coin_with_only_coingecko_bars_gets_its_yahoo_pair_and_earlier_history(
    ns: Namespace, data_dir: Path
):
    with stored(data_dir) as store:
        btc = mint(store, "bitcoin")
        kept = [swept(btc, "bitcoin", TODAY - timedelta(days=n)) for n in (0, 1)]
        store.upsert_bars(kept)

    outcome = await ensure_coin(ns, str(btc), refresh=True)

    with stored(data_dir) as store:
        yahoo = store.bars_for(btc, date.min, date.max, source=YH)
        coingecko = store.bars_for(btc, date.min, date.max, source=CG)
        instrument = store.load_instrument(btc)
        assert instrument is not None and instrument.provider_id(YH) == "BTC-USD"
        assert store.load_universe(PORTFOLIO_HELD) is None
    assert yahoo[0].bar_date == YAHOO_START < WINDOW_START
    assert (outcome.instrument_id, outcome.minted) == (btc, False)
    assert outcome.bars_written == len(yahoo) + len(coingecko) - len(kept)
    # Dated by the session closed: CoinGecko's bar stamped today closes yesterday.
    assert (outcome.first_date, outcome.last_date) == (YAHOO_START, TODAY - timedelta(days=1))
    assert outcome.failed == {}

    again = await ensure_coin(ns, str(btc), refresh=True)
    assert (again.fetched, again.bars_written) == (True, 0)


async def test_a_coin_with_bars_is_not_fetched_unless_refreshed(ns: Namespace, data_dir: Path):
    with stored(data_dir) as store:
        btc = mint(store, "bitcoin")
        store.upsert_bars([swept(btc, "bitcoin", TODAY)])

    outcome = await ensure_coin(ns, str(btc))

    with stored(data_dir) as store:
        assert store.bars_for(btc, date.min, date.max, source=YH) == []
        assert len(store.bars_for(btc, date.min, date.max, source=CG)) == 1
    assert (outcome.fetched, outcome.bars_written, outcome.failed) == (False, 0, {})
    assert (outcome.first_date, outcome.last_date) == (TODAY - timedelta(days=1),) * 2


async def test_a_refused_yahoo_pair_is_reported_and_the_coingecko_history_kept(
    ns: Namespace, data_dir: Path
):
    with stored(data_dir) as store:
        beam = mint(store, "beam-2")

    outcome = await ensure_coin(ns, str(beam))

    assert set(outcome.failed) == {YH}
    assert "BEAM-USD" in outcome.failed[YH]
    assert outcome.bars_written == 366
    assert outcome.first_date == WINDOW_START - timedelta(days=1)


async def test_a_held_sweep_lock_is_reported_as_the_sweep_reports_it(ns: Namespace, data_dir: Path):
    with (
        sweep_lock(data_dir),
        patch("cointoss.app.SWEEP_LOCK_WAIT", 0.0),
        pytest.raises(SweepInProgress),
    ):
        await ensure_stock(ns)

    with stored(data_dir) as store:
        assert store.bars_for(BRK, date.min, date.max) == []


class TestOverHttp(tornado.testing.AsyncHTTPTestCase):
    """`ensure_history` over JSON-RPC with auth on: only a `write` Grant reaches it."""

    home: TemporaryDirectory[str]  # pyright: ignore[reportUninitializedInstanceVariable]
    auth: AuthStore  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def get_app(self) -> Any:
        self.home = TemporaryDirectory()
        data_dir = Path(self.home.name)
        (data_dir / "cointoss.yaml").write_text(yaml.safe_dump(CONFIG))
        Store(data_dir / "cointoss.db").close()
        roles: dict[str, list[str]] = {
            PORTFOLIO_ROLE: list(PORTFOLIO_GRANTS),
            "viewer": ["call cointoss"],
        }
        self.auth = AuthStore(data_dir / "auth.db", resolve_roles(roles))
        config = WoodglueConfig(namespaces={}, auth=AuthConfig(enabled=True, roles=roles))
        entry = NamespaceEntry(entries=[fragment_entry()], run_engine=True)
        namespaces = load_namespaces({"cointoss": entry}, data_dir)
        return create_app(namespaces=namespaces, config=config, auth_store=self.auth)

    @override
    def tearDown(self) -> None:
        super().tearDown()
        self.home.cleanup()

    def test_refused_without_the_write_action(self) -> None:
        user = self.auth.create_service_user("viewer")
        self.auth.assign_role(user.id, "viewer")
        token = self.auth.create_token(user.id, "test").secret
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "cointoss.data:ensure_history",
                "params": {"instrument": "BRK-B", "source": "yahoo"},
            }
        )
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        response = self.fetch("/rpc", method="POST", body=body, headers=headers)

        assert json.loads(response.body)["error"]["code"] == -32003
        with Store(Path(self.home.name) / "cointoss.db") as store:
            assert store.load_instruments() == []
