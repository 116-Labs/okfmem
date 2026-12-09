import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import pytest

import memory_capture as mc
import memory_init as mi
import memory_transcript as mt


COPILOT_FIXTURE_HOME = Path(__file__).parent / "fixtures" / "copilot"
COPILOT_SESSION_ID = "11111111-2222-4333-8444-555555555555"
COPILOT_FIXTURE_EVENTS = (
    COPILOT_FIXTURE_HOME / "session-state" / COPILOT_SESSION_ID / "events.jsonl"
)
CURSOR_FIXTURE_DIR = Path(__file__).parent / "fixtures" / "cursor"
CURSOR_INTERACTIVE_FIXTURE = CURSOR_FIXTURE_DIR / "transcript-interactive.jsonl"
CURSOR_HEADLESS_FIXTURE = CURSOR_FIXTURE_DIR / "transcript-headless.jsonl"
CURSOR_SESSION_ID = "6adb0540-cc5b-45a7-b634-29b9d55d2d9b"


def write_jsonl(path, records, tail=b""):
    path.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in records) + tail)


def claude(text, session="s1"):
    return {"type": "user", "sessionId": session, "timestamp": "now",
            "message": {"role": "user", "content": text}}


def codex_meta(session="real", cwd="project"):
    return {"type": "session_meta", "payload": {"id": session, "cwd": cwd}}


