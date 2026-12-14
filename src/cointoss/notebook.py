"""JupyterLab as a woodglue UI at `/ui/notebook/`, for ad hoc analysis over the Dataset API.

woodglue has no Jupyter kind, so the UI is a `command:` entry (`woodglue.config.UiEntry`) that
runs this module with this environment's Python; woodglue fills in `{port}` and `{base_path}`
and proxies HTTP and websockets to it. `cointoss init` prints the entry, `ui_entry`, rather
than adding it: a kernel runs any code as the service user, so it is opt-in, for dev, and for
the admin only. No Role but the built-in `admin` should hold `view ui:notebook`.

The launcher:

- takes the data directory from `--data-dir`, else the working directory, which woodglue sets
  to its own data directory for a UI process, and exports it as `$COINTOSS_HOME`, so a kernel's
  `cointoss.client` finds this instance and its admin token;
- keeps notebooks in `<data dir>/notebooks/`, copying the starter notebook there, and the
  example notebooks with their data into `notebooks/examples/`, each only when it is missing,
  and never over an edited one;
- then becomes JupyterLab (`exec`), so woodglue's SIGTERM reaches it directly.

JupyterLab listens on 127.0.0.1 only, with its token and password off, since woodglue has
authenticated the viewer before proxying. `allow_remote_access` is on because the proxy keeps
the browser's `Host`, which is not a loopback name when woodglue is reached over the network;
the listening address alone keeps anyone else out.

Needs the `notebook` extra (JupyterLab and pandas).
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import sys
from collections.abc import Sequence
from importlib.resources import as_file, files
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any

from cointoss.app import NAMESPACE
from cointoss.config import HOME_ENV

__all__ = [
    "EXAMPLES",
    "EXAMPLES_DIR",
    "HOLDINGS_SAMPLE",
    "NOTEBOOKS_DIR",
    "NOTEBOOK_UI",
    "RECONSTRUCT",
    "STARTER",
    "jupyter_args",
    "jupyterlab_installed",
    "main",
    "prepare",
    "ui_entry",
]

NOTEBOOK_UI = "notebook"
NOTEBOOKS_DIR = "notebooks"
STARTER = "cointoss-starter.ipynb"
EXAMPLES_DIR = "examples"
RECONSTRUCT = "reconstruct-portfolio.ipynb"
HOLDINGS_SAMPLE = "holdings-sample.csv"
EXAMPLES = (RECONSTRUCT, HOLDINGS_SAMPLE)
"""The files shipped in the package's `examples` directory, copied into `notebooks/examples/`."""


def jupyterlab_installed() -> bool:
    """Whether this environment, the one woodglue runs the launcher with, has JupyterLab."""
    return importlib.util.find_spec("jupyterlab") is not None


def ui_entry(python: Path | None = None) -> dict[str, Any]:
    """The `uis.notebook` entry running this install's launcher under `python`.

    `python` defaults to this environment's, named by absolute path since a systemd unit's
    `PATH` does not hold the virtualenv. The Delegated Token woodglue sends JupyterLab is
    limited to calling the cointoss namespace, though no kernel can read it.

    >>> ui_entry(Path("/venv/bin/python"))["command"][:3]
    ['/venv/bin/python', '-m', 'cointoss.notebook']
    """
    return {
        "command": [
            str(python or Path(sys.executable)),
            "-m",
            __name__,
            "--port={port}",
            "--base-path={base_path}",
        ],
        "label": "Notebook",
        "grants": [f"call {NAMESPACE}"],
    }


def jupyter_args(root: Path, port: int, base_path: str) -> list[str]:
    """JupyterLab's arguments: loopback only, no token or password, served under `base_path`.

    >>> args = jupyter_args(Path("/d/notebooks"), 8601, "/ui/notebook")
    >>> [a for a in args if "port" in a or "base_url" in a or "ip=" in a]
    ['--ServerApp.ip=127.0.0.1', '--ServerApp.port=8601', '--ServerApp.port_retries=0', '--ServerApp.base_url=/ui/notebook/']
    """
    return [
        "--no-browser",
        "--ServerApp.ip=127.0.0.1",
        f"--ServerApp.port={port}",
        "--ServerApp.port_retries=0",
        f"--ServerApp.base_url={base_path.rstrip('/')}/",
        f"--ServerApp.root_dir={root}",
        "--IdentityProvider.token=",
        "--PasswordIdentityProvider.hashed_password=",
        "--ServerApp.allow_remote_access=True",
    ]


def prepare(data_dir: Path) -> Path:
    """Create `<data_dir>/notebooks/` with the starter and the examples in it; return the dir.

    Each file is copied only when missing, so an edited one is kept.
    """
    root = data_dir / NOTEBOOKS_DIR
    _copy_missing(files("cointoss").joinpath(STARTER), root / STARTER)
    shipped = files("cointoss").joinpath(EXAMPLES_DIR)
    for name in EXAMPLES:
        _copy_missing(shipped.joinpath(name), root / EXAMPLES_DIR / name)
    return root


def _copy_missing(shipped: Traversable, target: Path) -> None:
    if target.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with as_file(shipped) as source:
        shutil.copyfile(source, target)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cointoss.notebook",
        description="Run JupyterLab for a cointoss instance, as woodglue's `notebook` UI.",
    )
    parser.add_argument("--port", type=int, required=True, help="loopback port to listen on")
    parser.add_argument("--base-path", required=True, help="path to serve under, /ui/notebook")
    parser.add_argument(
        "--data-dir",
        type=Path,
        help="instance directory (default: the working directory, as woodglue sets it)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    data_dir = (args.data_dir or Path.cwd()).expanduser().absolute()
    root = prepare(data_dir)
    os.environ[HOME_ENV] = str(data_dir)
    command = [sys.executable, "-m", "jupyterlab", *jupyter_args(root, args.port, args.base_path)]
    sys.stdout.flush()
    os.execv(sys.executable, command)


if __name__ == "__main__":
    main()
