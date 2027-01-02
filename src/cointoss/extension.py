"""Extensions: separate packages that add a woodglue namespace or UIs to an instance (ADR-0012).

An Extension is a Python package that registers an `Extension` manifest under the
`cointoss.extensions` entry point group:

    # the Extension's pyproject.toml
    [project.entry-points."cointoss.extensions"]
    import_wizard = "cointoss_import_wizard:EXTENSION"

    # cointoss_import_wizard/__init__.py
    from cointoss.extension import Extension
    from woodglue.config import UiEntry

    EXTENSION = Extension(
        name="import_wizard",
        summary="Turn a list of holdings into a Portfolio.",
        uis={"import_wizard": UiEntry(kind="streamlit", app="package:cointoss_import_wizard/app.py",
                                      grants=["call cointoss", "write cointoss"])},
        roles={"import_wizard": ["view ui:import_wizard", "call cointoss", "write cointoss"]},
    )

An Extension reaches cointoss only through the API, as the Caller: a UI with its Delegated
Token through `cointoss.client`, an async node through woodglue's in-process client
(`current_mount.get().client()`, with `cointoss.client.frame_data` for a Dataset). It never
imports `cointoss.store` or opens `cointoss.db`; what it may import is this module,
`cointoss.client`, and models such as `cointoss.portable`, `cointoss.instrument.InstrumentId`,
`cointoss.search_model` and `cointoss.history_model`, none of which loads the store. Its own
state, if any, is its own SQLite file at `current_mount.get().state_path(...)`.

Wiring is opt-in. `discover` loads every installed manifest; `cointoss init` prints, for each,
the `woodglue.yaml` entries it lacks (`missing_config`) and warns of a UI no Role may open with
the Grants it needs (`uncovered_uis`). Nothing here writes a config.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from importlib.metadata import EntryPoint, entry_points
from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator, model_validator
from woodglue.access import ADMIN_ROLE, Action, Grant, allows
from woodglue.config import UiEntry, WoodglueConfig

__all__ = [
    "ENTRY_POINT_GROUP",
    "FRAGMENT_NSREF",
    "RESERVED_NAMES",
    "Extension",
    "ExtensionError",
    "discover",
    "missing_config",
    "namespace_entry",
    "uncovered_uis",
]

ENTRY_POINT_GROUP = "cointoss.extensions"

FRAGMENT_NSREF = "data:"
"""The nsref an Extension's fragment is mounted at, as cointoss's own is."""

RESERVED_NAMES = frozenset({"cointoss", "explore", "notebook", "console"})
"""Names an Extension cannot take: cointoss's namespace, its UIs, and woodglue's Console.

