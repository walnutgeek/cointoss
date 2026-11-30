"""`cointoss.notebook`: JupyterLab as woodglue's `notebook` UI, and the starter notebook.

The launcher is checked up to the `exec` of JupyterLab, which is patched out. The starter
notebook runs top to bottom in a real kernel against an instance served from a thread
(`tests.test_client.instance`), finding it through `$COINTOSS_HOME` as a kernel under the
launcher does. Nothing leaves the loopback interface.
"""

from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest.mock import patch

import nbformat
import pytest
import yaml
from nbclient import NotebookClient
from woodglue.apps.ui_process import ui_command
from woodglue.config import UiEntry, load_config

from cointoss.cli import main as cli_main
from cointoss.client import Client
from cointoss.config import HOME_ENV
from cointoss.notebook import (
    NOTEBOOK_UI,
    NOTEBOOKS_DIR,
    STARTER,
    main,
    prepare,
    ui_entry,
)
from cointoss.store import Store
from cointoss.universe import UniverseDefinition, UniverseParameters
from tests.test_client import CLIENT_ENV, instance
from tests.test_datasets import day


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    for name in CLIENT_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("cointoss.cli.streamlit_installed", lambda: False)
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
