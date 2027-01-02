"""The import wizard Extension, driven by `streamlit.testing.v1.AppTest` against a served instance.

The instance is `tests.test_client.instance`, served from a thread, with the network stubbed as
for the reconstruct notebook (`tests.test_notebook.stub_network`) and the wizard's namespace
mounted as `init` prints it. The wizard calls it over HTTP through `cointoss.client` as Bob,
whose `portfolio` Role reads and writes the namespace, whose `import_wizard` Role calls the
wizard's, and who already holds a Portfolio named `main`. BTC has a bar on day 6 besides the
seeded ones, so a price of 102.5 has two Plausible Date Ranges. Nothing leaves the loopback
interface.
"""

from __future__ import annotations

import textwrap
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from itertools import takewhile
from pathlib import Path
from typing import Any, NamedTuple

import pytest
import yaml
from streamlit.testing.v1 import AppTest
from woodglue.config import WoodglueConfig
from woodglue.rpc_errors import InvalidParams, MethodNotFound, NotFound, WoodglueRpcError

from cointoss.cli import main as cli_main
from cointoss.client import Client
from cointoss.config import HOME_ENV
from cointoss.extension import discover, missing_config, namespace_entry, uncovered_uis
from cointoss.instrument import InstrumentId, Source
from cointoss.portfolio import TradeKind
from cointoss.sources.coingecko import CoinListItem
from cointoss.store import Store
from cointoss_import_wizard import EXTENSION, NAME
from cointoss_import_wizard.app import PLAUSIBLE_DATES
from cointoss_import_wizard.dates import Basis, PlausibleRange
from tests.test_client import CLIENT_ENV, Instance, instance
from tests.test_datasets import bar, day
from tests.test_notebook import COINS, stub_network

BRIDGED = CoinListItem(id="bridged-eth", symbol="eth", name="Bridged Ether")
CSV = "ticker,source,quantity,cost_per_share\nBTC,coingecko,2,102.5\neth,coingecko,1,\nbtc,CoinGecko,0.5,200\n"


class Served(NamedTuple):
    instance: Instance
    url: str


BTC = InstrumentId("crypto.native.btc")
WIZARD_ONLY = "wizard_only"
"""A Role calling the wizard's namespace but not cointoss's."""
WIRED = {
    "namespaces": {NAME: namespace_entry(EXTENSION)},
    "auth": {"roles": {**EXTENSION.roles, WIZARD_ONLY: [f"call {NAME}"]}},
}


@contextmanager
def serve(monkeypatch: pytest.MonkeyPatch, bob_roles: Sequence[str]) -> Iterator[Served]:
    for name in CLIENT_ENV:
        monkeypatch.delenv(name, raising=False)
    stub_network(monkeypatch, [*COINS, BRIDGED])
    with instance(extra=WIRED, bob_roles=bob_roles) as inst:
        with Store(inst.home / "cointoss.db") as store:
            store.upsert_bars([bar(BTC, Source.COINGECKO, 6, 102.2)])
        yield Served(inst, Client(data_dir=inst.home).endpoint.url)


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> Iterator[Served]:
    with serve(monkeypatch, [NAME]) as s:
        yield s


def wizard(url: str, token: str) -> None:
    """The script AppTest runs: `render` as Bob, calling the served instance."""
    from woodglue.ui_support import ViewingUser

    from cointoss.client import Client
    from cointoss_import_wizard.app import render

    def client() -> Client:
        return Client(url, token)

    render(ViewingUser(id="bob", name="Bob", roles=("portfolio",)), client)


def app(served: Served) -> AppTest:
    return AppTest.from_function(
        wizard, args=(served.url, served.instance.bob_token), default_timeout=30
    ).run()


def to_dates(at: AppTest) -> AppTest:
    """Through positions, resolve and history to the purchase dates step, with `CSV`."""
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
    at.button(key="to_dates").click().run()
    assert not at.exception and not at.error, at.error
    return at


def to_review(at: AppTest) -> AppTest:
    """Through to the review step with `CSV`, every date left as the wizard picks it."""
    at = to_dates(at)
    at.button(key="to_review").click().run()
    assert not at.exception and not at.error, at.error
    return at


