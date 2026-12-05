"""What AI assistants changed, for More > AI assistants.

Every tool that changes something (the library or the pedal) adds a line here,
in the data folder of the person the assistant works for, so a guest sees
their own and the owner sees theirs. Only the last :data:`KEEP` lines are kept.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from . import config

KEEP = 200
_lock = threading.Lock()


def _path() -> Path:
    return config.data_dir() / "mcp-activity.jsonl"


def record(assistant: str, action: str, detail: str = "") -> None:
    """One change an assistant made: ``action`` is the tool, ``detail`` says what to."""
    line = json.dumps({"at": time.time(), "assistant": assistant or "AI assistant",
                       "action": action, "detail": detail[:300]})
    with _lock:
        path = _path()
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        lines = [*lines[-(KEEP - 1):], line]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def recent(limit: int = 30) -> list[dict[str, Any]]:
    """The newest changes first."""
    with _lock:
        path = _path()
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    out = []
    for line in reversed(lines[-limit:]):
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out
