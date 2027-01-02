"""The `cointoss` command: set up an instance, sweep by hand, check on it, and back it up.

    cointoss init     [--data-dir D] [--systemd [--unit NAME]] [--port N] [--schedule CRON]
                                                   create the instance, idempotently
    cointoss sweep    [--data-dir D] [--force]
    cointoss backfill [--data-dir D] [--days N]    fill dates with no stored bar, stocks too
    cointoss sweep-stocks [--data-dir D] [--force] evaluate yahoo-industries for the last session
    cointoss status   [--data-dir D]
    cointoss token    [--data-dir D]               print the JSON-RPC bearer token
    cointoss backup   [--data-dir D] DEST          copy the database and configs into DEST
    cointoss restore  [--data-dir D] SRC           copy a backup into a stopped instance
    cointoss portfolio create NAME [--kind K] [--custodian C]       [--url U] [--token=T]
    cointoss portfolio list                                         [--url U] [--token=T]
    cointoss portfolio export PORTFOLIO [--out PATH]                [--url U] [--token=T]
    cointoss portfolio import PATH|- [--name NAME]                  [--url U] [--token=T]
    cointoss trade add PORTFOLIO INSTRUMENT QUANTITY [--cost USD] [--at TIME] [--kind K]
                       [--note N] [--source S] [--coingecko-id ID]  [--url U] [--token=T]
    cointoss trade void TRADE                                       [--url U] [--token=T]

The data directory is `--data-dir`, else `$COINTOSS_HOME`, else `~/.local/share/cointoss`
(`cointoss.config.resolve_data_dir`). It holds `cointoss.db`, `cointoss.yaml`, `woodglue.yaml`
and woodglue's own stores (`auth.db`, `mounts/`, and `wgl.log` when not under systemd).

`init` writes each config only when it is missing, so an edited one is never overwritten, then
validates both, so a re-run doubles as a config check. The `woodglue.yaml` it writes does not
name the data directory: the fragment takes woodglue's own (`wgl --data D`), so `wgl --data D
start` from a shell serves the same store the unit does, and a copied instance serves its own.
The unit also sets `COINTOSS_HOME`, for any `cointoss` command run under it.

When Streamlit is installed (the `ui` extra), a new `woodglue.yaml` also serves the Dataset
explorer as `uis.explore`, naming the absolute path of `cointoss/explorer_app.py` in this
install, since woodglue resolves a relative `app` against the data directory. woodglue runs it
with its own Python, which is this environment's. A kept `woodglue.yaml` without it is reported
with the entry to add, as a differing port is.

JupyterLab (`cointoss.notebook`, the `notebook` extra) is never added: when it is installed
and `woodglue.yaml` has no `uis.notebook`, `init` prints the entry to add by hand; when it is
configured, `init` warns of a Role other than `admin` that may view it, or auth turned off.

Extensions (`cointoss.extension`, ADR-0012) are never added either: `init` lists each installed
one, prints the `namespaces`, `uis` and suggested `auth.roles` entries a kept or new
`woodglue.yaml` lacks for it, and warns of an Extension UI that no Role but `admin` may open
with the Grants it needs. An Extension whose entry point does not load is reported and skipped.

A second instance on the same host, such as a dev checkout beside an installed one, takes its
own `--data-dir`, `--unit` and `--port`. Each unit names its own virtualenv's `bin`, which is why
it is a plain unit per instance rather than a `cointoss@.service` template.

A sweep missed while the server was down is caught up by lythonic when the server starts: a
schedule trigger that missed its last firing fires once on start, so the unit needs no catch-up
step of its own.

`sweep` calls the fragment's own `sweep` node, so a manual run follows exactly the scheduled
run's idempotency rule and takes the same lock, but without waiting for it. It records
CoinGecko's current listing for today (UTC), so it has no date to choose; a missed past day is
history backfill: `backfill` calls the fragment's `backfill` node, waiting for the sweep lock
before each write as the scheduled one does, and fills stock bars as the stock sweep does.
`sweep-stocks` calls the fragment's `stock_sweep` node the same way: it evaluates
`yahoo-industries` for the latest US session closed and fetches the stocks' bars, and waits for
the sweep lock before its writes. `init` reports a kept `woodglue.yaml` that lacks the
`backfill` or `stock_sweep` trigger, with the entry to add.

`backup` and `restore` are described in `cointoss.backup`. `backup` runs beside a serving
instance and waits for a sweep in progress; `restore` refuses while the server for its data
directory runs, and checks the backup's configs as `init` checks an instance's before writing
anything. It leaves `auth.db` alone: `cointoss init` afterwards creates a token if there is none.

`portfolio` and `trade` are JSON-RPC clients of a running server rather than writers of the
local store, so they work the same from another machine on the tailnet, calling int, and run
as whoever the token names: that User owns what they create. They call the fragment's
`create_portfolio`, `list_portfolios`, `add_trade`, `void_trade`, `export_portfolio` and
`import_portfolio` (see `cointoss.app` for the Role they need). `portfolio export` writes the Portable Portfolio
(`cointoss.portable`) as JSON to stdout, or to `--out`; `portfolio import` reads one from a file,
or stdin for `-`, into a new Portfolio, and lists each Instrument Id the server remapped.
The server is `--url`, else `$COINTOSS_URL`, else the local instance's own `woodglue.yaml`; the
token is `--token`, else `$COINTOSS_TOKEN`, else the local instance's admin token when calling
it, else the one `wgl login URL` stored. `init` writes the `portfolio` Role into a new
`woodglue.yaml`, and reports a kept one that lacks it.

Expected failures -- a config that does not load, a sweep already running, a missing store --
are turned into `CliError` where they arise and reported as one line. Anything else is a bug
and keeps its traceback.

The CLI uses argparse rather than lythonic's `ActionTree`, which derives option names from
Python parameter names (`--data_dir`) and takes root options only before the subcommand.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import importlib.util
import json
import logging
import os
import string
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path
from string import Template
from typing import Any, NamedTuple, TypeVar

import yaml
from croniter import CroniterError, croniter
from lythonic.compose.engine import resolve_file
from pydantic import ValidationError
from pydantic_core import to_jsonable_python
from ruamel.yaml import YAMLError as WoodglueYAMLError
from tornado.httpclient import HTTPClientError
from woodglue.access import ADMIN_ROLE, Action, allows
from woodglue.auth_store import AuthStore
from woodglue.client import WoodglueClient
from woodglue.config import CONFIG_FILENAME as WOODGLUE_CONFIG
from woodglue.config import WoodglueConfig, is_package_ref, load_config, package_path
from woodglue.rpc_errors import WoodglueRpcError

from cointoss.app import (
    BACKFILL_NODE,
    BACKFILL_TRIGGER,
    DEFAULT_BACKFILL_SCHEDULE,
    DEFAULT_STOCK_SWEEP_SCHEDULE,
    DEFAULT_SWEEP_SCHEDULE,
    NAMESPACE,
    PORTFOLIO_GRANTS,
    PORTFOLIO_ROLE,
    STOCK_SWEEP_NODE,
    STOCK_SWEEP_TRIGGER,
    SWEEP_TRIGGER,
    CointossApp,
    ImportOutcome,
    NotInitialized,
    SweepInProgress,
    fragment_entry,
    fragment_schedule,
    one_line,
    utc_today,
    utcnow,
)
from cointoss.backfill import DEFAULT_DAYS as BACKFILL_DAYS
from cointoss.backfill import MIN_DAYS as BACKFILL_MIN_DAYS
from cointoss.backup import CONFIGS, BackupError, read_manifest, restore, take
from cointoss.config import (
    CONFIG_FILENAME,
    ConfigError,
    Settings,
    ensure_universes,
    resolve_data_dir,
)
from cointoss.extension import ExtensionError, discover, missing_config, uncovered_uis
from cointoss.instrument import InstrumentId, Source
from cointoss.notebook import NOTEBOOK_UI, jupyterlab_installed
from cointoss.notebook import ui_entry as notebook_ui_entry
from cointoss.portable import PortablePortfolio
from cointoss.portfolio import PORTFOLIO_HELD, Portfolio, PortfolioKind, Trade, TradeKind
from cointoss.prices import as_utc
from cointoss.sources.coingecko import MARKET_CHART_MAX_DAYS
from cointoss.stock_bars import StockBarsReport
from cointoss.stocks import YAHOO_INDUSTRIES, session_date
from cointoss.store import Store, UnknownUniverse
from cointoss.universe import UniverseError

__all__ = ["CliError", "Endpoint", "main", "render_unit", "resolve_endpoint", "user_unit_dir"]

R = TypeVar("R")

UNIT_TEMPLATE = "cointoss.service"
DEFAULT_UNIT = "cointoss"
DEFAULT_PORT = 5321
URL_ENV = "COINTOSS_URL"
TOKEN_ENV = "COINTOSS_TOKEN"
EXPLORE_UI = "explore"
EXPLORER_SCRIPT = Path(__file__).with_name("explorer_app.py")
UNIT_NAME_CHARS = frozenset(string.ascii_letters + string.digits + "_.-")


class CliError(Exception):
    """A failure reported as one line on stderr, with a non-zero exit."""


def user_unit_dir() -> Path:
    """Where `systemd --user` looks for units the user installed."""
    config_home = os.environ.get("XDG_CONFIG_HOME")
    base = Path(config_home) if config_home else Path.home() / ".config"
    return base / "systemd" / "user"


def render_unit(*, bin_dir: Path, data_dir: Path, unit: str = DEFAULT_UNIT) -> str:
    """The shipped `cointoss.service` template with this install's paths and unit name filled in.

    systemd splits `Exec*=` lines on whitespace, so a path containing any is refused rather than
    quoted into a unit that might still be misread. A `%` is doubled, since systemd would read
    it as the start of a specifier.
    """
    paths = {"bin_dir": bin_dir, "data_dir": data_dir}
    for path in paths.values():
        if any(c.isspace() for c in str(path)):
            raise ValueError(f"path contains whitespace, not supported in the unit: {path}")
    template = files("cointoss").joinpath(UNIT_TEMPLATE).read_text()
    # The template's header explains the placeholders, which are gone once filled in.
    body = template[template.index("\n[Unit]") + 1 :]
    header = (
        "# Written by `cointoss init --systemd` from the template cointoss/cointoss.service.\n\n"
    )
    escaped = {name: str(path).replace("%", "%%") for name, path in paths.items()}
    return header + Template(body).substitute(escaped, unit=unit)


def check_unit_name(name: str) -> None:
    """Refuse a unit name that is not a plain one, installed as `NAME.service`.

    >>> check_unit_name("cointoss-dev")
    >>> check_unit_name("x.service")
    Traceback (most recent call last):
    ...
    cointoss.cli.CliError: --unit 'x.service': give the name without .service
    """
    if not name or not set(name) <= UNIT_NAME_CHARS:
        raise CliError(f"--unit {name!r}: use only letters, digits, '_', '.' and '-'")
    if name.endswith(".service"):
        raise CliError(f"--unit {name!r}: give the name without .service")


def check_schedule(schedule: str) -> None:
    """Refuse anything but a 5-field cron expression, read as UTC by lythonic's trigger, that fires.

    >>> check_schedule("0 0 30 2 *")
    Traceback (most recent call last):
    ...
    cointoss.cli.CliError: --schedule '0 0 30 2 *': never fires
    """
    if len(schedule.split()) != 5 or not croniter.is_valid(schedule):
        raise CliError(f"--schedule {schedule!r}: not a 5-field cron expression")
    # A valid expression can still name no real day, such as 30 February.
    try:
        first_daily_firing(schedule)
    except CroniterError as exc:
        raise CliError(f"--schedule {schedule!r}: never fires") from exc


def first_daily_firing(schedule: str) -> dt.timedelta:
    """How long after 00:00 UTC a cron schedule first fires on a day it fires at all.

    The hour and minute fields do not depend on the day, so any day's first firing will do.

    >>> first_daily_firing("5 0 * * *")
    datetime.timedelta(seconds=300)
    >>> first_daily_firing("30 1,12 * * 1")
    datetime.timedelta(seconds=5400)
    """
    fired = croniter(schedule, -1).get_next(float)
    return dt.timedelta(seconds=fired % 86400)


def streamlit_installed() -> bool:
    """Whether this environment, the one woodglue runs a Streamlit UI with, has Streamlit."""
    return importlib.util.find_spec("streamlit") is not None


def explorer_ui() -> dict[str, Any]:
    """The `uis.explore` entry serving this install's Dataset explorer.

    Its only Grant is `call` on the cointoss namespace, so whoever views it, the app can do no
    more than call cointoss's read nodes: woodglue exposes only `api` nodes over JSON-RPC, so
    the sweep is not callable, and firing its trigger needs a `trigger` Grant. The portfolio
    writes are `api` nodes but require `cointoss.app.WRITE_ACTION`, which no `call` Grant
    reaches.
    """
    return {
        "kind": "streamlit",
        "app": str(EXPLORER_SCRIPT),
        "label": "Explore",
        "grants": [f"call {NAMESPACE}"],
    }


def auth_roles() -> dict[str, list[str]]:
    """The Roles a new `woodglue.yaml` defines: `portfolio`, for Users who record their trades.

    The built-in `admin` Role, whose token `cointoss token` prints, needs no definition. Only a
    `write cointoss` Grant reaches the portfolio writes, so a reader's Role may use any `call`
    pattern.
    """
    return {PORTFOLIO_ROLE: list(PORTFOLIO_GRANTS)}


def woodglue_config(
    *, port: int = DEFAULT_PORT, schedule: str = DEFAULT_SWEEP_SCHEDULE, explorer: bool = False
) -> dict[str, Any]:
    """The `woodglue.yaml` a new instance starts from: the cointoss namespace, local, with auth.

    With `explorer`, it also serves the Dataset explorer at `/ui/explore/`.
    """
    config: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": port,
        "auth": {"enabled": True, "roles": auth_roles()},
        "namespaces": {
            NAMESPACE: {
                "expose_api": True,
                "run_engine": True,
                "entries": [fragment_entry(schedule=schedule)],
            }
        },
    }
    if explorer:
        config["uis"] = {EXPLORE_UI: explorer_ui()}
    return config


def _namespace_entries(config: WoodglueConfig) -> list[dict[str, Any]]:
    """The entries a loaded `woodglue.yaml` gives the cointoss namespace, if it has one."""
    namespace = config.namespaces.get(NAMESPACE)
    return (namespace.entries or []) if namespace else []


def _sweep_schedule(config: WoodglueConfig) -> str | None:
    """The `daily_sweep` schedule a loaded `woodglue.yaml` gives the cointoss fragment, if any."""
    for entry in _namespace_entries(config):
        if (schedule := fragment_schedule(entry)) is not None:
            return schedule
    return None


def _scheduled(config: WoodglueConfig, node: str, trigger: str) -> bool:
    """Whether a loaded `woodglue.yaml` gives the cointoss fragment's `node` its `trigger`."""
    return any(
        fragment_schedule(entry, node, trigger) is not None for entry in _namespace_entries(config)
    )


