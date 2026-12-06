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
from pathlib import Path
from typing import Any, Callable

from .context_pack import ContextError, load_or_create_consent_key
from .runner.grok_result import sanitize_display_text
from .state.paths import user_config_root

TURNS_MAX_LIMIT = 4
FILES_MAX = 4
REPORT_MAX = 2000
_TASK_RE = __import__("re").compile(r"^[0-9a-f]{16}$")
CHECKS = {"pytest-quiet": ("pytest", "-q", "--tb=line", "-p", "no:cacheprovider")}
_CHECK_RUNNER: Callable | None = None


class CollabError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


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
        packed, _rep = _stage_and_pack(source, files, question, key)
    except ContextError as exc:
        raise CollabError(exc.code, exc.message) from None
    except SnapshotError as exc:
        raise CollabError(exc.code, exc.message) from None
    except OSError:
        raise CollabError("io_error", "unexpected OSError (details withheld: may contain paths)") from None
    return packed.prompt


def _run_model(executable: str, prompt: str, choice, *, resume: str | None, show: bool
               ) -> tuple[dict, str | None, str, str]:
    from .context_cli import LOCAL_PLACEHOLDER_CWD
    from .runner import posix_local as PL
    from .runner.grok_result import result_text
    try:
        PL.validate_executable(executable)
        cwd = PL.make_private_cwd()
        plan = PL.build_local_plan(
            grok_path=executable, cwd=cwd, prompt=prompt, model=choice, max_turns=1,
            timeout_sec=float(choice.default_timeout_sec or 180.0), resume_session=resume)
        res = PL.run_local(plan, capture_text=True, capture_session=True)
    except PL.RunnerError as exc:
        raise CollabError(exc.code, exc.message) from None
    session = res.pop("captured_session", None)
    text = res.pop("captured_text", None) or ""
    res.pop("captured_meta", None)
    res.pop("structured_state", None)
    res.pop("structured_value", None)
    shown, _cut = sanitize_display_text(text if show else "")
    if res.get("status") != "succeeded":
        raise CollabError("execution_" + str(res.get("status") or "failed"), "the model call did not succeed")
    return res, session if isinstance(session, str) else None, text, shown if show else ""


def _open_binding(executable: str, choice, files: list[str], goal: str, turns_max: int, prompt: str) -> dict:
    return {
        "op": "task-open", "executable": os.path.realpath(executable),
        "model_id": choice.model_id, "expect_usage_keys": list(choice.expect_usage_keys),
        "files": files, "goal_sha256": hashlib.sha256(goal.encode()).hexdigest(),
        "turns_max": turns_max, "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "max_turns": 1,
    }


def task_open(obj: dict) -> tuple[dict, int]:
    executable = obj["executable"]
    files = _files(obj.get("files"))
    goal = _text(obj.get("goal"), "goal")
    turns_max = obj.get("turns_max", TURNS_MAX_LIMIT)
    if isinstance(turns_max, bool) or not isinstance(turns_max, int) or not 1 <= turns_max <= TURNS_MAX_LIMIT:
        raise CollabError("field_invalid", f"turns_max must be 1..{TURNS_MAX_LIMIT}")
    show = bool(obj.get("show_report"))
    choice = _choice(obj["model"])
    key, created = load_or_create_consent_key(str(user_config_root() / "consent.key"))
    prompt = _pack(obj["source"], files, "Task. Do not edit files or claim that you did.\n" + goal, key)
    binding = _open_binding(executable, choice, files, goal, turns_max, prompt)
    token = _token(key, binding)
    if not obj.get("execute"):
        return {"schema": "gbbb.invoke/v1", "op": "task-open", "mode": "dry_run", "model_call": False,
                "consent_token": token, "source_writes": False, "stored_task": False, "turns_max": turns_max,
                "writes": {"consent_key_created": created, "db": False, "outbox": False}}, 0
    if obj.get("confirm_send") != token:
        raise CollabError("consent_mismatch", "token does not match this task open")
    res, session, _raw, report = _run_model(executable, prompt, choice, resume=None, show=show)
    import secrets
    task_id = secrets.token_hex(8)
    doc = {
        "schema": "gbbb.task/v1", "task_id": task_id, "source": obj["source"], "files": files,
        "goal_sha256": binding["goal_sha256"], "executable": os.path.realpath(executable),
        "model": {"id": choice.model_id, "kind": "custom_local",
                  "expect_usage_keys": list(choice.expect_usage_keys)},
        "turns_used": 1, "turns_max": turns_max, "session_id": session,
        "phase": "open" if session else "no_session", "report": report, "proposal": None,
    }
    _write_task(doc)
    body = _public(doc, report=show)
    body.update(mode="execute", model_call=True, result_status=res.get("status"),
                model_identity=res.get("model_identity"))
    return body, 0


