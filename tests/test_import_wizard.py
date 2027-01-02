"""The import wizard Extension, driven by `streamlit.testing.v1.AppTest` against a served instance.

The instance is `tests.test_client.instance`, served from a thread, with the network stubbed as
for the reconstruct notebook (`tests.test_notebook.stub_network`); the wizard calls it over
HTTP through `cointoss.client` as Bob, whose `portfolio` Role reads and writes the namespace
and who already holds a Portfolio named `main`. Nothing leaves the loopback interface.
"""

from __future__ import annotations

import textwrap
from collections.abc import Iterator
from itertools import takewhile
from pathlib import Path
from typing import Any, NamedTuple

import pytest
import yaml
from streamlit.testing.v1 import AppTest
from woodglue.config import WoodglueConfig

from cointoss.cli import main as cli_main
from cointoss.client import Client
from cointoss.config import HOME_ENV
from cointoss.extension import discover, missing_config, uncovered_uis
from cointoss.portfolio import TradeKind
from cointoss.sources.coingecko import CoinListItem
from cointoss.store import Store
from cointoss_import_wizard import EXTENSION
from tests.test_client import CLIENT_ENV, instance
from tests.test_datasets import day
from tests.test_notebook import COINS, stub_network

BRIDGED = CoinListItem(id="bridged-eth", symbol="eth", name="Bridged Ether")
CSV = "ticker,source,quantity,cost_per_share\nBTC,coingecko,2,102.5\neth,coingecko,1,\nbtc,CoinGecko,0.5,200\n"


class Served(NamedTuple):
    url: str
    token: str
    bob: str
    home: Path


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> Iterator[Served]:
    for name in CLIENT_ENV:
        monkeypatch.delenv(name, raising=False)
    stub_network(monkeypatch, [*COINS, BRIDGED])
    with instance() as inst:
        yield Served(Client(data_dir=inst.home).endpoint.url, inst.bob_token, inst.bob, inst.home)


def wizard(url: str, token: str) -> None:
    """The script AppTest runs: `render` as Bob, calling the served instance."""
    from woodglue.ui_support import ViewingUser

    from cointoss.client import Client
    from cointoss_import_wizard.app import render

    def client() -> Client:
        return Client(url, token)

    render(ViewingUser(id="bob", name="Bob", roles=("portfolio",)), client)


def app(served: Served) -> AppTest:
    return AppTest.from_function(wizard, args=(served.url, served.token), default_timeout=30).run()


def to_review(at: AppTest) -> AppTest:
    """Through positions, resolve and history to the review step, with `CSV`."""
    at.text_area(key="csv").input(CSV)
    at.button(key="use_csv").click().run()
    at.button(key="to_resolve").click().run()
    assert not at.exception and not at.error, at.error
    # ETH is also a bridged coin: the stored one is offered first and picked.
    pick = at.selectbox(key="pick.ETH.coingecko")
    assert len(pick.options) == 2 and pick.index == 0
    assert "crypto.native.eth" in pick.options[0]
    at.button(key="to_history").click().run()
    assert not at.exception and not at.error, at.error
    loaded: Any = at.dataframe[0].value
    assert loaded["instrument_id"].tolist() == ["crypto.native.btc", "crypto.native.eth"]
    at.button(key="to_review").click().run()
    assert not at.exception and not at.error, at.error
    return at


def test_the_wizard_imports_a_portfolio_of_synthetic_trades(served: Served):
    at = to_review(app(served))
    at.text_input(key="name").input("wizard")
    at.text_input(key="custodian").input("Kraken")
    at.date_input(key="default_date").set_value(day(3))
    at.date_input(key="date.1").set_value(day(2))
    at.button(key="import").click().run()
    assert not at.exception and not at.error, at.error
    assert at.success[0].value.startswith("Portfolio ")
    assert at.button(key="import").disabled

    with Store(served.home / "cointoss.db") as store:
        (portfolio,) = [p for p in store.portfolios_of(served.bob) if p.name == "wizard"]
        trades = store.trades_of(portfolio.id)
    assert portfolio.custodian == "Kraken"
    assert [(str(t.instrument_id), t.traded_at.date(), t.quantity, t.cost) for t in trades] == [
        ("crypto.native.eth", day(2), 1.0, None),
        ("crypto.native.btc", day(3), 2.0, 205.0),
        ("crypto.native.btc", day(3), 0.5, 100.0),
    ]
    assert all(t.kind is TradeKind.SYNTHETIC and t.traded_at.hour == 12 for t in trades)


