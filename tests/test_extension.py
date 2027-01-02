"""Extensions: the manifest, discovery by entry point, and what `cointoss init` prints for them.

Each test installs a sample Extension the way a wheel would, as a package beside a `.dist-info`
directory with an `entry_points.txt`, in a temporary directory put on `sys.path`, so
`importlib.metadata` finds it as it would an installed one.
"""

from __future__ import annotations

import ast
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from importlib.metadata import EntryPoint, entry_points
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
import yaml
from pydantic import ValidationError
from woodglue.cli import load_namespaces
from woodglue.config import UiEntry, WoodglueConfig

from cointoss.app import NAMESPACE
from cointoss.cli import EXPLORE_UI
from cointoss.cli import main as cli_main
from cointoss.config import HOME_ENV
from cointoss.extension import (
    ENTRY_POINT_GROUP,
    RESERVED_NAMES,
    Extension,
    ExtensionError,
    discover,
    missing_config,
    uncovered_uis,
)
from cointoss.notebook import NOTEBOOK_UI

SRC = Path(__file__).parent.parent / "src"
KNOWN_EXTENSION_PACKAGES = {"cointoss_import_wizard"}
"""Extension packages that may not be installed here, checked by name all the same."""

SAMPLE_PACKAGE = "sample_extension"
SAMPLE = """
from lythonic.compose.namespace import NamespaceFragment, nsnode
from woodglue.config import UiEntry

from cointoss.extension import Extension

EXTENSION = Extension(
    name="sample",
    summary="A sample Extension.",
    namespace="sample_extension:SampleApp",
    uis={
        "sample": UiEntry(
            kind="streamlit",
            app="package:sample_extension/app.py",
            grants=["call cointoss", "write cointoss", "call sample"],
        )
    },
    roles={"sample": ["view ui:sample", "call cointoss", "write cointoss", "call sample"]},
)
NOT_AN_EXTENSION = {"name": "sample"}


class SampleApp(NamespaceFragment):
    @nsnode(tags=["api"])
    def hello(self) -> str:
        return "hello"
"""


def install(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    points: dict[str, str],
) -> None:
    """Install `sample_extension` with `SAMPLE` as its `__init__`, registering `points`."""
    package = SAMPLE_PACKAGE
    (root / package).mkdir(parents=True)
    (root / package / "__init__.py").write_text(textwrap.dedent(SAMPLE))
    (root / package / "app.py").write_text("")
    dist = root / f"{package}-0.1.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {package}\nVersion: 0.1\n")
    lines = "".join(f"{name} = {value}\n" for name, value in points.items())
    (dist / "entry_points.txt").write_text(f"[{ENTRY_POINT_GROUP}]\n{lines}")
    monkeypatch.syspath_prepend(str(root))
    monkeypatch.delitem(sys.modules, package, raising=False)


