"""Exercise timeout enforcement in child pytest processes, never hang this runner."""

import subprocess
import sys
from pathlib import Path

import pytest

CONFIG = Path(__file__).resolve().parents[1] / "pytest.ini"
CHILD_DEADLINE_SECONDS = 30


def run_child(tmp_path, source, *options):
    (tmp_path / "pytest.ini").write_text(CONFIG.read_text())
    (tmp_path / "test_probe.py").write_text(source)
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", *options, "test_probe.py"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=CHILD_DEADLINE_SECONDS,
    )


@pytest.mark.slow
@pytest.mark.parametrize("source", [
    "import asyncio\nasync def test_probe():\n    await asyncio.Event().wait()\n",
    "import threading\ndef test_probe():\n    threading.Event().wait()\n",
    "import pytest, threading\n@pytest.fixture\ndef blocked():\n"
    "    threading.Event().wait()\ndef test_probe(blocked):\n    assert blocked\n",
], ids=["async-wait", "sync-wait", "fixture-wait"])
def test_hung_test_reports_timeout_instead_of_assertion(tmp_path, source):
    # Shorten only this child's limit; the normal suite uses the global budget.
    result = run_child(tmp_path, source, "--timeout=0.2")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Failed: Timeout (>0.2s)" in result.stdout, result.stdout
    assert "AssertionError" not in result.stdout, result.stdout


@pytest.mark.slow
def test_completed_test_passes_with_global_timeout_enabled(tmp_path):
    result = run_child(
        tmp_path,
        "def test_probe(request):\n"
        "    assert float(request.config.getini('timeout')) > 0\n"
        "    assert request.config.pluginmanager.hasplugin('timeout')\n",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout, result.stdout


@pytest.mark.slow
def test_missing_timeout_plugin_refuses_to_run_unprotected(tmp_path):
    result = run_child(tmp_path, "def test_probe():\n    assert False\n", "-p", "no:timeout")
    assert result.returncode == 4, result.stdout + result.stderr
    assert "pytest-timeout" in result.stderr, result.stdout + result.stderr
    assert "1 failed" not in result.stdout, result.stdout
