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
        "assert '--sandbox' in sys.argv and 'MCPTool' in sys.argv and '--deny' in sys.argv\n"
        "assert sys.argv[sys.argv.index('--max-turns') + 1] == '1'\n"
        "base = {'stopReason': 'end_turn', 'num_turns': 1, 'usage': {'input_tokens': 1, 'output_tokens': 1},\n"
        "        'modelUsage': {'provider-model-id': {}}}\n"
        "if 'You propose' in prompt:\n"
        "    base['text'] = " + json.dumps(proposal) + "\n"
        "elif '--resume' in sys.argv:\n"
        "    assert sys.argv[sys.argv.index('--resume') + 1] == 'sess-demo-1'\n"
        "    base['text'] = 'Turn 2. No files edited.'\n"
        "    base['sessionId'] = 'sess-demo-1'\n"
        "else:\n"
        "    assert '--resume' not in sys.argv and 'Task. Do not edit' in prompt\n"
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
    assert "sess-demo-1" not in blob and task["source_writes"] is False
    assert {path.name: path.read_bytes() for path in src.iterdir()} == before
    task_file = tmp_path / "config" / "grok-bot-build-bridge" / "tasks" / f"{task['task_id']}.json"
    assert stat.S_IMODE(task_file.stat().st_mode) == 0o600
    code, status = _run({"schema": "gbbb.invoke/v1", "op": "task-status", "task_id": task["task_id"]}, capsys)
    assert code == 0 and status["phase"] == "open" and "sess-demo-1" not in json.dumps(status)
    follow = {"schema": "gbbb.invoke/v1", "op": "task-continue", "task_id": task["task_id"],
              "follow_up": "What remains?"}
    code, cdry = _run(follow, capsys)
    sent = dict(follow, execute=True, allow_model_call=True, confirm_send=cdry["consent_token"],
                show_report=True)
    code, cont = _run(sent, capsys)
    assert code == 0 and cont["turn"] == 2 and "Turn 2" in cont["report"] and calls.read_text() == "2"
    propose = {"schema": "gbbb.invoke/v1", "op": "task-propose", "task_id": task["task_id"],
               "instruction": "Change both files.", "save_proposal": True, "return_replacement": True}
    code, pdry = _run(propose, capsys)
    sent = dict(propose, execute=True, allow_model_call=True, confirm_send=pdry["consent_token"])
    code, prop = _run(sent, capsys)
    assert code == 0 and prop["proposal_saved"] is True and prop["source_writes"] is False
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
    home = tmp_path / "home"
    rep = run_setup(save=True, desired="wsl")
    assert rep["saved"] is True and rep["grok_config"] == "not read and not written"
    assert rep["invoke_plan"]["mode"] == "example" and "<distro>" in rep["invoke_plan"]["argv"]
    assert rep["model_aliases_verified"] is False and not (home / ".grok").exists()
    assert (tmp_path / "config" / "grok-bot-build-bridge" / "preferences.json").is_file()
    live = run_setup(live=True)
    assert live["invoke_plan"]["mode"] == "detected" and live["invoke_plan"] != rep["invoke_plan"]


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


def test_version_flag():
    from grok_bot_build_bridge import cli
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
