"""`cointoss portfolio` and `cointoss trade`: the CLI as a JSON-RPC client of a running instance.

Each test runs `cointoss init` into a temporary data directory, then serves that instance the way
`wgl start` does -- its `woodglue.yaml`, namespaces and `auth.db` -- from a thread, on the port
`init` was given, so `cointoss.cli.main` reaches it over real HTTP with a real bearer token.
CoinGecko, OpenFIGI and the clock are patched as `tests/test_app_portfolio.py` patches them.
"""

from __future__ import annotations

import asyncio
import io
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

import pytest
import yaml
from tornado.httpserver import HTTPServer
from tornado.testing import bind_unused_port
from woodglue.apps.operation_runner import OperationRunner
from woodglue.apps.server import create_app
from woodglue.apps.system_api import build_system_namespace
from woodglue.auth_store import AuthStore
from woodglue.cli import load_namespaces
from woodglue.config import NamespaceEntry, load_config
from woodglue.mount import MountContext
from woodglue.operations import OperationStore

from cointoss.app import PORTFOLIO_GRANTS, PORTFOLIO_ROLE
from cointoss.cli import main
from cointoss.config import HOME_ENV
from cointoss.portfolio import PORTFOLIO_HELD
from cointoss.sources.openfigi import API_KEY_ENV
from cointoss.store import Store
from tests.test_app_portfolio import DAY1_AT, market
from tests.test_portfolio_stocks import TRADED_AT, markets


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    for name in (HOME_ENV, API_KEY_ENV, "COINTOSS_URL", "COINTOSS_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    with TemporaryDirectory() as tmp:
        yield Path(tmp) / "instance"


def merged(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    """`base` with `extra` merged in: a mapping into the mapping it meets, anything else replacing.

    >>> merged({"a": {"b": 1, "c": 2}, "d": 3}, {"a": {"c": 4}, "e": 5})
    {'a': {'b': 1, 'c': 4}, 'd': 3, 'e': 5}
    """
    out = dict(base)
    for key, value in extra.items():
        met: Any = out.get(key)
        if isinstance(met, dict) and isinstance(value, dict):
            out[key] = merged(cast(dict[str, Any], met), cast(dict[str, Any], value))
        else:
            out[key] = value
    return out


@contextmanager
def serving(
    home: Path, uis: dict[str, Any] | None = None, extra: dict[str, Any] | None = None
) -> Iterator[AuthStore]:
    """`cointoss init` an instance on a free port and serve it from a thread until the block ends.

    `uis` are added to its `woodglue.yaml`; their processes are not started, so woodglue
    answers 503 for one to a viewer it lets through. `extra` is merged into it, a mapping
    into the mapping it meets, so it may add namespaces or Roles.
    """
    sock, port = bind_unused_port()
    assert main(["init", "--data-dir", str(home), "--port", str(port)]) == 0
    if uis or extra:
        woodglue_yaml = home / "woodglue.yaml"
        config = yaml.safe_load(woodglue_yaml.read_text())
        woodglue_yaml.write_text(
            yaml.safe_dump(merged(config, {"uis": uis or {}, **(extra or {})}))
        )
    config = load_config(home)
    auth = AuthStore(home / "auth.db", config.auth.resolved_roles())
    namespaces = load_namespaces(config.namespaces, home)
    loop = asyncio.new_event_loop()
    started = threading.Event()

    def serve() -> None:
        asyncio.set_event_loop(loop)
        # The system namespace and its Operations, mounted as `wgl start` mounts them. The
        # store's SQLite connection is made here, on the thread that serves it.
        ttl = timedelta(hours=config.operations.ttl_hours)
        operations = OperationRunner(OperationStore(home / "operations.db", ttl=ttl))
        system = build_system_namespace(namespaces, None, auth, operations=operations)
        namespaces["system"] = (system, NamespaceEntry(gref="builtin:system", expose_api=True))
        # A mount per namespace, so a node's in-process client reaches the others.
        mounts = {prefix: MountContext(prefix, home) for prefix in namespaces}
        app = create_app(
            namespaces, config=config, mounts=mounts, auth_store=auth, operations=operations
        )
        server = HTTPServer(app)
        server.add_sockets([sock])
        started.set()
        loop.run_forever()
        server.stop()
        loop.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    started.wait()
    try:
        yield auth
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join()


def run(capsys: pytest.CaptureFixture[str], home: Path, *args: str) -> tuple[int, str]:
    capsys.readouterr()
    code = main([*args, "--data-dir", str(home)])
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def test_init_defines_the_portfolio_role(home: Path):
    assert main(["init", "--data-dir", str(home)]) == 0
    assert load_config(home).auth.roles == {PORTFOLIO_ROLE: list(PORTFOLIO_GRANTS)}


def test_init_reports_the_role_missing_from_a_kept_woodglue_yaml(
    home: Path, capsys: pytest.CaptureFixture[str]
):
    assert main(["init", "--data-dir", str(home)]) == 0
    written = yaml.safe_load((home / "woodglue.yaml").read_text())
    del written["auth"]["roles"]
    (home / "woodglue.yaml").write_text(yaml.safe_dump(written))

    code, out = run(capsys, home, "init")

    assert code == 0, out
    assert f"no `{PORTFOLIO_ROLE}` Role" in out
    assert "write cointoss" in out


def test_init_reports_a_portfolio_role_written_before_required_actions(
    home: Path, capsys: pytest.CaptureFixture[str]
):
    assert main(["init", "--data-dir", str(home)]) == 0
    written = yaml.safe_load((home / "woodglue.yaml").read_text())
    written["auth"]["roles"][PORTFOLIO_ROLE] = ["call cointoss", "call cointoss.portfolio"]
    (home / "woodglue.yaml").write_text(yaml.safe_dump(written))

    code, out = run(capsys, home, "init")

    assert code == 0, out
    assert f"the `{PORTFOLIO_ROLE}` Role cannot write portfolios" in out
    assert "write cointoss" in out


def test_create_trade_and_void_against_the_local_instance(
    home: Path, capsys: pytest.CaptureFixture[str]
):
    with serving(home), market(DAY1_AT):
        code, out = run(capsys, home, "portfolio", "create", "main", "--kind", "paper")
        assert (code, out) == (0, "portfolio 1: main (paper), owned by admin\n")

        code, out = run(capsys, home, "trade", "add", "1", "neo", "10", "--cost", "25")
        assert code == 0, out
        assert out == "trade 1: +10 crypto.native.neo at 2026-09-30T00:05:00Z, cost 25 USD\n"

        code, out = run(capsys, home, "trade", "add", "1", "crypto.native.neo", "-2.5")
        assert (code, out.split(":")[0]) == (0, "trade 2")
        assert "-2.5 crypto.native.neo" in out

        code, out = run(capsys, home, "trade", "void", "1")
        assert (code, out) == (0, "trade 1: voided at 2026-09-30T00:05:00Z\n")

        code, out = run(capsys, home, "trade", "void", "1")
        assert code == 1
        assert out.startswith("cointoss trade: ") and "voided" in out
        assert len(out.splitlines()) == 1

    with Store(home / "cointoss.db") as store:
        assert [t.voided for t in store.trades_of(1)] == [True, False]
        assert "crypto.native.neo" in store.require_universe(PORTFOLIO_HELD).parameters.inclusions


def test_list_prints_each_portfolio_you_own(home: Path, capsys: pytest.CaptureFixture[str]):
    with serving(home):
        assert run(capsys, home, "portfolio", "list") == (0, "no portfolios\n")
        assert run(capsys, home, "portfolio", "create", "main", "--custodian", "Kraken")[0] == 0
        assert run(capsys, home, "portfolio", "create", "side", "--kind", "paper")[0] == 0

        code, out = run(capsys, home, "portfolio", "list")
        assert (code, out) == (
            0,
            "portfolio 1: main (real), at Kraken\nportfolio 2: side (paper)\n",
        )


def test_export_writes_the_portfolio_as_json_to_stdout_or_a_file(
    home: Path, capsys: pytest.CaptureFixture[str]
):
    with serving(home), market(DAY1_AT):
        assert run(capsys, home, "portfolio", "create", "main", "--kind", "paper")[0] == 0
        assert run(capsys, home, "trade", "add", "1", "neo", "10", "--cost", "25")[0] == 0

        code, out = run(capsys, home, "portfolio", "export", "1")
        assert code == 0, out
        exported = json.loads(out)
        assert exported["portfolio"] == {"name": "main", "kind": "paper", "custodian": None}
        (trade,) = exported["trades"]
        assert trade["instrument"]["id"] == "crypto.native.neo"
        assert (trade["quantity"], trade["cost"]) == (10.0, 25.0)
        assert "note" not in trade

        target = home / "exports" / "main.json"
        code, out = run(capsys, home, "portfolio", "export", "1", "--out", str(target))
        assert (code, out) == (0, f"portfolio 1: 1 trade written to {target}\n")
        assert json.loads(target.read_text()) == exported

        code, out = run(capsys, home, "portfolio", "export", "2")
        assert code == 1
        assert out == "cointoss portfolio: no portfolio 2 of yours\n"


def test_import_reads_a_file_or_stdin_and_reports_each_remapping(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    portable = {
        "cointoss_portfolio_version": 1,
        "portfolio": {"name": "moved", "kind": "paper"},
        "trades": [
            {
                "instrument": {"id": "crypto.native.neo_2", "symbol": "NEO", "source": "coingecko"},
                "traded_at": "2026-09-29T15:00:00+00:00",
                "quantity": 10.0,
                "kind": "real",
            }
        ],
    }
    path = home.parent / "moved.json"
    path.write_text(json.dumps(portable))
    with serving(home), market(DAY1_AT):
        code, out = run(capsys, home, "portfolio", "import", str(path))
        assert code == 0, out
        assert out == (
            "portfolio 1: moved (paper), 1 trade imported\n"
            "  crypto.native.neo_2 -> crypto.native.neo\n"
        )

        code, out = run(capsys, home, "portfolio", "import", str(path))
        assert (code, out) == (1, f"cointoss portfolio: {_held('moved')}\n")

        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(portable)))
        code, out = run(capsys, home, "portfolio", "import", "-", "--name", "copy")
        assert code == 0, out
        assert out.startswith("portfolio 2: copy (paper), 1 trade imported\n")

        code, out = run(capsys, home, "portfolio", "import", str(home / "missing.json"))
        assert code == 1
        assert out.startswith(f"cointoss portfolio: {home / 'missing.json'}: ")
        path.write_text("{not json")
        code, out = run(capsys, home, "portfolio", "import", str(path))
        assert code == 1
        assert out.startswith(f"cointoss portfolio: {path}: not JSON")

    with Store(home / "cointoss.db") as store:
        assert [p.name for p in store.portfolios_of("admin")] == ["copy", "moved"]


def _held(name: str) -> str:
    return f"admin already holds a portfolio named {name!r}"


def test_trade_add_pins_a_yahoo_ticker_and_holds_the_stock(
    home: Path, capsys: pytest.CaptureFixture[str]
):
    with serving(home), markets(TRADED_AT):
        assert run(capsys, home, "portfolio", "create", "main", "--kind", "paper")[0] == 0

        code, out = run(capsys, home, "trade", "add", "1", "BRK-B", "3", "--source", "yahoo")

    assert code == 0, out
    assert out.startswith("trade 1: +3 stock.us.brk-b at ")
    with Store(home / "cointoss.db") as store:
        assert "stock.us.brk-b" in store.require_universe(PORTFOLIO_HELD).parameters.inclusions


def test_a_token_without_the_role_is_refused_in_one_line(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    with serving(home) as auth, market(DAY1_AT):
        auth.ensure_admin_token()
        explorer = auth.delegate(auth.create_session("admin"), "explore", ["call cointoss"])
        url = f"http://127.0.0.1:{load_config(home).port}"
        monkeypatch.setenv("COINTOSS_URL", url)

        code, out = run(capsys, home, "portfolio", "create", "main", f"--token={explorer}")

    assert code == 1
    assert out == ("cointoss portfolio: Forbidden: requires 'write' on 'cointoss'\n")
    with Store(home / "cointoss.db") as store:
        assert store.portfolios_of("admin") == []


@pytest.mark.parametrize("by_env", [False, True], ids=["option", "env"])
def test_a_token_starting_with_a_dash_reaches_the_server(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, by_env: bool
):
    # A token is random base64url, so about one in 64 starts with `-`.
    token = "-" + "x" * 42
    with serving(home):
        if by_env:
            monkeypatch.setenv("COINTOSS_TOKEN", token)
            code, out = run(capsys, home, "portfolio", "create", "main")
        else:
            code, out = run(capsys, home, "portfolio", "create", "main", f"--token={token}")

    assert code == 1
    # Refused by the server, not by argparse, which would read the token as an option.
    assert (
        out
        == "cointoss portfolio: Unauthorized; give --token=TOKEN, or `wgl login` to the server\n"
    )


def test_an_unreachable_server_is_one_line(home: Path, capsys: pytest.CaptureFixture[str]):
    sock, port = bind_unused_port()
    sock.close()
    code, out = run(
        capsys, home, "trade", "void", "1", "--url", f"http://127.0.0.1:{port}", "--token=x"
    )
    assert code == 1
    assert out.startswith(f"cointoss trade: http://127.0.0.1:{port}: ")
    assert len(out.splitlines()) == 1


def test_without_an_instance_or_a_url_it_says_how_to_name_one(
    home: Path, capsys: pytest.CaptureFixture[str]
):
    code, out = run(capsys, home, "portfolio", "create", "main")
    assert code == 1
    assert "--url" in out
