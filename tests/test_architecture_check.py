"""The local architecture gate must pass on this repo and fail on violations."""

from __future__ import annotations

import importlib.util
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


def _mirrored(root: Path, relative: str, text: str) -> None:
    _write(root, f"{gate.CORE}/{relative}", text)
    _write(root, f"{gate.BUNDLE}/{relative}", text)


@pytest.fixture
def clean_tree(tmp_path: Path) -> Path:
    _mirrored(tmp_path, "requirements.txt", "websockets\n")
    _mirrored(tmp_path, "bin/shared.py", "import os\n")
    _mirrored(tmp_path, "bin/storage.py", "import sqlite3\nfrom bin import shared\n")
    _mirrored(tmp_path, "bin/server.py", "from bin import shared, storage\n")
    return tmp_path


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
    ("import server\n", "may not import 'server'"),
    ("def lazy():\n    import bin.server\n", "may not import 'server'"),
    ("from bin import discover\n", "may not import 'discover'"),
    ("from bin import plugins\n", "'plugins', which has no assigned layer"),
    ("import adapters.codex\n", "adapter module 'adapters'"),
    ("from journal import Journal\n", "adapter module 'journal'"),
    ("import sqlite3\n", "'sqlite3' is only reachable"),
])
def test_forbidden_import_is_reported(clean_tree, source, expected):
    _mirrored(clean_tree, "bin/spawn.py", source)

    violations = gate.check(clean_tree)

    assert len(violations) == 1, violations
    assert violations[0].startswith("spawn: ")
    assert expected in violations[0]


def test_new_core_module_must_be_assigned_a_layer(clean_tree):
    _mirrored(clean_tree, "bin/inbox.py", "import os\n")

    assert gate.check(clean_tree) == ["inbox: core module has no assigned layer"]


@pytest.mark.parametrize("relative", ["bin/shared.py", "requirements.txt"])
def test_bundle_drift_is_reported(clean_tree, relative):
    _write(clean_tree, f"{gate.BUNDLE}/{relative}", "changed\n")

    assert gate.check(clean_tree) == [
        f"mirror: {relative} differs between the core and the plugin bundle"
    ]


@pytest.mark.parametrize("side", [gate.CORE, gate.BUNDLE])
def test_module_present_on_one_side_only_is_reported(clean_tree, side):
    _write(clean_tree, f"{side}/bin/auto_start.py", "import os\n")

    assert gate.check(clean_tree) == [
        "mirror: bin/auto_start.py differs between the core and the plugin bundle"
    ]


def test_missing_core_fails_closed(tmp_path, capsys):
    assert gate.main(tmp_path) == 1

    assert "no core modules found" in capsys.readouterr().err
