"""Proposal parser: untrusted model text, no source writes."""
import json

import pytest

from grok_bot_build_bridge.proposal import (
    ProposalError, model_text_diagnostic, parse_literal, parse_replacements,
)

SEL = ["notes/a.txt"]


def _obj(files):
    return json.dumps({"schema": "gbbb.file_replacements/v1", "files": files})


def test_rejects_malformed_schema_chatter_and_duplicate_json():
    good = [{"path": "notes/a.txt", "content": "next\n"}]
    cases = [
        ("{nope", "proposal_malformed"),
        (json.dumps({"schema": "other", "files": good}), "proposal_wrong_schema"),
        ("```json\n" + _obj(good) + "\n```", "proposal_chatter"),
        ("note\n" + _obj(good), "proposal_malformed"),
        (_obj(good) + _obj(good), "proposal_duplicate_json"),
        ("", "proposal_empty"),
        (_obj([{"path": "other.txt", "content": "x\n"}]), "proposal_wrong_path"),
        (_obj([{"path": "../a.txt", "content": "x\n"}]), "proposal_wrong_path"),
        (_obj([{"path": "notes/a.txt", "content": "x" * 20000}]), "proposal_oversize"),
        (_obj([{"path": "notes/a.txt", "content": "a\u202eb"}]), "proposal_not_utf8"),
    ]
    for text, code in cases:
        with pytest.raises(ProposalError) as exc:
            parse_replacements(text, SEL)
        assert exc.value.code == code


def test_repairs_one_closer_spaced_key_and_identical_extra():
    base = _obj([{"path": "notes/a.txt", "content": "next\n"}])
    missing_object = base[:-1]
    repairs: list[str] = []
    found = parse_replacements(missing_object, SEL, repairs=repairs)
    assert found == {"notes/a.txt": "next\n"}
    assert repairs == ["appended_closer }"]
    missing_array = base[:-2]
    repairs = []
    found = parse_replacements(missing_array, SEL, repairs=repairs)
    assert found["notes/a.txt"] == "next\n" and repairs == ["appended_closer ]}"]
    spaced = base.replace('"content":', '"content ":', 1)
    repairs = []
    found = parse_replacements(spaced, SEL, repairs=repairs)
    assert found["notes/a.txt"] == "next\n" and repairs == ["stripped_key content"]
    both = (
        '{"schema":"gbbb.file_replacements/v1","files":['
        '{"path":"notes/a.txt","content ":"next\\n"},'
        '{"path":"other.txt","content":"same\\n"}]}'
    )
    repairs = []
    found = parse_replacements(both, SEL, repairs=repairs, read_current=lambda path: b"same\n")
    assert found == {"notes/a.txt": "next\n"}
    assert "stripped_key content" in repairs and "dropped_unchanged other.txt" in repairs
    with pytest.raises(ProposalError) as changed:
        parse_replacements(both, SEL, read_current=lambda path: b"different\n")
    assert changed.value.code == "proposal_wrong_path"
    doubled = json.dumps({
        "schema": "gbbb.file_replacements/v1",
        "files": [{"path": "notes/a.txt", "content": "next\n", "content ": "next\n"}],
    })
    with pytest.raises(ProposalError) as schema:
        parse_replacements(doubled, SEL)
    assert schema.value.code == "proposal_wrong_schema"
    with pytest.raises(ProposalError) as mid:
        parse_replacements("{nope", SEL)
    assert mid.value.code == "proposal_malformed"


def test_hunk_search_must_match_once_and_partial_is_optional():
    from grok_bot_build_bridge.proposal import parse_edits
    base = "alpha\nreturn a - b\n"
    edits = json.dumps({
        "schema": "gbbb.file_edits/v1",
        "files": [{"path": "notes/a.txt", "edits": [{"search": "return a - b", "replace": "return a + b"}]}],
    })
    found = parse_edits(edits, ["notes/a.txt"], {"notes/a.txt": base})
    assert found["notes/a.txt"] == "alpha\nreturn a + b\n"
    twice = json.dumps({
        "schema": "gbbb.file_edits/v1",
        "files": [{"path": "notes/a.txt", "edits": [{"search": "a", "replace": "b"}]}],
    })
    with pytest.raises(ProposalError) as ambiguous:
        parse_edits(twice, ["notes/a.txt"], {"notes/a.txt": base})
    assert ambiguous.value.code == "edit_ambiguous"
    missing = json.dumps({
        "schema": "gbbb.file_edits/v1",
        "files": [{"path": "notes/a.txt", "edits": [{"search": "nope", "replace": "x"}]}],
    })
    with pytest.raises(ProposalError) as absent:
        parse_edits(missing, ["notes/a.txt"], {"notes/a.txt": base})
    assert absent.value.code == "edit_not_found"
    ranged = json.dumps({
        "schema": "gbbb.file_edits/v1",
        "files": [{"path": "notes/a.txt", "edits": [{"start_line": 2, "end_line": 2, "replace": "return a + b\n"}]}],
    })
    assert "return a + b" in parse_edits(ranged, ["notes/a.txt"], {"notes/a.txt": base})["notes/a.txt"]
    one = _obj([{"path": "notes/a.txt", "content": "next\n"}])
    # strict callers still reject a missing path
    with pytest.raises(ProposalError):
        parse_replacements(one, ["notes/a.txt", "other.txt"])
    skipped: list[str] = []
    found = parse_replacements(one, ["notes/a.txt", "other.txt"], missing=skipped)
    assert found == {"notes/a.txt": "next\n"} and skipped == ["other.txt"]


