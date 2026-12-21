"""Task open/continue/propose/apply/check and setup. Offline dummies only."""
from __future__ import annotations

import json
import os
import stat
import sys

import pytest

from grok_bot_build_bridge.collab import run_setup
from grok_bot_build_bridge.invoke import run_invoke
from grok_bot_build_bridge.runner.plan import build_wsl_grok_ask_plan

pytestmark = pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="POSIX non-root")
MODEL = {"id": "LM-Studio", "kind": "custom_local", "expect_usage_keys": ["provider-model-id"]}


def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    (tmp_path / "home").mkdir()


def _run(raw, capsys):
    code = run_invoke(json.dumps(raw).encode())
    return code, json.loads(capsys.readouterr().out)


def _tree(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    os.chmod(src, 0o755)
    (src / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (src / "extra.py").write_text("alpha\n")
    for path in src.iterdir():
        os.chmod(path, 0o644)
    return src


def _dummy(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir(mode=0o755)
    calls = tmp_path / "calls"
    dummy = bindir / "grok"
    proposal = json.dumps({
        "schema": "gbbb.file_replacements/v1",
        "files": [
            {"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"},
            {"path": "extra.py", "content": "beta\n"},
        ],
    })
    dummy.write_text(
        "#!" + sys.executable + "\n"
        "import json, os, sys\n"
        f"p = {str(calls)!r}\n"
        "n = int(open(p).read()) if os.path.exists(p) else 0\n"
        "open(p, 'w').write(str(n + 1))\n"
        "prompt = sys.argv[sys.argv.index('--single') + 1]\n"
        "cwd = sys.argv[sys.argv.index('--cwd') + 1]\n"
        "assert '--sandbox' in sys.argv and 'MCPTool' in sys.argv and '--deny' in sys.argv\n"
        "assert sys.argv[sys.argv.index('--max-turns') + 1] == '1'\n"
        "base = {'stopReason': 'end_turn', 'num_turns': 1, 'usage': {'input_tokens': 1, 'output_tokens': 1},\n"
        "        'modelUsage': {'provider-model-id': {}}}\n"
        "if 'You propose' in prompt:\n"
        "    base['text'] = " + json.dumps(proposal) + "\n"
        "elif '--resume' in sys.argv:\n"
        "    assert sys.argv[sys.argv.index('--resume') + 1] == 'sess-demo-1'\n"
        "    assert open(cwd + '/kept.txt').read() == '1'\n"
        "    base['text'] = 'Turn 2. No files edited.'\n"
        "    base['sessionId'] = 'sess-demo-1'\n"
        "else:\n"
        "    assert '--resume' not in sys.argv and 'Task. Do not edit' in prompt\n"
        "    assert 'NOT_IN_CONTEXT' not in prompt and 'does not exist yet' in prompt\n"
        "    open(cwd + '/kept.txt', 'w').write('1')\n"
        "    base['text'] = 'Turn 1. No files edited.'\n"
        "    base['sessionId'] = 'sess-demo-1'\n"
        "print(json.dumps(base))\n")
    dummy.chmod(0o755)
    return dummy, calls


def test_resume_flag_is_absent_unless_requested():
    common = dict(task_id="t", distro="Ubuntu", user="gbbbdemo", grok_path="/usr/bin/grok",
                  cwd="/tmp/gbbb-ask-0123456789abcdef", prompt="hello", max_turns=1, timeout_sec=60)
    plain = build_wsl_grok_ask_plan(**common)
    resumed = build_wsl_grok_ask_plan(**common, resume_session="sess-demo-1")
    assert "--resume" not in plain.argv
    assert resumed.argv[resumed.argv.index("--resume") + 1] == "sess-demo-1"
    assert resumed.argv.count("--deny") == plain.argv.count("--deny") == 7


def test_task_round_trip_and_setup(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    src = _tree(tmp_path)
    before = {path.name: path.read_bytes() for path in src.iterdir()}
    dummy, calls = _dummy(tmp_path)
    opened = {
        "schema": "gbbb.invoke/v1", "op": "task-open", "executable": str(dummy), "model": dict(MODEL),
        "source": str(src), "files": ["calc.py", "extra.py"], "goal": "Explain add.",
        "turns_max": 4,
    }
    code, gated = _run(dict(opened, execute=True, confirm_send="0" * 32), capsys)
    assert code == 2 and gated["error"]["code"] == "model_call_gated" and not calls.exists()
    code, bad_type = _run(dict(opened, execute="no"), capsys)
    assert code == 2 and bad_type["error"]["code"] == "field_invalid"
    code, bad_time = _run(dict(opened, timeout_sec=99999), capsys)
    assert code == 2 and bad_time["error"]["code"] == "field_invalid"
    code, dry = _run(opened, capsys)
    assert code == 0 and dry["model_call"] is False and "consent_token" in dry and not calls.exists()
    assert dry["context"]["per_file_bytes"] and dry["context"]["budget_bytes"] > 0
    sent = dict(opened, execute=True, allow_model_call=True, confirm_send=dry["consent_token"],
                show_report=True)
    code, task = _run(sent, capsys)
    blob = json.dumps(task)
    assert code == 0 and task["has_session"] is True and task["turn"] == 1
    assert task["grok_session_id"] == "sess-demo-1"
    assert task["human_resume"]["argv"][-2:] == ["--resume", "sess-demo-1"]
    assert "watch" in task["human_watch"]["paste"] and task["source_writes"] is False
    assert {path.name: path.read_bytes() for path in src.iterdir()} == before
    task_file = tmp_path / "config" / "grok-bot-build-bridge" / "tasks" / f"{task['task_id']}.json"
    assert stat.S_IMODE(task_file.stat().st_mode) == 0o600
    stored = json.loads(task_file.read_text())
    session_cwd = stored["session_cwd"]
    assert session_cwd.startswith(str(tmp_path / "state"))
    assert "/gbbb-ask-" not in session_cwd and session_cwd.endswith(task["task_id"])
    assert stat.S_IMODE(os.stat(session_cwd).st_mode) == 0o700
    assert open(os.path.join(session_cwd, "kept.txt")).read() == "1"
    code, status = _run({"schema": "gbbb.invoke/v1", "op": "task-status", "task_id": task["task_id"]}, capsys)
    assert code == 0 and status["phase"] == "open" and status["grok_session_id"] == "sess-demo-1"
    follow = {"schema": "gbbb.invoke/v1", "op": "task-continue", "task_id": task["task_id"],
              "follow_up": "What remains?"}
    code, cdry = _run(follow, capsys)
    sent = dict(follow, execute=True, allow_model_call=True, confirm_send=cdry["consent_token"],
                show_report=True)
    code, cont = _run(sent, capsys)
    assert code == 0 and cont["turn"] == 2 and "Turn 2" in cont["report"] and calls.read_text() == "2"
    propose = {"schema": "gbbb.invoke/v1", "op": "task-propose", "task_id": task["task_id"],
               "instruction": "Change both files."}
    code, flagged = _run(dict(propose, show_proposal=True), capsys)
    assert code == 2 and flagged["error"]["code"] == "field_invalid"
    code, pdry = _run(propose, capsys)
    sent = dict(propose, execute=True, allow_model_call=True, confirm_send=pdry["consent_token"],
                save_proposal=True, return_replacement=True, show_proposal=True)
    code, prop = _run(sent, capsys)
    assert code == 0 and prop["proposal_saved"] is True and prop["source_writes"] is False
    from grok_bot_build_bridge.session_watch import spool_path
    assert not spool_path(task["task_id"]).exists()
    assert {path.name: path.read_bytes() for path in src.iterdir()} == before
    apply = {"schema": "gbbb.invoke/v1", "op": "task-apply", "task_id": task["task_id"]}
    (src / "extra.py").write_text("changed\n")
    code, bad = _run(apply, capsys)
    assert code == 2 and bad["error"]["code"] == "proposal_base_changed"
    assert (src / "calc.py").read_text().endswith("return a - b\n")
    (src / "extra.py").write_text("alpha\n")
    code, preview = _run(apply, capsys)
    assert code == 0 and preview["source_writes"] is False and preview["partial"] is False
    mismatched = dict(apply, show_diff=True, confirm_apply=preview["apply_token"])
    code, flag = _run(mismatched, capsys)
    assert code == 2 and flag["error"]["code"] == "confirm_flag_mismatch"
    assert (src / "calc.py").read_text().endswith("return a - b\n")
    apply["confirm_apply"] = preview["apply_token"]
    code, done = _run(apply, capsys)
    assert code == 0 and done["applied"] is True and done["files_written"] == ["calc.py", "extra.py"]
    assert (src / "calc.py").read_text().endswith("return a + b\n")
    assert (src / "extra.py").read_text() == "beta\n"
    follow2 = dict(follow, follow_up="After apply.")
    code, cdry = _run(follow2, capsys)
    sent = dict(follow2, execute=True, allow_model_call=True, confirm_send=cdry["consent_token"])
    code, after = _run(sent, capsys)
    assert code == 0 and after["phase"] == "applied"
    code, capped = _run(follow2, capsys)
    assert code == 2 and capped["error"]["code"] == "turn_cap"
    refused = {"schema": "gbbb.invoke/v1", "op": "task-check", "task_id": task["task_id"], "check": "bash"}
    code, err = _run(refused, capsys)
    assert code == 2 and err["error"]["code"] == "check_refused"

    def fake(argv, cwd):
        assert argv[1:3] == ["-m", "pytest"] and argv[0] == sys.executable and cwd == str(src)
        return {"exit_code": 0, "stdout": "1 passed", "stdout_cut": False}

    import grok_bot_build_bridge.collab as collab
    monkeypatch.setattr(collab, "_CHECK_RUNNER", fake)
    check = {"schema": "gbbb.invoke/v1", "op": "task-check", "task_id": task["task_id"], "check": "pytest-quiet"}
    code, cdry = _run(check, capsys)
    assert code == 0 and cdry["argv"][:3] == ["<python>", "-m", "pytest"] and cdry["model_call"] is False
    sent = dict(check, execute=True, confirm_send=cdry["consent_token"])
    code, checked = _run(sent, capsys)
    assert code == 0 and checked["check"]["stdout"] == "1 passed"
    code, status = _run({"schema": "gbbb.invoke/v1", "op": "task-status", "task_id": task["task_id"]}, capsys)
    assert code == 0 and status["phase"] == "applied"
    code, closed = _run({"schema": "gbbb.invoke/v1", "op": "task-close", "task_id": task["task_id"]}, capsys)
    assert code == 0 and not os.path.exists(session_cwd) and not task_file.exists()
    home = tmp_path / "home"
    rep = run_setup(save=True, desired="wsl")
    assert rep["saved"] is True and rep["grok_config"] == "not read and not written"
    assert rep["invoke_plan"]["mode"] == "example" and "<distro>" in rep["invoke_plan"]["argv"]
    assert rep["invoke_plan"]["grok"] == "<path-ending-in-grok>"
    assert rep["pytest"]["probed"] is False
    assert rep["model_aliases_verified"] is False and not (home / ".grok").exists()
    assert (tmp_path / "config" / "grok-bot-build-bridge" / "preferences.json").is_file()
    live = run_setup(live=True)
    assert live["invoke_plan"]["mode"] == "detected" and live["invoke_plan"] != rep["invoke_plan"]
    assert live["pytest"]["probed"] is True and "python" in live["pytest"]


def test_versioned_grok_symlink_is_kept_for_later_turns(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    src = _tree(tmp_path)
    dummy, _calls = _dummy(tmp_path)
    target = dummy.parent / "grok-1.2.3-bin"
    dummy.rename(target)
    link = dummy.parent / "grok"
    link.symlink_to(target.name)
    opened = {
        "schema": "gbbb.invoke/v1", "op": "task-open", "executable": str(link), "model": dict(MODEL),
        "source": str(src), "files": ["calc.py"], "goal": "Explain add.", "turns_max": 2,
    }
    code, dry = _run(opened, capsys)
    sent = dict(opened, execute=True, allow_model_call=True, confirm_send=dry["consent_token"])
    code, task = _run(sent, capsys)
    assert code == 0, task
    stored = json.loads((tmp_path / "config" / "grok-bot-build-bridge" / "tasks" /
                         f"{task['task_id']}.json").read_text())
    assert stored["executable"].endswith("/grok")
    assert stored["executable_realpath"].endswith("/grok-1.2.3-bin")
    follow = {"schema": "gbbb.invoke/v1", "op": "task-continue", "task_id": task["task_id"],
              "follow_up": "Continue."}
    code, cdry = _run(follow, capsys)
    sent = dict(follow, execute=True, allow_model_call=True, confirm_send=cdry["consent_token"])
    code, cont = _run(sent, capsys)
    assert code == 0 and cont["turn"] == 2, cont


def test_check_preflight_names_a_missing_pytest(tmp_path):
    script = tmp_path / "python"
    script.write_text("#!/bin/sh\necho 'No module named pytest' >&2\nexit 1\n")
    script.chmod(0o755)
    from grok_bot_build_bridge.collab import CollabError, run_allowlisted_check
    with pytest.raises(CollabError) as exc:
        run_allowlisted_check("pytest-quiet", str(tmp_path), str(script))
    assert exc.value.code == "check_unavailable"
    assert exc.value.message == "pytest not importable"
    assert "pytest" in exc.value.extra["stderr_tail"]


def test_identity_and_timeout_are_top_level():
    from grok_bot_build_bridge.collab import CollabError, _fail_result
    with pytest.raises(CollabError) as mismatch:
        _fail_result({"status": "needs_review", "error_code": "model_identity_mismatch",
                      "model_identity": "mismatch", "reported_usage_keys": ["provider-model-id"]})
    assert mismatch.value.code == "model_identity_mismatch"
    assert mismatch.value.extra["reported_usage_keys"] == ["provider-model-id"]
    assert "expect_usage_keys" in mismatch.value.extra["hint"]
    with pytest.raises(CollabError) as timed:
        _fail_result({"status": "needs_review", "error_code": "timeout"})
    assert timed.value.code == "timeout" and "timeout_sec" in timed.value.extra["hint"]


def test_invoke_plan_uses_the_discovered_grok():
    from grok_bot_build_bridge.collab import invoke_plan
    plan = invoke_plan(live=True, grok="/opt/example/bin/grok")
    assert plan["grok"] == "/opt/example/bin/grok" and plan["mode"] == "detected"
    example = invoke_plan(live=False, grok="/opt/example/bin/grok")
    assert example["grok"] == "<path-ending-in-grok>" and example["mode"] == "example"


def test_setup_fills_grok_from_the_doctor_check(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    import grok_bot_build_bridge.doctor as doctor
    real = doctor.run_doctor

    def wrapped(**kwargs):
        report = real(**kwargs)
        if kwargs.get("mode") == "live":
            report["checks"].append({"id": "wsl_grok", "status": "ok", "grok_path": "/opt/example/bin/grok"})
        return report

    monkeypatch.setattr(doctor, "run_doctor", wrapped)
    live = run_setup(live=True)
    assert live["invoke_plan"]["grok"] == "/opt/example/bin/grok"


def test_probe_stays_planned_until_confirm(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    import grok_bot_build_bridge.collab as collab
    called = {}

    def runner(executable, alias):
        called["yes"] = executable
        return {"alias": alias, "model_call": True, "reported_usage_keys": ["provider-model-id"]}

    monkeypatch.setattr(collab, "_PROBE_RUNNER", runner)
    planned = run_setup(live=True, probe_alias_name="LM-Studio")
    assert planned["alias_probe"]["model_call"] is False and "yes" not in called
    assert "--confirm-probe" in planned["alias_probe"]["notice"]
    done = run_setup(live=True, probe_alias_name="LM-Studio", confirm_probe=True,
                     probe_executable="/opt/example/bin/grok")
    assert called["yes"] == "/opt/example/bin/grok"
    assert done["alias_probe"]["model_call"] is True
    assert "--confirm-probe" not in done["alias_probe"]["notice"]
    assert "expect_usage_keys" in done["alias_probe"]["hint"]
    with pytest.raises(collab.CollabError) as bare:
        run_setup(confirm_probe=True)
    assert bare.value.code == "field_invalid"


def test_rejected_propose_does_not_spend_a_turn(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    src = _tree(tmp_path)
    bindir = tmp_path / "bin"
    bindir.mkdir(mode=0o755)
    dummy = bindir / "grok"
    dummy.write_text(
        "#!" + sys.executable + "\n"
        "import json, sys\n"
        "prompt = sys.argv[sys.argv.index('--single') + 1]\n"
        "base = {'stopReason': 'end_turn', 'num_turns': 1,\n"
        "        'usage': {'input_tokens': 1, 'output_tokens': 1},\n"
        "        'modelUsage': {'provider-model-id': {}}, 'sessionId': 'sess-demo-1'}\n"
        "base['text'] = 'not a proposal' if 'You propose' in prompt else 'Turn 1. No files edited.'\n"
        "print(json.dumps(base))\n")
    dummy.chmod(0o755)
    opened = {
        "schema": "gbbb.invoke/v1", "op": "task-open", "executable": str(dummy), "model": dict(MODEL),
        "source": str(src), "files": ["calc.py"], "goal": "Explain add.", "turns_max": 2,
    }
    code, dry = _run(opened, capsys)
    code, task = _run(dict(opened, execute=True, allow_model_call=True, confirm_send=dry["consent_token"]), capsys)
    assert code == 0 and task["turn"] == 1
    propose = {"schema": "gbbb.invoke/v1", "op": "task-propose", "task_id": task["task_id"],
               "instruction": "Change the file."}
    code, pdry = _run(propose, capsys)
    code, rejected = _run(dict(propose, execute=True, allow_model_call=True,
                               confirm_send=pdry["consent_token"]), capsys)
    assert code == 2 and rejected["error"]["code"] == "proposal_malformed"
    assert "JSON" in rejected["error"]["message"] and "not accepted" not in rejected["error"]["message"]
    assert rejected["error"]["turns_used"] == 1 and "turns_max" in rejected["error"]["hint"]
    code, again = _run(propose, capsys)
    assert code == 0 and again["consent_token"]
    code, status = _run({"schema": "gbbb.invoke/v1", "op": "task-status", "task_id": task["task_id"]}, capsys)
    assert status["turn"] == 1 and status["phase"] == "open"


def test_missing_task_directory_hints_a_new_open(monkeypatch, tmp_path, capsys):
    import shutil
    _env(monkeypatch, tmp_path)
    src = _tree(tmp_path)
    dummy, _calls = _dummy(tmp_path)
    opened = {
        "schema": "gbbb.invoke/v1", "op": "task-open", "executable": str(dummy), "model": dict(MODEL),
        "source": str(src), "files": ["calc.py"], "goal": "Explain add.", "turns_max": 2,
    }
    code, dry = _run(opened, capsys)
    code, task = _run(dict(opened, execute=True, allow_model_call=True, confirm_send=dry["consent_token"]), capsys)
    assert code == 0
    stored = json.loads((tmp_path / "config" / "grok-bot-build-bridge" / "tasks" /
                         f"{task['task_id']}.json").read_text())
    shutil.rmtree(stored["session_cwd"])
    follow = {"schema": "gbbb.invoke/v1", "op": "task-continue", "task_id": task["task_id"],
              "follow_up": "Continue."}
    code, err = _run(follow, capsys)
    assert code == 2 and err["error"]["code"] == "session_cwd_missing"
    assert err["error"]["hint"] == "Start a new task-open."


def test_check_stderr_redacts_the_interpreter_directory(tmp_path):
    script = tmp_path / "bin" / "python3"
    script.parent.mkdir()
    script.write_text("#!/bin/sh\nprintf '%s: No module named pytest\\n' " + repr(str(script)) + " >&2\nexit 1\n")
    script.chmod(0o755)
    from grok_bot_build_bridge.collab import CollabError, run_allowlisted_check
    with pytest.raises(CollabError) as exc:
        run_allowlisted_check("pytest-quiet", str(tmp_path), str(script))
    tail = exc.value.extra["stderr_tail"]
    assert str(script.parent) not in tail
    assert tail.startswith("python3:")


def test_setup_suggests_another_pytest_interpreter(monkeypatch, tmp_path):
    good = tmp_path / "python3"
    good.write_text("#!/bin/sh\nexit 0\n")
    good.chmod(0o755)
    bad = tmp_path / "bridge-python"
    bad.write_text("#!/bin/sh\nexit 1\n")
    bad.chmod(0o755)
    import grok_bot_build_bridge.collab as collab
    monkeypatch.setattr(collab, "_PYTEST_CANDIDATES", (str(good),))
    report = collab._pytest_report(str(bad))
    assert report["available"] is False and report["reason"] == "pytest not importable"
    assert report["suggested_python"] == str(good)


def test_setup_text_prints_the_suggested_python(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    import grok_bot_build_bridge.collab as collab

    def report(python):
        return {"probed": True, "available": False, "python": python,
                "reason": "pytest not importable", "suggested_python": "/usr/bin/python3"}

    monkeypatch.setattr(collab, "_pytest_report", report)
    from grok_bot_build_bridge.cli import main
    assert main(["setup", "--live", "--format", "text"]) == 0
    out = capsys.readouterr().out
    assert "Suggested task-check python: /usr/bin/python3\nPaste:" in out


def test_install_script_refuses_a_nonempty_directory(tmp_path):
    from pathlib import Path
    import subprocess
    occupied = tmp_path / "occupied"
    occupied.mkdir()
    (occupied / "keep.txt").write_text("x")
    script = Path(__file__).resolve().parents[1] / "scripts" / "install-wsl.sh"
    text = script.read_text()
    assert "$HOME/.local/share/grok-bot-build-bridge/venv" in text
    assert 'venv "$HOME/.venv"' not in text
    proc = subprocess.run(["sh", str(script), str(tmp_path / "missing.whl"), str(occupied)],
                          capture_output=True, text=True)
    assert proc.returncode != 0 and "not a venv" in proc.stderr
    assert (occupied / "keep.txt").read_text() == "x"


def test_ci_publishes_the_package_job_wheel():
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml").read_text()
    release = text.split("  release:", 1)[1]
    assert "actions/download-artifact@v4" in release
    assert "name: grok-bot-build-bridge-wheel" in text
    assert "python -m build" not in release
    assert "sha256sum -c" in release


def test_chatter_rejection_starts_a_fresh_session(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    src = _tree(tmp_path)
    bindir = tmp_path / "bin"
    bindir.mkdir(mode=0o755)
    log = tmp_path / "calls.jsonl"
    proposal = json.dumps({
        "schema": "gbbb.file_replacements/v1",
        "files": [{"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"}],
    })
    dummy = bindir / "grok"
    dummy.write_text(
        "#!" + sys.executable + "\n"
        "import json, sys\n"
        f"log = {str(log)!r}\n"
        f"proposal = {proposal!r}\n"
        "cwd = sys.argv[sys.argv.index('--cwd') + 1]\n"
        "resume = '--resume' in sys.argv\n"
        "open(log, 'a').write(json.dumps({'cwd': cwd, 'resume': resume}) + '\\n')\n"
        "prompt = sys.argv[sys.argv.index('--single') + 1]\n"
        "base = {'stopReason': 'end_turn', 'num_turns': 1,\n"
        "        'usage': {'input_tokens': 1, 'output_tokens': 1},\n"
        "        'modelUsage': {'provider-model-id': {}}, 'sessionId': 'sess-demo-1'}\n"
        "if 'You propose' in prompt and resume:\n"
        "    base['text'] = '```\\nnot a proposal\\n```'\n"
        "elif 'You propose' in prompt:\n"
        "    base['text'] = proposal\n"
        "    base['sessionId'] = 'sess-fresh'\n"
        "else:\n"
        "    base['text'] = 'Turn 1. No files edited.'\n"
        "print(json.dumps(base))\n")
    dummy.chmod(0o755)
    opened = {
        "schema": "gbbb.invoke/v1", "op": "task-open", "executable": str(dummy), "model": dict(MODEL),
        "source": str(src), "files": ["calc.py"], "goal": "Explain add.", "turns_max": 3,
    }
    code, dry = _run(opened, capsys)
    code, task = _run(dict(opened, execute=True, allow_model_call=True, confirm_send=dry["consent_token"]), capsys)
    assert code == 0
    task_file = tmp_path / "config" / "grok-bot-build-bridge" / "tasks" / f"{task['task_id']}.json"
    original_cwd = json.loads(task_file.read_text())["session_cwd"]
    propose = {"schema": "gbbb.invoke/v1", "op": "task-propose", "task_id": task["task_id"],
               "instruction": "Change the file."}
    code, pdry = _run(propose, capsys)
    code, rejected = _run(dict(propose, execute=True, allow_model_call=True,
                               confirm_send=pdry["consent_token"]), capsys)
    assert rejected["error"]["code"] == "proposal_chatter"
    assert "fresh Grok session" in rejected["error"]["hint"]
    assert rejected["error"]["turns_used"] == 1
    stored = json.loads(task_file.read_text())
    assert stored["task_id"] == task["task_id"] and stored["session_id"] is None
    assert stored["session_cwd"] != original_cwd and os.path.isdir(stored["session_cwd"])
    assert not os.path.exists(original_cwd)
    code, pdry = _run(propose, capsys)
    code, accepted = _run(dict(propose, execute=True, allow_model_call=True,
                               confirm_send=pdry["consent_token"], save_proposal=True), capsys)
    assert code == 0 and accepted["proposal_saved"] is True and accepted["turn"] == 2, accepted
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    propose_rows = rows[1:]
    assert propose_rows[0]["resume"] is True and propose_rows[0]["cwd"] == original_cwd
    assert propose_rows[1]["resume"] is False and propose_rows[1]["cwd"] == stored["session_cwd"]
    assert json.loads(task_file.read_text())["session_id"] == "sess-fresh"


def test_project_watch_resume_and_adopt(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    src = _tree(tmp_path)
    log = tmp_path / "calls.jsonl"
    dummy = tmp_path / "bin" / "grok"
    dummy.parent.mkdir()
    dummy.write_text(
        "#!" + sys.executable + "\n"
        "import json, sys\n"
        f"log = {str(log)!r}\n"
        "cwd = sys.argv[sys.argv.index('--cwd') + 1]\n"
        "resume = sys.argv[sys.argv.index('--resume') + 1] if '--resume' in sys.argv else ''\n"
        "open(log, 'a').write(json.dumps({'cwd': cwd, 'resume': resume}) + '\\n')\n"
        "print(json.dumps({'stopReason': 'end_turn', 'num_turns': 1,\n"
        " 'usage': {'input_tokens': 1, 'output_tokens': 1},\n"
        " 'modelUsage': {'provider-model-id': {}}, 'sessionId': 'sess-demo-1',\n"
        " 'text': 'Turn 1. No files edited.'}))\n")
    dummy.chmod(0o755)
    opened = {
        "schema": "gbbb.invoke/v1", "op": "task-open", "executable": str(dummy), "model": dict(MODEL),
        "source": str(src), "files": ["calc.py"], "goal": "Explain add.", "turns_max": 3,
        "workdir": "project",
    }
    code, dry = _run(opened, capsys)
    code, task = _run(dict(opened, execute=True, allow_model_call=True, confirm_send=dry["consent_token"]), capsys)
    assert code == 0 and task["human_resume"]["cwd"] == str(src), task
    assert "watch" in task["human_watch"]["paste"] and task["task_id"] in task["human_watch"]["paste"]
    from grok_bot_build_bridge.cli import main
    assert main(["watch", task["task_id"]]) == 0
    watched = capsys.readouterr().out
    assert "turn_start" in watched and "model_done" in watched
    code, closed = _run({"schema": "gbbb.invoke/v1", "op": "task-close", "task_id": task["task_id"]}, capsys)
    assert closed["session_kept"] is True and os.path.isdir(src)
    code, listed = _run({"schema": "gbbb.invoke/v1", "op": "task-list"}, capsys)
    assert listed["tasks"][0]["grok_session_id"] == "sess-demo-1"
    adopt = {"schema": "gbbb.invoke/v1", "op": "task-adopt", "task_id": task["task_id"],
             "session_id": "sess-human-1"}
    code, adry = _run(adopt, capsys)
    code, adopted = _run(dict(adopt, execute=True, confirm_send=adry["consent_token"]), capsys)
    assert adopted["grok_session_id"] == "sess-human-1"
    follow = {"schema": "gbbb.invoke/v1", "op": "task-continue", "task_id": task["task_id"],
              "follow_up": "Continue."}
    code, cdry = _run(follow, capsys)
    code, cont = _run(dict(follow, execute=True, allow_model_call=True, confirm_send=cdry["consent_token"]), capsys)
    assert code == 0, cont
    last = json.loads(log.read_text().splitlines()[-1])
    assert last["cwd"] == str(src) and last["resume"] == "sess-human-1"


def test_reject_cap_and_continue_hint(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    src = _tree(tmp_path)
    calls = tmp_path / "n"
    dummy = tmp_path / "bin" / "grok"
    dummy.parent.mkdir()
    dummy.write_text(
        "#!" + sys.executable + "\n"
        "import json, os, sys\n"
        f"p = {str(calls)!r}\n"
        "n = int(open(p).read()) if os.path.exists(p) else 0\n"
        "open(p, 'w').write(str(n + 1))\n"
        "prompt = sys.argv[sys.argv.index('--single') + 1]\n"
        "text = '```\\nnope\\n```' if 'You propose' in prompt else 'Turn 1.'\n"
        "print(json.dumps({'stopReason': 'end_turn', 'num_turns': 1,\n"
        " 'usage': {'input_tokens': 1, 'output_tokens': 1},\n"
        " 'modelUsage': {'provider-model-id': {}}, 'sessionId': 'sess-demo-1', 'text': text}))\n")
    dummy.chmod(0o755)
    opened = {
        "schema": "gbbb.invoke/v1", "op": "task-open", "executable": str(dummy), "model": dict(MODEL),
        "source": str(src), "files": ["calc.py"], "goal": "Explain add.", "turns_max": 4,
    }
    code, dry = _run(opened, capsys)
    code, task = _run(dict(opened, execute=True, allow_model_call=True, confirm_send=dry["consent_token"]), capsys)
    propose = {"schema": "gbbb.invoke/v1", "op": "task-propose", "task_id": task["task_id"],
               "instruction": "Change the file.", "files": ["calc.py"]}
    code, pdry = _run(propose, capsys)
    code, rejected = _run(dict(propose, execute=True, allow_model_call=True,
                               confirm_send=pdry["consent_token"]), capsys)
    assert rejected["error"]["code"] == "proposal_chatter"
    follow = {"schema": "gbbb.invoke/v1", "op": "task-continue", "task_id": task["task_id"],
              "follow_up": "Continue."}
    code, err = _run(follow, capsys)
    assert err["error"]["code"] == "session_unavailable" and "task-propose" in err["error"]["hint"]
    for _ in range(2):
        code, pdry = _run(propose, capsys)
        code, rejected = _run(dict(propose, execute=True, allow_model_call=True,
                                   confirm_send=pdry["consent_token"]), capsys)
        assert rejected["error"]["code"] == "proposal_chatter"
    before = int(calls.read_text())
    code, capped = _run(propose, capsys)
    assert capped["error"]["code"] == "reject_cap" and int(calls.read_text()) == before


def test_create_and_delete_are_reviewed(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    src = _tree(tmp_path)
    dummy, _calls = _dummy(tmp_path)
    created = json.dumps({
        "schema": "gbbb.file_replacements/v1",
        "files": [{"path": "new.txt", "content": "hello\n"}],
    })
    dummy.write_text(dummy.read_text().replace(
        "if 'You propose' in prompt:\n",
        "if 'You propose' in prompt:\n    base['text'] = " + json.dumps(created) + "\n"
        "    print(json.dumps(base))\n    raise SystemExit\n"))
    opened = {
        "schema": "gbbb.invoke/v1", "op": "task-open", "executable": str(dummy), "model": dict(MODEL),
        "source": str(src), "files": ["extra.py"], "goal": "Add a file.", "turns_max": 3,
    }
    code, dry = _run(opened, capsys)
    code, task = _run(dict(opened, execute=True, allow_model_call=True, confirm_send=dry["consent_token"]), capsys)
    propose = {"schema": "gbbb.invoke/v1", "op": "task-propose", "task_id": task["task_id"],
               "instruction": "Add new.txt and remove extra.py.", "files": [],
               "create": ["new.txt"], "delete": ["extra.py"], "save_proposal": True}
    code, pdry = _run({k: v for k, v in propose.items() if k != "save_proposal"}, capsys)
    code, prop = _run(dict(propose, execute=True, allow_model_call=True, confirm_send=pdry["consent_token"]), capsys)
    assert code == 0 and prop["proposal_saved"] is True, prop
    apply = {"schema": "gbbb.invoke/v1", "op": "task-apply", "task_id": task["task_id"]}
    code, preview = _run(apply, capsys)
    assert preview["source_writes"] is False and preview["files_created"] == ["new.txt"]
    assert preview["files_deleted"] == ["extra.py"] and (src / "extra.py").is_file()
    code, done = _run(dict(apply, confirm_apply=preview["apply_token"]), capsys)
    assert code == 0 and (src / "new.txt").read_text() == "hello\n", done
    assert stat.S_IMODE((src / "new.txt").stat().st_mode) == 0o644
    assert not (src / "extra.py").exists()
    again = {"schema": "gbbb.invoke/v1", "op": "task-propose", "task_id": task["task_id"],
             "instruction": "Edit the new file.", "files": ["new.txt"]}
    code, nxt = _run(again, capsys)
    assert code == 0 and "consent_token" in nxt, nxt


def test_rejection_includes_head_tail_and_offset(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    src = _tree(tmp_path)
    dummy = tmp_path / "bin" / "grok"
    dummy.parent.mkdir()
    dummy.write_text(
        "#!" + sys.executable + "\n"
        "import json, sys\n"
        "prompt = sys.argv[sys.argv.index('--single') + 1]\n"
        "text = '```\\nnope at the end\\n```' if 'You propose' in prompt else 'Turn 1.'\n"
        "print(json.dumps({'stopReason': 'end_turn', 'num_turns': 1,\n"
        " 'usage': {'input_tokens': 1, 'output_tokens': 1},\n"
        " 'modelUsage': {'provider-model-id': {}}, 'sessionId': 'sess-demo-1', 'text': text}))\n")
    dummy.chmod(0o755)
    opened = {
        "schema": "gbbb.invoke/v1", "op": "task-open", "executable": str(dummy), "model": dict(MODEL),
        "source": str(src), "files": ["calc.py"], "goal": "Keep this goal.", "turns_max": 3,
        "context_files": [],
    }
    code, dry = _run(opened, capsys)
    code, task = _run(dict(opened, execute=True, allow_model_call=True, confirm_send=dry["consent_token"]), capsys)
    propose = {"schema": "gbbb.invoke/v1", "op": "task-propose", "task_id": task["task_id"],
               "instruction": "Change the file."}
    code, pdry = _run(propose, capsys)
    code, rejected = _run(dict(propose, execute=True, allow_model_call=True,
                               confirm_send=pdry["consent_token"]), capsys)
    err = rejected["error"]
    assert err["code"] == "proposal_chatter"
    assert err["parse_reason"] == "fence" and isinstance(err["parse_offset"], int)
    assert "nope" in err["reply_tail"]
    from grok_bot_build_bridge.cli import main
    assert main(["watch", task["task_id"]]) == 0
    watched = capsys.readouterr().out
    assert "reply_tail" in watched and "nope" in watched
    from grok_bot_build_bridge.session_watch import render_events
    assert "heartbeat" in render_events('{"t":"00:00:01","kind":"heartbeat","note":"still"}\n')


def test_context_files_are_not_the_default_propose_selection(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    src = _tree(tmp_path)
    (src / "SPEC.md").write_text("spec\n")
    os.chmod(src / "SPEC.md", 0o644)
    dummy, _calls = _dummy(tmp_path)
    opened = {
        "schema": "gbbb.invoke/v1", "op": "task-open", "executable": str(dummy), "model": dict(MODEL),
        "source": str(src), "files": ["calc.py"], "context_files": ["SPEC.md"],
        "goal": "Explain add.", "turns_max": 2,
    }
    code, dry = _run(opened, capsys)
    code, task = _run(dict(opened, execute=True, allow_model_call=True, confirm_send=dry["consent_token"]), capsys)
    assert code == 0, task
    propose = {"schema": "gbbb.invoke/v1", "op": "task-propose", "task_id": task["task_id"],
               "instruction": "Change the code."}
    code, pdry = _run(propose, capsys)
    assert code == 0 and "consent_token" in pdry, pdry


def test_shrink_warning_and_repin(monkeypatch, tmp_path, capsys):
    from grok_bot_build_bridge.collab import _shrink_warnings
    old = "def keep():\n" + ("x = 1\n" * 40)
    new = "x = 1\n"
    notes = _shrink_warnings({"bases": {"a.py": old}, "proposed": {"a.py": new}})
    assert any("shrinks" in note for note in notes) and any("keep" in note for note in notes)
    _env(monkeypatch, tmp_path)
    src = _tree(tmp_path)
    dummy, _calls = _dummy(tmp_path)
    opened = {
        "schema": "gbbb.invoke/v1", "op": "task-open", "executable": str(dummy), "model": dict(MODEL),
        "source": str(src), "files": ["calc.py"], "goal": "Explain add.", "turns_max": 2,
    }
    code, dry = _run(opened, capsys)
    code, task = _run(dict(opened, execute=True, allow_model_call=True, confirm_send=dry["consent_token"]), capsys)
    code, bad = _run({"schema": "gbbb.invoke/v1", "op": "task-open", "executable": str(dummy),
                      "model": dict(MODEL), "source": str(src), "files": ["codedb.snapshot"],
                      "goal": "no"}, capsys)
    assert bad["error"]["code"] == "field_invalid"
    repin = {"schema": "gbbb.invoke/v1", "op": "task-repin", "task_id": task["task_id"]}
    code, rdry = _run(repin, capsys)
    code, done = _run(dict(repin, execute=True, confirm_send=rdry["consent_token"]), capsys)
    assert code == 0 and done["grok_session_id"] == "sess-demo-1", done


def test_selftest_command_is_model_free(capsys):
    from grok_bot_build_bridge.cli import main
    assert main(["selftest"]) == 0
    out = capsys.readouterr().out
    assert "preview_shrink: passed" in out and "preview_syntax: passed" in out
    assert "syntax_blocks_apply: passed" in out
    assert "instruction_crlf_multiline: passed" in out and "instruction_control_rejected: passed" in out
    assert "line_scope_unpinned: passed" in out and "line_scope_pinned: passed" in out
    assert "file_range_excerpt: passed" in out and "file_range_fits_budget: passed" in out
    assert "file_range_keeps_rest: passed" in out
    assert "file_range_scopes_search: passed" in out
    assert "js_property_not_definition: passed" in out and "js_local_not_cross_file: passed" in out
    assert "js_toplevel_still_warned: passed" in out
    assert "repin_keeps_session: passed" in out and out.strip().endswith("selftest: passed")


def test_proposal_repairs_are_in_the_watch_log(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    src = _tree(tmp_path)
    (src / "same.txt").write_text("same\n")
    os.chmod(src / "same.txt", 0o644)
    slipped = (
        '{"schema":"gbbb.file_replacements/v1","files":['
        '{"path":"calc.py","content ":"def add(a, b):\\n    return a + b\\n"},'
        '{"path":"same.txt","content":"same\\n"}'
        ']'
    )
    bindir = tmp_path / "bin"
    bindir.mkdir(mode=0o755)
    dummy = bindir / "grok"
    dummy.write_text(
        "#!" + sys.executable + "\n"
        "import json, sys\n"
        "prompt = sys.argv[sys.argv.index('--single') + 1]\n"
        "base = {'stopReason': 'end_turn', 'num_turns': 1,\n"
        "        'usage': {'input_tokens': 1, 'output_tokens': 1},\n"
        "        'modelUsage': {'provider-model-id': {}}, 'sessionId': 'sess-demo-1'}\n"
        "base['text'] = " + json.dumps(slipped) + " if 'You propose' in prompt else 'Turn 1. No files edited.'\n"
        "print(json.dumps(base))\n")
    dummy.chmod(0o755)
    opened = {
        "schema": "gbbb.invoke/v1", "op": "task-open", "executable": str(dummy), "model": dict(MODEL),
        "source": str(src), "files": ["calc.py"], "goal": "Add a later file.", "turns_max": 3,
    }
    code, dry = _run(opened, capsys)
    code, task = _run(dict(opened, execute=True, allow_model_call=True, confirm_send=dry["consent_token"]), capsys)
    assert code == 0, task
    propose = {"schema": "gbbb.invoke/v1", "op": "task-propose", "task_id": task["task_id"],
               "instruction": "Change calc."}
    code, pdry = _run(propose, capsys)
    code, done = _run(dict(propose, execute=True, allow_model_call=True, save_proposal=True,
                           confirm_send=pdry["consent_token"]), capsys)
    assert code == 0, done
    assert "appended_closer }" in done["repairs"]
    assert "stripped_key content" in done["repairs"]
    assert "dropped_unchanged same.txt" in done["repairs"]
    from grok_bot_build_bridge.cli import main
    assert main(["watch", task["task_id"]]) == 0
    watched = capsys.readouterr().out
    assert "appended_closer }" in watched and "dropped_unchanged same.txt" in watched


def test_stale_running_turn_is_cleared(monkeypatch, tmp_path, capsys):
    import subprocess
    _env(monkeypatch, tmp_path)
    src = _tree(tmp_path)
    from grok_bot_build_bridge.collab import _proc_start, _write_task
    sleeper = subprocess.Popen(["/bin/sleep", "30"])
    try:
        live = {
            "schema": "gbbb.task/v1", "task_id": "aaaaaaaaaaaaaaaa", "source": str(src),
            "files": ["calc.py"], "phase": "open", "turns_used": 1, "turns_max": 4,
            "session_id": "sess-demo-1", "session_cwd": str(src), "workdir": "project",
            "executable": "/bin/sleep", "executable_realpath": "/bin/sleep",
            "model": {"id": "LM-Studio", "kind": "custom_local",
                      "expect_usage_keys": ["provider-model-id"]},
            "created_at": __import__("time").time(), "proposal": None, "report": "",
            "goal": "Explain add.", "context_files": [],
            "turn_state": {"op": "task-propose", "status": "running", "pid": sleeper.pid,
                           "pid_start": _proc_start(sleeper.pid), "since": 1},
        }
        _write_task(live)
        code, body = _run({"schema": "gbbb.invoke/v1", "op": "task-status", "task_id": live["task_id"]}, capsys)
        assert code == 0 and body["turn_state"]["status"] == "running" and "turn_cleared" not in body
    finally:
        sleeper.kill()
        sleeper.wait()
    dead = dict(live, task_id="bbbbbbbbbbbbbbbb",
                turn_state={"op": "task-propose", "status": "running", "pid": sleeper.pid,
                            "pid_start": "1", "since": 1})
    _write_task(dead)
    code, cleared = _run({"schema": "gbbb.invoke/v1", "op": "task-status", "task_id": dead["task_id"]}, capsys)
    assert code == 0 and cleared.get("turn_cleared") is True and "turn_state" not in cleared
    assert "not counted" in cleared["hint"]
    code, again = _run({"schema": "gbbb.invoke/v1", "op": "task-recover", "task_id": dead["task_id"]}, capsys)
    assert again["error"]["code"] == "nothing_to_recover"


def test_killed_parent_spool_can_be_recovered(monkeypatch, tmp_path, capsys):
    import signal
    import subprocess
    import time
    _env(monkeypatch, tmp_path)
    src = _tree(tmp_path)
    bindir = tmp_path / "bin"
    bindir.mkdir(mode=0o755)
    dummy = bindir / "grok"
    proposal = json.dumps({
        "schema": "gbbb.file_replacements/v1",
        "files": [{"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"}],
    })
    dummy.write_text(
        "#!" + sys.executable + "\n"
        "import json, sys, time\n"
        "prompt = sys.argv[sys.argv.index('--single') + 1]\n"
        "base = {'stopReason': 'end_turn', 'num_turns': 1,\n"
        "        'usage': {'input_tokens': 1, 'output_tokens': 1},\n"
        "        'modelUsage': {'provider-model-id': {}}}\n"
        "if 'You propose' in prompt:\n"
        "    time.sleep(3)\n"
        "    base['text'] = " + json.dumps(proposal) + "\n"
        "    base['sessionId'] = 'sess-recover-1'\n"
        "else:\n"
        "    base['text'] = 'Turn 1. No files edited.'\n"
        "    base['sessionId'] = 'sess-demo-1'\n"
        "print(json.dumps(base))\n")
    dummy.chmod(0o755)
    opened = {
        "schema": "gbbb.invoke/v1", "op": "task-open", "executable": str(dummy), "model": dict(MODEL),
        "source": str(src), "files": ["calc.py"], "goal": "Explain add.", "turns_max": 4,
    }
    code, dry = _run(opened, capsys)
    code, task = _run(dict(opened, execute=True, allow_model_call=True, confirm_send=dry["consent_token"]), capsys)
    assert code == 0, task
    propose = {
        "schema": "gbbb.invoke/v1", "op": "task-propose", "task_id": task["task_id"],
        "instruction": "Change the code.",
    }
    code, pdry = _run(propose, capsys)
    sent = dict(propose, execute=True, allow_model_call=True, save_proposal=True,
                confirm_send=pdry["consent_token"])
    envelope = tmp_path / "envelope.json"
    envelope.write_text(json.dumps(sent))
    child = subprocess.Popen(
        [sys.executable, "-c",
         "import sys\nfrom grok_bot_build_bridge.invoke import run_invoke\n"
         "raise SystemExit(run_invoke(open(sys.argv[1], 'rb').read()))\n",
         str(envelope)],
        env=os.environ.copy(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    from grok_bot_build_bridge.state.paths import user_config_root, user_state_root
    task_path = user_config_root() / "tasks" / f"{task['task_id']}.json"
    spool = user_state_root() / "task-spool" / f"{task['task_id']}.out"
    try:
        deadline = time.time() + 8
        pid = None
        while time.time() < deadline:
            if task_path.is_file():
                state = json.loads(task_path.read_text()).get("turn_state") or {}
                if state.get("pid"):
                    pid = state["pid"]
                    break
            time.sleep(0.05)
        assert pid, "child pid was not recorded"
        code, running = _run({"schema": "gbbb.invoke/v1", "op": "task-status",
                              "task_id": task["task_id"]}, capsys)
        assert running["turn_state"]["pid"] == pid and running["turn_state"].get("pid_start")
        assert not spool.is_file() or b"end_turn" not in spool.read_bytes()
        os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=5)
        deadline = time.time() + 8
        raw = b""
        while time.time() < deadline:
            if spool.is_file():
                raw = spool.read_bytes()
                if b"end_turn" in raw and b"sess-recover-1" in raw:
                    break
            time.sleep(0.05)
        assert b"sess-recover-1" in raw
        code, status = _run({"schema": "gbbb.invoke/v1", "op": "task-status", "task_id": task["task_id"]}, capsys)
        assert status.get("result_ready") is True and status["turn_state"]["status"] == "running"
        code, rdry = _run({"schema": "gbbb.invoke/v1", "op": "task-recover", "task_id": task["task_id"]}, capsys)
        code, recovered = _run(dict(
            schema="gbbb.invoke/v1", op="task-recover", task_id=task["task_id"],
            execute=True, confirm_send=rdry["consent_token"]), capsys)
        assert code == 0 and recovered.get("recovered") is True and recovered.get("proposal_saved") is True, recovered
        assert recovered["grok_session_id"] == "sess-recover-1"
        assert "turn_state" not in recovered and not spool.exists()
        apply = {"schema": "gbbb.invoke/v1", "op": "task-apply", "task_id": task["task_id"]}
        code, preview = _run(apply, capsys)
        assert code == 0 and preview["source_writes"] is False and preview.get("apply_token"), preview
        code, applied = _run(dict(apply, confirm_apply=preview["apply_token"]), capsys)
        assert code == 0 and applied["applied"] is True, applied
        assert (src / "calc.py").read_text().endswith("return a + b\n")
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


def test_partial_proposal_is_pending_and_spool_is_removed(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    src = _tree(tmp_path)
    bindir = tmp_path / "bin"
    bindir.mkdir(mode=0o755)
    only = json.dumps({
        "schema": "gbbb.file_replacements/v1",
        "files": [{"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"}],
    })
    dummy = bindir / "grok"
    dummy.write_text(
        "#!" + sys.executable + "\n"
        "import json, sys\n"
        "prompt = sys.argv[sys.argv.index('--single') + 1]\n"
        "base = {'stopReason': 'end_turn', 'sessionId': 'sess-demo-1', 'num_turns': 1,\n"
        "        'usage': {'input_tokens': 1, 'output_tokens': 1},\n"
        "        'modelUsage': {'provider-model-id': {}}}\n"
        "base['text'] = " + json.dumps(only) + " if 'You propose' in prompt else 'Turn 1.'\n"
        "print(json.dumps(base))\n")
    dummy.chmod(0o755)
    opened = {
        "schema": "gbbb.invoke/v1", "op": "task-open", "executable": str(dummy), "model": dict(MODEL),
        "source": str(src), "files": ["calc.py", "extra.py"], "goal": "Change both.", "turns_max": 2,
    }
    code, dry = _run(opened, capsys)
    code, task = _run(dict(opened, execute=True, allow_model_call=True, confirm_send=dry["consent_token"]), capsys)
    assert code == 0, task
    propose = {"schema": "gbbb.invoke/v1", "op": "task-propose", "task_id": task["task_id"],
               "instruction": "Change both files."}
    code, pdry = _run(propose, capsys)
    code, done = _run(dict(propose, execute=True, allow_model_call=True, save_proposal=True,
                           confirm_send=pdry["consent_token"]), capsys)
    assert code == 0, done
    assert done["missing_files"] == ["extra.py"]
    assert "at most 2 files" in done["hint"]
    from grok_bot_build_bridge.session_watch import spool_path
    assert not spool_path(task["task_id"]).exists()


def test_hunk_edit_builds_a_full_file(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    src = _tree(tmp_path)
    bindir = tmp_path / "bin"
    bindir.mkdir(mode=0o755)
    edits = json.dumps({
        "schema": "gbbb.file_edits/v1",
        "files": [{"path": "calc.py", "edits": [{"search": "return a - b", "replace": "return a + b"}]}],
    })
    dummy = bindir / "grok"
    dummy.write_text(
        "#!" + sys.executable + "\n"
        "import json, sys\n"
        "prompt = sys.argv[sys.argv.index('--single') + 1]\n"
        "base = {'stopReason': 'end_turn', 'sessionId': 'sess-demo-1', 'num_turns': 1,\n"
        "        'usage': {'input_tokens': 1, 'output_tokens': 1},\n"
        "        'modelUsage': {'provider-model-id': {}}}\n"
        "if 'You propose small edits' in prompt:\n"
        "    assert 'search must occur exactly once' in prompt\n"
        "    base['text'] = " + json.dumps(edits) + "\n"
        "else:\n"
        "    base['text'] = 'Turn 1.'\n"
        "print(json.dumps(base))\n")
    dummy.chmod(0o755)
    opened = {
        "schema": "gbbb.invoke/v1", "op": "task-open", "executable": str(dummy), "model": dict(MODEL),
        "source": str(src), "files": ["calc.py"], "goal": "Fix add.", "turns_max": 2,
    }
    code, dry = _run(opened, capsys)
    code, task = _run(dict(opened, execute=True, allow_model_call=True, confirm_send=dry["consent_token"]), capsys)
    propose = {"schema": "gbbb.invoke/v1", "op": "task-propose", "task_id": task["task_id"],
               "instruction": "Change the return.", "edit_mode": "hunk"}
    code, pdry = _run(propose, capsys)
    code, done = _run(dict(propose, execute=True, allow_model_call=True, save_proposal=True,
                           confirm_send=pdry["consent_token"]), capsys)
    assert code == 0 and done["edit_mode"] == "hunk", done
    apply = {"schema": "gbbb.invoke/v1", "op": "task-apply", "task_id": task["task_id"]}
    code, preview = _run(apply, capsys)
    code, applied = _run(dict(apply, confirm_apply=preview["apply_token"]), capsys)
    assert applied["applied"] is True
    assert (src / "calc.py").read_text().endswith("return a + b\n")


def test_preview_warns_for_html_renames_and_outside_references(tmp_path):
    from grok_bot_build_bridge.collab import _preview_warnings, _syntax_warning
    src = tmp_path / "proj"
    src.mkdir()
    os.chmod(src, 0o755)
    (src / "use.py").write_text("print(keep())\n")
    os.chmod(src / "use.py", 0o644)
    page = (
        '<script src="a.js"></script>\n<script src="b.js"></script>\n'
        '<link href="site.css">\n<div id="map"></div>\n' + ("<!-- pad -->\n" * 30)
    )
    shrunk = '<script src="a.js"></script>\n<div></div>\n'
    code = "BULLDOZE = 1\npattern = /old/\ndef keep():\n    return 1\n"
    edited = "BULDLODE = 1\npattern = /new/\nx = 1\n"
    saved = {
        "instruction": "Change the title",
        "bases": {"page.html": page, "app.py": code},
        "proposed": {"page.html": shrunk, "app.py": edited},
    }
    notes = "\n".join(_preview_warnings(saved, str(src)))
    assert "drops script src: b.js" in notes
    assert "drops link href: site.css" in notes
    assert "drops element ids: map" in notes
    assert "BULLDOZE -> BULDLODE" in notes
    assert "drops keep, still referenced in use.py" in notes
    syntax = _syntax_warning("app.py", "def (\n")
    assert syntax.startswith("app.py:") and "syntax error" in syntax
    assert syntax.split(":")[1].isdigit()


def test_cleanup_drops_orphan_spools_and_context_budget(monkeypatch, tmp_path):
    import subprocess
    import time
    _env(monkeypatch, tmp_path)
    from grok_bot_build_bridge.collab import (
        _context_fields, _proc_start, _shrink_warnings, _write_task, cleanup_orphan_spools,
    )
    from grok_bot_build_bridge.context_pack import ContextError
    from grok_bot_build_bridge.session_watch import spool_path
    path = spool_path("0123456789abcdef")
    path.parent.mkdir(parents=True, mode=0o700)
    path.write_text("leftover\n")
    os.chmod(path, 0o600)
    dead = "abcdef0123456789"
    _write_task({
        "schema": "gbbb.task/v1", "task_id": dead, "files": ["a.py"], "phase": "open",
        "turns_used": 1, "turns_max": 4, "created_at": time.time(),
        "turn_state": {"op": "task-propose", "status": "running", "pid": 2 ** 22,
                       "pid_start": "1", "since": 1},
    })
    dead_out = spool_path(dead)
    dead_out.write_text("old\n")
    dead_err = dead_out.with_name(dead + ".out.err")
    dead_err.write_text("err\n")
    sleeper = subprocess.Popen(["/bin/sleep", "30"])
    live = "fedcba9876543210"
    try:
        _write_task({
            "schema": "gbbb.task/v1", "task_id": live, "files": ["a.py"], "phase": "open",
            "turns_used": 1, "turns_max": 4, "created_at": time.time(),
            "turn_state": {"op": "task-propose", "status": "running", "pid": sleeper.pid,
                           "pid_start": _proc_start(sleeper.pid), "since": time.time()},
        })
        live_out = spool_path(live)
        live_out.write_text("live\n")
        report = cleanup_orphan_spools()
        assert not path.exists() and not dead_out.exists() and not dead_err.exists()
        assert live_out.is_file() and report["kept"] >= 1
        from grok_bot_build_bridge.state.paths import user_config_root
        stored = json.loads((user_config_root() / "tasks" / f"{dead}.json").read_text())
        assert "turn_state" not in stored
    finally:
        sleeper.kill()
        sleeper.wait()
    fields = _context_fields(ContextError("context_too_large", "over", needed_bytes=20000, budget_bytes=16384))
    assert fields["needed_bytes"] == 20000 and fields["budget_bytes"] == 16384
    assert "hunk" in fields["hint"]
    skipped = _shrink_warnings({
        "instruction": "rewrite state.fire to map.fire",
        "bases": {"a.js": "state.fire = function () {}\n"},
        "proposed": {"a.js": "map.fire = function () {}\n"},
    })
    assert not any("state.fire" in note for note in skipped)


def test_js_preview_ignores_property_writes_and_markdown_words(tmp_path):
    from grok_bot_build_bridge.collab import _preview_warnings
    src = tmp_path / "proj"
    src.mkdir()
    os.chmod(src, 0o755)
    docs = src / "docs"
    docs.mkdir()
    os.chmod(docs, 0o755)
    (docs / "ARCHITECTURE.md").write_text("Look at the helper and keep going.\n")
    os.chmod(docs / "ARCHITECTURE.md", 0o644)
    (src / "use.js").write_text("Iso.maxLevel();\nkeepLevel();\n")
    os.chmod(src / "use.js", 0o644)
    noisy = "\n".join(_preview_warnings({
        "instruction": "Draw a polygon",
        "bases": {"draw.js": (
            "function draw(ctx) {\n"
            "    ctx.font = '12px sans';\n"
            "    ctx.textAlign = 'left';\n"
            "    ctx.textBaseline = 'top';\n"
            "    var at = 1;\n"
            "    var bt = 2;\n"
            "    return at + bt;\n"
            "}\n"
        )},
        "proposed": {"draw.js": "function draw(ctx) {\n    ctx.fillRect(0, 0, 1, 1);\n}\n"},
    }, str(src)))
    assert "drops definitions" not in noisy
    assert "ctx.font" not in noisy and "ctx.textAlign" not in noisy and "ctx.textBaseline" not in noisy
    assert "drops at" not in noisy and "drops bt" not in noisy
    assert "ARCHITECTURE.md" not in noisy
    kept = "\n".join(_preview_warnings({
        "instruction": "Rename the helper",
        "bases": {"iso.js": "Iso.maxLevel = function () {}\nfunction keepLevel() { return 1; }\n"},
        "proposed": {"iso.js": "function other() { return 1; }\n"},
    }, str(src)))
    assert "drops definitions:" in kept and "Iso.maxLevel" in kept and "keepLevel" in kept
    assert "still referenced in use.js" in kept


def test_instruction_length_names_the_budget_and_syntax_blocks_apply(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    from grok_bot_build_bridge.collab import CollabError, _text
    try:
        _text("x" * 4500, "instruction")
    except CollabError as exc:
        assert exc.message == "instruction must be 1..4096 bytes, got 4500"
    else:
        raise AssertionError("oversize instruction was accepted")


def test_task_apply_preview_exposes_syntax_errors_before_write(monkeypatch, tmp_path):
    import hashlib
    import time
    _env(monkeypatch, tmp_path)
    from grok_bot_build_bridge.collab import CollabError, _write_task, task_apply
    from grok_bot_build_bridge.context_pack import load_or_create_consent_key
    from grok_bot_build_bridge.proposal import proposal_token
    from grok_bot_build_bridge.state.paths import user_config_root
    src = tmp_path / "src"
    src.mkdir()
    os.chmod(src, 0o755)
    base = "def keep():\n    return 1\n"
    proposed = "def (\n"
    app = src / "app.py"
    app.write_text(base)
    os.chmod(app, 0o644)
    key, _created = load_or_create_consent_key(str(user_config_root() / "consent.key"))
    files = ["app.py"]
    bases = {"app.py": base}
    proposed_map = {"app.py": proposed}
    token = proposal_token(key, files, bases, proposed_map)
    _write_task({
        "schema": "gbbb.task/v1", "task_id": "0123456789abcdef", "source": str(src),
        "files": files, "phase": "proposal_ready", "turns_used": 1, "turns_max": 2,
        "created_at": time.time(),
        "proposal": {
            "format": "json-v1", "token": token, "files": files, "creates": [], "deletes": [],
            "base_sha256": [hashlib.sha256(base.encode()).hexdigest()],
            "bases": bases, "proposed": proposed_map,
        },
    })
    body, code = task_apply({"schema": "gbbb.invoke/v1", "op": "task-apply",
                             "task_id": "0123456789abcdef"})
    assert code == 0 and body.get("mode") == "preview"
    assert body.get("syntax_errors") and any("syntax error" in item for item in body["syntax_errors"])
    assert any("syntax error blocks apply" in item for item in body.get("preview_warnings") or [])
    assert "apply_token" not in body
    assert app.read_text() == base
    try:
        task_apply({"schema": "gbbb.invoke/v1", "op": "task-apply",
                    "task_id": "0123456789abcdef", "confirm_apply": "no-token"})
    except CollabError as exc:
        assert exc.code == "syntax_error" and exc.extra.get("syntax_errors")
    else:
        raise AssertionError("syntax error write was accepted")
    allowed, allowed_code = task_apply({
        "schema": "gbbb.invoke/v1", "op": "task-apply", "task_id": "0123456789abcdef",
        "allow_syntax_errors": True,
    })
    assert allowed_code == 0 and allowed.get("apply_token") and allowed.get("syntax_errors")
    assert app.read_text() == base


def test_file_ranges_require_hunk_and_valid_spans(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    src = _tree(tmp_path)
    dummy, _calls = _dummy(tmp_path)
    opened = {
        "schema": "gbbb.invoke/v1", "op": "task-open", "executable": str(dummy), "model": dict(MODEL),
        "source": str(src), "files": ["calc.py"], "goal": "Fix add.", "turns_max": 2,
    }
    code, dry = _run(opened, capsys)
    code, task = _run(dict(opened, execute=True, allow_model_call=True, confirm_send=dry["consent_token"]), capsys)
    base = {"schema": "gbbb.invoke/v1", "op": "task-propose", "task_id": task["task_id"],
            "instruction": "Change the return.", "edit_mode": "hunk"}
    for bad in (
        dict(base, file_ranges=["calc.py", 1, 2]),
        dict(base, file_ranges={"calc.py": [2, 1]}),
        dict(base, file_ranges={"calc.py": [1]}),
        dict(base, file_ranges={"missing.py": [1, 2]}),
        dict(base, file_ranges={"calc.py": [True, 2]}),
        dict(base, edit_mode="full", file_ranges={"calc.py": [1, 2]}),
    ):
        code, err = _run(bad, capsys)
        assert code != 0 and err["error"]["code"] == "field_invalid", err
    code, ok = _run(dict(base, file_ranges={"calc.py": [1, 2]}), capsys)
    assert code == 0 and ok.get("consent_token"), ok


def test_instruction_normalizes_crlf_and_rejects_controls():
    from grok_bot_build_bridge.collab import CollabError, _scope_warnings, _text
    assert _text("Change add.\r\nKeep mul.\rDone.", "instruction") == "Change add.\nKeep mul.\nDone."
    assert _text("Change add.\nKeep mul.", "instruction") == "Change add.\nKeep mul."
    try:
        _text("Change add.\x0bnow", "instruction")
    except CollabError as exc:
        assert exc.code == "field_invalid"
        assert exc.message == "instruction must not contain control characters"
    else:
        raise AssertionError("control character was accepted")
    base = "def keep():\n    return 1\nmarker = 1\n"
    edited = "def keep():\n    return 1\nmarker = 2\n"
    loose = _scope_warnings({
        "instruction": "Follow SPEC.md and change keep",
        "bases": {"app.py": base},
        "proposed": {"app.py": edited},
        "context_files": ["SPEC.md"],
    })
    assert not any("changes lines" in note for note in loose)
    pinned = _scope_warnings({
        "instruction": "Change keep on lines 1-2",
        "bases": {"app.py": base},
        "proposed": {"app.py": edited},
    })
    assert any("changes lines the instruction does not name: L3" in note for note in pinned)


def test_version_flag():
    from grok_bot_build_bridge import cli
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
