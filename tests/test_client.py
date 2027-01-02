"""`cointoss.client`: Datasets read synchronously from a served instance, as a notebook does.

Each test runs `cointoss init` into a temporary data directory and serves it from a thread as
`wgl start` would (`tests.test_cli_portfolio.serving`), with `tests.test_datasets_portfolio`'s
store: Alice's Portfolios belong to the admin, whose token `init` created, and Bob's to a User
with a token of his own. Nothing leaves the loopback interface.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, NamedTuple, cast

import pandas as pd
import pytest
from woodglue.auth_store import ADMIN_USER_ID, AuthStore
from woodglue.rpc_errors import NotFound, WoodglueRpcError

from cointoss.app import PORTFOLIO_ROLE
from cointoss.client import Client, call, datasets, frame
from cointoss.config import HOME_ENV
from cointoss.portable import ImportOutcome, PortablePortfolio
from cointoss.portfolio import Portfolio, PortfolioKind
from cointoss.store import Store
from tests.test_cli_portfolio import serving
from tests.test_datasets import iso
from tests.test_datasets_portfolio import seed


class Instance(NamedTuple):
    home: Path
    bob_token: str
    bob: str
    auth: AuthStore


CLIENT_ENV = (HOME_ENV, "COINTOSS_URL", "COINTOSS_TOKEN")
"""What `cointoss.client` reads from the environment, cleared so a test sees only its own."""


@contextmanager
def instance(
    uis: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
    bob_roles: Sequence[str] = (),
) -> Iterator[Instance]:
    """An initialized instance, seeded with Alice's (the admin's) and Bob's Portfolios, served.

    `uis` and `extra` go into its `woodglue.yaml` as `tests.test_cli_portfolio.serving` puts
    them. Bob holds the `portfolio` Role and `bob_roles`.
    """
    with TemporaryDirectory() as tmp:
        home = Path(tmp) / "instance"
        with serving(home, uis, extra) as auth:
            bob = auth.create_service_user("bob").id
            for role in (PORTFOLIO_ROLE, *bob_roles):
                auth.assign_role(bob, role)
            seed(home / "cointoss.db", alice=ADMIN_USER_ID, bob=bob)
            with Store(home / "cointoss.db") as store:
                assert store.portfolios_of(bob)
            yield Instance(home, auth.create_token(bob, "notebook").secret, bob, auth)


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> Iterator[Instance]:
    for name in CLIENT_ENV:
        monkeypatch.delenv(name, raising=False)
    with instance() as served:
        yield served


def portfolios(df: pd.DataFrame) -> list[str]:
    return sorted(set(cast("list[str]", df["portfolio"].tolist())))


def test_the_local_instance_is_read_as_its_admin(served: Instance):
    client = Client(data_dir=served.home)
    value = client.frame("portfolio_value", start=iso(3), end=iso(5))
    assert portfolios(value) == ["main", "paper"]
    assert pd.api.types.is_datetime64_dtype(value["date"])
    assert value.loc[value["portfolio"] == "paper", "value"].tolist() == [13.0, 14.0, 15.0]


def test_an_owned_dataset_returns_only_the_token_holders_portfolios(served: Instance):
    bobs = Client(token=served.bob_token, data_dir=served.home).frame("trades")
    assert portfolios(bobs) == ["main"]
    assert bobs["quantity"].tolist() == [1.0]


def test_the_module_functions_resolve_the_instance_from_the_environment(
    served: Instance, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv(HOME_ENV, str(served.home))
    assert {"bars", "trades", "portfolio_value"} <= {d["name"] for d in datasets()}
    bars = frame("bars", start=dt.date(2024, 3, 5), end=dt.date(2024, 3, 5))
    assert sorted(cast("list[float]", bars["close"].tolist())) == [15.0, 200.0]

    monkeypatch.setenv("COINTOSS_TOKEN", served.bob_token)
    assert portfolios(frame("trades")) == ["main"]
    assert len(frame("trades")) == 1


def test_a_call_works_inside_a_running_event_loop_as_in_a_kernel(served: Instance):
    client = Client(data_dir=served.home)

    async def cell() -> pd.DataFrame:
        return client.frame("trades", portfolio="paper")

    assert asyncio.run(cell())["quantity"].tolist() == [1.0]


def test_a_refused_read_raises_the_json_rpc_error(served: Instance):
    client = Client(data_dir=served.home)
    with pytest.raises(WoodglueRpcError) as unknown:
        client.frame("prices")
    assert unknown.value.code == -32001
    with pytest.raises(WoodglueRpcError) as theirs:
        Client(token=served.bob_token, data_dir=served.home).frame("trades", portfolio="paper")
    assert theirs.value.code == -32001


def test_call_returns_the_nodes_models_typed(served: Instance):
    with Client(data_dir=served.home) as client:
        listed = client.call("list_portfolios")
        assert [p.name for p in listed] == ["main", "paper"]
        assert all(isinstance(p, Portfolio) for p in listed)
        created = client.call("create_portfolio", name="new", kind=PortfolioKind.PAPER)
        assert isinstance(created, Portfolio) and created.kind is PortfolioKind.PAPER


def test_call_sends_a_model_and_returns_one(served: Instance):
    with Client(data_dir=served.home) as client:
        paper = next(p for p in client.call("list_portfolios") if p.name == "paper")
        portable = client.call("export_portfolio", portfolio_id=paper.id)
        assert isinstance(portable, PortablePortfolio)
        outcome = client.call("import_portfolio", portable=portable, name="copy")
        assert isinstance(outcome, ImportOutcome)
        assert [t.quantity for t in outcome.trades] == [t.quantity for t in portable.trades]


def test_call_raises_woodglues_typed_error(served: Instance):
    with Client(data_dir=served.home) as client, pytest.raises(NotFound):
        client.call("export_portfolio", portfolio_id=999)


def test_call_works_inside_a_running_event_loop(served: Instance, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(HOME_ENV, str(served.home))

    async def cell() -> list[Portfolio]:
        return call("list_portfolios")

    assert [p.name for p in asyncio.run(cell())] == ["main", "paper"]


def test_submit_runs_a_node_as_an_operation_and_wait_returns_it_typed(served: Instance):
    with Client(data_dir=served.home) as client:
        bare = client.submit("list_portfolios")
        full = client.submit("cointoss.data:export_portfolio", portfolio_id=999)
        assert bare.method == full.method.replace("export_portfolio", "list_portfolios")
        listed = client.wait(bare.id)
        assert [p.name for p in listed] == ["main", "paper"]
        assert all(isinstance(p, Portfolio) for p in listed)
        with pytest.raises(NotFound):
            client.wait(full.id)