def cointoss_config() -> dict[str, Any]:
    """The `cointoss.yaml` a new instance starts from: the default universes and listing width."""
    defaults = Settings(data_dir=Path("."))
    return {
        "top_n": defaults.top_n,
        "bar_window_hours": defaults.bar_window_hours,
        "universes": [declared.model_dump() for declared in defaults.universes],
    }


def _write_new(path: Path, text: str) -> bool:
    """Write `text` to `path` unless it exists; whether it was written."""
    try:
        with path.open("x") as f:
            f.write(text)
    except FileExistsError:
        return False
    return True


def _yaml(header: str, content: dict[str, Any]) -> str:
    return header + yaml.safe_dump(content, sort_keys=False)


def _load_woodglue(data_dir: Path) -> WoodglueConfig:
    try:
        return load_config(data_dir)
    except FileNotFoundError as exc:
        raise CliError(f"{exc}; run `cointoss init` first") from exc
    except (ValidationError, WoodglueYAMLError) as exc:
        raise CliError(f"{data_dir / WOODGLUE_CONFIG}: {one_line(exc, whole='config')}") from exc


def _auth_store(data_dir: Path, config: WoodglueConfig) -> AuthStore | None:
    """The token database woodglue will use, or None when auth is off."""
    if not config.auth.enabled:
        return None
    auth_db = resolve_file(data_dir, config.storage.auth_db, "auth.db")
    return AuthStore(auth_db, config.auth.resolved_roles())