def task_status(obj: dict) -> tuple[dict, int]:
    doc = _read_task(obj.get("task_id"))
    return _public(doc, report=bool(doc.get("report"))), 0


def task_continue(obj: dict) -> tuple[dict, int]:
    doc = _read_task(obj.get("task_id"))
    if not doc.get("session_id"):
        raise CollabError("session_unavailable", "this task has no captured session to continue")
    if doc["turns_used"] >= doc["turns_max"]:
        raise CollabError("turn_cap", "the task turn cap is already used")
    follow = _text(obj.get("follow_up"), "follow_up")
    show = bool(obj.get("show_report"))
    choice = _choice(doc["model"])
    key, _created = load_or_create_consent_key(str(user_config_root() / "consent.key"))
    prompt = _pack(doc["source"], doc["files"], "Follow-up. Do not edit files or claim that you did.\n" + follow, key)
    binding = {
        "op": "task-continue", "task_id": doc["task_id"], "turns_used": doc["turns_used"],
        "follow_sha256": hashlib.sha256(follow.encode()).hexdigest(),
        "session_sha256": hashlib.sha256(doc["session_id"].encode()).hexdigest(),
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(), "max_turns": 1,
    }
    token = _token(key, binding)
    if not obj.get("execute"):
        return {"schema": "gbbb.invoke/v1", "op": "task-continue", "mode": "dry_run", "model_call": False,
                "task_id": doc["task_id"], "consent_token": token, "source_writes": False}, 0
    if obj.get("confirm_send") != token:
        raise CollabError("consent_mismatch", "token does not match this follow-up")
    res, session, _raw, report = _run_model(doc["executable"], prompt, choice, resume=doc["session_id"], show=show)
    doc["turns_used"] += 1
    if session:
        doc["session_id"] = session
    doc["phase"] = "open"
    doc["report"] = report or doc.get("report") or ""
    _write_task(doc)
    body = _public(doc, report=show)
    body.update(mode="execute", model_call=True, result_status=res.get("status"),
                model_identity=res.get("model_identity"))
    return body, 0


def task_propose(obj: dict) -> tuple[dict, int]:
    from .proposal import proposal_token, stage_proposal
    from .snapshot_posix import SnapshotError
    doc = _read_task(obj.get("task_id"))
    files = _files(obj["files"]) if "files" in obj else list(doc["files"])
    if any(path not in doc["files"] for path in files):
        raise CollabError("field_invalid", "propose files must be part of the task selection")
    instruction = _text(obj.get("instruction"), "instruction")
    fmt = obj.get("replacement_format", "json-v1")
    if fmt != "json-v1":
        raise CollabError("field_invalid", "task-propose accepts json-v1 in this version")
    show = bool(obj.get("show_proposal"))
    save = bool(obj.get("save_proposal"))
    ret = bool(obj.get("return_replacement"))
    choice = _choice(doc["model"])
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
        "save_proposal": save, "return_replacement": ret, "max_turns": 1,
    }
    token = _token(key, binding)
    if not obj.get("execute"):
        return {"schema": "gbbb.invoke/v1", "op": "task-propose", "mode": "dry_run", "model_call": False,
                "task_id": doc["task_id"], "consent_token": token, "source_writes": False,
                "proposal_saved": False}, 0
    if obj.get("confirm_send") != token:
        raise CollabError("consent_mismatch", "token does not match this propose")
    _res, _session, raw, _shown = _run_model(
        doc["executable"], packed.prompt, choice, resume=doc.get("session_id"), show=False)
    from .proposal import ProposalError, parse_proposal
    try:
        proposed = parse_proposal(raw, files, fmt=fmt, nonce="")
    except ProposalError as exc:
        raise CollabError(exc.code, "the proposal was not accepted") from None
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
                base_sha256=[hashlib.sha256(bases[path].encode()).hexdigest() for path in files])
    if ret:
        body["replacement"] = {
            "schema": "gbbb.file_replacements/v1",
            "files": [{"path": path, "content": proposed[path]} for path in files],
        }
    if show:
        from .proposal import review
        body["proposal"] = review(files, bases, proposed, key, show=True, fmt=fmt)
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
            replacement_format=saved["format"], show_diff=bool(obj.get("show_diff")),
            confirm_apply=obj.get("confirm_apply"))
    except ApplyError as exc:
        raise CollabError(exc.code, exc.message) from None
    body["task_id"] = doc["task_id"]
    if body.get("applied") and obj.get("confirm_apply"):
        doc["phase"] = "applied"
        doc["proposal"] = None
        _write_task(doc)
    return body, code


