"""`cointoss.notebook`: JupyterLab as woodglue's `notebook` UI, and the starter notebook.

The launcher is checked up to the `exec` of JupyterLab, which is patched out. The starter
notebook runs top to bottom in a real kernel against an instance served from a thread
(`tests.test_client.instance`), finding it through `$COINTOSS_HOME` as a kernel under the
launcher does. Nothing leaves the loopback interface.
"""

from __future__ import annotations

import os
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest.mock import patch

import nbformat
import pytest
import yaml
from nbclient import NotebookClient
from woodglue.apps.ui_process import ui_command
from woodglue.auth_store import ADMIN_USER_ID
from woodglue.config import UiEntry, load_config

from cointoss.cli import main as cli_main
from cointoss.client import Client
from cointoss.config import HOME_ENV
from cointoss.history import HistoryOutcome
from cointoss.instrument import InstrumentId
from cointoss.notebook import (
    EXAMPLES_DIR,
    HOLDINGS_SAMPLE,
    NOTEBOOK_UI,
    NOTEBOOKS_DIR,
    RECONSTRUCT,
    STARTER,
    main,
    prepare,
    ui_entry,
)
from cointoss.portable import PortablePortfolio
from cointoss.portfolio import TradeKind
from cointoss.search import CoinList
from cointoss.sources.coingecko import CoinListItem
from cointoss.store import Store
from cointoss.universe import UniverseDefinition, UniverseParameters
from tests.test_client import CLIENT_ENV, instance
from tests.test_datasets import day
from tests.test_extension import only_sample_extension

COINS = (
    CoinListItem(id="btc", symbol="btc", name="Bitcoin"),
    CoinListItem(id="eth", symbol="eth", name="Ethereum"),
)
"""CoinGecko's coin list for the seeded coins, whose CoinGecko ids are their symbols."""


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    for name in CLIENT_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("cointoss.cli.streamlit_installed", lambda: False)
    only_sample_extension(monkeypatch)
    with TemporaryDirectory() as tmp:
        yield Path(tmp) / "instance"


def test_prepare_copies_the_starter_once_and_keeps_an_edited_one(home: Path):
    root = prepare(home)
    assert root == home / NOTEBOOKS_DIR
    starter = root / STARTER
    nbformat.validate(nbformat.read(starter, as_version=4))

    starter.write_text("{}")
    prepare(home)
    assert starter.read_text() == "{}"

    starter.unlink()
    prepare(home)
    assert starter.read_text() != "{}"


def test_prepare_copies_each_example_once_and_keeps_an_edited_one(home: Path):
    examples = prepare(home) / EXAMPLES_DIR
    notebook, csv = examples / RECONSTRUCT, examples / HOLDINGS_SAMPLE
    nbformat.validate(nbformat.read(notebook, as_version=4))
    assert csv.read_text().startswith("ticker,source,quantity,cost_per_share")

    csv.write_text("edited")
    notebook.unlink()
    prepare(home)
    assert csv.read_text() == "edited"
    nbformat.validate(nbformat.read(notebook, as_version=4))


def test_the_ui_entry_runs_jupyterlab_under_its_base_path_in_the_data_dir(
    home: Path, monkeypatch: pytest.MonkeyPatch
):
    command = ui_command(NOTEBOOK_UI, UiEntry.model_validate(ui_entry()), 8601)
    assert command[:3] == [sys.executable, "-m", "cointoss.notebook"]
    monkeypatch.chdir(home.parent)
    with patch("os.execv") as execv:
        main(command[3:])

    # `Path.cwd()` is the resolved path; on macOS the temp dir sits under the `/var` symlink.
    data_dir = home.parent.resolve()
    assert os.environ[HOME_ENV] == str(data_dir)
    assert (data_dir / NOTEBOOKS_DIR / STARTER).is_file()
    ((python, argv),) = [call.args for call in execv.call_args_list]
    assert python == sys.executable
    assert argv[:3] == [sys.executable, "-m", "jupyterlab"]
    assert {
        "--ServerApp.ip=127.0.0.1",
        "--ServerApp.port=8601",
        "--ServerApp.base_url=/ui/notebook/",
        f"--ServerApp.root_dir={data_dir / NOTEBOOKS_DIR}",
        "--IdentityProvider.token=",
    } <= set(argv)


def init(capsys: pytest.CaptureFixture[str], home: Path, *, installed: bool) -> str:
    with patch("cointoss.cli.jupyterlab_installed", return_value=installed):
        assert cli_main(["init", "--data-dir", str(home)]) == 0
    captured = capsys.readouterr()
    return captured.out + captured.err