@contextmanager
def _loading_settings(data_dir: Path) -> Iterator[None]:
    """Report a `cointoss.yaml` that does not load as a `CliError`."""
    try:
        yield
    except (ValidationError, ConfigError, UniverseError, yaml.YAMLError) as exc:
        raise CliError(f"{data_dir / CONFIG_FILENAME}: {one_line(exc, whole='config')}") from exc


def _settings(data_dir: Path) -> Settings:
    with _loading_settings(data_dir):
        return Settings.load(data_dir)


def _bin_dir() -> Path:
    """The bin directory of the environment running this command, holding `wgl` and `cointoss`."""
    bin_dir = Path(sys.executable).parent
    missing = [name for name in ("wgl", "cointoss") if not (bin_dir / name).exists()]
    if missing:
        raise CliError(f"{', '.join(missing)} not found in {bin_dir}; run from the project venv")
    return bin_dir


def cmd_init(
    data_dir: Path,
    systemd: bool,
    *,
    unit: str | None = None,
    port: int | None = None,
    schedule: str | None = None,
) -> None:
    """Create or check the instance; `port` and `schedule` apply to a new `woodglue.yaml` only.

    Every option is checked before anything is written.
    """
    if unit is not None:
        if not systemd:
            raise CliError("--unit names the systemd unit; give it with --systemd")
        check_unit_name(unit)
    if port is not None and not 0 < port < 65536:
        raise CliError(f"--port {port}: not a TCP port")
    if schedule is not None:
        check_schedule(schedule)

    data_dir.mkdir(parents=True, exist_ok=True)
    print(f"data dir: {data_dir}")

    written = _write_new(
        data_dir / CONFIG_FILENAME,
        _yaml(
            "# cointoss: declared universes and how wide a listing each sweep fetches.\n",
            cointoss_config(),
        ),
    )
    print(f"{CONFIG_FILENAME}: {'created' if written else 'kept'}")
    settings = _settings(data_dir)

    explorer = streamlit_installed()
    written = _write_new(
        data_dir / WOODGLUE_CONFIG,
        _yaml(
            "# woodglue: serves the cointoss namespace and runs its sweep, backfill and stock "
            "sweep triggers.\n",
            woodglue_config(
                port=DEFAULT_PORT if port is None else port,
                schedule=schedule or DEFAULT_SWEEP_SCHEDULE,
                explorer=explorer,
            ),
        ),
    )
    print(f"{WOODGLUE_CONFIG}: {'created' if written else 'kept'}")
    config = _load_woodglue(data_dir)
    auth = _auth_store(data_dir, config)
    if not written:
        _report_differences(config, port=port, schedule=schedule)
    elif schedule is not None:
        _warn_after_bar_window(schedule, settings.bar_window)
    _report_trigger(
        config, BACKFILL_NODE, BACKFILL_TRIGGER, DEFAULT_BACKFILL_SCHEDULE, "backfill daily"
    )
    _report_trigger(
        config,
        STOCK_SWEEP_NODE,
        STOCK_SWEEP_TRIGGER,
        DEFAULT_STOCK_SWEEP_SCHEDULE,
        "sweep stocks after each US close",
    )
    _report_explorer(data_dir, config, installed=explorer)
    _report_notebook(config, installed=jupyterlab_installed())
    _report_portfolio_role(config)
    _report_extensions(config)

    with Store(settings.db_path) as store:
        for reconciled in ensure_universes(store, settings.universes, utc_today()):
            print(f"universe {reconciled.name}: {reconciled.outcome} (rev {reconciled.revision})")
    print(f"database: {settings.db_path}")

    if auth is None:
        print("auth: disabled in woodglue.yaml")
    else:
        created = not auth.admin_tokens()
        auth.ensure_admin_token()
        print(f"auth token: {'created' if created else 'exists'}; `cointoss token` prints it")

    if systemd:
        _install_unit(data_dir, unit or DEFAULT_UNIT)


