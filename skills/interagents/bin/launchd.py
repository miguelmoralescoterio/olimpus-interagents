"""Does launchd own the bus server for this endpoint?

When it does, nobody else may start one: two origins for the same process race
for the port, and the loser leaves the launchd job failing on a bound address.
"""

from __future__ import annotations

import os
import subprocess
import sys

LABEL = "local.olimpus.interagents.server"
QUERY_TIMEOUT_S = 5.0
_LOOPBACK = frozenset({"127.0.0.1", "localhost"})


def _arguments(printout: str) -> list[str]:
    """The `arguments = { ... }` block of `launchctl print`."""
    lines = [line.strip() for line in printout.splitlines()]
    if "arguments = {" not in lines:
        return []
    block = lines[lines.index("arguments = {") + 1:]
    return block[:block.index("}")] if "}" in block else []


def _option(arguments: list[str], flag: str, default: str) -> str:
    if flag not in arguments[:-1]:
        return default
    return arguments[arguments.index(flag) + 1]


def _serves(arguments: list[str], host: str, port: int, default_port: int) -> bool:
    if not arguments:
        return False
    job_host = _option(arguments, "--host", "127.0.0.1")
    same_host = job_host == host or {job_host, host} <= _LOOPBACK
    return same_host and _option(arguments, "--port", str(default_port)) == str(port)


def manages(host: str, port: int, default_port: int) -> bool:
    """True when a loaded launchd job serves (host, port).

    A query that times out answers True: the caller then waits and asks again,
    while a wrong False would start a second server next to launchd's.
    """
    if sys.platform != "darwin":
        return False
    try:
        result = subprocess.run(
            ["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"],
            capture_output=True, text=True, timeout=QUERY_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return True
    except OSError:
        return False
    return result.returncode == 0 and _serves(_arguments(result.stdout), host, port, default_port)
