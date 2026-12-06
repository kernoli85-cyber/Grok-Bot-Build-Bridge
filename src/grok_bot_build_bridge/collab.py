"""Bounded Bot ↔ Build task: one JSON call at a time, no Grok config writes.

A task id is the Bot's handle. A Grok session id, when the headless JSON result
includes one, stays in a private 0600 task file and is not returned. Each model
call still needs its own dry-run consent token. ``--resume`` is passed only when
a session id was captured. Whether the installed Grok honors that flag together
with the deny list is not claimed here; the selected files are packed again on
every turn so the bridge-controlled context does not depend on resume.

Follow-up calls do not write the workspace. A reviewed multi-file apply is a
separate model-free confirmation and is not an atomic transaction. The only
check command is a fixed catalog entry, never a string from the model.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from .context_pack import ContextError, load_or_create_consent_key
from .runner.grok_result import sanitize_display_text
from .state.paths import user_config_root

TURNS_MAX_LIMIT = 4
FILES_MAX = 4
REPORT_MAX = 2000
TASK_TTL_SEC = 24 * 60 * 60
_TASK_RE = __import__("re").compile(r"^[0-9a-f]{16}$")
_CWD_RE = __import__("re").compile(r"^/tmp/gbbb-ask-[a-f0-9]{16}$")
_CHECK_RUNNER: Callable | None = None
_PROBE_RUNNER: Callable | None = None


class CollabError(Exception):
    def __init__(self, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra


def _token(key: bytes, binding: dict) -> str:
    payload = json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(key, b"task\x00" + payload, hashlib.sha256).hexdigest()[:32]


def _tasks_dir() -> Path:
    root = user_config_root()
    path = root / "tasks"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise CollabError("task_store_unsafe", "task directory must not be a symlink")
    os.chmod(path, 0o700)
    return path


def _write_task(doc: dict) -> None:
    path = _tasks_dir() / f"{doc['task_id']}.json"
    if path.is_symlink():
        raise CollabError("task_store_unsafe", "task file must not be a symlink")
    blob = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, blob)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def _read_task(task_id: str) -> dict:
    if not isinstance(task_id, str) or not _TASK_RE.fullmatch(task_id):
        raise CollabError("field_invalid", "task_id must be 16 lowercase hex characters")
    path = _tasks_dir() / f"{task_id}.json"
    if path.is_symlink():
        raise CollabError("task_store_unsafe", "task file must not be a symlink")
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError:
        raise CollabError("task_not_found", "no such task") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.getuid() \
                or stat.S_IMODE(st.st_mode) & 0o077:
            raise CollabError("task_store_unsafe", "task file is not a private regular file")
        raw = os.read(fd, 1_000_000)
    finally:
        os.close(fd)
    try:
        doc = json.loads(raw.decode())
    except (UnicodeError, json.JSONDecodeError):
        raise CollabError("task_store_unsafe", "task file is not valid JSON") from None
    if not isinstance(doc, dict) or doc.get("schema") != "gbbb.task/v1" or doc.get("task_id") != task_id:
        raise CollabError("task_store_unsafe", "task file schema does not match")
    created = doc.get("created_at")
    if isinstance(created, (int, float)) and time.time() - float(created) > TASK_TTL_SEC:
        _remove_cwd(doc.get("session_cwd"))
        doc["session_id"] = None
        doc["session_cwd"] = None
        doc["proposal"] = None
        doc["phase"] = "expired"
        _write_task(doc)
    return doc


def _public(doc: dict, *, report: bool) -> dict[str, Any]:
    body = {
        "schema": "gbbb.task_report/v1",
        "task_id": doc["task_id"],
        "phase": doc["phase"],
        "turn": doc["turns_used"],
        "turns_max": doc["turns_max"],
        "has_session": bool(doc.get("session_id")),
        "file_count": len(doc["files"]),
        "files": list(doc["files"]),
        "proposal_saved": bool(doc.get("proposal")),
        "model_call": False,
        "source_writes": False,
        "retry": False,
        "stored_task": True,
        "db": False,
        "outbox": False,
        "mcp": False,
        "limits": {
            "resume": "passed only when a session id was captured; not re-verified on every installed build",
            "context": "selected files are packed again on every model turn",
            "apply": "multi-file apply is not atomic and does not roll back",
            "checks": "only the fixed catalog; a check may still write its own cache",
            "turns": doc["turns_max"],
        },
    }
    if report and doc.get("report"):
        body["report"] = doc["report"]
    else:
        body["report_present"] = bool(doc.get("report"))
    return body


def _flag(obj: dict, name: str) -> bool:
    if name not in obj:
        return False
    if not isinstance(obj[name], bool):
        raise CollabError("field_invalid", f"{name} must be a boolean")
    return obj[name]


def _model_gate(obj: dict) -> bool:
    execute = _flag(obj, "execute")
    allow = _flag(obj, "allow_model_call")
    if "show_report" in obj and not isinstance(obj["show_report"], bool):
        raise CollabError("field_invalid", "show_report must be a boolean")
    if obj.get("show_report") and not execute:
        raise CollabError("field_invalid", "show_report requires execute")
    if not execute and (allow or "confirm_send" in obj):
        raise CollabError("field_invalid", "allow_model_call and confirm_send require execute")
    if execute and not allow:
        raise CollabError("model_call_gated", "real call requires allow_model_call")
    if execute and "confirm_send" not in obj:
        raise CollabError("send_not_confirmed", "real call requires confirm_send from the dry-run")
    if "max_turns" in obj and obj["max_turns"] != 1:
        raise CollabError("field_invalid", "max_turns must be 1")
    return execute


def _timeout_of(obj: dict, choice) -> float:
    if "timeout_sec" not in obj:
        return 180.0
    value = obj["timeout_sec"]
    ceiling = float(choice.timeout_ceiling_sec)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not (0 < float(value) <= ceiling):
        raise CollabError("field_invalid", f"timeout_sec must be a number from 0 to {ceiling:g}")
    return float(value)


def _given_executable(value: Any) -> str:
    from .invoke import InvokeError, _executable
    try:
        return _executable(value)
    except InvokeError as exc:
        raise CollabError(exc.code, exc.message) from None


def _cwd_owned(path: Any) -> bool:
    from .state.paths import is_task_cwd
    if isinstance(path, str) and (_CWD_RE.fullmatch(path) or is_task_cwd(path)):
        return True
    return False


def make_task_cwd(task_id: str) -> str:
    from .state.paths import task_cwd_root
    if not _TASK_RE.fullmatch(task_id):
        raise CollabError("field_invalid", "task_id must be 16 lowercase hex characters")
    root = task_cwd_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink():
        raise CollabError("task_store_unsafe", "task directory must not be a symlink")
    os.chmod(root, 0o700)
    path = root / task_id
    os.mkdir(path, 0o700)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() \
            or stat.S_IMODE(st.st_mode) != 0o700 or os.listdir(path):
        raise CollabError("cwd_untrusted", "the task directory failed verification")
    return str(path)


def _replace_session_cwd(doc: dict) -> str:
    """Drop the resumed Grok session and allocate a new private directory.

    The task id and turn count stay. The old directory is removed after the
    task file points at the new one.
    """
    import secrets
    old = doc.get("session_cwd")
    fresh = make_task_cwd(secrets.token_hex(8))
    doc["session_id"] = None
    doc["session_cwd"] = fresh
    _write_task(doc)
    if old != fresh:
        _remove_cwd(old)
    return fresh


def _remove_cwd(path: Any) -> None:
    if not _cwd_owned(path):
        return
    try:
        st = os.lstat(path)
    except OSError:
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        return
    if stat.S_IMODE(st.st_mode) != 0o700:
        return
    nested: list[str] = []
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            names = os.listdir(cur)
        except OSError:
            continue
        for name in names:
            full = os.path.join(cur, name)
            try:
                child = os.lstat(full)
            except OSError:
                continue
            if stat.S_ISDIR(child.st_mode) and not stat.S_ISLNK(child.st_mode):
                stack.append(full)
                nested.append(full)
            else:
                try:
                    os.unlink(full)
                except OSError:
                    pass
    for directory in reversed(nested):
        try:
            os.rmdir(directory)
        except OSError:
            pass
    try:
        os.rmdir(path)
    except OSError:
        pass


def _cwd_missing(message: str, **extra: Any) -> None:
    raise CollabError("session_cwd_missing", message, hint="Start a new task-open.", **extra)


def _task_cwd(doc: dict) -> str:
    path = doc.get("session_cwd")
    if not _cwd_owned(path):
        _cwd_missing("The task directory is gone.")
    try:
        st = os.lstat(path)
    except OSError:
        _cwd_missing("The task directory is gone.")
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() \
            or stat.S_IMODE(st.st_mode) != 0o700:
        _cwd_missing("The task directory is not usable.")
    return path


def _choice(model: dict):
    from .invoke import InvokeError, _model_choice
    if not isinstance(model, dict):
        raise CollabError("schema_invalid", "model must be an object")
    try:
        return _model_choice({"model": model}, None)
    except InvokeError as exc:
        raise CollabError(exc.code, exc.message) from None


def _files(value: Any) -> list[str]:
    if not isinstance(value, list) or not 1 <= len(value) <= FILES_MAX or not all(isinstance(x, str) for x in value):
        raise CollabError("field_invalid", f"files must be 1..{FILES_MAX} strings")
    if len(set(value)) != len(value):
        raise CollabError("field_invalid", "duplicate file")
    return list(value)


def _text(value: Any, label: str) -> str:
    from .context_pack import MAX_QUESTION_BYTES, _BAD
    if not isinstance(value, str) or not value.strip() or len(value.encode()) > MAX_QUESTION_BYTES or _BAD.search(value):
        raise CollabError("field_invalid", f"{label} must be short plain text")
    return value.strip()


def _pack(source: str, files: list[str], question: str, key: bytes):
    from .context_cli import _stage_and_pack
    from .snapshot_posix import SnapshotError
    try:
        packed, rep = _stage_and_pack(source, files, question, key)
    except ContextError as exc:
        raise CollabError(exc.code, exc.message) from None
    except SnapshotError as exc:
        raise CollabError(exc.code, exc.message) from None
    except OSError:
        raise CollabError("io_error", "unexpected OSError (details withheld: may contain paths)") from None
    summary = packed.summary()
    summary["per_file_bytes"] = [{"path": rel, "bytes": len(data)} for rel, data in rep.files]
    return packed.prompt, summary


def _fail_result(res: dict) -> None:
    cause = res.get("error_code") or "execution_failed"
    extra = {"result_status": res.get("status"), "error_code": cause}
    if res.get("model_identity"):
        extra["model_identity"] = res["model_identity"]
    if res.get("reported_usage_keys"):
        extra["reported_usage_keys"] = res["reported_usage_keys"]
    if cause == "session_cwd_missing":
        _cwd_missing("The task directory is gone.", **extra)
    if cause == "model_identity_mismatch":
        raise CollabError(
            "model_identity_mismatch",
            "Grok reported different modelUsage keys than expect_usage_keys.",
            hint="This costs one model call; there is no cheaper check. Copy reported_usage_keys into expect_usage_keys.",
            **extra)
    if cause == "timeout":
        raise CollabError(
            "timeout",
            "The model call exceeded timeout_sec.",
            hint="Raise timeout_sec on the next dry-run. It cannot exceed the model ceiling.",
            **extra)
    raise CollabError("execution_" + str(res.get("status") or "failed"),
                      "the model call did not succeed",
                      hint=cause, **extra)


def _run_model(executable: str, prompt: str, choice, *, resume: str | None, show: bool,
               timeout_sec: float, cwd: str | None, keep_cwd: bool
               ) -> tuple[dict, str | None, str, str, str]:
    from .runner import posix_local as PL
    created = cwd is None
    if created:
        cwd = PL.make_private_cwd()
    try:
        PL.validate_executable(executable)
        plan = PL.build_local_plan(
            grok_path=executable, cwd=cwd, prompt=prompt, model=choice, max_turns=1,
            timeout_sec=timeout_sec, resume_session=resume)
    except PL.RunnerError as exc:
        if created:
            PL._cleanup_cwd(cwd)
        raise CollabError(exc.code, exc.message) from None
    except Exception:
        if created:
            PL._cleanup_cwd(cwd)
        raise
    res = PL.run_local(plan, capture_text=True, capture_session=True, keep_cwd=True)
    session = res.pop("captured_session", None)
    text = res.pop("captured_text", None) or ""
    res.pop("captured_meta", None)
    res.pop("structured_state", None)
    res.pop("structured_value", None)
    shown, _cut = sanitize_display_text(text if show else "")
    if res.get("status") != "succeeded":
        if created:
            _remove_cwd(cwd)
        _fail_result(res)
    if not keep_cwd and created:
        _remove_cwd(cwd)
    return res, session if isinstance(session, str) else None, text, shown if show else "", cwd


def _open_binding(executable: str, choice, files: list[str], goal: str, turns_max: int, prompt: str,
                  timeout_sec: float) -> dict:
    return {
        "op": "task-open", "executable": executable,
        "executable_realpath": os.path.realpath(executable),
        "model_id": choice.model_id, "expect_usage_keys": list(choice.expect_usage_keys),
        "files": files, "goal_sha256": hashlib.sha256(goal.encode()).hexdigest(),
        "turns_max": turns_max, "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "timeout_sec": timeout_sec, "max_turns": 1,
    }


def task_open(obj: dict) -> tuple[dict, int]:
    execute = _model_gate(obj)
    executable = _given_executable(obj["executable"])
    files = _files(obj.get("files"))
    goal = _text(obj.get("goal"), "goal")
    turns_max = obj.get("turns_max", TURNS_MAX_LIMIT)
    if isinstance(turns_max, bool) or not isinstance(turns_max, int) or not 1 <= turns_max <= TURNS_MAX_LIMIT:
        raise CollabError("field_invalid", f"turns_max must be 1..{TURNS_MAX_LIMIT}")
    choice = _choice(obj["model"])
    timeout_sec = _timeout_of(obj, choice)
    show = bool(obj.get("show_report"))
    key, created = load_or_create_consent_key(str(user_config_root() / "consent.key"))
    prompt, context = _pack(obj["source"], files, "Task. Do not edit files or claim that you did.\n" + goal, key)
    binding = _open_binding(executable, choice, files, goal, turns_max, prompt, timeout_sec)
    token = _token(key, binding)
    if not execute:
        return {"schema": "gbbb.invoke/v1", "op": "task-open", "mode": "dry_run", "model_call": False,
                "consent_token": token, "source_writes": False, "stored_task": False, "turns_max": turns_max,
                "timeout_sec": timeout_sec, "context": context,
                "writes": {"consent_key_created": created, "db": False, "outbox": False}}, 0
    if obj.get("confirm_send") != token:
        raise CollabError("consent_mismatch", "token does not match this task open")
    import secrets
    task_id = secrets.token_hex(8)
    cwd = make_task_cwd(task_id)
    try:
        res, session, _raw, report, cwd = _run_model(
            executable, prompt, choice, resume=None, show=show, timeout_sec=timeout_sec,
            cwd=cwd, keep_cwd=True)
    except CollabError:
        _remove_cwd(cwd)
        raise
    doc = {
        "schema": "gbbb.task/v1", "task_id": task_id, "source": obj["source"], "files": files,
        "goal_sha256": binding["goal_sha256"], "executable": executable,
        "executable_realpath": binding["executable_realpath"],
        "model": {"id": choice.model_id, "kind": "custom_local",
                  "expect_usage_keys": list(choice.expect_usage_keys)},
        "turns_used": 1, "turns_max": turns_max, "timeout_sec": timeout_sec,
        "session_id": session, "session_cwd": cwd, "created_at": time.time(),
        "phase": "open" if session else "no_session", "report": report, "proposal": None,
    }
    _write_task(doc)
    body = _public(doc, report=show)
    body.update(mode="execute", model_call=True, result_status=res.get("status"),
                model_identity=res.get("model_identity"))
    if res.get("reported_usage_keys"):
        body["reported_usage_keys"] = res["reported_usage_keys"]
    return body, 0


def task_status(obj: dict) -> tuple[dict, int]:
    doc = _read_task(obj.get("task_id"))
    return _public(doc, report=bool(doc.get("report"))), 0


def _same_binary(doc: dict) -> None:
    current = os.path.realpath(doc["executable"])
    if current != doc.get("executable_realpath"):
        raise CollabError("executable_changed", "the grok path no longer points at the binary this task pinned")


def _turn_room(doc: dict) -> None:
    if doc.get("phase") == "expired":
        raise CollabError("task_expired", "this task is past its lifetime")
    if doc["turns_used"] >= doc["turns_max"]:
        raise CollabError("turn_cap", "the task turn cap is already used")


def task_continue(obj: dict) -> tuple[dict, int]:
    execute = _model_gate(obj)
    doc = _read_task(obj.get("task_id"))
    _turn_room(doc)
    if not doc.get("session_id"):
        raise CollabError("session_unavailable", "this task has no captured session to continue")
    cwd = _task_cwd(doc)
    follow = _text(obj.get("follow_up"), "follow_up")
    show = bool(obj.get("show_report")) and execute
    choice = _choice(doc["model"])
    timeout_sec = _timeout_of(obj, choice)
    _same_binary(doc)
    key, _created = load_or_create_consent_key(str(user_config_root() / "consent.key"))
    prompt, context = _pack(doc["source"], doc["files"],
                            "Follow-up. Do not edit files or claim that you did.\n" + follow, key)
    binding = {
        "op": "task-continue", "task_id": doc["task_id"], "turns_used": doc["turns_used"],
        "follow_sha256": hashlib.sha256(follow.encode()).hexdigest(),
        "session_sha256": hashlib.sha256(doc["session_id"].encode()).hexdigest(),
        "cwd": cwd, "executable": doc["executable"],
        "executable_realpath": doc["executable_realpath"],
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "timeout_sec": timeout_sec, "max_turns": 1,
    }
    token = _token(key, binding)
    if not execute:
        return {"schema": "gbbb.invoke/v1", "op": "task-continue", "mode": "dry_run", "model_call": False,
                "task_id": doc["task_id"], "consent_token": token, "source_writes": False,
                "timeout_sec": timeout_sec, "context": context}, 0
    if obj.get("confirm_send") != token:
        raise CollabError("consent_mismatch", "token does not match this follow-up")
    res, session, _raw, report, _cwd = _run_model(
        doc["executable"], prompt, choice, resume=doc["session_id"], show=show,
        timeout_sec=timeout_sec, cwd=cwd, keep_cwd=True)
    doc["turns_used"] += 1
    if session:
        doc["session_id"] = session
    if doc.get("phase") not in {"applied", "proposal_ready"}:
        doc["phase"] = "open"
    doc["report"] = report or doc.get("report") or ""
    _write_task(doc)
    body = _public(doc, report=show)
    body.update(mode="execute", model_call=True, result_status=res.get("status"),
                model_identity=res.get("model_identity"))
    if res.get("reported_usage_keys"):
        body["reported_usage_keys"] = res["reported_usage_keys"]
    return body, 0


def task_propose(obj: dict) -> tuple[dict, int]:
    from .proposal import proposal_token, stage_proposal
    from .snapshot_posix import SnapshotError
    execute = _model_gate(obj)
    doc = _read_task(obj.get("task_id"))
    _turn_room(doc)
    _task_cwd(doc)
    files = _files(obj["files"]) if "files" in obj else list(doc["files"])
    if any(path not in doc["files"] for path in files):
        raise CollabError("field_invalid", "propose files must be part of the task selection")
    instruction = _text(obj.get("instruction"), "instruction")
    fmt = obj.get("replacement_format", "json-v1")
    if fmt != "json-v1":
        raise CollabError("field_invalid", "task-propose accepts json-v1 in this version")
    for name in ("show_proposal", "save_proposal", "return_replacement"):
        if _flag(obj, name) and not execute:
            raise CollabError("field_invalid", f"{name} requires execute")
    show = bool(obj.get("show_proposal"))
    save = bool(obj.get("save_proposal"))
    ret = bool(obj.get("return_replacement"))
    choice = _choice(doc["model"])
    timeout_sec = _timeout_of(obj, choice)
    _same_binary(doc)
    key, _created = load_or_create_consent_key(str(user_config_root() / "consent.key"))
    try:
        packed, texts, _skipped = stage_proposal(doc["source"], files, instruction, key, fmt)
    except (ContextError, SnapshotError) as exc:
        raise CollabError(exc.code, exc.message) from None
    except OSError:
        raise CollabError("io_error", "unexpected OSError (details withheld: may contain paths)") from None
    bases = dict(texts)
    binding = {
        "op": "task-propose", "task_id": doc["task_id"], "files": files, "format": fmt,
        "instruction_sha256": hashlib.sha256(instruction.encode()).hexdigest(),
        "prompt_sha256": hashlib.sha256(packed.prompt.encode()).hexdigest(),
        "timeout_sec": timeout_sec, "max_turns": 1,
        "executable": doc["executable"], "executable_realpath": doc.get("executable_realpath"),
    }
    token = _token(key, binding)
    if not execute:
        return {"schema": "gbbb.invoke/v1", "op": "task-propose", "mode": "dry_run", "model_call": False,
                "task_id": doc["task_id"], "consent_token": token, "source_writes": False,
                "proposal_saved": False}, 0
    if obj.get("confirm_send") != token:
        raise CollabError("consent_mismatch", "token does not match this propose")
    res, session, raw, _shown, _cwd = _run_model(
        doc["executable"], packed.prompt, choice, resume=doc.get("session_id"), show=False,
        timeout_sec=timeout_sec, cwd=doc.get("session_cwd"), keep_cwd=True)
    from .proposal import ProposalError, parse_proposal
    try:
        proposed = parse_proposal(raw, files, fmt=fmt, nonce="")
    except ProposalError as exc:
        _replace_session_cwd(doc)
        if exc.code == "proposal_chatter":
            hint = ("This rejected proposal did not count toward turns_max. "
                    "The next task-propose starts a fresh Grok session in this same task. "
                    "The task id is unchanged.")
        else:
            hint = ("This rejected proposal did not count toward turns_max. "
                    "The next task-propose starts a fresh Grok session in this same task.")
        raise CollabError(exc.code, exc.message, hint=hint,
                          turns_used=doc["turns_used"], turns_max=doc["turns_max"]) from None
    doc["turns_used"] += 1
    if isinstance(session, str) and session:
        doc["session_id"] = session
    ptoken = proposal_token(key, files, bases, proposed, fmt=fmt)
    saved = None
    if save:
        saved = {
            "format": fmt, "token": ptoken, "files": files,
            "base_sha256": [hashlib.sha256(bases[path].encode()).hexdigest() for path in files],
            "bases": {path: bases[path] for path in files},
            "proposed": {path: proposed[path] for path in files},
        }
        doc["proposal"] = saved
        doc["phase"] = "proposal_ready"
    _write_task(doc)
    body = _public(doc, report=False)
    body.update(mode="execute", model_call=True, op="task-propose", proposal_saved=bool(saved),
                proposal_token=ptoken, source_writes=False,
                result_status=res.get("status"), model_identity=res.get("model_identity"),
                base_sha256=[hashlib.sha256(bases[path].encode()).hexdigest() for path in files])
    if res.get("reported_usage_keys"):
        body["reported_usage_keys"] = res["reported_usage_keys"]
    if ret:
        body["replacement"] = {
            "schema": "gbbb.file_replacements/v1",
            "files": [{"path": path, "content": proposed[path]} for path in files],
        }
    if show:
        from .proposal import review
        body["proposal"] = review(files, bases, proposed, key, show=True, fmt=fmt)
        body["proposal"].pop("stored", None)
    return body, 0


def task_apply(obj: dict) -> tuple[dict, int]:
    from .apply_file import ApplyError, run_apply_set
    doc = _read_task(obj.get("task_id"))
    saved = doc.get("proposal")
    if not isinstance(saved, dict):
        raise CollabError("proposal_missing", "save the proposal before apply")
    key, _created = load_or_create_consent_key(str(user_config_root() / "consent.key"))
    try:
        replacements = {path: saved["proposed"][path] for path in saved["files"]}
        body, code = run_apply_set(
            source=doc["source"], replacements=replacements, key=key,
            base_sha256=saved["base_sha256"], proposal_token=saved["token"],
            replacement_format=saved["format"], show_diff=_flag(obj, "show_diff"),
            confirm_apply=obj.get("confirm_apply"))
    except ApplyError as exc:
        raise CollabError(exc.code, exc.message) from None
    body["task_id"] = doc["task_id"]
    if body.get("applied") and obj.get("confirm_apply"):
        doc["phase"] = "applied"
        doc["proposal"] = None
        _write_task(doc)
    return body, code


def check_argv(python: str) -> list[str]:
    return [python, "-m", "pytest", "-q", "--tb=line", "-p", "no:cacheprovider"]


def _python_path(value: Any) -> str:
    if value is None:
        return sys.executable
    if not isinstance(value, str) or not value.startswith("/") or any(ch in value for ch in " \t\n|&;<>`$"):
        raise CollabError("field_invalid", "python must be an absolute path")
    if not os.path.isfile(value) or not os.access(value, os.X_OK):
        raise CollabError("check_unavailable", "the check interpreter is not executable")
    return value


def _redact_interpreter(text: str, python: str) -> str:
    """Drop the absolute interpreter path. Keep its basename."""
    paths = [python]
    try:
        real = os.path.realpath(python)
    except OSError:
        real = python
    if real not in paths:
        paths.append(real)
    out = text
    for path in sorted(paths, key=len, reverse=True):
        if path:
            out = out.replace(path, os.path.basename(path) or "python")
    return out


def run_allowlisted_check(check_id: str, cwd: str, python: str) -> dict[str, Any]:
    if check_id != "pytest-quiet":
        raise CollabError("check_refused", "check must be one of the fixed catalog ids")
    argv = check_argv(python)
    if _CHECK_RUNNER is not None:
        return _CHECK_RUNNER(argv, cwd)
    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
    if os.environ.get("HOME"):
        env["HOME"] = os.environ["HOME"]
    try:
        pre = subprocess.run([python, "-m", "pytest", "--version"], cwd=cwd, env=env, shell=False,
                             capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise CollabError("check_timeout", "the check exceeded its time limit") from None
    except OSError:
        raise CollabError("check_unavailable", "the check could not be started") from None
    if pre.returncode != 0:
        tail, _cut = sanitize_display_text(_redact_interpreter((pre.stderr or pre.stdout or "")[-500:], python))
        raise CollabError("check_unavailable", "pytest not importable", stderr_tail=tail)
    try:
        proc = subprocess.run(argv, cwd=cwd, env=env, shell=False, capture_output=True,
                              text=True, timeout=60)
    except subprocess.TimeoutExpired:
        raise CollabError("check_timeout", "the check exceeded its time limit") from None
    except OSError:
        raise CollabError("check_unavailable", "the check could not be started") from None
    out, cut = sanitize_display_text(proc.stdout or "")
    err, _err_cut = sanitize_display_text(_redact_interpreter((proc.stderr or "")[-500:], python))
    return {"exit_code": proc.returncode, "stdout": out[:REPORT_MAX],
            "stdout_cut": cut or len(proc.stdout or "") > REPORT_MAX, "stderr_tail": err}


def task_check(obj: dict) -> tuple[dict, int]:
    from .apply_file import _open_chain, _source_parts
    doc = _read_task(obj.get("task_id"))
    execute = _flag(obj, "execute")
    if execute and "confirm_send" not in obj:
        raise CollabError("send_not_confirmed", "real call requires confirm_send from the dry-run")
    if not execute and "confirm_send" in obj:
        raise CollabError("field_invalid", "confirm_send requires execute")
    check_id = obj.get("check")
    if check_id != "pytest-quiet":
        raise CollabError("check_refused", "check must be one of the fixed catalog ids")
    python = _python_path(obj.get("python"))
    key, _created = load_or_create_consent_key(str(user_config_root() / "consent.key"))
    binding = {"op": "task-check", "task_id": doc["task_id"], "check": check_id, "python": python,
               "source_sha256": hashlib.sha256(doc["source"].encode()).hexdigest()}
    token = _token(key, binding)
    if not execute:
        shown = check_argv("<python>")
        return {"schema": "gbbb.invoke/v1", "op": "task-check", "mode": "dry_run", "model_call": False,
                "task_id": doc["task_id"], "check": check_id, "consent_token": token,
                "argv": shown, "source_writes": False}, 0
    if obj.get("confirm_send") != token:
        raise CollabError("consent_mismatch", "token does not match this check")
    fd, _idents = _open_chain(_source_parts(doc["source"]), os.geteuid())
    os.close(fd)
    result = run_allowlisted_check(check_id, doc["source"], python)
    if doc.get("phase") not in {"applied", "proposal_ready"}:
        doc["phase"] = "checked"
    _write_task(doc)
    body = _public(doc, report=False)
    body.update(mode="execute", model_call=False, op="task-check", check=result)
    return body, 0 if result["exit_code"] == 0 else 3


def run_task(obj: dict) -> tuple[dict, int]:
    op = obj.get("op")
    if op == "task-open":
        return task_open(obj)
    if op == "task-status":
        return task_status(obj)
    if op == "task-continue":
        return task_continue(obj)
    if op == "task-propose":
        return task_propose(obj)
    if op == "task-apply":
        return task_apply(obj)
    if op == "task-check":
        return task_check(obj)
    if op == "task-close":
        return task_close(obj)
    raise CollabError("schema_invalid", "unknown task op")


def task_close(obj: dict) -> tuple[dict, int]:
    doc = _read_task(obj.get("task_id"))
    _remove_cwd(doc.get("session_cwd"))
    path = _tasks_dir() / f"{doc['task_id']}.json"
    try:
        os.unlink(path)
    except OSError:
        raise CollabError("io_error", "the task file could not be removed") from None
    return {"schema": "gbbb.task_report/v1", "task_id": doc["task_id"], "phase": "closed",
            "has_session": False, "model_call": False, "source_writes": False, "stored_task": False}, 0


def invoke_plan(*, live: bool, grok: str | None = None) -> dict[str, Any]:
    """Fixture plans use placeholders. Live plans name this process's distro, user, and binaries."""
    example = {
        "mode": "example",
        "distro": "<distro>",
        "user": "<user>",
        "companion": "<venv>/bin/grok-bot-build-bridge",
        "grok": "<path-ending-in-grok>",
        "argv": ["wsl.exe", "-d", "<distro>", "-u", "<user>", "--exec",
                 "<venv>/bin/grok-bot-build-bridge", "invoke"],
        "note": "Placeholder invoke command, not this machine.",
    }
    if not live:
        return example
    import getpass
    import shutil
    from .mcp_facade.scope import runtime_location
    loc = runtime_location()["runtime_location"]
    companion = shutil.which("grok-bot-build-bridge") or (sys.argv[0] if sys.argv else "")
    companion = os.path.abspath(companion) if companion else None
    grok = grok or shutil.which("grok")
    distro = os.environ.get("WSL_DISTRO_NAME") or None
    user = getpass.getuser()
    if loc == "wsl" and distro and companion:
        argv = ["wsl.exe", "-d", distro, "-u", user, "--exec", companion, "invoke"]
        note = "Detected WSL invoke command for this process."
    elif loc == "windows_host":
        argv = ["wsl.exe", "-d", "<distro>", "-u", "<user>", "--exec",
                companion or "<venv>/bin/grok-bot-build-bridge", "invoke"]
        note = "Windows host. Distro and user still have to be chosen; companion is this process when found."
    else:
        argv = [companion or "grok-bot-build-bridge", "invoke"]
        note = "This process is not WSL. Invoke runs directly here."
    return {"mode": "detected", "runtime_location": loc, "distro": distro, "user": user,
            "companion": companion, "grok": grok, "argv": argv, "note": note}