Written out rather than imported from `cointoss.app` and `cointoss.cli`, which every Extension
would then load with this module; a test keeps them in step.
"""

_NAME = re.compile(r"[a-z][a-z0-9_]*")


class ExtensionError(Exception):
    """An installed Extension whose entry point does not load a valid, unique manifest."""


class Extension(BaseModel):
    """An Extension's manifest: what it adds to an instance once wired into `woodglue.yaml`.

    `name` is the name of its woodglue namespace, if it has one, and the prefix of each of its
    UIs' names: a UI is named `name` or `name_<more>`. `namespace` is the global ref of its
    `NamespaceFragment` (or module fragment), or None for an Extension with UIs only. `uis` are
    woodglue UI entries of any kind, a `package:` reference for `app` or `path` included.
    `roles` are Roles it suggests, by name, each a list of Grants.
    """

    model_config: ConfigDict = ConfigDict(extra="forbid", frozen=True)  # pyright: ignore[reportIncompatibleVariableOverride]

    name: str
    summary: str
    namespace: str | None = None
    uis: dict[str, UiEntry] = {}
    roles: dict[str, list[str]] = {}

    @field_validator("name")
    @classmethod
    def _check_name(cls, name: str) -> str:
        if not _NAME.fullmatch(name):
            raise ValueError(f"{name!r} must be lowercase letters, digits and '_', from a letter")
        if name in RESERVED_NAMES:
            raise ValueError(f"{name!r} is reserved")
        return name

    @field_validator("roles")
    @classmethod
    def _check_roles(cls, roles: dict[str, list[str]]) -> dict[str, list[str]]:
        if ADMIN_ROLE in roles:
            raise ValueError(f"Role {ADMIN_ROLE!r} is built in")
        for grants in roles.values():
            for grant in grants:
                Grant.parse(grant)  # raises on a malformed Grant
        return roles

    @model_validator(mode="after")
    def _check_uis(self) -> Extension:
        for ui in self.uis:
            if ui != self.name and not ui.startswith(f"{self.name}_"):
                raise ValueError(
                    f"UI {ui!r} must be named {self.name!r} or start with {self.name + '_'!r}"
                )
        return self


def namespace_entry(extension: Extension) -> dict[str, Any] | None:
    """The `namespaces.<name>` entry mounting the Extension's fragment, or None without one.

    >>> namespace_entry(Extension(name="w", summary="s", namespace="pkg.app:WizardApp"))
    {'expose_api': True, 'entries': [{'type': 'fragment', 'gref': 'pkg.app:WizardApp', 'nsref': 'data:'}]}
    """
    if extension.namespace is None:
        return None
    return {
        "expose_api": True,
        "entries": [{"type": "fragment", "gref": extension.namespace, "nsref": FRAGMENT_NSREF}],
    }


def discover(on_error: Callable[[ExtensionError], None] | None = None) -> list[Extension]:
    """Every installed Extension, in entry point name order.

    An entry point that fails to load, loads anything but an `Extension`, or repeats a name
    already found raises `ExtensionError`, or with `on_error` is passed to it and skipped.
    """
    found: dict[str, Extension] = {}
    seen: set[tuple[str, str]] = set()
    for point in sorted(entry_points(group=ENTRY_POINT_GROUP), key=lambda p: p.name):
        # One distribution on sys.path twice lists its entry points twice.
        if (point.name, point.value) in seen:
            continue
        seen.add((point.name, point.value))
        try:
            extension = _load(point)
            if extension.name in found:
                raise ExtensionError(
                    f"{_where(point)}: an Extension named {extension.name!r} is already installed"
                )
        except ExtensionError as exc:
            if on_error is None:
                raise
            on_error(exc)
            continue
        found[extension.name] = extension
    return list(found.values())


def _where(point: EntryPoint) -> str:
    return f"{ENTRY_POINT_GROUP} entry point {point.name} ({point.value})"


def _load(point: EntryPoint) -> Extension:
    try:
        loaded = point.load()
    except Exception as exc:
        raise ExtensionError(f"{_where(point)}: {type(exc).__name__}: {exc}") from exc
    if not isinstance(loaded, Extension):
        raise ExtensionError(f"{_where(point)}: is a {type(loaded).__name__}, not an Extension")
    return loaded


def missing_config(extension: Extension, config: WoodglueConfig) -> dict[str, Any]:
    """The `woodglue.yaml` entries the Extension needs that `config` lacks, as a snippet.

    Empty when its namespace and every UI are configured, under their own names. Otherwise the
    missing `namespaces` and `uis` entries, with `auth.roles` for each suggested Role not yet
    defined when auth is on. An entry present under the right name counts as configured
    however it was edited.
    """
    snippet: dict[str, Any] = {}
    entry = namespace_entry(extension)
    if entry is not None and extension.name not in config.namespaces:
        snippet["namespaces"] = {extension.name: entry}
    uis = {
        name: ui.model_dump(mode="json", exclude_unset=True)
        for name, ui in extension.uis.items()
        if name not in config.uis
    }
    if uis:
        snippet["uis"] = uis
    if not snippet or not config.auth.enabled:
        return snippet
    roles = {
        name: grants for name, grants in extension.roles.items() if name not in config.auth.roles
    }
    if roles:
        snippet["auth"] = {"roles": roles}
    return snippet


def uncovered_uis(extension: Extension, config: WoodglueConfig) -> dict[str, list[str]]:
    """The Extension's UIs no Role but `admin` may open with the Grants each needs.

    A UI needs `view ui:<name>` and, when it limits its Delegated Token, each of its `grants`,
    since the token holds only those the viewer has too. Its `grants` are the configured
    entry's, else the manifest's. A Grant is held when the Role allows its action on its
    pattern taken as a target, so `call *` holds `call cointoss` but `call cointoss.*` does not.
    Maps each uncovered UI to the Grants it needs; empty when auth is off.
    """
    if not config.auth.enabled:
        return {}
    roles = [grants for name, grants in config.auth.resolved_roles().items() if name != ADMIN_ROLE]
    uncovered: dict[str, list[str]] = {}
    for name, manifest_ui in extension.uis.items():
        ui = config.uis.get(name, manifest_ui)
        needed = [f"{Action.view} ui:{name}", *(ui.grants or [])]
        parsed = [Grant.parse(g) for g in needed]
        if not any(all(allows(role, g.action, g.pattern) for g in parsed) for role in roles):
            uncovered[name] = needed
    return uncovered
