"""Local architecture gate for the interagents runtime.

Rules:
- core modules only import core modules from a strictly lower layer, which
  also rules out import cycles; every core module must be assigned a layer;
- the core never imports an agent adapter;
- the storage and snapshot adapters are imported only by the composition root
  (`bootstrap`), and `launchd` only by `spawn`;
  the server and the CLIs (drain, state, mcp_stdio) reach it through the port;
- persistence libraries are reachable only through their owning module;
- the Codex plugin bundle links to the core runtime instead of copying it, so
  it cannot drift (a symlink is followed when reading, so byte-comparing a
  linked bundle against the core could never fail).
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).resolve().parents[1]
CORE = Path("skills/interagents")
BUNDLE = Path("plugins/interagents-codex/skills/interagents")
LAYERS = {
    "__init__": 0,
    "auto_start": 0,
    "compaction": 1,
    "decisionbox": 1,
    "eventschema": 0,
    "hook": 3,
    "hooknotice": 1,
    "memorybox": 1,
    "identity": 1,
    "policy": 0,
    "presence": 0,
    "ports": 0,
    "shared": 0,
    "discover": 1,
    "failure_trace": 1,
    "recorder": 1,
    "launchd": 0,
    "rescue_file": 1,
    "rescuelog": 1,
    "retention": 1,
    "snapshots": 1,
    "vigil": 1,
    "spawn": 1,
    "storage": 1,
    "bootstrap": 2,
    "clientsweep": 2,
    "client": 2,
    "disconnect": 2,
    "interagents": 2,
    "list": 2,
    "send": 2,
    "server": 3,
    "decisions": 3,
    "drain": 3,
    "events": 3,
    "maintenance": 3,
    "mcp_stdio": 3,
    "project_memory": 3,
    "rescues": 3,
    "state": 3,
    "watchdog": 3,
    "loop": 4,
}
ADAPTER_MODULES = frozenset({"adapters", "journal", "logrotate", "monitor", "rpc"})
RESTRICTED_LIBRARIES = {
    "sqlite3": frozenset({"snapshots", "storage"}),
    "websockets": frozenset({"client", "disconnect", "list", "send", "server", "watchdog"}),
}
# Adapters are reached only through their listed importers. The server, the CLIs
# and the ports get a `MessageStore` from `bootstrap`; none imports it. `launchd`
# runs `launchctl`, and only the spawn arbitration may ask it.
RESTRICTED_MODULES = {
    "launchd": frozenset({"spawn"}),
    "rescue_file": frozenset({"bootstrap"}),
    "snapshots": frozenset({"bootstrap"}),
    "storage": frozenset({"bootstrap"}),
}
LINKED_PATHS = ("bin", "requirements.txt")


def imported_names(source: str) -> Iterator[str]:
    """Dotted names imported anywhere in `source`, including nested imports."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            yield from _names_from(node)


def _names_from(node: ast.ImportFrom) -> Iterator[str]:
    module = node.module or ""
    if node.level:
        module = f"bin.{module}" if module else "bin"
    return (f"{module}.{alias.name}" for alias in node.names)


def _core_target(parts: list[str]) -> str | None:
    if parts[0] == "bin":
        return parts[1] if len(parts) > 1 else None
    return parts[0] if parts[0] in LAYERS else None


def _layer_violation(module: str, target: str) -> str | None:
    if target not in LAYERS:
        return f"{module}: imports '{target}', which has no assigned layer"
    if LAYERS[target] >= LAYERS[module]:
        return f"{module}: may not import '{target}' from the same or a higher layer"
    return None


def import_violation(module: str, name: str) -> str | None:
    parts = name.split(".")
    if parts[0] in ADAPTER_MODULES:
        return f"{module}: the core may not import adapter module '{parts[0]}'"
    owners = RESTRICTED_LIBRARIES.get(parts[0])
    if owners is not None and module not in owners:
        return f"{module}: '{parts[0]}' is only reachable through its owning module"
    target = _core_target(parts)
    owners = RESTRICTED_MODULES.get(target or "")
    if owners is not None and module not in owners:
        through = "the composition root" if owners == {"bootstrap"} else ", ".join(sorted(owners))
        return f"{module}: adapter '{target}' is only reachable through {through}"
    return _layer_violation(module, target) if target else None


def module_violations(path: Path) -> Iterator[str]:
    module = path.stem
    if module not in LAYERS:
        yield f"{module}: core module has no assigned layer"
        return
    found = (import_violation(module, n) for n in imported_names(path.read_text()))
    yield from sorted({violation for violation in found if violation})


def _link_violation(root: Path, name: str) -> Iterator[str]:
    link = root / BUNDLE / name
    core = root / CORE / name
    if not link.is_symlink():
        yield f"mirror: bundle '{name}' must be a symlink to the core, not a copy or missing"
    elif link.resolve() != core.resolve():
        yield f"mirror: bundle '{name}' links to {link.resolve()}, not to the core"


def mirror_violations(root: Path) -> Iterator[str]:
    for name in LINKED_PATHS:
        yield from _link_violation(root, name)


def check(root: Path) -> list[str]:
    modules = sorted((root / CORE / "bin").glob("*.py"))
    if not modules:
        return [f"no core modules found under {root / CORE / 'bin'}"]
    violations = [v for path in modules for v in module_violations(path)]
    return violations + list(mirror_violations(root))


def main(root: Path = ROOT) -> int:
    violations = check(root)
    for violation in violations:
        print(f"architecture: {violation}", file=sys.stderr)
    if violations:
        return 1
    print("architecture: OK")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