def test_a_name_already_held_is_reported_as_a_conflict(served: Served):
    at = to_review(app(served))
    at.text_input(key="name").input("main")
    at.button(key="import").click().run()
    assert not at.exception
    assert [e.value for e in at.error] == [
        f"{served.bob} already holds a portfolio named 'main'; choose another name"
    ]


def test_a_row_that_makes_no_position_is_reported_and_blocks_the_next_step(served: Served):
    at = app(served)
    at.text_area(key="csv").input("ticker,source,quantity\nBTC,binance,1\nETH,coingecko,x\n")
    at.button(key="use_csv").click().run()
    assert not at.exception
    assert [e.value for e in at.error] == [
        "row 1: source must be yahoo or coingecko; row 2: quantity must be a number"
    ]
    at.button(key="to_resolve").click().run()
    assert [e.value for e in at.error] == ["no positions: paste a CSV or fill in the table"]
    assert at.button(key="to_resolve")


def test_a_ticker_with_no_candidate_blocks_loading_history(served: Served):
    at = app(served)
    at.text_area(key="csv").input("ticker,source,quantity\nNOPE,coingecko,1\n")
    at.button(key="use_csv").click().run()
    at.button(key="to_resolve").click().run()
    assert not at.exception
    assert [e.value for e in at.error] == [
        "NOPE at coingecko: no candidate; fix the ticker or its source"
    ]
    assert at.button(key="to_history").disabled


def test_init_prints_the_wizards_entries_until_they_are_configured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    assert EXTENSION in discover()
    monkeypatch.delenv(HOME_ENV, raising=False)
    home = tmp_path / "instance"
    assert cli_main(["init", "--data-dir", str(home)]) == 0
    out = capsys.readouterr().out
    header = "extension import_wizard (Turn a list of holdings into a Portfolio): not configured"
    assert header in out
    printed = out.split(header)[1].split("\n", 1)[1]
    snippet = yaml.safe_load(textwrap.dedent("".join(takewhile_indented(printed))))
    assert snippet["uis"]["import_wizard"]["app"] == "package:cointoss_import_wizard/app.py"
    assert "namespaces" not in snippet
    assert snippet["auth"]["roles"]["import_wizard"][0] == "view ui:import_wizard"

    woodglue_yaml = home / "woodglue.yaml"
    raw = yaml.safe_load(woodglue_yaml.read_text())
    raw["uis"] = {**raw.get("uis", {}), **snippet["uis"]}
    raw["auth"]["roles"] |= snippet["auth"]["roles"]
    woodglue_yaml.write_text(yaml.safe_dump(raw))
    assert cli_main(["init", "--data-dir", str(home)]) == 0
    captured = capsys.readouterr()
    assert "extension import_wizard (Turn a list of holdings into a Portfolio): configured" in (
        captured.out
    )
    assert "uis.import_wizard" not in captured.err


def takewhile_indented(text: str) -> list[str]:
    """The lines of `text` up to the first one not indented: a snippet `init` printed."""
    lines = text.splitlines(keepends=True)
    return list(takewhile(lambda line: line.startswith("  "), lines))


def test_the_manifest_needs_no_namespace_and_its_role_opens_its_ui():
    config = WoodglueConfig.model_validate({"namespaces": {}})
    snippet = missing_config(EXTENSION, config)
    assert snippet["uis"]["import_wizard"]["app"] == "package:cointoss_import_wizard/app.py"
    assert "namespaces" not in snippet
    assert snippet["auth"]["roles"]["import_wizard"][0] == "view ui:import_wizard"
    configured = WoodglueConfig.model_validate({"namespaces": {}, **snippet})
    assert uncovered_uis(EXTENSION, configured) == {}
    assert missing_config(EXTENSION, configured) == {}