def run_allowlisted_check(check_id: str, cwd: str) -> dict[str, Any]:
    if check_id not in CHECKS:
        raise CollabError("check_refused", "check must be one of the fixed catalog ids")
    argv = CHECKS[check_id]
    if _CHECK_RUNNER is not None:
        return _CHECK_RUNNER(argv, cwd)
    proc = subprocess.run(list(argv), cwd=cwd, shell=False, capture_output=True, text=True, timeout=60)
    out, cut = sanitize_display_text(proc.stdout or "")
    return {"exit_code": proc.returncode, "stdout": out[:REPORT_MAX], "stdout_cut": cut or len(proc.stdout or "") > REPORT_MAX}


def task_check(obj: dict) -> tuple[dict, int]:
    from .apply_file import _open_chain, _source_parts
    doc = _read_task(obj.get("task_id"))
    check_id = obj.get("check")
    if check_id not in CHECKS:
        raise CollabError("check_refused", "check must be one of the fixed catalog ids")
    key, _created = load_or_create_consent_key(str(user_config_root() / "consent.key"))
    binding = {"op": "task-check", "task_id": doc["task_id"], "check": check_id,
               "source_sha256": hashlib.sha256(doc["source"].encode()).hexdigest()}
    token = _token(key, binding)
    if not obj.get("execute"):
        return {"schema": "gbbb.invoke/v1", "op": "task-check", "mode": "dry_run", "model_call": False,
                "task_id": doc["task_id"], "check": check_id, "consent_token": token,
                "argv": list(CHECKS[check_id]), "source_writes": False}, 0
    if obj.get("confirm_send") != token:
        raise CollabError("consent_mismatch", "token does not match this check")
    fd, _idents = _open_chain(_source_parts(doc["source"]), os.geteuid())
    os.close(fd)
    result = run_allowlisted_check(check_id, doc["source"])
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
    raise CollabError("schema_invalid", "unknown task op")


def run_setup(*, live: bool = False, save: bool = False, desired: str | None = None,
              default_backend: str | None = None, overwrite: bool = False) -> dict[str, Any]:
    """Guided report. Writes only the bridge preferences file, and only with save."""
    from .doctor import run_doctor
    from .mcp_facade.scope import runtime_location
    from .model_select import default_settings_path, load_settings
    from .preferences import OperatorPreferences, default_preferences_path, save_preferences
    loc = runtime_location()["runtime_location"]
    doctor = run_doctor(mode="live" if live else "fixture")
    aliases: list[str] = []
    settings_path = default_settings_path()
    if settings_path.is_file() and not settings_path.is_symlink():
        try:
            settings = load_settings(settings_path)
            aliases = sorted(settings.aliases)
        except Exception:
            aliases = []
    transport = ("PowerShell pipes one JSON object to wsl.exe -d <distro> -u <user> --exec "
                 "<venv>/bin/grok-bot-build-bridge invoke" if loc == "windows_host"
                 else "This process can run invoke directly. A Windows desktop reaches it with "
                      "wsl.exe --exec and the same JSON stdin.")
    body: dict[str, Any] = {
        "schema": "gbbb.setup/v1",
        "mode": "live" if live else "fixture",
        "runtime_location": loc,
        "invoke_transport": transport,
        "model_aliases": aliases,
        "model_aliases_verified": False,
        "grok_config": "not read and not written",
        "preferences_present": default_preferences_path().is_file(),
        "doctor_summary": {c["id"]: c["status"] for c in doctor["checks"]},
        "saved": False,
    }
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