def _report_differences(config: WoodglueConfig, *, port: int | None, schedule: str | None) -> None:
    """Say which requested values a kept `woodglue.yaml` does not have; it is never rewritten."""
    fix = "edit it, or remove it to regenerate"
    if port is not None and config.port != port:
        print(f"{WOODGLUE_CONFIG}: port {config.port} differs from --port {port}; {fix}")
    configured = _sweep_schedule(config)
    if schedule is not None and (configured or "").split() != schedule.split():
        print(
            f"{WOODGLUE_CONFIG}: {SWEEP_TRIGGER} schedule {configured!r} differs from "
            f"--schedule {schedule!r}; {fix}"
        )


def _report_trigger(
    config: WoodglueConfig, node: str, trigger: str, schedule: str, purpose: str
) -> None:
    """Say what to add when `woodglue.yaml` does not schedule `node` by `trigger`."""
    if _scheduled(config, node, trigger):
        return
    print(
        f"{WOODGLUE_CONFIG}: no {trigger} trigger; to {purpose}, add to the "
        "cointoss fragment entry's `configs`:"
    )
    _print_snippet({node: {"triggers": [{"name": trigger, "schedule": schedule}]}})


def _report_portfolio_role(config: WoodglueConfig) -> None:
    """Say what to add when a kept `woodglue.yaml` has no `portfolio` Role that can write.

    Without it only the admin token can write portfolios, so it is reported rather than refused.
    A Role written before v0.0.5 grants `call cointoss.portfolio`, which reaches nothing now.
    """
    if not config.auth.enabled:
        return
    grants = config.auth.roles.get(PORTFOLIO_ROLE)
    if grants is None:
        print(f"{WOODGLUE_CONFIG}: no `{PORTFOLIO_ROLE}` Role; for Users who record trades, add:")
    elif not set(PORTFOLIO_GRANTS) <= set(grants):
        print(
            f"{WOODGLUE_CONFIG}: the `{PORTFOLIO_ROLE}` Role cannot write portfolios; replace it with:"
        )
    else:
        return
    _print_snippet({"auth": {"roles": auth_roles()}})


def _print_snippet(content: dict[str, Any]) -> None:
    """Print `content` as YAML indented under the line before, for the user to add."""
    snippet = yaml.safe_dump(content, sort_keys=False)
    print("".join(f"  {line}" for line in snippet.splitlines(keepends=True)), end="")


def _ui_app_exists(data_dir: Path, app: str) -> bool:
    """Whether a UI's `app`, a path under `data_dir` or a `package:` reference, is a file."""
    if not is_package_ref(app):
        return (data_dir / app).exists()
    try:
        package_path(app, directory=False)
    except ValueError:
        return False
    return True


def _report_explorer(data_dir: Path, config: WoodglueConfig, *, installed: bool) -> None:
    """Say whether `woodglue.yaml` serves the explorer, and what to change if it cannot."""
    entry = config.uis.get(EXPLORE_UI)
    if entry is None:
        if not installed:
            print("explorer: not served; install the `ui` extra (Streamlit) to have it")
            return
        print(f"{WOODGLUE_CONFIG}: no `{EXPLORE_UI}` UI; to serve the explorer, add:")
        _print_snippet({"uis": {EXPLORE_UI: explorer_ui()}})
    elif not installed:
        print(
            f"{WOODGLUE_CONFIG}: uis.{EXPLORE_UI} is configured but Streamlit is not installed "
            "here; install the `ui` extra or remove the UI"
        )
    elif entry.app is not None and not _ui_app_exists(data_dir, entry.app):
        print(
            f"{WOODGLUE_CONFIG}: uis.{EXPLORE_UI} app {entry.app} does not exist; "
            f"this install's is {EXPLORER_SCRIPT}; edit it"
        )
    else:
        print(f"explorer: /ui/{EXPLORE_UI}/")