def test_model_declined_note_and_edit_diagnostics():
    from grok_bot_build_bridge.proposal import parse_edits
    refused = json.dumps({
        "schema": "gbbb.file_replacements/v1", "files": [], "note": "I cannot change that.",
    })
    with pytest.raises(ProposalError) as declined:
        parse_replacements(refused, SEL)
    assert declined.value.code == "model_declined"
    assert declined.value.extra["note"] == "I cannot change that."
    base = "    alpha\n    return a - b\n"
    missing = json.dumps({
        "schema": "gbbb.file_edits/v1",
        "files": [{"path": "notes/a.txt", "edits": [{"search": "return a + b", "replace": "x"}]}],
    })
    with pytest.raises(ProposalError) as err:
        parse_edits(missing, ["notes/a.txt"], {"notes/a.txt": base})
    assert err.value.code == "edit_not_found"
    assert err.value.extra["path"] == "notes/a.txt" and err.value.extra["edit_index"] == 1
    assert err.value.extra["match_count"] == 0
    assert err.value.extra["nearest_line"].startswith("    return a - b")
    assert err.value.extra["search_indent"] == 0 and err.value.extra["nearest_indent"] == 4
    assert "search has 0 leading spaces, nearest line has 4" in err.value.message
    kept = parse_edits(json.dumps({
        "schema": "gbbb.file_edits/v1",
        "files": [{"path": "notes/a.txt", "edits": [{"search": "    return a - b", "replace": "return a + b"}]}],
    }), ["notes/a.txt"], {"notes/a.txt": base})
    assert kept["notes/a.txt"].splitlines()[-1] == "    return a + b"


def test_identical_content_parses():
    found = parse_replacements(_obj([{"path": "notes/a.txt", "content": "same\n"}]), SEL)
    assert found == {"notes/a.txt": "same\n"}


def test_pack_proposal_normalizes_crlf_instruction(tmp_path):
    import os
    import threading
    from grok_bot_build_bridge import snapshot_posix as S
    from grok_bot_build_bridge.context_pack import ContextError
    from grok_bot_build_bridge.proposal import pack_proposal

    if os.name != "posix" or os.geteuid() == 0:
        return
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "notes").mkdir()
    (repo / "notes" / "a.txt").write_text("ok\n")
    for path in [repo, repo / "notes", repo / "notes" / "a.txt"]:
        os.chmod(path, 0o755 if path.is_dir() else 0o644)
    stage = tmp_path / "stage"
    stage.mkdir(mode=0o700)
    report = S.read_selection(str(repo), ["notes/a.txt"])
    read_fd, write_fd = os.pipe()
    thread = threading.Thread(target=lambda: (S.send_report(report, write_fd, deadline_s=20), os.close(write_fd)))
    thread.start()
    received = S.receive_snapshot(read_fd, str(stage), deadline_s=20)
    thread.join()
    os.close(read_fd)
    packed, _texts = pack_proposal(
        received.snapshot_dir, ["notes/a.txt"], "Change a.\r\nKeep b.",
        consent_key=b"k" * 32)
    assert packed.prompt.endswith("INSTRUCTION: Change a.\nKeep b.")
    try:
        pack_proposal(received.snapshot_dir, ["notes/a.txt"], "bad\x00text", consent_key=b"k" * 32)
    except ContextError as exc:
        assert exc.code == "instruction_invalid"
        assert exc.message == "instruction must not contain control characters"
    else:
        raise AssertionError("control character was accepted")


