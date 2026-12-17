"""Per-task event log a human can follow from a terminal.

Headless Grok 1.0.100 is ``--output-format json``: one object when the process
exits. The bridge keeps that stdout for the invoke contract. This log is the
live view. It is not Grok's session store, not ``~/.grok``, and not a secret
store. Events are one JSON line each, mode 0600, capped, and deleted when a
private task is closed.
"""
from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path
from typing import Any

from .runner.grok_result import sanitize_display_text
from .state.paths import user_state_root

LOG_MAX = 64 * 1024
_TEXT_MAX = 400


def task_log_path(task_id: str) -> Path:
    return user_state_root() / "task-log" / f"{task_id}.log"


def spool_path(task_id: str) -> Path:
    return user_state_root() / "task-spool" / f"{task_id}.out"


def append_event(task_id: str, kind: str, **fields: Any) -> None:
    if not isinstance(task_id, str) or not task_id:
        return
    body = {"t": time.strftime("%H:%M:%S"), "kind": kind}
    for key, value in fields.items():
        if isinstance(value, str):
            shown, _cut = sanitize_display_text(value)
            body[key] = shown[:_TEXT_MAX]
        elif isinstance(value, (int, float, bool)) or value is None:
            body[key] = value
        elif isinstance(value, list) and all(isinstance(item, str) for item in value):
            body[key] = [item[:80] for item in value[:8]]
    line = json.dumps(body, sort_keys=True, separators=(",", ":")) + "\n"
    path = task_log_path(task_id)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink():
        return
    os.chmod(path.parent, 0o700)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC | os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        os.write(fd, line.encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(path, 0o600)
    _trim(path)


def delete_spool(task_id: str) -> None:
    """Remove a finished turn's spool. An interrupted turn keeps the file."""
    path = spool_path(task_id)
    for extra in (path, Path(str(path) + ".err")):
        if extra.is_symlink():
            continue
        try:
            os.unlink(extra)
        except OSError:
            continue


def delete_log(task_id: str) -> None:
    path = task_log_path(task_id)
    if path.is_symlink():
        return
    try:
        os.unlink(path)
    except OSError:
        return


def render_events(raw: str) -> str:
    lines = []
    for row in raw.splitlines():
        try:
            event = json.loads(row)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        kind = str(event.get("kind") or "event")
        rest = " ".join(f"{key}={event[key]}" for key in sorted(event) if key not in {"t", "kind"})
        lines.append(f"{event.get('t', '')} {kind} {rest}".rstrip())
    return "\n".join(lines) + ("\n" if lines else "")


def render_log(task_id: str) -> str:
    path = task_log_path(task_id)
    if not path.is_file() or path.is_symlink():
        return ""
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return render_events(raw)


def follow_log(task_id: str) -> None:
    """Print the log and keep printing new lines until interrupted."""
    import sys
    path = task_log_path(task_id)
    sys.stdout.write(render_log(task_id))
    sys.stdout.flush()
    offset = path.stat().st_size if path.is_file() and not path.is_symlink() else 0
    pending = ""
    while True:
        time.sleep(0.2)
        if not path.is_file() or path.is_symlink():
            continue
        size = path.stat().st_size
        if size < offset:
            offset = 0
        if size == offset:
            continue
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            handle.seek(offset)
            chunk = handle.read()
            offset = handle.tell()
        pending += chunk
        if "\n" not in pending:
            continue
        done, pending = pending.rsplit("\n", 1)
        sys.stdout.write(render_events(done + "\n"))
        sys.stdout.flush()


def _trim(path: Path) -> None:
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size <= LOG_MAX:
        return
    data = path.read_bytes()[-LOG_MAX:]
    cut = data.find(b"\n")
    if cut >= 0:
        data = data[cut + 1:]
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    os.chmod(path, 0o600)
    if stat.S_IMODE(path.stat().st_mode) != 0o600:
        os.chmod(path, 0o600)