def _report_notebook(config: WoodglueConfig, *, installed: bool) -> None:
    """Say whether `woodglue.yaml` serves JupyterLab, and what is unsafe or broken about it.

    Never added by `init`, since a kernel runs any code as the service user: with JupyterLab
    installed and no entry, the entry is printed to add by hand. A Role other than `admin` that
    may view it, or auth turned off, is reported.
    """
    entry = config.uis.get(NOTEBOOK_UI)
    if entry is None:
        if installed:
            print(
                f"notebook: not served; to serve JupyterLab to the admin at /ui/{NOTEBOOK_UI}/, "
                "add to woodglue.yaml:"
            )
            _print_snippet({"uis": {NOTEBOOK_UI: notebook_ui_entry()}})
        return
    if not installed:
        print(
            f"{WOODGLUE_CONFIG}: uis.{NOTEBOOK_UI} is configured but JupyterLab is not installed "
            "here; install the `notebook` extra or remove the UI"
        )
        return
    if entry.command and not Path(entry.command[0]).exists():
        print(
            f"{WOODGLUE_CONFIG}: uis.{NOTEBOOK_UI} runs {entry.command[0]}, which does not exist; "
            f"this install's Python is {sys.executable}; edit it"
        )
        return
    if not config.auth.enabled:
        print(
            f"warning: {WOODGLUE_CONFIG}: auth is disabled, so anyone reaching the server can run "
            f"code in uis.{NOTEBOOK_UI}",
            file=sys.stderr,
        )
    elif viewers := [
        role
        for role, grants in config.auth.resolved_roles().items()
        if role != ADMIN_ROLE and allows(grants, Action.view, f"ui:{NOTEBOOK_UI}")
    ]:
        print(
            f"warning: {WOODGLUE_CONFIG}: Role {', '.join(viewers)} may view uis.{NOTEBOOK_UI}, "
            "which runs code as the service user; keep it to admin",
            file=sys.stderr,
        )
    print(f"notebook: /ui/{NOTEBOOK_UI}/")


def _report_extensions(config: WoodglueConfig) -> None:
    """List the installed Extensions, with what to add for each and the Roles it lacks."""

    def broken(exc: ExtensionError) -> None:
        print(f"warning: {exc}; skipped", file=sys.stderr)

    for extension in discover(on_error=broken):
        label = f"extension {extension.name} ({extension.summary.rstrip('.')})"
        snippet = missing_config(extension, config)
        if snippet:
            print(f"{label}: not configured; to enable it, add to {WOODGLUE_CONFIG}:")
            _print_snippet(snippet)
        else:
            print(f"{label}: configured")
        for ui, needed in uncovered_uis(extension, config).items():
            print(
                f"warning: {WOODGLUE_CONFIG}: no Role but admin may open uis.{ui}; "
                f"it needs {', '.join(needed)}",
                file=sys.stderr,
            )


def _warn_after_bar_window(schedule: str, bar_window: dt.timedelta) -> None:
    """Warn when the sweep would first fire too late in the day to write the day's bars."""
    first = first_daily_firing(schedule)
    if first > bar_window:
        at = (dt.datetime.min + first).strftime("%H:%M")
        print(
            f"warning: --schedule {schedule!r} first fires at {at} UTC, after the "
            f"{bar_window} bar window; sweeps then record membership but no bars",
            file=sys.stderr,
        )


def _install_unit(data_dir: Path, name: str) -> None:
    try:
        unit = render_unit(bin_dir=_bin_dir(), data_dir=data_dir, unit=name)
    except ValueError as exc:
        raise CliError(f"unit not written: {exc}") from exc
    unit_dir = user_unit_dir()
    unit_dir.mkdir(parents=True, exist_ok=True)
    path = unit_dir / f"{name}.service"
    if _write_new(path, unit):
        print(f"unit: created {path}")
    elif path.read_text() == unit:
        print(f"unit: kept {path}")
    else:
        print(f"unit: kept {path}, which differs from this install's; remove it to regenerate")
    print("to start it now and at every login:")
    print(f"  systemctl --user daemon-reload && systemctl --user enable --now {name}")
    print("to keep it running while logged out:")
    print("  loginctl enable-linger $USER")


def cmd_sweep(data_dir: Path, force: bool) -> int:
    with _loading_settings(data_dir):
        app = CointossApp(str(data_dir))
    try:
        outcome = asyncio.run(app.sweep(force=force, wait=0))
    except SweepInProgress as exc:
        raise CliError(f"{exc}; not sweeping") from exc
    if outcome.report is None:
        print(f"sweep {outcome.day}: already swept")
        return 0
    report = outcome.report
    print(
        f"sweep {outcome.day} at {report.at.isoformat()}: listed {report.listed}, "
        f"{report.bars} bars, {report.bars_kept} kept, {report.restatements} restatements, "
        f"{len(report.skipped)} skipped"
    )
    if report.bars_skipped_late:
        print("  no bars: swept after the bar window; the day's bars are left for a backfill")
    for run in report.runs:
        print(f"  {run.definition}: {run.outcome}, +{run.n_admitted} -{run.n_dropped}")
    for name, why in sorted(report.failed.items()):
        print(f"  {name}: FAILED {why}")
    return 1 if report.failed else 0


def cmd_backfill(data_dir: Path, days: int) -> int:
    with _loading_settings(data_dir):
        app = CointossApp(str(data_dir))
    try:
        report = asyncio.run(app.backfill(days=days))
    except (NotInitialized, ValueError) as exc:
        raise CliError(str(exc)) from exc
    except SweepInProgress as exc:
        raise CliError(f"{exc}; backfill stopped") from exc
    print(
        f"backfill {report.at.date()} over {report.days} days: {report.targets} coins, "
        f"{report.coingecko_bars} CoinGecko bars, {report.yahoo_bars} Yahoo bars"
    )
    _print_stock_bars(report.stocks)
    for instrument_id in report.paired:
        print(f"  {instrument_id}: paired with Yahoo")
    failed = {i: "; ".join(by_source.values()) for i, by_source in report.failed.items()}
    for label, why_by_id in (
        ("rejected", report.rejected),
        ("FAILED", failed),
        ("skipped", report.skipped),
    ):
        for instrument_id, why in sorted(why_by_id.items()):
            print(f"  {instrument_id}: {label} {why}")
    _print_invalid_bars(report.invalid_bars)
    return 0


def cmd_sweep_stocks(data_dir: Path, force: bool) -> int:
    with _loading_settings(data_dir):
        app = CointossApp(str(data_dir))
    try:
        report = asyncio.run(app.stock_sweep(force=force))
    except SweepInProgress as exc:
        raise CliError(f"{exc}; nothing written") from exc
    if report.already_swept:
        print(f"stock sweep {report.session}: already swept")
        return 0
    print(
        f"stock sweep {report.session} at {report.at.isoformat()}: listed {report.listed}, "
        f"{report.held} held, {report.resolved} resolved, {report.unresolved} unresolved, "
        f"{len(report.skipped)} skipped; retried {report.retried}, "
        f"anchored {len(report.anchored)}"
    )
    if report.run is not None:
        run = report.run
        print(f"  {run.definition}: {run.outcome}, +{run.n_admitted} -{run.n_dropped}")
    for ticker, why in sorted(report.skipped.items()):
        print(f"  {ticker}: skipped {why}")
    if report.bars is not None:
        _print_stock_bars(report.bars)
    return 0