def test_file_range_packs_excerpt_and_keeps_full_text(tmp_path):
    import os
    import threading
    from grok_bot_build_bridge import snapshot_posix as S
    from grok_bot_build_bridge.context_pack import ContextError
    from grok_bot_build_bridge.proposal import excerpt_lines, pack_proposal, parse_edits

    if os.name != "posix" or os.geteuid() == 0:
        return
    body = "".join(f"pad {n:04d} " + ("x" * 40) + "\n" for n in range(1, 401))
    excerpt, total, lo, hi = excerpt_lines(body, 10, 12)
    assert (total, lo, hi) == (400, 10, 12) and excerpt.startswith("pad 0010 ")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "big.py").write_text(body)
    os.chmod(repo, 0o755)
    os.chmod(repo / "big.py", 0o644)
    stage = tmp_path / "stage"
    stage.mkdir(mode=0o700)
    report = S.read_selection(str(repo), ["big.py"])
    read_fd, write_fd = os.pipe()
    thread = threading.Thread(target=lambda: (S.send_report(report, write_fd, deadline_s=20), os.close(write_fd)))
    thread.start()
    received = S.receive_snapshot(read_fd, str(stage), deadline_s=20)
    thread.join()
    os.close(read_fd)
    try:
        pack_proposal(received.snapshot_dir, ["big.py"], "Change pad 0010.",
                      consent_key=b"k" * 32, edit_mode="hunk")
    except ContextError as exc:
        assert exc.code == "context_too_large"
    else:
        raise AssertionError("full large file fit in the ask budget")
    packed, texts = pack_proposal(
        received.snapshot_dir, ["big.py"], "Change pad 0010.",
        consent_key=b"k" * 32, edit_mode="hunk", file_ranges={"big.py": [10, 12]})
    assert "RANGE path=big.py lines 10-12 of 400" in packed.prompt
    assert "pad 0010 " in packed.prompt and "pad 0001 " not in packed.prompt
    assert texts == [("big.py", body)]
    edited = parse_edits(json.dumps({
        "schema": "gbbb.file_edits/v1",
        "files": [{"path": "big.py", "edits": [
            {"search": "pad 0010 " + ("x" * 40), "replace": "pad 0010 changed"},
        ]}],
    }), ["big.py"], {"big.py": texts[0][1]})
    assert edited["big.py"].startswith("pad 0001 ")
    assert "pad 0010 changed" in edited["big.py"]
    assert edited["big.py"].endswith("pad 0400 " + ("x" * 40) + "\n")


def _hunk(path, search, replace, extra=None):
    edits = [{"search": search, "replace": replace}]
    if extra:
        edits.extend(extra)
    return json.dumps({
        "schema": "gbbb.file_edits/v1",
        "files": [{"path": path, "edits": edits}],
    })


def test_file_range_scopes_repeated_search_and_falls_back():
    from grok_bot_build_bridge.proposal import parse_edits
    body = (
        "function a() {\n"
        "  return 1;\n"
        "};\n"
        "function b() {\n"
        "  return 2;\n"
        "};\n"
        "function c() {\n"
        "  return 3;\n"
        "};\n"
    )
    scoped = parse_edits(
        _hunk("app.js", "};", "}; // end"),
        ["app.js"], {"app.js": body}, file_ranges={"app.js": [9, 9]})
    lines = scoped["app.js"].splitlines()
    assert lines[2] == "};" and lines[5] == "};" and lines[8] == "}; // end"
    twice = (
        "keep\n"
        "};\n"
        "mid\n"
        "};\n"
        "tail\n"
    )
    with pytest.raises(ProposalError) as inside:
        parse_edits(_hunk("app.js", "};", "x"), ["app.js"], {"app.js": twice},
                    file_ranges={"app.js": [2, 4]})
    assert inside.value.code == "edit_ambiguous"
    assert inside.value.extra["match_count"] == 2
    assert "lines 2-4" in inside.value.message
    unique_elsewhere = "alpha\nunique-token\nbeta\n};\n"
    fallen = parse_edits(
        _hunk("app.js", "unique-token", "changed"),
        ["app.js"], {"app.js": unique_elsewhere}, file_ranges={"app.js": [4, 4]})
    assert fallen["app.js"] == "alpha\nchanged\nbeta\n};\n"
    with pytest.raises(ProposalError) as repeated:
        parse_edits(_hunk("app.js", "};", "x"), ["app.js"], {"app.js": body},
                    file_ranges={"app.js": [1, 1]})
    assert repeated.value.code == "edit_ambiguous"
    assert repeated.value.extra["match_count"] == 3
    with pytest.raises(ProposalError) as whole:
        parse_edits(_hunk("app.js", "};", "x"), ["app.js"], {"app.js": body})
    assert whole.value.code == "edit_ambiguous"
    unique = parse_edits(
        _hunk("app.js", "return 3;", "return 4;"),
        ["app.js"], {"app.js": body})
    assert "return 4;" in unique["app.js"] and unique["app.js"].count("};") == 3
    shifted = parse_edits(
        _hunk("app.js", "};", "};\nextra();", extra=[{"search": "};", "replace": "}; // last"}]),
        ["app.js"], {"app.js": body}, file_ranges={"app.js": [9, 9]})
    shifted_lines = shifted["app.js"].splitlines()
    assert shifted_lines[2] == "};" and shifted_lines[5] == "};"
    assert shifted_lines[-2] == "}; // last" and shifted_lines[-1] == "extra();"


