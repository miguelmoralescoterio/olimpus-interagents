import socket
import sys
from pathlib import Path

import pytest

from tests import isolation
from tests.verdict import (  # noqa: F401 - hooks pytest finds by name
    pytest_runtest_makereport,
    pytest_sessionfinish,
    pytest_terminal_summary,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = REPO_ROOT / "skills" / "interagents"
# Put the skill dir first so `from bin import ...` resolves to
# <skill-dir>/bin/, where the runtime now lives.
sys.path.insert(0, str(SKILL_DIR))

# Must run before any test module imports `bin`: several entry points compute
# paths under HOME at import time. Also disables the re-exec into the user's
# runtime venv. Raises, so nothing runs, if isolation cannot be established.
isolation.activate()


@pytest.fixture(autouse=True)
def unsupervised(monkeypatch):
    """The suite must not depend on which launchd jobs this machine has loaded."""
    from bin import spawn

    monkeypatch.setattr(spawn, "supervisor_owns", lambda *a: False)


@pytest.fixture(autouse=True)
def settled_server(monkeypatch):
    """Test servers are seconds old; only the tests about it want them to say so."""
    monkeypatch.setenv("INTERAGENTS_LIST_WARMUP_SECONDS", "0")


@pytest.fixture
def tmp_data_dir(tmp_path, monkeypatch):
    d = tmp_path / "interagents"
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(d))
    return d


@pytest.fixture
def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def no_direct_ttl(monkeypatch):
    """For tests built on fixed dates that are about something else than the age
    limit of directs (`test_direct_ttl.py` owns that)."""
    monkeypatch.setenv("INTERAGENTS_DIRECT_TTL_SECONDS", "0")