def _print_stock_bars(report: StockBarsReport) -> None:
    print(
        f"stock bars {report.session}: {report.targets} stocks, {len(report.full)} whole "
        f"histories, {report.bars} bars, {report.actions} corporate actions, "
        f"{report.restatements} restatements"
    )
    for label, why_by_id in (("FAILED", report.failed), ("skipped", report.skipped)):
        for instrument_id, why in sorted(why_by_id.items()):
            print(f"  {instrument_id}: {label} {why}")
    _print_invalid_bars(report.invalid_bars)


def _print_invalid_bars(counts: dict[InstrumentId, int]) -> None:
    for instrument_id, count in sorted(counts.items()):
        print(f"  {instrument_id}: {count} invalid session{'' if count == 1 else 's'} skipped")


def _server(data_dir: Path) -> tuple[int | None, str]:
    """The pid of the `wgl start` named in its pid file if it is alive, and a word on it.

    The file alone is not enough: a server killed outright, such as by `kill -9`, leaves it
    behind.
    """
    pid_file = data_dir / "wgl.pid"
    if not pid_file.exists():
        return None, "not running"
    try:
        pid = int(pid_file.read_text().strip())
    except ValueError:
        return None, "not running (unreadable wgl.pid)"
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None, "not running (stale wgl.pid)"
    except PermissionError:
        pass
    return pid, f"running (pid {pid})"


def cmd_status(data_dir: Path) -> None:
    settings = _settings(data_dir)
    if not settings.db_path.exists():
        raise CliError(f"no database at {settings.db_path}; run `cointoss init` first")
    today = utc_today()
    print(f"data dir: {data_dir}")
    print(f"server: {_server(data_dir)[1]}")
    with Store(settings.db_path) as store:
        for declared in settings.universes:
            print(_universe_status(store, declared.name, today))
        if store.load_universe(PORTFOLIO_HELD) is not None:
            print(_universe_status(store, PORTFOLIO_HELD, today))
        if store.load_universe(YAHOO_INDUSTRIES) is not None:
            session = session_date(utcnow())
            print(
                _universe_status(
                    store, YAHOO_INDUSTRIES, session, source=Source.YAHOO, due_is="last session"
                )
            )
        latest = store.latest_bar_date()
    print(f"last bar {latest}" if latest else "last bar: none yet")


def _universe_status(
    store: Store,
    name: str,
    due: dt.date,
    *,
    source: Source = Source.COINGECKO,
    due_is: str = "today is",
) -> str:
    """One universe's latest run, `BEHIND` when it is older than `due`, the date it should hold.

    `due` is today (UTC) for a crypto universe and the latest US session closed for a stock one.
    """
    try:
        runs = store.load_evaluation_runs(name)
    except UnknownUniverse:
        return f"{name}: not stored yet (the next sweep creates it)"
    if not runs:
        return f"{name}: no runs yet"
    run = max(runs, key=lambda r: (r.source_asof, r.run_at))
    # What the run's own sweep wrote: CoinGecko bars stamped with its date, which close the
    # session before (Session Offset), so a resolved read of that date finds none yet.
    bar_by_member = store.member_bars(name, run.source_asof, source=source)
    priced = sum(bar is not None for bar in bar_by_member.values())
    behind = "" if run.source_asof >= due else f"; BEHIND, {due_is} {due}"
    return (
        f"{name}: last run {run.source_asof} at {as_utc(run.run_at).isoformat()} {run.outcome}, "
        f"+{run.n_admitted} -{run.n_dropped}; {len(bar_by_member)} members, "
        f"{priced}/{len(bar_by_member)} bars{behind}"
    )


def cmd_token(data_dir: Path) -> None:
    auth = _auth_store(data_dir, _load_woodglue(data_dir))
    if auth is None:
        raise CliError("auth is disabled in woodglue.yaml; no token is needed")
    auth.ensure_admin_token()
    tokens = auth.admin_tokens()
    if len(tokens) > 1:
        raise CliError(f"{auth.db_path} holds several admin tokens; `wgl token` lists them")
    print(tokens[0])


def cmd_backup(data_dir: Path, dest: Path) -> None:
    try:
        manifest = take(data_dir, dest)
    except BackupError as exc:
        raise CliError(str(exc)) from exc
    copied = [name for name in CONFIGS if (dest / name).exists()]
    print(f"backup: {dest}")
    print(
        f"cointoss {manifest.cointoss_version}, schema version {manifest.schema_version}, "
        f"taken {manifest.taken_at.isoformat(timespec='seconds')}"
    )
    print(f"copied: cointoss.db{''.join(f', {name}' for name in copied)}")


def cmd_restore(data_dir: Path, src: Path) -> None:
    pid, _ = _server(data_dir)
    if pid is not None:
        raise CliError(f"the server for {data_dir} is running (pid {pid}); stop it first")
    try:
        read_manifest(src)
        _settings(src)
        if (src / WOODGLUE_CONFIG).exists():
            _load_woodglue(src)
        written = restore(src, data_dir)
    except BackupError as exc:
        raise CliError(str(exc)) from exc
    print(f"data dir: {data_dir}")
    for line in written:
        print(line)
    if not (data_dir / "auth.db").exists():
        print("no auth.db: run `cointoss init` to create a token")


class Endpoint(NamedTuple):
    """A server's base URL, and the bearer token to send it; None for what `wgl login` stored."""

    url: str
    token: str | None


def resolve_endpoint(data_dir: Path, url: str | None, token: str | None) -> Endpoint:
    """Where the portfolio commands and `cointoss.client` send their calls, and as whom.

    The URL is `--url`, else `$COINTOSS_URL`, else the local instance's `woodglue.yaml`. The
    token is `--token`, else `$COINTOSS_TOKEN`, else the local instance's admin token when
    calling that instance, else whatever `wgl login` stored for the URL.
    """
    url = url or os.environ.get(URL_ENV)
    token = token or os.environ.get(TOKEN_ENV)
    if url:
        return Endpoint(url, token)
    try:
        config = load_config(data_dir)
    except FileNotFoundError:
        raise CliError(
            f"no instance at {data_dir}; give --url (or ${URL_ENV}) to reach one elsewhere"
        ) from None
    except (ValidationError, WoodglueYAMLError) as exc:
        raise CliError(f"{data_dir / WOODGLUE_CONFIG}: {one_line(exc, whole='config')}") from exc
    # A server listening on every interface is reached locally on loopback.
    host = "127.0.0.1" if config.host in ("0.0.0.0", "::", "") else config.host
    if token is None and (auth := _auth_store(data_dir, config)) is not None:
        tokens = auth.admin_tokens()
        token = tokens[0] if len(tokens) == 1 else None
    return Endpoint(f"http://{host}:{config.port}", token)


