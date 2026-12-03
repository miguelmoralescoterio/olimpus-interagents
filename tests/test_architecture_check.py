"""The local architecture gate must pass on this repo and fail on violations."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "architecture_check.py"
spec = importlib.util.spec_from_file_location("architecture_check", SCRIPT)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _symlink(link: Path, target: Path) -> None:
    link.symlink_to(os.path.relpath(target, link.parent))


def _bundle(root: Path, **modes: str) -> None:
    """Build the plugin bundle. Each entry is "link" (the default, as in the
    repository), "copy", "missing" or "elsewhere" (a link to a foreign path)."""
    bundle = root / gate.BUNDLE
    bundle.mkdir(parents=True, exist_ok=True)
    elsewhere = root / "elsewhere"
    elsewhere.mkdir(exist_ok=True)
    for name in gate.LINKED_PATHS:
        mode = modes.get(name.replace(".", "_"), "link")
        if mode == "link":
            _symlink(bundle / name, root / gate.CORE / name)
        elif mode == "elsewhere":
            _symlink(bundle / name, elsewhere)
        elif mode == "copy":
            _write(root, f"{gate.BUNDLE}/{name}" + ("/shared.py" if name == "bin" else ""), "copy\n")


@pytest.fixture
def core_tree(tmp_path: Path) -> Path:
    _write(tmp_path, f"{gate.CORE}/requirements.txt", "websockets\n")
    _write(tmp_path, f"{gate.CORE}/bin/shared.py", "import os\n")
    _write(tmp_path, f"{gate.CORE}/bin/storage.py", "import sqlite3\nfrom bin import shared\n")
    _write(tmp_path, f"{gate.CORE}/bin/spawn.py", "from bin import shared\n")
    _write(tmp_path, f"{gate.CORE}/bin/client.py", "import websockets\nfrom bin import shared, spawn\n")
    _write(tmp_path, f"{gate.CORE}/bin/bootstrap.py", "from bin import storage\n")
    _write(tmp_path, f"{gate.CORE}/bin/server.py", "from bin import bootstrap, shared\n")
    return tmp_path


@pytest.fixture
def clean_tree(core_tree: Path) -> Path:
    _bundle(core_tree)
    return core_tree


def _core(root: Path, module: str, source: str) -> None:
    _write(root, f"{gate.CORE}/bin/{module}.py", source)


def test_repository_respects_its_own_architecture(capsys):
    assert gate.main() == 0

    assert "architecture: OK" in capsys.readouterr().out


def test_layered_tree_passes(clean_tree):
    assert gate.check(clean_tree) == []


@pytest.mark.parametrize("source, expected", [
    ("from bin import server\n", "may not import 'server'"),
    ("from bin.server import Server\n", "may not import 'server'"),
    ("from . import server\n", "may not import 'server'"),
    ("from .server import Server\n", "may not import 'server'"),
    ("from .. import server\n", "may not import 'server'"),
    ("from ..server import Server\n", "may not import 'server'"),
    ("import server\n", "may not import 'server'"),
    ("def lazy():\n    import bin.server\n", "may not import 'server'"),
    ("from bin import discover\n", "may not import 'discover'"),
    ("from bin import plugins\n", "'plugins', which has no assigned layer"),
    ("from bin import *\n", "'*', which has no assigned layer"),
    ("import adapters.codex\n", "adapter module 'adapters'"),
    ("from journal import Journal\n", "adapter module 'journal'"),
    ("import sqlite3\n", "'sqlite3' is only reachable"),
    ("import websockets\n", "'websockets' is only reachable"),
])
def test_forbidden_import_is_reported(clean_tree, source, expected):
    _core(clean_tree, "spawn", source)

    violations = gate.check(clean_tree)

    assert len(violations) == 1, violations
    assert violations[0].startswith("spawn: ")
    assert expected in violations[0]


@pytest.mark.parametrize("source", ["import bin\n", "from bin import shared\n"])
def test_import_of_the_package_itself_or_a_lower_layer_is_accepted(clean_tree, source):
    _core(clean_tree, "spawn", source)

    assert gate.check(clean_tree) == []


ADAPTER_REACH = "adapter 'storage' is only reachable through the composition root"


@pytest.mark.parametrize(
    "module",
    ["server", "ports", "policy", "client", "spawn", "loop", "drain", "mcp_stdio", "state"],
)
@pytest.mark.parametrize("source", [
    "from bin import storage\n",
    "from bin.storage import SqliteMessageStore\n",
    "def lazy():\n    from bin import storage\n",
])
def test_the_server_and_every_other_module_cannot_import_the_storage_adapter(
    clean_tree, module, source,
):
    _core(clean_tree, module, source)

    violations = gate.check(clean_tree)

    assert violations == [f"{module}: {ADAPTER_REACH}"]


def test_only_the_composition_root_may_import_the_storage_adapter(clean_tree):
    _core(clean_tree, "bootstrap", "from bin import storage\n")

    assert gate.check(clean_tree) == []
    assert gate.RESTRICTED_MODULES == {
        "launchd": frozenset({"spawn"}),
        "rescue_file": frozenset({"bootstrap"}),
        "snapshots": frozenset({"bootstrap"}),
        "storage": frozenset({"bootstrap"}),
    }


@pytest.mark.parametrize("module", ["client", "server", "watchdog"])
def test_only_the_spawn_arbitration_may_ask_launchd(clean_tree, module):
    _core(clean_tree, "spawn", "from bin import launchd\n")
    _core(clean_tree, module, "from bin import launchd\n")

    assert gate.check(clean_tree) == [
        f"{module}: adapter 'launchd' is only reachable through spawn"
    ]


@pytest.mark.parametrize("module", ["drain", "mcp_stdio", "state"])
def test_the_clis_reach_the_store_through_the_composition_root(clean_tree, module):
    _core(clean_tree, module, "from bin import bootstrap, shared\n")
    _core(clean_tree, "loop", "from bin import drain\n")

    assert gate.check(clean_tree) == []


def test_new_core_module_must_be_assigned_a_layer(clean_tree):
    _core(clean_tree, "inbox", "import os\n")

    assert gate.check(clean_tree) == ["inbox: core module has no assigned layer"]


MUST_LINK = "mirror: bundle '{}' must be a symlink to the core, not a copy or missing"


@pytest.mark.parametrize("name, entries", [
    ("bin", {"bin": "copy"}),
    ("requirements.txt", {"requirements_txt": "copy"}),
    ("bin", {"bin": "missing"}),
    ("requirements.txt", {"requirements_txt": "missing"}),
])
def test_bundle_copy_or_absence_is_reported(core_tree, name, entries):
    _bundle(core_tree, **entries)

    assert gate.check(core_tree) == [MUST_LINK.format(name)]


def test_bundle_link_pointing_elsewhere_is_reported(core_tree):
    _bundle(core_tree, bin="elsewhere")

    violations = gate.check(core_tree)

    assert len(violations) == 1, violations
    assert violations[0].startswith("mirror: bundle 'bin' links to ")
    assert violations[0].endswith(", not to the core")


def test_missing_core_fails_closed(tmp_path, capsys):
    assert gate.main(tmp_path) == 1

    assert "no core modules found" in capsys.readouterr().err


def test_violations_are_printed_and_fail_the_gate(clean_tree, capsys):
    _core(clean_tree, "inbox", "import os\n")

    assert gate.main(clean_tree) == 1

    assert "architecture: inbox: core module has no assigned layer" in capsys.readouterr().err