def test_init_prints_the_entry_but_never_adds_it(home: Path, capsys: pytest.CaptureFixture[str]):
    assert "notebook" not in init(capsys, home, installed=False)

    out = init(capsys, home, installed=True)
    assert load_config(home).uis == {}
    lines = out.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("notebook: not served"))
    snippet = "\n".join(ln for ln in lines[start + 1 :] if ln.startswith("  "))
    assert yaml.safe_load(snippet)["uis"][NOTEBOOK_UI] == ui_entry()

    woodglue_yaml = home / "woodglue.yaml"
    woodglue_yaml.write_text(woodglue_yaml.read_text() + snippet.replace("\n  ", "\n")[2:] + "\n")
    assert load_config(home).uis[NOTEBOOK_UI].command == ui_entry()["command"]
    out = init(capsys, home, installed=True)
    assert "notebook: /ui/notebook/" in out
    assert "warning" not in out
    assert "JupyterLab is not installed" in init(capsys, home, installed=False)


def test_init_warns_of_a_role_that_may_view_the_notebook(
    home: Path, capsys: pytest.CaptureFixture[str]
):
    init(capsys, home, installed=False)
    config = yaml.safe_load((home / "woodglue.yaml").read_text())
    config["auth"]["roles"]["viewer"] = ["call cointoss", "view ui:*"]
    config["uis"] = {NOTEBOOK_UI: ui_entry()}
    (home / "woodglue.yaml").write_text(yaml.safe_dump(config))
    out = init(capsys, home, installed=True)
    assert "warning: woodglue.yaml: Role viewer may view uis.notebook" in out

    config["auth"]["enabled"] = False
    (home / "woodglue.yaml").write_text(yaml.safe_dump(config))
    out = init(capsys, home, installed=True)
    assert "auth is disabled, so anyone reaching the server can run code" in out
    assert "Role viewer" not in out
    config["auth"]["enabled"] = True

    config["uis"][NOTEBOOK_UI]["command"][0] = "/gone/python"
    (home / "woodglue.yaml").write_text(yaml.safe_dump(config))
    out = init(capsys, home, installed=True)
    assert (
        f"runs /gone/python, which does not exist; this install's Python is {sys.executable}"
        in (out)
    )


def test_only_a_viewer_with_view_on_the_ui_gets_through_to_jupyterlab(
    monkeypatch: pytest.MonkeyPatch,
):
    for name in CLIENT_ENV:
        monkeypatch.delenv(name, raising=False)
    with instance({NOTEBOOK_UI: ui_entry()}) as served:
        admin = Client(data_dir=served.home).endpoint
        url = f"{admin.url}/ui/{NOTEBOOK_UI}/lab"

        def status(token: str) -> int:
            request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
            try:
                with urllib.request.urlopen(request) as response:
                    return response.status
            except urllib.error.HTTPError as exc:
                return exc.code

        assert admin.token is not None
        # Let through to a JupyterLab this test never started.
        assert status(admin.token) == 503
        # Bob's `portfolio` Role reads and writes the namespace, but holds no `view ui:notebook`.
        assert status(served.bob_token) == 403


def test_the_starter_notebook_runs_top_to_bottom(monkeypatch: pytest.MonkeyPatch):
    for name in CLIENT_ENV:
        monkeypatch.delenv(name, raising=False)
    with instance() as served:
        with Store(served.home / "cointoss.db") as store:
            store.save_universe(UniverseDefinition.create("top", UniverseParameters(), day(1)))
        notebook = cast(Any, nbformat.read(prepare(served.home) / STARTER, as_version=4))
        params = next(
            i for i, c in enumerate(notebook.cells) if "parameters" in c.metadata.get("tags", [])
        )
        # Overrides after the parameters cell, as papermill injects them: the seeded dates.
        notebook.cells.insert(
            params + 1,
            nbformat.v4.new_code_cell(
                "START, END = dt.date(2024, 3, 1), dt.date(2024, 3, 5)\n"
                'SYMBOLS = ["btc", "eth"]\n'
                'UNIVERSE = "top"'
            ),
        )
        monkeypatch.setenv(HOME_ENV, str(served.home))
        monkeypatch.setenv("MPLBACKEND", "agg")
        NotebookClient(notebook, timeout=60, kernel_name="python3").execute()

    outputs = [o for c in notebook.cells if c.cell_type == "code" for o in c.outputs]
    assert not [o for o in outputs if o.output_type == "error"]
    shown = "".join(str(o.get("data", {}).get("text/plain", "")) for o in outputs)
    assert "crypto.native.btc" in shown
    assert "paper" in shown