def test_diagnostic_categories_do_not_include_text():
    prose = "def add(a, b):\n    return a + b\n"
    diag = model_text_diagnostic(prose, extraction_key="text", stdout_truncated=False)
    blob = json.dumps(diag)
    assert diag["leading"] == "letter" and diag["json"] == "expecting_value" and diag["json_offset"] == 0
    assert diag["fence"] == "none" and diag["fenced_json"] is False
    assert diag["stdout_capture_truncated"] is False
    assert "def add" not in blob and "return" not in blob
    fenced = "```json\n" + _obj([{"path": "notes/a.txt", "content": "beta\n"}]) + "\n```"
    wrapped = model_text_diagnostic(fenced)
    assert wrapped["fence"] == "backtick" and wrapped["fenced_json"] is True
    with pytest.raises(ProposalError) as exc:
        parse_replacements(fenced, SEL)
    assert exc.value.code == "proposal_chatter"
    assert "notes/a.txt" not in json.dumps(wrapped) and "beta" not in json.dumps(wrapped)
    partial = '{"schema":"gbbb.file_replacements/v1","files":['
    cut = model_text_diagnostic(partial, extraction_key="result")
    assert cut["leading"] == "object" and cut["extraction_key"] == "result"
    assert cut["json"] in {"unterminated_string", "expecting_delimiter", "expecting_value", "expecting_property", "json_decode"}
    assert isinstance(cut["json_offset"], int)
    assert "gbbb.file_replacements" not in json.dumps(cut)


def test_quote_escaping_json_is_malformed_and_literal_preserves_bytes():
    bad = (
        '{"schema":"gbbb.file_replacements/v1","files":[{"path":"calc.py","content":'
        + '"' * 4
        + "Synthetic calculator fixture."
        + '\\"\\"\\"'
        + "\\n\\n\\ndef add(a, b):\\n    return a + b\\n\\n\\ndef mul(a, b):\\n    return a * b\\n\"}]}"
    )
    assert len(bad) == 196
    with pytest.raises(json.JSONDecodeError) as decoded:
        json.loads(bad)
    assert decoded.value.pos == 77
    with pytest.raises(ProposalError) as exc:
        parse_replacements(bad, ["calc.py"])
    assert exc.value.code == "proposal_malformed"
    rich = "\n".join([
        '"""Synthetic calculator fixture."""',
        "",
        "def add(a, b):",
        "    return a + b",
        "",
        "def mul(a, b):",
        "    return a * b",
        "",
        "def show(s):",
        '    return "say \\"hi\\"\\n" + s',
        "",
        'NOTE = r"line\\nbreak"',
        'MARK = "```not a fence```"',
        'WORD = "café ✓"',
        "QUOTES = " + chr(39) + '"' * 4 + chr(39),
        "",
    ])
    assert '""""' in rich and "```" in rich and "\\n" in rich and "café" in rich
    nonce = "0123456789abcdef"
    framed = _frame(nonce, [("calc.py", rich)])
    assert parse_literal(framed, ["calc.py"], nonce) == {"calc.py": rich}
    no_nl = rich.rstrip("\n")
    assert parse_literal(_frame(nonce, [("calc.py", no_nl)]), ["calc.py"], nonce)["calc.py"] == no_nl
    collided = rich + f"\nFILE {nonce} path=other.py\n"
    with pytest.raises(ProposalError) as exc:
        parse_literal(_frame(nonce, [("calc.py", collided)]), ["calc.py"], nonce)
    assert exc.value.code == "proposal_delimiter_collision"
    with pytest.raises(ProposalError) as exc:
        parse_literal(_frame(nonce, [("calc.py", rich), ("extra.py", "x\n")]), ["calc.py"], nonce)
    assert exc.value.code == "proposal_wrong_path"
    with pytest.raises(ProposalError) as exc:
        parse_literal(_frame(nonce, [("calc.py", rich)]), ["calc.py", "other.py"], nonce)
    assert exc.value.code == "proposal_partial"
    with pytest.raises(ProposalError) as exc:
        parse_literal("note\n" + framed, ["calc.py"], nonce)
    assert exc.value.code == "proposal_chatter"


def _frame(nonce, items):
    chunks = [f"GBBB-REPLACEMENTS 1 {nonce}"]
    for path, content in items:
        chunks.append(f"FILE {nonce} path={path}\n{content}")
        chunks.append(f"END {nonce} path={path}")
    chunks.append(f"END-REPLACEMENTS {nonce}")
    return "\n".join(chunks) + "\n"


def test_files_only_object_stays_wrong_schema():
    with pytest.raises(ProposalError) as exc:
        parse_replacements(json.dumps({"files": [{"path": "notes/a.txt", "content": "same\n"}]}), SEL)
    assert exc.value.code == "proposal_wrong_schema"