def codex_message(text):
    return {"type": "response_item", "timestamp": "now", "payload": {
        "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}}


@pytest.mark.parametrize("record_type", ["session-owner", "custom-title", "mode", "last-prompt"])
def test_claude_identity_reads_past_metadata_without_cwd(tmp_path, record_type):
    path = tmp_path / "sessions" / "session.jsonl"
    path.parent.mkdir()
    cwd = str(tmp_path / "repo")
    write_jsonl(path, [
        {"type": record_type, "sessionId": "S"},
        {"type": "queue-operation", "sessionId": "S"},
        {"type": "attachment", "sessionId": "S", "cwd": cwd},
    ])

    identity = mt.transcript_identity("claude-code", path)

    assert identity["session"] == "S" and identity["cwd"] == cwd
    first_line = path.read_bytes().splitlines(keepends=True)[0]
    assert identity["fingerprint"] == hashlib.sha256(first_line).hexdigest()


def test_claude_identity_keeps_fallbacks_when_cwd_is_beyond_record_limit(tmp_path):
    path = tmp_path / "sessions" / "session.jsonl"
    path.parent.mkdir()
    records = [{"type": "session-owner", "sessionId": "S"}]
    records.extend({"type": "queue-operation", "sessionId": "S"} for _ in range(199))
    records.append({"type": "attachment", "sessionId": "S", "cwd": str(tmp_path / "repo")})
    write_jsonl(path, records)

    identity = mt.transcript_identity("claude-code", path)

    assert identity["session"] == path.stem
    assert identity["cwd"] == "sessions"


def test_claude_identity_stops_at_byte_limit(tmp_path):
    path = tmp_path / "sessions" / "session.jsonl"
    path.parent.mkdir()
    records = [{"type": "session-owner", "sessionId": "S"}]
    records.extend({"type": "queue-operation", "sessionId": "S", "padding": "x" * 1500}
                   for _ in range(45))
    records.append({"type": "attachment", "sessionId": "S", "cwd": str(tmp_path / "repo")})
    write_jsonl(path, records)

    identity = mt.transcript_identity("claude-code", path)

    assert identity["session"] == path.stem
    assert identity["cwd"] == "sessions"


def test_read_since_is_contiguous_and_leaves_partial_line(tmp_path):
    path = tmp_path / "claude.jsonl"
    write_jsonl(path, [claude("one"), claude("two"), claude("three")], b'{"type":"user"')
    offset, seen = 0, []
    while True:
        turns, end, _ = mt.read_since("claude-code", path, offset, 12)
        seen.extend(turn["text"] for turn in turns)
        if end == offset:
            break
        offset = end
    assert seen == ["one", "two", "three"]
    assert offset < path.stat().st_size


def test_five_megabyte_transcript_is_covered_by_bounded_chunks(tmp_path):
    path = tmp_path / "large.jsonl"
    write_jsonl(path, [claude("x" * 2400) for _ in range(2100)])
    assert path.stat().st_size >= 5_000_000
    offset, seen = 0, []
    while offset < path.stat().st_size:
        turns, end, _ = mt.read_since("claude-code", path, offset, 200_000)
        assert len(mt.render_slice(turns).encode()) <= 200_000
        seen.extend(turn["text"] for turn in turns)
        assert end > offset
        offset = end
    assert seen == ["x" * 2400 for _ in range(2100)]


def test_chunk_that_fits_only_without_separator_stops_before_the_record(tmp_path):
    path = tmp_path / "exact.jsonl"
    write_jsonl(path, [claude("aaaa"), claude("bbbb")])
    turns, end, _ = mt.read_since("claude-code", path, 0, 20)
    assert len(mt.render_slice(turns).encode()) <= 20
    assert [turn["text"] for turn in turns] == ["aaaa"]
    turns, end, _ = mt.read_since("claude-code", path, end, 20)
    assert [turn["text"] for turn in turns] == ["bbbb"] and end == path.stat().st_size


def multi_block(texts):
    return {"type": "assistant", "sessionId": "s1", "timestamp": "now", "message": {
        "role": "assistant", "content": [{"type": "text", "text": t} for t in texts]}}


def test_oversized_multi_turn_record_keeps_every_turn_within_cap(tmp_path):
    path = tmp_path / "multi.jsonl"
    write_jsonl(path, [multi_block(["a" * 1000, "b" * 10, "c" * 1000])])
    turns, end, stats = mt.read_since("claude-code", path, 0, 300)
    rendered = mt.render_slice(turns)
    assert end == path.stat().st_size and stats["truncated_records"] == 1
    assert len(rendered.encode()) <= 300
    assert [turn["text"][0] for turn in turns] == ["a", "b", "c"]
    assert turns[1]["text"] == "b" * 10 and rendered.count("truncated") == 2


def test_oversized_record_with_more_turns_than_fit_folds_the_tail_within_cap(tmp_path):
    path = tmp_path / "many.jsonl"
    write_jsonl(path, [multi_block([f"t{i}-" + "x" * 200 for i in range(50)])])
    turns, end, stats = mt.read_since("claude-code", path, 0, 300)
    rendered = mt.render_slice(turns)
    assert end == path.stat().st_size and stats["truncated_records"] == 1
    assert len(rendered.encode()) <= 300 and len(turns) > 1
    assert "truncated" in turns[-1]["text"]


def test_core_memory_modules_do_not_import_plugins():
    root = Path(mt.__file__).parent
    imports = re.compile(r"^\s*(?:from\s+plugins(?:\.|\s)|import\s+plugins(?:\.|,|\s|$))")
    for path in root.glob("memory_*.py"):
        assert not any(imports.search(line) for line in path.read_text().splitlines()), path


def test_codex_identity_and_exec_wrapper_are_independent_of_slice_offset(tmp_path):
    path = tmp_path / "unknown.jsonl"
    call = {"type": "response_item", "payload": {"type": "custom_tool_call", "name": "exec",
            "input": "text(await tools.exec_command({cmd:'git status'}))"}}
    write_jsonl(path, [[], codex_meta(), codex_message("hello"), call])
    identity = mt.transcript_identity("codex", path)
    offset = len(json.dumps([]).encode()) + 1 + len(json.dumps(codex_meta()).encode()) + 1
    turns, _, _ = mt.read_since("codex", path, offset, 1000)
    assert identity["session"] == identity["thread"] == "real"
    assert identity["cwd"] == "project"
    assert mt.render_slice(turns).endswith("TOOL: git status")


def test_oversized_turn_is_truncated_and_secrets_and_tool_results_do_not_render(tmp_path):
    path = tmp_path / "x.jsonl"
    secret = "sk-abcdefghijklmnopqrst"
    write_jsonl(path, [claude("x" * 1_000_000 + secret), {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": "ghp_abcdefghijklmnop"}]}}])
    turns, end, stats = mt.read_since("claude-code", path, 0, 100)
    rendered = mt.render_slice(turns)
    assert end == path.stat().st_size and stats["truncated_records"] == 1
    assert len(rendered.encode()) <= 100 and "truncated" in rendered
    assert secret not in rendered and "ghp_" not in rendered


def test_ledger_round_trip_corruption_and_uncaptured_filters(tmp_path):
    store, root = tmp_path / "store", tmp_path / "sessions"
    root.mkdir()
    path = root / "s.jsonl"
    write_jsonl(path, [codex_meta("s"), codex_message("one")])
    old = time.time() - 20
    os.utime(path, (old, old))
    key = "codex:s"
    ledger = store / ".okfmem" / "capture" / "ledger.json"
    ledger.parent.mkdir(parents=True)
    ledger.write_text(json.dumps({"catchup_floor": "1970-01-01T00:00:00+00:00", "entries": {}}))
    identity = mt.transcript_identity("codex", path)
    mt.ledger_put(store, key, transcript=str(path), fingerprint=identity["fingerprint"], offset=1, updated="now", outcome="ok")
    assert mt.ledger_get(store, key)["offset"] == 1
    assert [item[0] for item in mt.uncaptured(store, "codex", [root], 1)] == [key]
    mt.ledger_put(store, key, transcript=str(path), fingerprint="f", offset=path.stat().st_size, updated="now", outcome="ok")
    path.write_bytes(b'{"type":"session_meta"}\n')
    reset = mt.ledger_get(store, key)
    assert reset["offset"] == 0 and reset["outcome"] == "reset"
    write_jsonl(path, [codex_meta("s"), codex_message("one")])
    identity = mt.transcript_identity("codex", path)
    mt.ledger_put(store, key, transcript=str(path), fingerprint=identity["fingerprint"], offset=path.stat().st_size, updated="now", outcome="ok")
    assert list(mt.uncaptured(store, "codex", [root], 1)) == []
    recent = root / "recent.jsonl"
    write_jsonl(recent, [codex_meta("recent"), codex_message("one")])
    old = root / "before-floor.jsonl"
    write_jsonl(old, [codex_meta("before-floor"), codex_message("one")])
    os.utime(old, (1262304000, 1262304000))
    ledger.write_text(json.dumps({"catchup_floor": "2000-01-01T00:00:00+00:00", "entries": {}}))
    assert {item[0] for item in mt.uncaptured(store, "codex", [root], 3600)} == {"codex:before-floor"}
    ledger.write_text(json.dumps({"catchup_floor": "2020-01-01T00:00:00+00:00", "entries": {}}))
    assert list(mt.uncaptured(store, "codex", [root], 3600)) == []
    ledger.write_text("not json")
    assert mt.ledger_get(store, key) is None
    assert list(ledger.parent.glob("ledger.json.corrupt-*"))
    replacement = json.loads(ledger.read_text())
    assert replacement["entries"] == {} and replacement["catchup_floor"]


def test_copilot_identity_prefers_session_start_and_falls_back_to_workspace_yaml(tmp_path):
    identity = mt.transcript_identity("copilot", COPILOT_FIXTURE_EVENTS)
    assert identity["harness"] == "copilot"
    assert identity["session"] == COPILOT_SESSION_ID
    assert identity["thread"] == COPILOT_SESSION_ID
    assert identity["cwd"] == "/Users/you/sample-repo"
    first_line = COPILOT_FIXTURE_EVENTS.read_bytes().splitlines(keepends=True)[0]
    assert identity["fingerprint"] == hashlib.sha256(first_line).hexdigest()

    # Without session.start, fall back to sibling workspace.yaml (including quoted paths).
    no_start = tmp_path / "sess-yaml"
    no_start.mkdir()
    events = no_start / "events.jsonl"
    events.write_text(
        json.dumps({"id": "e1", "type": "user.message", "data": {"content": "hi"}}) + "\n",
        encoding="utf-8",
    )
    (no_start / "workspace.yaml").write_text(
        'id: sess-yaml\ncwd: "/Users/you/quoted repo"\n',
        encoding="utf-8",
    )
    yaml_id = mt.transcript_identity("copilot", events)
    assert yaml_id["session"] == "sess-yaml"
    assert yaml_id["cwd"] == "/Users/you/quoted repo"

    # Without session.start or workspace.yaml, fall back to "unknown".
    bare = tmp_path / "sess-bare"
    bare.mkdir()
    bare_events = bare / "events.jsonl"
    bare_events.write_text(
        json.dumps({"id": "e1", "type": "user.message", "data": {"content": "hi"}}) + "\n",
        encoding="utf-8",
    )
    bare_id = mt.transcript_identity("copilot", bare_events)
    assert bare_id["session"] == "sess-bare"
    assert bare_id["cwd"] == "unknown"


def test_copilot_extract_file_order_dedup_scrub_and_malformed_recovery():
    turns = list(mt.extract_file("copilot", COPILOT_FIXTURE_EVENTS))
    assert [(t["role"], t["tool_name"]) for t in turns] == [
        ("user", None),
        ("assistant", None),
        ("tool", "bash"),
        ("assistant", None),
        ("assistant", None),
    ]
    assert [t["idx"] for t in turns] == [0, 1, 2, 3, 4]
    assert all(t["harness"] == "copilot" and t["session_id"] == COPILOT_SESSION_ID for t in turns)
    assert "sk-abcdefghijklmnopqrst" not in turns[0]["text"]
    assert mt._REDACT in turns[0]["text"]
    assert turns[1]["text"] == "I will run the test suite now."
    assert turns[2]["text"] == "pytest -q"
    assert turns[3]["text"] == "All tests passed (part 1)."
    assert turns[4]["text"] == "Summary saved (part 2)."

    rendered = mt.render_slice(turns)
    for excluded in (
        "DELTA_ONLY_FRAGMENT",
        "EPHEMERAL_NOISE",
        "SHELL_OUTPUT_SECRET_BODY",
        "COMPLETE_TOOL_OUTPUT_BODY",
        "sk-abcdefghijklmnopqrst",
    ):
        assert excluded not in rendered


def test_copilot_read_since_honours_offset_cap_bytes_and_upto(tmp_path):
    raw_lines = COPILOT_FIXTURE_EVENTS.read_bytes().splitlines(keepends=True)
    # Stop before the tool.execution_start line (index 6): only user + assistant turns appear.
    upto_before_tool = sum(len(line) for line in raw_lines[:6])
    bounded, end, _ = mt.read_since("copilot", COPILOT_FIXTURE_EVENTS, 0, 10_000, upto=upto_before_tool)
    assert end == upto_before_tool
    assert all(t["role"] != "tool" for t in bounded)
    assert bounded[0]["role"] == "user"
    assert any(t["text"] == "I will run the test suite now." for t in bounded)

    # Read from offset across malformed line and tight cap_bytes, leaving partial trailing line unread.
    sdir = tmp_path / "sess-slice"
    sdir.mkdir()
    path = sdir / "events.jsonl"
    lines = [
        json.dumps({"id": "e1", "type": "session.start", "data": {"context": {"cwd": "/Users/you/r"}}}),
        json.dumps({"id": "e2", "type": "user.message", "data": {"content": "first message"}}),
        "{broken json",
        json.dumps({"id": "e3", "type": "assistant.message", "data": {"messageId": "m1", "content": "second message"}}),
        json.dumps({"id": "e4", "type": "tool.execution_start", "data": {"toolName": "bash", "arguments": {"command": "echo hi"}}}),
    ]
    path.write_bytes(("\n".join(lines) + "\n").encode("utf-8") + b'{"id":"partial"')
    offset, seen = 0, []
    while True:
        turns, next_end, _ = mt.read_since("copilot", path, offset, 26)
        assert len(mt.render_slice(turns).encode("utf-8")) <= 26
        seen.extend((t["role"], t["text"]) for t in turns)
        if next_end == offset:
            break
        offset = next_end
    assert seen == [
        ("user", "first message"),
        ("assistant", "second message"),
        ("tool", "echo hi"),
    ]
    assert offset < path.stat().st_size


def test_copilot_capture_now_and_record_with_fixture(tmp_path, monkeypatch):
    store = tmp_path / "store"
    store.mkdir()
    okfmem = Path(mc.__file__).parent / "okfmem"
    env = {**os.environ, "COPILOT_HOME": str(COPILOT_FIXTURE_HOME)}
    env.pop("OKFMEM_INTERNAL", None)

    now = subprocess.run(
        [
            sys.executable, str(okfmem), "capture", "--now",
            "--harness", "copilot", "--session", COPILOT_SESSION_ID,
            "--store", str(store),
        ],
        capture_output=True, text=True, env=env, timeout=30,
    )
    assert now.returncode == 3, (now.stdout, now.stderr)
    payload = json.loads(now.stdout)
    assert payload["status"] == "no-runner"
    assert payload["harness"] == "copilot"
    assert payload["identity"] is not None
    assert payload["identity"]["session"] == COPILOT_SESSION_ID
    assert payload["identity"]["ledger_key"] == f"copilot:{COPILOT_SESSION_ID}"
    assert payload["upto"] == mc.complete_end(str(COPILOT_FIXTURE_EVENTS))
    assert not (store / ".okfmem" / "capture" / "jobs").exists()

    rec = subprocess.run(
        [
            sys.executable, str(okfmem), "capture", "--record",
            "--harness", "copilot", "--session", COPILOT_SESSION_ID,
            "--upto", str(payload["upto"]), "--outcome", "saved",
            "--store", str(store),
        ],
        capture_output=True, text=True, env=env, timeout=30,
    )
    assert rec.returncode == 0, (rec.stdout, rec.stderr)
    recorded = json.loads(rec.stdout)
    assert recorded["ledger_key"] == f"copilot:{COPILOT_SESSION_ID}"
    entry = mt.ledger_get(str(store), f"copilot:{COPILOT_SESSION_ID}")
    assert entry is not None and entry["offset"] == payload["upto"]


def test_copilot_unknown_ambiguous_and_invalid_session_ids(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(COPILOT_FIXTURE_HOME))

    with pytest.raises(mc.EnqueueError, match="0 copilot transcripts match session missing-id"):
        mc.find_transcript("copilot", "missing-id")

    with pytest.raises(mc.EnqueueError, match="invalid session id"):
        mc.find_transcript("copilot", "..")

    # Ambiguous match across two session-state roots gives the existing EnqueueError.
    r1 = tmp_path / "root1" / "dup-sess"
    r2 = tmp_path / "root2" / "dup-sess"
    r1.mkdir(parents=True)
    r2.mkdir(parents=True)
    (r1 / "events.jsonl").write_text('{"id":"1","type":"user.message","data":{"content":"a"}}\n', encoding="utf-8")
    (r2 / "events.jsonl").write_text('{"id":"2","type":"user.message","data":{"content":"b"}}\n', encoding="utf-8")
    monkeypatch.setattr(mc, "_session_files", lambda h: ([str(r1.parent), str(r2.parent)], "copilot"))
    with pytest.raises(mc.EnqueueError, match="2 copilot transcripts match session dup-sess"):
        mc.find_transcript("copilot", "dup-sess")

    # CLI paths report clean EnqueueError messages without tracebacks.
    monkeypatch.undo()
    monkeypatch.setenv("COPILOT_HOME", str(COPILOT_FIXTURE_HOME))
    assert mc.main(["--record", "--harness", "copilot", "--session", "missing-id", "--upto", "10", "--store", str(store)]) == 4
    err = capsys.readouterr().err
    assert "0 copilot transcripts match session missing-id" in err
    assert "Traceback" not in err

    assert mc.main(["--now", "--harness", "copilot", "--session", "missing-id", "--store", str(store)]) == 3
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "no-runner" and out["identity"] is None and out["upto"] is None


def test_cursor_identity_decodes_projects_slug_with_spaces_and_falls_back_to_unknown(tmp_path):
    repo = tmp_path / "demo repo"
    repo.mkdir()
    slug = mi.encode_root(str(repo)).lstrip("-")
    transcript = (
        tmp_path / "cursor-data" / "projects" / slug / "agent-transcripts"
        / CURSOR_SESSION_ID / f"{CURSOR_SESSION_ID}.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    transcript.write_bytes(CURSOR_INTERACTIVE_FIXTURE.read_bytes())

    identity = mt.transcript_identity("cursor", transcript)
    assert identity["harness"] == "cursor"
    assert identity["session"] == CURSOR_SESSION_ID
    assert identity["thread"] == CURSOR_SESSION_ID
    assert identity["cwd"] == os.path.normpath(str(repo))
    first_line = transcript.read_bytes().splitlines(keepends=True)[0]
    assert identity["fingerprint"] == hashlib.sha256(first_line).hexdigest()

    # Fixture directly under projects/<slug>/<id>.jsonl also decodes the repo path.
    direct = tmp_path / "direct-data" / "projects" / slug / f"{CURSOR_SESSION_ID}.jsonl"
    direct.parent.mkdir(parents=True)
    direct.write_bytes(CURSOR_HEADLESS_FIXTURE.read_bytes())
    direct_id = mt.transcript_identity("cursor", direct)
    assert direct_id["session"] == CURSOR_SESSION_ID
    assert direct_id["cwd"] == os.path.normpath(str(repo))

    # Non-existent decoded path and standalone fixture fall back to "unknown".
    missing_slug = (
        tmp_path / "cursor-data" / "projects" / "nonexistent-cursor-slug-xyz"
        / "agent-transcripts" / CURSOR_SESSION_ID / f"{CURSOR_SESSION_ID}.jsonl"
    )
    missing_slug.parent.mkdir(parents=True)
    missing_slug.write_bytes(CURSOR_HEADLESS_FIXTURE.read_bytes())
    assert mt.transcript_identity("cursor", missing_slug)["cwd"] == "unknown"

    standalone = mt.transcript_identity("cursor", CURSOR_INTERACTIVE_FIXTURE)
    assert standalone["session"] == "transcript-interactive"
    assert standalone["cwd"] == "unknown"


def test_cursor_extract_file_interactive_and_headless_fixtures():
    turns = list(mt.extract_file("cursor", CURSOR_INTERACTIVE_FIXTURE))
    assert [(t["role"], t["tool_name"]) for t in turns] == [
        ("user", None),
        ("assistant", None),
        ("tool", "Shell"),
        ("tool", "Read"),
        ("assistant", None),
        ("user", None),
        ("tool", "StrReplace"),
        ("assistant", None),
    ]
    assert [t["idx"] for t in turns] == list(range(8))
    assert all(t["harness"] == "cursor" and t["session_id"] == "transcript-interactive" for t in turns)
    assert turns[0]["text"] == "Run the shell command ls in this folder, then read notes.txt and tell me its first line."
    assert turns[0]["ts"] == "Monday, Dec 7, 2026, 9:35 PM (UTC-8)"
    assert turns[1]["text"] == "Running `ls`, then reading `notes.txt`."
    assert turns[2]["text"] == "ls"
    assert turns[3]["text"] == "/Users/you/demo repo/notes.txt"
    assert turns[4]["text"] == "Folder has `app.py` and `notes.txt`.\n\nFirst line of `notes.txt`: **alpha**"
    assert turns[5]["text"] == "Now edit notes.txt: change the line beta to gamma. Nothing else."
    assert turns[5]["ts"] == "Monday, Dec 7, 2026, 9:36 PM (UTC-8)"
    assert turns[6]["text"] == "/Users/you/demo repo/notes.txt"
    assert turns[7]["text"] == "Done. `beta` → `gamma`."
    assert len(turns) == len({(t["role"], t["tool_name"], t["text"]) for t in turns})
    rendered = mt.render_slice(turns)
    assert "<user_query>" not in rendered and "<timestamp>" not in rendered and "turn_ended" not in rendered

    headless = list(mt.extract_file("cursor", CURSOR_HEADLESS_FIXTURE))
    assert [(t["role"], t["tool_name"], t["text"]) for t in headless] == [
        ("user", None, "say hi"),
        ("assistant", None, "Hi."),
    ]
    assert [t["idx"] for t in headless] == [0, 1]


def test_cursor_scrubs_secrets_skips_malformed_and_tool_results(tmp_path):
    path = tmp_path / f"{CURSOR_SESSION_ID}.jsonl"
    secret = "sk-abcdefghijklmnopqrst"
    lines = [
        json.dumps({"role": "user", "message": {"content": [{"type": "text", "text": f"<timestamp>Monday</timestamp>\n<user_query>\nUse key {secret} here\n</user_query>"}]}}),
        "{broken json line",
        json.dumps({"role": "user", "message": {"content": [{"type": "tool_result", "content": "TOOL_RESULT_SECRET_BODY"}]}}),
        json.dumps({"role": "tool", "message": {"content": [{"type": "text", "text": "TOP_LEVEL_TOOL_RESULT"}]}}),
        json.dumps({"role": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Shell", "input": {"command": f"curl -H 'Authorization: Bearer {secret}'"}},
            {"type": "text", "text": "after malformed"},
        ]}}),
        json.dumps({"type": "turn_ended", "status": "success"}),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    turns = list(mt.extract_file("cursor", path))
    assert [(t["role"], t["tool_name"]) for t in turns] == [
        ("user", None),
        ("tool", "Shell"),
        ("assistant", None),
    ]
    assert [t["idx"] for t in turns] == [0, 1, 2]
    assert mt._REDACT in turns[0]["text"]
    assert turns[2]["text"] == "after malformed"
    rendered = mt.render_slice(turns)
    assert secret not in rendered
    assert "TOOL_RESULT_SECRET_BODY" not in rendered
    assert "TOP_LEVEL_TOOL_RESULT" not in rendered


def test_cursor_read_since_honours_offset_cap_bytes_and_upto(tmp_path):
    raw_lines = CURSOR_INTERACTIVE_FIXTURE.read_bytes().splitlines(keepends=True)
    upto_first_three = sum(len(line) for line in raw_lines[:3])
    bounded, end, _ = mt.read_since("cursor", CURSOR_INTERACTIVE_FIXTURE, 0, 10_000, upto=upto_first_three)
    assert end == upto_first_three
    assert [(t["role"], t["tool_name"]) for t in bounded] == [
        ("user", None),
        ("assistant", None),
        ("tool", "Shell"),
        ("tool", "Read"),
        ("assistant", None),
    ]
    rest, rest_end, _ = mt.read_since("cursor", CURSOR_INTERACTIVE_FIXTURE, end, 10_000)
    assert rest_end == sum(len(line) for line in raw_lines)
    assert [(t["role"], t["tool_name"]) for t in rest] == [
        ("user", None),
        ("tool", "StrReplace"),
        ("assistant", None),
    ]

    path = tmp_path / "slice.jsonl"
    lines = [
        json.dumps({"role": "user", "message": {"content": [{"type": "text", "text": "<user_query>\nfirst msg\n</user_query>"}]}}),
        "{broken json",
        json.dumps({"role": "assistant", "message": {"content": [{"type": "text", "text": "second msg"}]}}),
        json.dumps({"role": "assistant", "message": {"content": [{"type": "tool_use", "name": "Shell", "input": {"command": "echo hi"}}]}}),
    ]
    path.write_bytes(("\n".join(lines) + "\n").encode("utf-8") + b'{"role":"user"')
    offset, seen = 0, []
    while True:
        turns, next_end, _ = mt.read_since("cursor", path, offset, 26)
        assert len(mt.render_slice(turns).encode("utf-8")) <= 26
        seen.extend((t["role"], t["text"]) for t in turns)
        if next_end == offset:
            break
        offset = next_end
    assert seen == [
        ("user", "first msg"),
        ("assistant", "second msg"),
        ("tool", "echo hi"),
    ]
    assert offset < path.stat().st_size


def test_cursor_capture_now_and_record_with_fixture_tree(tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    repo = tmp_path / "demo repo"
    repo.mkdir()
    cursor_data = tmp_path / "cursor-data"
    slug = mi.encode_root(str(repo)).lstrip("-")
    transcript = (
        cursor_data / "projects" / slug / "agent-transcripts"
        / CURSOR_SESSION_ID / f"{CURSOR_SESSION_ID}.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    transcript.write_bytes(CURSOR_INTERACTIVE_FIXTURE.read_bytes())

    okfmem = Path(mc.__file__).parent / "okfmem"
    env = {**os.environ, "CURSOR_DATA_DIR": str(cursor_data)}
    env.pop("OKFMEM_INTERNAL", None)

    now = subprocess.run(
        [
            sys.executable, str(okfmem), "capture", "--now",
            "--harness", "cursor", "--session", CURSOR_SESSION_ID,
            "--store", str(store),
        ],
        capture_output=True, text=True, env=env, timeout=30,
    )
    assert now.returncode == 3, (now.stdout, now.stderr)
    payload = json.loads(now.stdout)
    assert payload["status"] == "no-runner"
    assert payload["harness"] == "cursor"
    assert payload["identity"] is not None
    assert payload["identity"]["session"] == CURSOR_SESSION_ID
    assert payload["identity"]["cwd"] == os.path.normpath(str(repo))
    assert payload["identity"]["ledger_key"] == f"cursor:{CURSOR_SESSION_ID}"
    assert payload["upto"] == mc.complete_end(str(transcript))
    assert not (store / ".okfmem" / "capture" / "jobs").exists()

    rec = subprocess.run(
        [
            sys.executable, str(okfmem), "capture", "--record",
            "--harness", "cursor", "--session", CURSOR_SESSION_ID,
            "--upto", str(payload["upto"]), "--outcome", "saved",
            "--store", str(store),
        ],
        capture_output=True, text=True, env=env, timeout=30,
    )
    assert rec.returncode == 0, (rec.stdout, rec.stderr)
    recorded = json.loads(rec.stdout)
    assert recorded["ledger_key"] == f"cursor:{CURSOR_SESSION_ID}"
    entry = mt.ledger_get(str(store), f"cursor:{CURSOR_SESSION_ID}")
    assert entry is not None and entry["offset"] == payload["upto"]


def test_cursor_find_transcript_missing_ambiguous_invalid_and_no_walk(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store"
    store.mkdir()
    cursor_data = tmp_path / "cursor-data"
    transcript = (
        cursor_data / "projects" / "slug-a" / "agent-transcripts"
        / CURSOR_SESSION_ID / f"{CURSOR_SESSION_ID}.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    transcript.write_bytes(CURSOR_HEADLESS_FIXTURE.read_bytes())
    monkeypatch.setenv("CURSOR_DATA_DIR", str(cursor_data))

    def forbid_walk(*_a, **_kw):
        raise AssertionError("cursor find_transcript must not call os.walk")

    monkeypatch.setattr(mc.os, "walk", forbid_walk)
    assert mc.find_transcript("cursor", CURSOR_SESSION_ID) == os.path.realpath(str(transcript))

    with pytest.raises(mc.EnqueueError, match="0 cursor transcripts match session missing-id"):
        mc.find_transcript("cursor", "missing-id")

    with pytest.raises(mc.EnqueueError, match="invalid session id"):
        mc.find_transcript("cursor", "..")

    dup = (
        cursor_data / "projects" / "slug-b" / "agent-transcripts"
        / CURSOR_SESSION_ID / f"{CURSOR_SESSION_ID}.jsonl"
    )
    dup.parent.mkdir(parents=True)
    dup.write_bytes(CURSOR_HEADLESS_FIXTURE.read_bytes())
    with pytest.raises(mc.EnqueueError, match=f"2 cursor transcripts match session {CURSOR_SESSION_ID}"):
        mc.find_transcript("cursor", CURSOR_SESSION_ID)

    assert mc.main(["--record", "--harness", "cursor", "--session", "missing-id", "--upto", "10", "--store", str(store)]) == 4
    err = capsys.readouterr().err
    assert "0 cursor transcripts match session missing-id" in err
    assert "Traceback" not in err

    assert mc.main(["--now", "--harness", "cursor", "--session", "missing-id", "--store", str(store)]) == 3
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "no-runner" and out["identity"] is None and out["upto"] is None

    # Empty CURSOR_DATA_DIR falls back to ~/.cursor/projects rather than cwd.
    monkeypatch.setenv("CURSOR_DATA_DIR", "")
    roots, kind = mc._session_files("cursor")
    assert kind == "cursor"
    assert roots == [os.path.abspath(os.path.join(os.path.expanduser("~"), ".cursor", "projects"))]