def only_sample_extension(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hide from `discover` every installed Extension, the import wizard included, but `install`'s."""

    def points(*, group: str) -> list[EntryPoint]:
        return [
            p
            for p in entry_points(group=group)
            if p.dist is not None and p.dist.name == SAMPLE_PACKAGE
        ]

    monkeypatch.setattr("cointoss.extension.entry_points", points)


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    only_sample_extension(monkeypatch)
    with TemporaryDirectory() as tmp:
        yield Path(tmp)
    sys.modules.pop(SAMPLE_PACKAGE, None)


@pytest.fixture
def sample(site: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    install(site, monkeypatch, {"sample": "sample_extension:EXTENSION"})
    return site


def config(**raw: object) -> WoodglueConfig:
    return WoodglueConfig.model_validate({"namespaces": {}, **raw})


def manifest(**fields: object) -> Extension:
    return Extension.model_validate(
        {
            "name": "sample",
            "summary": "s",
            "namespace": "pkg:App",
            "uis": {"sample": UiEntry(upstream="http://127.0.0.1:9", grants=["call sample"])},
            "roles": {"sample": ["view ui:sample", "call sample"]},
        }
        | fields
    )


@pytest.mark.usefixtures("sample")
def test_discover_finds_an_extension_registered_by_entry_point():
    (extension,) = discover()
    assert extension.name == "sample"
    assert extension.namespace == "sample_extension:SampleApp"
    assert extension.uis["sample"].app == "package:sample_extension/app.py"


@pytest.mark.usefixtures("sample")
def test_the_printed_namespace_mounts_the_fragment_under_its_own_name(tmp_path: Path):
    (extension,) = discover()
    snippet = missing_config(extension, config())
    namespaces = load_namespaces(config(**snippet).namespaces, tmp_path)
    (ns, entry) = namespaces["sample"]
    assert entry.expose_api
    assert [n.nsref.name for n in ns.query("api")] == ["hello"]
    assert ns.get("data:hello")() == "hello"


def test_discover_reports_a_broken_entry_point_and_keeps_the_others(
    site: Path, monkeypatch: pytest.MonkeyPatch
):
    install(
        site,
        monkeypatch,
        {
            "a_missing": "sample_extension:MISSING",
            "b_dict": "sample_extension:NOT_AN_EXTENSION",
            "c_sample": "sample_extension:EXTENSION",
            "d_again": "sample_extension:EXTENSION",
        },
    )
    with pytest.raises(ExtensionError, match="a_missing"):
        discover()
    errors: list[ExtensionError] = []
    assert [e.name for e in discover(on_error=errors.append)] == ["sample"]
    assert [str(e).split(" (")[0] for e in errors] == [
        f"{ENTRY_POINT_GROUP} entry point {name}" for name in ("a_missing", "b_dict", "d_again")
    ]
    assert "not an Extension" in str(errors[1])
    assert "already installed" in str(errors[2])


def test_the_manifest_refuses_a_name_a_ui_or_a_role_that_would_collide():
    manifest()
    for bad in ("Sample", "2x", "with-dash", *RESERVED_NAMES):
        with pytest.raises(ValidationError):
            manifest(name=bad, uis={}, roles={})
    with pytest.raises(ValidationError, match="must be named 'sample' or start with 'sample_'"):
        manifest(uis={"samples": UiEntry(upstream="http://x")})
    manifest(uis={"sample_admin": UiEntry(upstream="http://x")})
    with pytest.raises(ValidationError, match="built in"):
        manifest(roles={"admin": ["call sample"]})
    with pytest.raises(ValidationError, match="Grant must be"):
        manifest(roles={"sample": ["call"]})
    with pytest.raises(ValidationError):
        manifest(extra="field")


def test_reserved_names_are_cointoss_own():
    assert {NAMESPACE, EXPLORE_UI, NOTEBOOK_UI, "console"} == RESERVED_NAMES


def test_missing_config_is_whatever_woodglue_yaml_lacks():
    extension = manifest()
    snippet = missing_config(extension, config())
    assert snippet == {
        "namespaces": {
            "sample": {
                "expose_api": True,
                "entries": [{"type": "fragment", "gref": "pkg:App", "nsref": "data:"}],
            }
        },
        "uis": {"sample": {"upstream": "http://127.0.0.1:9", "grants": ["call sample"]}},
        "auth": {"roles": {"sample": ["view ui:sample", "call sample"]}},
    }
    # The snippet is valid woodglue config once added.
    WoodglueConfig.model_validate(snippet)

    assert missing_config(extension, config(**snippet)) == {}
    only_ns = {"namespaces": snippet["namespaces"]}
    assert set(missing_config(extension, config(**only_ns))) == {"uis", "auth"}
    # A suggested Role already defined is not suggested again, and none without auth.
    roles = {"auth": {"roles": {"sample": ["call *"]}}}
    assert set(missing_config(extension, config(**only_ns, **roles))) == {"uis"}
    no_auth = {"auth": {"enabled": False}}
    assert set(missing_config(extension, config(**no_auth))) == {"namespaces", "uis"}
    # A UI-only Extension needs no namespace.
    assert "namespaces" not in missing_config(manifest(namespace=None), config())


def test_a_ui_is_uncovered_until_a_role_holds_view_and_its_grants():
    extension = manifest()
    needs = {"sample": ["view ui:sample", "call sample"]}
    assert uncovered_uis(extension, config()) == needs
    for grants in (["view ui:sample"], ["call sample"], ["view ui:*", "call sample.*"]):
        assert uncovered_uis(extension, config(auth={"roles": {"r": grants}})) == needs
    for grants in (["view ui:sample", "call sample"], ["view ui:*", "call *"]):
        assert uncovered_uis(extension, config(auth={"roles": {"r": grants}})) == {}
    # The configured entry's grants win over the manifest's.
    edited = {"sample": {"upstream": "http://x", "grants": ["call other"]}}
    roles = {"r": ["view ui:sample", "call other"]}
    assert uncovered_uis(extension, config(uis=edited, auth={"roles": roles})) == {}
    assert uncovered_uis(extension, config(auth={"enabled": False})) == {}


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.delenv(HOME_ENV, raising=False)
    monkeypatch.setattr("cointoss.cli.jupyterlab_installed", lambda: False)
    monkeypatch.setattr("cointoss.cli.streamlit_installed", lambda: False)
    only_sample_extension(monkeypatch)
    return tmp_path / "instance"


def init(capsys: pytest.CaptureFixture[str], home: Path) -> tuple[str, str]:
    assert cli_main(["init", "--data-dir", str(home)]) == 0
    captured = capsys.readouterr()
    return captured.out, captured.err


@pytest.mark.usefixtures("sample")
def test_init_prints_an_unconfigured_extensions_snippets_and_warns_of_role_coverage(
    home: Path, capsys: pytest.CaptureFixture[str]
):
    out, err = init(capsys, home)
    header = (
        "extension sample (A sample Extension): not configured; to enable it, add to woodglue.yaml:"
    )
    assert header in out
    printed = out.split(header + "\n")[1].split("\n  auth:")[0]
    snippet = yaml.safe_load(textwrap.dedent(printed))
    assert snippet["namespaces"]["sample"]["entries"][0]["gref"] == "sample_extension:SampleApp"
    assert snippet["uis"]["sample"]["kind"] == "streamlit"
    assert "sample:" in out.split("\n  auth:")[1]
    assert "no Role but admin may open uis.sample" in err
    assert (home / "woodglue.yaml").read_text().count("sample") == 0


@pytest.mark.usefixtures("sample")
def test_init_prints_nothing_to_add_for_a_configured_extension(
    home: Path, capsys: pytest.CaptureFixture[str]
):
    init(capsys, home)
    (extension,) = discover()
    woodglue_yaml = home / "woodglue.yaml"
    raw = yaml.safe_load(woodglue_yaml.read_text())
    for key, value in missing_config(extension, WoodglueConfig.model_validate(raw)).items():
        if key == "auth":
            raw["auth"]["roles"] |= value["roles"]
        else:
            raw.setdefault(key, {}).update(value)
    woodglue_yaml.write_text(yaml.safe_dump(raw))

    out, err = init(capsys, home)
    assert "extension sample (A sample Extension): configured" in out
    assert "to enable it" not in out
    assert "uis.sample" not in err


def test_init_skips_a_broken_extension_with_a_warning(
    site: Path, home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    install(site, monkeypatch, {"broken": "sample_extension:MISSING"})
    out, err = init(capsys, home)
    assert "extension" not in out
    assert "entry point broken" in err and "skipped" in err


def _imported_modules(path: Path) -> Iterator[str]:
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            yield node.module
            # `from cointoss import store` imports `cointoss.store`.
            yield from (f"{node.module}.{alias.name}" for alias in node.names)


def test_no_cointoss_module_imports_an_extension_package():
    installed = {p.value.split(":")[0].split(".")[0] for p in entry_points(group=ENTRY_POINT_GROUP)}
    extensions = (installed | KNOWN_EXTENSION_PACKAGES) - {"cointoss"}
    offending = [
        f"{path.relative_to(SRC)}: {module}"
        for path in sorted((SRC / "cointoss").rglob("*.py"))
        for module in _imported_modules(path)
        if module.split(".")[0] in extensions
    ]
    assert offending == []


def test_no_extension_in_this_source_tree_imports_the_store():
    offending = [
        f"{path.relative_to(SRC)}: {module}"
        for package in sorted(SRC.glob("cointoss_*"))
        for path in sorted(package.rglob("*.py"))
        for module in _imported_modules(path)
        if module == "cointoss.store" or module.startswith("cointoss.store.")
    ]
    assert offending == []


def test_no_extension_in_this_source_tree_loads_the_store_through_its_imports():
    """Transitively too: importing every module of each, and making a `Client` with a URL and
    a token as a UI does, in a fresh interpreter, leaves `cointoss.store` unloaded."""
    modules = [
        ".".join(path.relative_to(SRC).with_suffix("").parts).removesuffix(".__init__")
        for package in sorted(SRC.glob("cointoss_*"))
        for path in sorted(package.rglob("*.py"))
    ]
    script = textwrap.dedent(
        f"""
        import importlib, sys
        for module in {modules!r}:
            importlib.import_module(module)
        from cointoss.client import Client
        Client("http://127.0.0.1:9", "token").close()
        print(sorted(m for m in sys.modules if m.split(".")[:2] == ["cointoss", "store"]))
        """
    )
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )
    assert modules and done.stdout.strip() == "[]"