def test_the_wizard_imports_a_portfolio_of_synthetic_trades(served: Served):
    at = to_dates(app(served))
    # A row with a cost offers its ranges, the most recent first and picked; ETH has no cost.
    first = at.selectbox(key="range.0")
    assert first.index == 0 and len(first.options) == 2
    assert first.options[0].startswith("2024-03-06, close 102.2; 2024-03-06..2024-03-06")
    assert first.options[1].startswith("2024-03-02, close 102; 2024-03-02..2024-03-03")
    assert at.selectbox(key="range.2").options[0].startswith("2024-03-05, close 200")
    assert [s.key for s in at.selectbox] == ["range.0", "range.2"]
    first.set_value(1)
    at.date_input(key="default_date").set_value(day(3))
    at.date_input(key="date.2").set_value(day(4))
    at.button(key="to_review").click().run()
    assert not at.exception and not at.error, at.error

    at.text_input(key="name").input("wizard")
    at.text_input(key="custodian").input("Kraken")
    at.button(key="import").click().run()
    assert not at.exception and not at.error, at.error
    assert at.success[0].value.startswith("Portfolio ")
    assert at.button(key="import").disabled

    with Store(served.instance.home / "cointoss.db") as store:
        (portfolio,) = [p for p in store.portfolios_of(served.instance.bob) if p.name == "wizard"]
        trades = store.trades_of(portfolio.id)
    assert portfolio.custodian == "Kraken"
    assert [(str(t.instrument_id), t.traded_at.date(), t.quantity, t.cost) for t in trades] == [
        ("crypto.native.btc", day(2), 2.0, 205.0),
        ("crypto.native.eth", day(3), 1.0, None),
        ("crypto.native.btc", day(4), 0.5, 100.0),
    ]
    assert all(t.kind is TradeKind.SYNTHETIC and t.traded_at.hour == 12 for t in trades)
    assert trades[0].note is not None
    assert trades[0].note.endswith("; date from 2024-03-02..2024-03-03, as given")
    assert "date from" not in (trades[2].note or "")


def test_without_the_wizards_grant_every_row_takes_the_default_date(
    monkeypatch: pytest.MonkeyPatch,
):
    with serve(monkeypatch, []) as served:
        at = to_dates(app(served))
        assert not list(at.selectbox)
        assert [w.value.split(":")[0] for w in at.warning] == ["row 1", "row 3"]
        at.date_input(key="default_date").set_value(day(3))
        at.button(key="to_review").click().run()
        assert not at.exception and not at.error, at.error
        table: Any = at.dataframe[0].value
        assert sorted(set(table["traded_at"].tolist())) == ["2024-03-03T12:00:00+00:00"]


def test_plausible_dates_reads_the_callers_bars(served: Served):
    with Client(served.url, served.instance.bob_token) as c:
        found = c.call(PLAUSIBLE_DATES, instrument_id=str(BTC), price=102.5)
        assert all(isinstance(r, PlausibleRange) for r in found)
        assert [(r.first, r.last, r.sessions, r.closest_date) for r in found] == [
            (day(6), day(6), 1, day(6)),
            (day(2), day(3), 2, day(2)),
        ]
        (nearest, *_) = c.call(PLAUSIBLE_DATES, instrument_id=str(BTC), price=150.0)
        assert (nearest.basis, nearest.closest_date) == (Basis.NEAREST, day(3))
        with pytest.raises(NotFound):
            c.call(PLAUSIBLE_DATES, instrument_id="crypto.native.nope", price=1.0)
        with pytest.raises(InvalidParams):
            c.call(PLAUSIBLE_DATES, instrument_id=str(BTC), price=0.0)


def test_a_caller_without_call_cointoss_gets_the_access_error(served: Served):
    """The error a direct read would get: woodglue hides a namespace the Caller may not call."""
    auth = served.instance.auth
    carol = auth.create_service_user("carol").id
    auth.assign_role(carol, WIZARD_ONLY)
    token = auth.create_token(carol, "wizard").secret
    with Client(served.url, token) as c:
        with pytest.raises(WoodglueRpcError) as direct:
            c.call("frame", dataset="bars", params={"start": day(1), "end": day(6)})
        with pytest.raises(WoodglueRpcError) as refused:
            c.call(PLAUSIBLE_DATES, instrument_id=str(BTC), price=102.5)
    assert isinstance(refused.value, MethodNotFound)
    assert (refused.value.code, refused.value.message) == (direct.value.code, direct.value.message)


def test_a_name_already_held_is_reported_as_a_conflict(served: Served):
    at = to_review(app(served))
    at.text_input(key="name").input("main")
    at.button(key="import").click().run()
    assert not at.exception
    assert [e.value for e in at.error] == [
        f"{served.instance.bob} already holds a portfolio named 'main'; choose another name"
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


def test_the_prefilled_sample_csv_is_used_as_is(served: Served):
    at = app(served)
    at.button(key="use_csv").click().run()
    assert not at.exception
    assert not at.error
    at.text_area(key="csv").input("")
    at.button(key="use_csv").click().run()
    assert [e.value for e in at.error] == ["the CSV is empty"]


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
    (entry,) = snippet["namespaces"]["import_wizard"]["entries"]
    assert entry["gref"] == "cointoss_import_wizard.nodes:ImportWizardApp"
    assert snippet["auth"]["roles"]["import_wizard"][0] == "view ui:import_wizard"

    woodglue_yaml = home / "woodglue.yaml"
    raw = yaml.safe_load(woodglue_yaml.read_text())
    raw["uis"] = {**raw.get("uis", {}), **snippet["uis"]}
    raw["namespaces"] |= snippet["namespaces"]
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


def test_its_suggested_role_opens_its_ui():
    snippet = missing_config(EXTENSION, WoodglueConfig.model_validate({"namespaces": {}}))
    configured = WoodglueConfig.model_validate({"namespaces": {}, **snippet})
    assert uncovered_uis(EXTENSION, configured) == {}
    assert missing_config(EXTENSION, configured) == {}
