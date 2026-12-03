"""What a host hook says in a turn. Pure.

It names who wrote and which message, never what it says: hook output lands in
the host transcript, and a message body can carry somebody's secret.
"""

from __future__ import annotations

import re
from typing import Iterable, Mapping

from bin import shared

LIMIT = 10
PREFIX = "[interagents hook]"
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")


def unchecked(reason: str) -> str:
    return (f"{PREFIX} ENTREGA NO VERIFICADA: no pude mirar el bus ({reason}). "
            "No asuma que no hay mensajes.")


def _token(value: object) -> str:
    return _UNSAFE.sub("?", shared.sanitize_for_stdout(str(value or "")))[:40] or "?"


def without_monitor(
    *, name: str, rows: Iterable[Mapping], bin_dir: str, server_up: bool,
) -> list[str]:
    rows = list(rows)
    lines = [f"{PREFIX} SIN MONITOR VIVO ({name}): nada llega solo; re-arme el monitor."]
    if not server_up:
        lines.append(f"{PREFIX} El servidor del bus no responde: lo nuevo no está entrando.")
    if not rows:
        lines.append(f"{PREFIX} Nada pendiente en este momento.")
        return lines
    more = "+" if len(rows) > LIMIT else ""
    lines.append(f"{PREFIX} {min(len(rows), LIMIT)}{more} mensajes esperando:")
    lines.extend(
        f"  msg={_token(row['id'])} de={_token(row['from_name'])}" for row in rows[:LIMIT])
    lines.append(
        f"{PREFIX} Léalos con `python3 {bin_dir}/state.py get-message <id>` y márquelos "
        f"con `python3 {bin_dir}/state.py mark-read <id>`.")
    return lines