def _call(endpoint: Endpoint, method: str, returns: type[R], **params: Any) -> R:
    """Call one of the fragment's JSON-RPC methods; a failure of any kind is a `CliError`.

    The result is validated as `returns`, given explicitly so no OpenAPI spec is fetched.
    """

    async def call() -> R:
        # Built inside the loop `asyncio.run` makes: tornado binds a client to its loop.
        client = WoodglueClient(endpoint.url, token=endpoint.token)
        sent = {name: value for name, value in params.items() if value is not None}
        return await client.call(f"{NAMESPACE}.data:{method}", return_type=returns, **sent)

    try:
        return asyncio.run(call())
    except WoodglueRpcError as exc:
        hint = "; give --token=TOKEN, or `wgl login` to the server" if exc.code == -32000 else ""
        raise CliError(f"{exc.message}{hint}") from None
    except (HTTPClientError, OSError) as exc:
        raise CliError(f"{endpoint.url}: {exc}") from None


def cmd_portfolio_create(endpoint: Endpoint, name: str, kind: str, custodian: str | None) -> None:
    portfolio = _call(
        endpoint, "create_portfolio", Portfolio, name=name, kind=kind, custodian=custodian
    )
    print(
        f"portfolio {portfolio.id}: {portfolio.name} ({portfolio.kind}), owned by {portfolio.owner}"
    )


def cmd_portfolio_list(endpoint: Endpoint) -> None:
    portfolios = _call(endpoint, "list_portfolios", list[Portfolio])
    if not portfolios:
        print("no portfolios")
    for portfolio in portfolios:
        custodian = "" if portfolio.custodian is None else f", at {portfolio.custodian}"
        print(f"portfolio {portfolio.id}: {portfolio.name} ({portfolio.kind}){custodian}")


def cmd_portfolio_export(endpoint: Endpoint, portfolio_id: int, out: Path | None) -> None:
    portable = _call(endpoint, "export_portfolio", PortablePortfolio, portfolio_id=portfolio_id)
    text = json.dumps(portable.model_dump(mode="json"), indent=2) + "\n"
    if out is None:
        sys.stdout.write(text)
        return
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
    except OSError as exc:
        raise CliError(f"{out}: {exc.strerror or exc}") from None
    count = len(portable.trades)
    print(f"portfolio {portfolio_id}: {count} trade{'' if count == 1 else 's'} written to {out}")


def cmd_portfolio_import(endpoint: Endpoint, path: Path | None, name: str | None) -> None:
    """Import the Portable Portfolio at `path`, or on stdin when it is None."""
    where = "stdin" if path is None else str(path)
    try:
        text = sys.stdin.read() if path is None else path.read_text()
    except OSError as exc:
        raise CliError(f"{where}: {exc.strerror or exc}") from None
    try:
        portable = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CliError(f"{where}: not JSON: {exc}") from None
    outcome = _call(endpoint, "import_portfolio", ImportOutcome, portable=portable, name=name)
    portfolio, count = outcome.portfolio, len(outcome.trades)
    print(
        f"portfolio {portfolio.id}: {portfolio.name} ({portfolio.kind}), "
        f"{count} trade{'' if count == 1 else 's'} imported"
    )
    for remapped in outcome.remapped:
        print(f"  {remapped.file_id} -> {remapped.target_id}")


def cmd_trade_add(
    endpoint: Endpoint,
    portfolio_id: int,
    instrument: str,
    quantity: float,
    *,
    cost: float | None,
    traded_at: str | None,
    kind: str,
    note: str | None,
    source: str,
    coingecko_id: str | None,
) -> None:
    trade = _call(
        endpoint,
        "add_trade",
        Trade,
        portfolio_id=portfolio_id,
        instrument=instrument,
        quantity=quantity,
        cost=cost,
        traded_at=traded_at,
        kind=kind,
        note=note,
        source=source,
        coingecko_id=coingecko_id,
    )
    costed = "" if trade.cost is None else f", cost {trade.cost:g} USD"
    print(
        f"trade {trade.id}: {trade.quantity:+g} {trade.instrument_id} "
        f"at {to_jsonable_python(trade.traded_at)}{costed}"
    )