def stub_network(monkeypatch: pytest.MonkeyPatch, coins: Sequence[CoinListItem] = COINS) -> None:
    """Keep a served instance offline: `coins` as CoinGecko's list, and no history fetched.

    `ensure_history` then pins an Instrument as usual and reports nothing fetched and no bars.
    """
    listed = CoinList()
    listed._coins = list(coins)  # pyright: ignore[reportPrivateUsage]
    listed._fetched = time.monotonic()  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr("cointoss.search.COIN_LIST", listed)

    async def nothing_fetched(
        store: Store,
        instrument_id: InstrumentId,
        at: Any,
        *,
        minted: bool,
        refresh: bool,
        lock: Any,
    ) -> HistoryOutcome:
        del store, at, refresh, lock
        return HistoryOutcome(
            instrument_id=instrument_id,
            minted=minted,
            fetched=False,
            bars_written=0,
            first_date=None,
            last_date=None,
            failed={},
        )

    monkeypatch.setattr("cointoss.app.fill_history", nothing_fetched)


def test_the_reconstruct_example_runs_top_to_bottom_and_imports(monkeypatch: pytest.MonkeyPatch):
    """Against the seeded coins, with the server's CoinGecko list and history fetch stubbed.

    BTC closes 101, 102, 103 on days 1 to 3, so 102.4 falls in days 2 and 3 within 1% and is
    nearest day 2. ETH never closes near 50, so its nearest close, day 5's 15, is picked.
    """
    for name in CLIENT_ENV:
        monkeypatch.delenv(name, raising=False)
    stub_network(monkeypatch)
    with instance() as served:
        examples = prepare(served.home) / EXAMPLES_DIR
        (examples / "test.csv").write_text(
            "ticker,source,quantity,cost_per_share\nBTC,coingecko,2,102.4\nETH,coingecko,1,50\n"
        )
        notebook = cast(Any, nbformat.read(examples / RECONSTRUCT, as_version=4))
        params = next(
            i for i, c in enumerate(notebook.cells) if "parameters" in c.metadata.get("tags", [])
        )
        notebook.cells.insert(
            params + 1,
            nbformat.v4.new_code_cell(
                'CSV = Path("test.csv")\n'
                "START, END = dt.date(2024, 3, 1), dt.date(2024, 3, 5)\n"
                "IMPORT = True"
            ),
        )
        monkeypatch.setenv(HOME_ENV, str(served.home))
        NotebookClient(
            notebook,
            timeout=60,
            kernel_name="python3",
            resources={"metadata": {"path": str(examples)}},
        ).execute()

        outputs = [o for c in notebook.cells if c.cell_type == "code" for o in c.outputs]
        assert not [o for o in outputs if o.output_type == "error"]
        written = PortablePortfolio.model_validate_json(
            (examples / "reconstructed-portfolio.json").read_text()
        )
        # The written file imports through the CLI as well, alongside the notebook's own import.
        json_path = str(examples / "reconstructed-portfolio.json")
        args = ["portfolio", "import", json_path, "--name", "via-cli", "--data-dir"]
        assert cli_main([*args, str(served.home)]) == 0
        with Store(served.home / "cointoss.db") as store:
            names = {p.name for p in store.portfolios_of(ADMIN_USER_ID)}
            assert {"reconstructed", "via-cli"} <= names
            imported = next(
                p for p in store.portfolios_of(ADMIN_USER_ID) if p.name == "reconstructed"
            )
            trades = store.trades_of(imported.id)

    assert [(t.instrument.id, t.traded_at.date(), t.quantity, t.cost) for t in written.trades] == [
        ("crypto.native.btc", day(2), 2.0, 204.8),
        ("crypto.native.eth", day(5), 1.0, 50.0),
    ]
    assert all(t.kind is TradeKind.SYNTHETIC for t in written.trades)
    assert "2024-03-02..2024-03-03 (as given)" in (written.trades[0].note or "")
    assert "(nearest close)" in (written.trades[1].note or "")
    assert [(str(t.instrument_id), t.quantity) for t in trades] == [
        ("crypto.native.btc", 2.0),
        ("crypto.native.eth", 1.0),
    ]