def probe_alias(executable: str, alias: str) -> dict[str, Any]:
    """One opt-in model call. Returns usage-key names only, not the answer."""
    if _PROBE_RUNNER is not None:
        return _PROBE_RUNNER(executable, alias)
    from .invoke import _model_choice
    from .runner import posix_local as PL
    exe = _given_executable(executable)
    choice = _model_choice({"model": {"id": alias, "kind": "custom_local", "expect_usage_keys": [alias]}}, 60.0)
    cwd = PL.make_private_cwd()
    try:
        PL.validate_executable(exe)
        plan = PL.build_local_plan(grok_path=exe, cwd=cwd, prompt="Reply ok.", model=choice,
                                   max_turns=1, timeout_sec=60.0)
    except PL.RunnerError as exc:
        PL._cleanup_cwd(cwd)
        raise CollabError(exc.code, exc.message) from None
    except Exception:
        PL._cleanup_cwd(cwd)
        raise
    res = PL.run_local(plan, capture_text=False, capture_session=False, keep_cwd=False)
    return {"alias": alias, "model_call": True, "model_identity": res.get("model_identity"),
            "reported_usage_keys": list(res.get("reported_usage_keys") or [])}


_PYTEST_CANDIDATES = ("/usr/bin/python3", "/usr/bin/python")