def cmd_trade_void(endpoint: Endpoint, trade_id: int) -> None:
    trade = _call(endpoint, "void_trade", Trade, trade_id=trade_id)
    print(f"trade {trade.id}: voided at {to_jsonable_python(trade.voided_at)}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cointoss", description="Set up, sweep and check a cointoss instance."
    )
    data = argparse.ArgumentParser(add_help=False)
    data.add_argument(
        "--data-dir",
        type=Path,
        help="instance directory (default: $COINTOSS_HOME, else ~/.local/share/cointoss)",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", parents=[data], help="create or check the instance")
    init.add_argument(
        "--systemd",
        action="store_true",
        help=f"also install the systemd --user unit as {user_unit_dir()}/NAME.service",
    )
    init.add_argument(
        "--unit",
        metavar="NAME",
        help=f"the unit's name, for a second instance on this host (default: {DEFAULT_UNIT})",
    )
    init.add_argument(
        "--port",
        type=int,
        help=f"the server port in a new woodglue.yaml (default: {DEFAULT_PORT})",
    )
    init.add_argument(
        "--schedule",
        metavar="CRON",
        help=f"the daily sweep's UTC cron schedule in a new woodglue.yaml "
        f"(default: {DEFAULT_SWEEP_SCHEDULE!r})",
    )
    sweep = commands.add_parser("sweep", parents=[data], help="run today's sweep now")
    sweep.add_argument(
        "--force", action="store_true", help="re-fetch even if today is already swept"
    )
    sweep_stocks = commands.add_parser(
        "sweep-stocks",
        parents=[data],
        help="evaluate yahoo-industries for the latest US session and resolve its tickers",
    )
    sweep_stocks.add_argument(
        "--force", action="store_true", help="resolve again even if the session is already swept"
    )
    backfill = commands.add_parser(
        "backfill", parents=[data], help="fill dates with no stored bar from CoinGecko and Yahoo"
    )
    backfill.add_argument(
        "--days",
        type=int,
        default=BACKFILL_DAYS,
        help=f"how many days of CoinGecko history to fill, {BACKFILL_MIN_DAYS} to "
        f"{MARKET_CHART_MAX_DAYS} (default: {BACKFILL_DAYS})",
    )
    commands.add_parser("status", parents=[data], help="last Evaluation Run per universe")
    commands.add_parser("token", parents=[data], help="print the JSON-RPC bearer token")
    backup = commands.add_parser(
        "backup", parents=[data], help="copy the database and configs into a new directory"
    )
    backup.add_argument("dest", type=Path, help="directory to write; must not exist or be empty")
    restore = commands.add_parser(
        "restore", parents=[data], help="copy a backup into an instance with no database"
    )
    restore.add_argument("src", type=Path, help="a directory `cointoss backup` wrote")

    server = argparse.ArgumentParser(add_help=False, parents=[data])
    server.add_argument(
        "--url",
        help=f"the server's base URL (default: ${URL_ENV}, else the local instance's)",
    )
    server.add_argument(
        "--token",
        help=f"bearer token, given as --token=TOKEN since one may start with '-'; prefer "
        f"${TOKEN_ENV}, which keeps it out of the process list (default: ${TOKEN_ENV}, else the "
        "local instance's admin token, else what `wgl login` stored for the URL)",
    )
    portfolio = commands.add_parser(
        "portfolio", help="create, list, export or import portfolios on a server"
    )
    portfolio_actions = portfolio.add_subparsers(dest="action", required=True)
    create = portfolio_actions.add_parser(
        "create", parents=[server], help="create a portfolio you own"
    )
    create.add_argument("name")
    create.add_argument(
        "--kind", choices=[k.value for k in PortfolioKind], default=PortfolioKind.REAL.value
    )
    create.add_argument("--custodian", help="who holds the assets, such as an exchange")
    portfolio_actions.add_parser("list", parents=[server], help="list the portfolios you own")
    export = portfolio_actions.add_parser(
        "export", parents=[server], help="write a portfolio you own as portable JSON"
    )
    export.add_argument("portfolio_id", type=int, metavar="PORTFOLIO")
    export.add_argument("--out", type=Path, metavar="PATH", help="write to PATH (default: stdout)")
    imports = portfolio_actions.add_parser(
        "import", parents=[server], help="create a portfolio you own from portable JSON"
    )
    imports.add_argument("path", metavar="PATH", help="the exported JSON, or - for stdin")
    imports.add_argument("--name", help="name the portfolio NAME rather than as the file does")

    trade = commands.add_parser("trade", help="record or void a trade on a server")
    trade_actions = trade.add_subparsers(dest="action", required=True)
    add = trade_actions.add_parser(
        "add", parents=[server], help="record a trade in a portfolio you own"
    )
    add.add_argument("portfolio_id", type=int, metavar="PORTFOLIO")
    add.add_argument(
        "instrument",
        metavar="INSTRUMENT",
        help="an Instrument Id or a symbol, such as btc, or BRK-B with --source yahoo",
    )
    add.add_argument("quantity", type=float, metavar="QUANTITY", help="negative for a sale")
    add.add_argument("--cost", type=float, metavar="USD", help="the trade's total in USD")
    add.add_argument(
        "--at", metavar="TIME", help="when it traded, ISO, UTC unless an offset is given (now)"
    )
    add.add_argument("--kind", choices=[k.value for k in TradeKind], default=TradeKind.REAL.value)
    add.add_argument("--note")
    add.add_argument(
        "--source",
        choices=[s.value for s in Source],
        default=Source.COINGECKO.value,
        help="what a symbol is typed against (default: coingecko)",
    )
    add.add_argument("--coingecko-id", help="the CoinGecko coin, when several share a symbol")
    void = trade_actions.add_parser(
        "void", parents=[server], help="void a trade; it stays recorded and counts for nothing"
    )
    void.add_argument("trade_id", type=int, metavar="TRADE")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    data_dir = resolve_data_dir(args.data_dir).expanduser().absolute()
    try:
        match args.command:
            case "init":
                cmd_init(
                    data_dir,
                    args.systemd,
                    unit=args.unit,
                    port=args.port,
                    schedule=args.schedule,
                )
            case "sweep":
                return cmd_sweep(data_dir, args.force)
            case "backfill":
                return cmd_backfill(data_dir, args.days)
            case "sweep-stocks":
                return cmd_sweep_stocks(data_dir, args.force)
            case "status":
                cmd_status(data_dir)
            case "token":
                cmd_token(data_dir)
            case "backup":
                cmd_backup(data_dir, args.dest.expanduser().absolute())
            case "restore":
                cmd_restore(data_dir, args.src.expanduser().absolute())
            case "portfolio":
                endpoint = resolve_endpoint(data_dir, args.url, args.token)
                if args.action == "create":
                    cmd_portfolio_create(endpoint, args.name, args.kind, args.custodian)
                elif args.action == "list":
                    cmd_portfolio_list(endpoint)
                elif args.action == "export":
                    out = None if args.out is None else args.out.expanduser().absolute()
                    cmd_portfolio_export(endpoint, args.portfolio_id, out)
                else:
                    path = None if args.path == "-" else Path(args.path).expanduser().absolute()
                    cmd_portfolio_import(endpoint, path, args.name)
            case "trade":
                endpoint = resolve_endpoint(data_dir, args.url, args.token)
                if args.action == "add":
                    cmd_trade_add(
                        endpoint,
                        args.portfolio_id,
                        args.instrument,
                        args.quantity,
                        cost=args.cost,
                        traded_at=args.at,
                        kind=args.kind,
                        note=args.note,
                        source=args.source,
                        coingecko_id=args.coingecko_id,
                    )
                else:
                    cmd_trade_void(endpoint, args.trade_id)
            case _:
                raise AssertionError(args.command)
    except CliError as exc:
        print(f"cointoss {args.command}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