def _pytest_imports(python: str) -> bool:
    if not python or not os.path.isfile(python) or not os.access(python, os.X_OK):
        return False
    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
    if os.environ.get("HOME"):
        env["HOME"] = os.environ["HOME"]
    try:
        pre = subprocess.run([python, "-m", "pytest", "--version"], shell=False, capture_output=True,
                             text=True, timeout=30, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return pre.returncode == 0


def _pytest_report(python: str) -> dict[str, Any]:
    available = _pytest_imports(python)
    report: dict[str, Any] = {
        "probed": True, "available": available, "python": python,
        "reason": None if available else "pytest not importable",
    }
    suggested = python if available else None
    if suggested is None:
        for cand in _PYTEST_CANDIDATES:
            if cand != python and _pytest_imports(cand):
                suggested = cand
                break
    if suggested:
        report["suggested_python"] = suggested
    return report


def run_setup(*, live: bool = False, save: bool = False, desired: str | None = None,
              default_backend: str | None = None, overwrite: bool = False,
              probe_alias_name: str | None = None, probe_executable: str | None = None,
              confirm_probe: bool = False) -> dict[str, Any]:
    """Guided report. Writes only the bridge preferences file, and only with save."""
    if confirm_probe and not probe_alias_name:
        raise CollabError("field_invalid", "--confirm-probe requires --probe-alias")
    from .doctor import run_doctor
    from .mcp_facade.scope import runtime_location
    from .model_select import default_settings_path, load_settings
    from .preferences import OperatorPreferences, default_preferences_path, save_preferences
    loc = runtime_location()["runtime_location"]
    doctor = run_doctor(mode="live" if live else "fixture")
    discovered = next((c.get("grok_path") for c in doctor["checks"]
                       if c["id"] == "wsl_grok" and c.get("grok_path")), None)
    aliases: list[str] = []
    settings_path = default_settings_path()
    if settings_path.is_file() and not settings_path.is_symlink():
        try:
            settings = load_settings(settings_path)
            aliases = sorted(settings.aliases)
        except Exception:
            aliases = []
    plan = invoke_plan(live=live, grok=discovered if live else None)
    if live:
        body_pytest = _pytest_report(sys.executable)
    else:
        body_pytest = {"probed": False, "available": None,
                       "note": "Run setup --live to see whether this interpreter can import pytest."}
    body: dict[str, Any] = {
        "schema": "gbbb.setup/v1",
        "mode": "live" if live else "fixture",
        "runtime_location": loc,
        "invoke_transport": plan["note"],
        "invoke_plan": plan,
        "model_aliases": aliases,
        "model_aliases_verified": False,
        "grok_config": "not read and not written",
        "pytest": body_pytest,
        "preferences_present": default_preferences_path().is_file(),
        "doctor_summary": {c["id"]: c["status"] for c in doctor["checks"]},
        "saved": False,
    }
    if probe_alias_name:
        if not live:
            raise CollabError("probe_requires_live", "an alias probe requires a live setup")
        if not confirm_probe:
            body["alias_probe"] = {
                "model_call": False, "status": "planned", "alias": probe_alias_name,
                "notice": ("This probe runs one model call and returns usage-key names only. "
                           "Repeat the command with --confirm-probe to run it. "
                           "It does not edit Grok configuration."),
            }
        else:
            if not probe_executable:
                raise CollabError("field_invalid", "an alias probe requires the grok executable path")
            body["alias_probe"] = probe_alias(probe_executable, probe_alias_name)
            body["alias_probe"]["notice"] = (
                "This probe ran one model call and returned usage-key names only. "
                "It does not edit Grok configuration.")
            body["alias_probe"]["hint"] = "Put reported_usage_keys into the model's expect_usage_keys."
    if not save:
        return body
    if desired not in ("native", "wsl", "both"):
        raise CollabError("field_invalid", "setup --save needs desired native, wsl, or both")
    default = default_backend or ("wsl" if desired == "both" else desired)
    prefs = OperatorPreferences(1, desired, default, None, ())
    save_preferences(prefs, overwrite=overwrite)
    body["saved"] = True
    body["preferences_present"] = True
    body["desired"] = desired
    body["default_backend"] = default
    return body
