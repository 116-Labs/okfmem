import io
import json
import os
import re
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import memory_capture as mc
import memory_init as mi
import memory_transcript as mt

pytestmark = pytest.mark.os_real

ROOT = Path(mc.__file__).parent
OKFMEM = str(ROOT / "okfmem")

STUB = r'''
import json, os, sys, time
data = sys.stdin.read()
log = os.environ["STUB_LOG"]
with open(log, "a", encoding="utf-8") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "internal": os.environ.get("OKFMEM_INTERNAL"),
                        "stdin": data, "cwd": os.getcwd(), "cwd_files": os.listdir(".")}) + "\n")
with open(log, encoding="utf-8") as f:
    n = sum(1 for _ in f) - 1
path = os.environ.get("STUB_RESPONSES", "")
responses = json.load(open(path, encoding="utf-8")) if path and os.path.exists(path) else []
resp = (responses[n] if n < len(responses) else responses[-1]) if responses else {}
hold = resp.get("hold_until")
if hold:
    end = time.monotonic() + 120
    while not os.path.exists(hold) and time.monotonic() < end:
        time.sleep(0.05)
time.sleep(resp.get("sleep", 0))
print(json.dumps({"type": "result", "subtype": resp.get("subtype", "success"), "is_error": False,
                  "total_cost_usd": resp.get("cost", 0.0), "structured_output": resp.get("reply")}))
sys.exit(resp.get("exit", 0))
'''

GIT_STUB = r'''
import os, sys
with open(os.environ["GIT_STUB_LOG"], "a", encoding="utf-8") as f:
    f.write(" ".join(sys.argv[1:]) + "\n")
sys.exit(1)
'''


def _install_stub(bindir, name, source):
    script = bindir / f"{name}_stub.py"
    script.write_text(source, encoding="utf-8")
    if os.name == "nt":
        (bindir / f"{name}.cmd").write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        exe = bindir / name
        exe.write_text(f"#!{sys.executable}\n" + source, encoding="utf-8")
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@pytest.fixture
def cap(tmp_path, monkeypatch):
    store = tmp_path / "store"
    (store / "pages").mkdir(parents=True)
    for args in (["init", "-q"], ["config", "user.email", "t@e.st"], ["config", "user.name", "t"],
                 ["config", "commit.gpgsign", "false"]):
        subprocess.run(["git", "-C", str(store), *args], check=True)
    (store / ".gitignore").write_text(".okfmem/\nviews/\n.okfmem-sync.lock\n")
    repo = tmp_path / "proj"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    sessions = Path(os.environ["HOME"]) / ".claude" / "projects" / "-proj"
    sessions.mkdir(parents=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _install_stub(bindir, "claude", STUB)
    log, responses = tmp_path / "stub.log", tmp_path / "responses.json"
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("STUB_LOG", str(log))
    monkeypatch.setenv("STUB_RESPONSES", str(responses))
    monkeypatch.setenv("OKFMEM_STORE", str(store))
    monkeypatch.delenv("OKFMEM_INTERNAL", raising=False)
    spawned = []
    monkeypatch.setattr(mc, "spawn_worker", lambda s: spawned.append(s))
    monkeypatch.setattr(mc, "apply_result", lambda s, j: None)  # the engine tests stop at the result

    def transcript(records, sid="s1", name=None):
        path = sessions / f"{name or sid}.jsonl"
        path.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in records))
        return path

    def calls():
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    def respond(items):
        responses.write_text(json.dumps(items), encoding="utf-8")

    def config(**values):
        path = store / ".okfmem" / "capture" / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(values), encoding="utf-8")

    def job(transcript_path, focus=None):
        identity, upto = mc.resolve_identity(str(store), "claude-code", transcript=str(transcript_path))
        return mc.enqueue(str(store), identity, upto, "test", focus)

    def jobs():
        return [j for _, j in mc.iter_jobs(str(store))]

    def ledger_offset(key="claude-code:s1"):
        path = store / ".okfmem" / "capture" / "ledger.json"
        entry = json.loads(path.read_text())["entries"].get(key) if path.exists() else None
        return entry["offset"] if entry else None

    return SimpleNamespace(store=store, repo=repo, sessions=sessions, bindir=bindir, log=log,
                           transcript=transcript, calls=calls, respond=respond, config=config,
                           job=job, jobs=jobs, ledger_offset=ledger_offset, spawned=spawned,
                           tmp=tmp_path)


def user(text, cwd, sid="s1"):
    return {"type": "user", "sessionId": sid, "cwd": str(cwd), "timestamp": "t",
            "message": {"role": "user", "content": text}}


def assistant(text, cwd, sid="s1"):
    return {"type": "assistant", "sessionId": sid, "cwd": str(cwd), "timestamp": "t",
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def tool_use(cwd, sid="s1"):
    return {"type": "assistant", "sessionId": sid, "cwd": str(cwd), "timestamp": "t",
            "message": {"role": "assistant", "content": [
                {"type": "tool_use", "name": "Read", "input": {"file_path": "x.py"}}]}}


def page(slug="runner-image-pin", action="create", body="# Pin the runner image\n\nDrift broke CI.\n",
         labels=("repo:proj",)):
    return {"slug": slug, "action": action, "name": "Pin the runner image",
            "description": "Unpinned runner images drift", "type": "project",
            "labels": list(labels), "body": body}


def reply(*pages, state=None):
    return {"pages": list(pages) or [page()], "state": state, "summary": "captured"}


TRIAGE_SAVE = {"reply": {"decision": "save", "reason": "a decision"}, "cost": 0.0123}
TRIAGE_SKIP = {"reply": {"decision": "skip", "reason": "routine"}, "cost": 0.01}


def _flag(argv, name):
    return argv[argv.index(name) + 1]


def test_now_returns_at_once_and_the_detached_worker_calls_the_stub_internally(cap, monkeypatch):
    cap.transcript([user("We decided to pin the runner image because drift broke CI", cap.repo)])
    release = cap.tmp / "release"
    cap.respond([{**TRIAGE_SAVE, "hold_until": str(release)}, {"reply": reply(), "cost": 0.1}])
    started = time.monotonic()
    r = subprocess.run([sys.executable, OKFMEM, "capture", "--now", "--harness", "claude-code",
                        "--session", "s1", "--store", str(cap.store)],
                       capture_output=True, text=True, timeout=60)
    elapsed = time.monotonic() - started
    assert r.returncode == 0, r.stderr
    assert elapsed < 30, elapsed
    assert json.loads(r.stdout)["status"] == "queued"
    assert not any(j["status"] == "saved" for j in cap.jobs())
    release.write_text("go", encoding="utf-8")
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        if any(j["status"] not in mc.PENDING + ("captured",) for j in cap.jobs()):
            break
        time.sleep(0.2)
    calls = cap.calls()
    assert calls and all(c["internal"] == "1" for c in calls)
    assert [j["status"] for j in cap.jobs()] == ["saved"]


def test_find_transcript_counts_a_symlinked_project_dir_once(cap):
    path = cap.transcript([user("hello", cap.repo)])
    try:
        os.symlink(cap.sessions, cap.sessions.parent / "-alias", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    assert mc.find_transcript("claude-code", "s1") == os.path.realpath(path)


def test_now_queues_when_a_project_dir_has_a_symlink_alias(cap):
    cap.transcript([user("We decided to pin the runner image", cap.repo)])
    try:
        os.symlink(cap.sessions, cap.sessions.parent / "-alias", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    rc = mc.main(["--now", "--harness", "claude-code", "--session", "s1",
                  "--store", str(cap.store)])
    assert rc == 0


def test_find_transcript_still_rejects_two_distinct_files_for_one_session(cap):
    cap.transcript([user("one", cap.repo)])
    other = cap.sessions.parent / "-other"
    other.mkdir()
    (other / "s1.jsonl").write_bytes(json.dumps(user("two", cap.repo)).encode() + b"\n")
    with pytest.raises(mc.EnqueueError, match="2 claude-code transcripts match"):
        mc.find_transcript("claude-code", "s1")


def test_find_transcript_dedupes_a_symlinked_codex_dir(cap, monkeypatch):
    real = cap.tmp / "codex-real"
    real.mkdir()
    rollout = real / "rollout-s1.jsonl"
    rollout.write_text("{}\n")
    alias = cap.tmp / "codex-alias"
    try:
        os.symlink(real, alias, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    monkeypatch.setattr(mc, "_session_files", lambda h: ([str(real), str(alias)], "codex"))
    monkeypatch.setattr(mc, "_session_of", lambda h, p: "s1")
    assert mc.find_transcript("codex", "s1") == os.path.realpath(rollout)


def test_internal_flag_makes_trigger_consolidate_pull_and_codex_exit_without_model_or_git(cap, monkeypatch):
    _install_stub(cap.bindir, "git", GIT_STUB)
    git_log = cap.tmp / "git.log"
    env = {**os.environ, "OKFMEM_INTERNAL": "1", "GIT_STUB_LOG": str(git_log)}
    payload = json.dumps({"session_id": "s1", "transcript_path": "x", "cwd": str(cap.repo)})
    runs = [
        [sys.executable, OKFMEM, "capture", "--stdin-hook", "--store", str(cap.store)],
        [sys.executable, str(ROOT / "memory_consolidate.py"), "--stdin-hook", "--store", str(cap.store)],
        [sys.executable, OKFMEM, "pull", "--store", str(cap.store)],
        [sys.executable, str(ROOT / "memory_codex.py"), "--event", "Stop", "--store", str(cap.store)],
    ]
    for argv in runs:
        r = subprocess.run(argv, input=payload, capture_output=True, text=True, env=env, timeout=60)
        assert r.returncode == 0, (argv, r.stdout, r.stderr)
    assert cap.calls() == []
    assert not git_log.exists() or git_log.read_text() == ""
    assert cap.jobs() == []


def test_stdin_hook_with_empty_stdin_exits_zero_and_logs(cap, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert mc.main(["--stdin-hook", "--store", str(cap.store)]) == 0
    log = (cap.store / ".okfmem" / "capture" / "capture.log").read_text()
    assert "empty payload" in log
    assert cap.jobs() == []


def test_stdin_hook_payload_queues_a_job_and_starts_the_worker(cap, monkeypatch):
    path = cap.transcript([user("prefer tabs", cap.repo)])
    payload = {"session_id": "s1", "transcript_path": str(path), "cwd": str(cap.repo),
               "hook_event_name": "SessionEnd"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert mc.main(["--stdin-hook", "--store", str(cap.store)]) == 0
    [job] = cap.jobs()
    assert job["trigger"] == "SessionEnd" and job["project"] == "proj"
    assert job["upto"] == path.stat().st_size and cap.spawned == [str(cap.store)]


def test_now_for_codex_exits_3_with_identity_and_writes_no_job(cap, capsys):
    rollout = cap.tmp / "rollout.jsonl"
    rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": "c1", "cwd": str(cap.repo)}}) + "\n")
    assert mc.main(["--now", "--harness", "codex", "--transcript", str(rollout)]) == 3
    out = json.loads(capsys.readouterr().out)
    assert out["identity"]["session"] == "c1" and out["upto"] == rollout.stat().st_size
    assert mc.main(["--now", "--harness", "codex", "--session", "missing"]) == 3
    assert json.loads(capsys.readouterr().out)["identity"] is None
    assert not (cap.store / ".okfmem" / "capture" / "jobs").exists()
    assert cap.spawned == []


def test_now_with_unwritable_jobs_dir_exits_4(cap, capsys):
    cap.transcript([user("hello", cap.repo)])
    jobs = cap.store / ".okfmem" / "capture" / "jobs"
    jobs.parent.mkdir(parents=True)
    jobs.write_text("not a directory")
    assert mc.main(["--now", "--harness", "claude-code", "--session", "s1"]) == 4
    assert "not queued" in capsys.readouterr().err
    assert cap.spawned == []


def test_two_now_calls_with_different_focus_files_create_two_jobs(cap, capsys):
    records = [user("first point", cap.repo)]
    path = cap.transcript(records)
    focus_a, focus_b = cap.tmp / "a.txt", cap.tmp / "b.txt"
    focus_a.write_text("remember A")
    focus_b.write_text("remember B")
    assert mc.main(["--now", "--harness", "claude-code", "--session", "s1", "--focus", str(focus_a)]) == 0
    first_upto = path.stat().st_size
    cap.transcript(records + [user("second point", cap.repo)])
    assert mc.main(["--now", "--harness", "claude-code", "--session", "s1", "--focus", str(focus_b)]) == 0
    jobs = cap.jobs()
    assert [(j["focus"], j["upto"]) for j in jobs] == [("remember A", first_upto),
                                                        ("remember B", path.stat().st_size)]
    assert len({j["request_id"] for j in jobs}) == 2


def _session_end_job(cap, path):
    identity, upto = mc.resolve_identity(str(cap.store), "claude-code", transcript=str(path))
    return mc.enqueue(str(cap.store), identity, upto, "SessionEnd", None)


def _apply_by_advancing_the_ledger(cap, monkeypatch):
    def apply(store, job):
        mc._advance_ledger(store, job, job["cursor"], "saved")
        job.update(status="saved")
        mc._write_json(os.path.join(mc.jobs_dir(store), f"{job['request_id']}.json"), job)

    monkeypatch.setattr(mc, "apply_result", apply)


def test_session_end_job_queued_behind_a_focus_job_captures_only_the_bytes_after_it(cap, monkeypatch):
    _apply_by_advancing_the_ledger(cap, monkeypatch)
    records = [user("from now on we always pin the runner image", cap.repo)]
    path = cap.transcript(records)
    focus_upto = path.stat().st_size
    cap.job(path, focus="pin the runner image")
    cap.transcript(records + [assistant("noted", cap.repo), user("and keep it pinned", cap.repo)])
    automatic, apath = _session_end_job(cap, path)
    # The SessionEnd hook fires after the focus save, so drain()'s newest-first
    # order visits it first: only the #263 deferral makes the focus job run first.
    automatic["updated"] = "9999-01-01T00:00:00+00:00"
    mc._write_json(apath, automatic)
    cap.respond([{"reply": reply(), "cost": 0.2}, TRIAGE_SAVE, {"reply": reply(), "cost": 0.1}])
    mc.run_worker(str(cap.store))
    calls = cap.calls()
    assert [_flag(c["argv"], "--model") for c in calls] == ["sonnet", "haiku", "sonnet"]
    focus, automatic = sorted(cap.jobs(), key=lambda j: j["focus"] is None)
    assert [focus["status"], automatic["status"]] == ["saved", "saved"]
    assert _result(cap, automatic)["start"] == focus_upto
    assert _result(cap, automatic)["end"] == path.stat().st_size
    slice_text = calls[2]["stdin"].split("## Transcript slice", 1)[1]
    assert "keep it pinned" in slice_text and "always pin the runner image" not in slice_text
    assert cap.ledger_offset() == path.stat().st_size


def test_session_end_job_waits_for_a_failed_focus_job_and_spends_no_model_call(cap):
    records = [user("from now on we always pin the runner image", cap.repo)]
    path = cap.transcript(records)
    _fail(cap, cap.job(path, focus="pin the runner image")[1])
    cap.transcript(records + [user("and keep it pinned", cap.repo)])
    _session_end_job(cap, path)
    mc.run_worker(str(cap.store))
    assert cap.calls() == []
    assert sorted(j["status"] for j in cap.jobs()) == ["failed", "queued"]


def test_focus_slice_goes_straight_to_capture(cap):
    path = cap.transcript([user("from now on we always pin the runner image", cap.repo)])
    cap.job(path, focus="pin the runner image")
    cap.respond([{"reply": reply(), "cost": 0.2}])
    assert mc.run_worker(str(cap.store)) == 0
    [call] = cap.calls()
    assert _flag(call["argv"], "--model") == "sonnet"
    [job] = cap.jobs()
    assert job["status"] == "captured" and job["cost_usd"] == 0.2
    result = json.loads((cap.store / ".okfmem" / "capture" / "jobs" / f"{job['request_id']}.result.json").read_text())
    assert result["reply"]["pages"][0]["slug"] == "runner-image-pin"
    assert result["end"] == path.stat().st_size
    assert cap.ledger_offset() is None  # the apply step advances it for captured chunks


def test_same_slice_without_focus_reaches_triage_first(cap):
    path = cap.transcript([user("from now on we always pin the runner image", cap.repo)])
    cap.job(path)
    cap.respond([TRIAGE_SAVE, {"reply": reply(), "cost": 0.1}])
    mc.run_worker(str(cap.store))
    assert [_flag(c["argv"], "--model") for c in cap.calls()] == ["haiku", "sonnet"]


def test_triage_skip_marks_the_job_skipped_and_advances_the_ledger(cap):
    path = cap.transcript([user("what does this function do?", cap.repo)])
    cap.job(path)
    cap.respond([TRIAGE_SKIP])
    mc.run_worker(str(cap.store))
    [job] = cap.jobs()
    assert job["status"] == "skipped" and "routine" in job["outcome"]
    assert cap.ledger_offset() == path.stat().st_size
    assert len(cap.calls()) == 1


def test_slice_without_a_user_turn_makes_no_model_call(cap):
    path = cap.transcript([assistant("done", cap.repo), tool_use(cap.repo)])
    cap.job(path)
    mc.run_worker(str(cap.store))
    assert cap.calls() == []
    [job] = cap.jobs()
    assert job["status"] == "skipped" and job["outcome"] == "skipped (floor)"
    assert cap.ledger_offset() == path.stat().st_size


def test_slice_over_cap_is_read_in_chunks_and_ledger_stops_before_unhandled_chunk(cap):
    texts = [f"chunk{i} " + "word " * 40 for i in range(3)]
    path = cap.transcript([user(t, cap.repo) for t in texts])
    first_end = len(json.dumps(user(texts[0], cap.repo)).encode()) + 1
    cap.config(cap_bytes=300)
    cap.job(path)
    cap.respond([TRIAGE_SKIP, TRIAGE_SAVE, {"reply": reply(), "cost": 0.1}])
    mc.run_worker(str(cap.store))
    calls = cap.calls()
    assert [_flag(c["argv"], "--model") for c in calls] == ["haiku", "haiku", "sonnet"]
    slices = [c["stdin"].split("## Transcript slice", 1)[1] for c in calls]
    assert "chunk0" in slices[0] and "chunk1" not in slices[0]
    assert "chunk1" in slices[1] and "chunk0" not in slices[1] and "chunk2" not in slices[1]
    assert cap.ledger_offset() == first_end
    [job] = cap.jobs()
    assert job["status"] == "captured" and first_end < job["cursor"] < path.stat().st_size


def test_chunks_beyond_the_per_run_limit_stay_queued_as_a_continuation(cap):
    texts = [f"chunk{i} " + "word " * 40 for i in range(3)]
    path = cap.transcript([user(t, cap.repo) for t in texts])
    cap.config(cap_bytes=300, max_chunks_per_job=2)
    cap.job(path)
    cap.respond([TRIAGE_SKIP])
    mc.run_worker(str(cap.store))
    assert len(cap.calls()) == 2 and cap.jobs()[0]["status"] == "queued"
    assert cap.ledger_offset() < path.stat().st_size
    mc.run_worker(str(cap.store))
    assert len(cap.calls()) == 3 and cap.jobs()[0]["status"] == "skipped"
    assert cap.ledger_offset() == path.stat().st_size


def test_capture_argv_is_tool_less_hookless_and_budgeted_after_triage(cap):
    path = cap.transcript([user("we decided to drop the cache", cap.repo)])
    cap.job(path)
    cap.respond([TRIAGE_SAVE, {"reply": reply(), "cost": 0.1}])
    mc.run_worker(str(cap.store))
    triage, capture = cap.calls()
    argv = capture["argv"]
    assert _flag(argv, "--tools") == ""
    assert _flag(argv, "--model") == "sonnet"
    assert "--no-session-persistence" in argv and "--json-schema" in argv
    assert json.loads(_flag(argv, "--json-schema")) == mc.CAPTURE_SCHEMA
    settings = _flag(argv, "--settings")
    assert '"disableAllHooks": true' in settings and json.loads(settings) == {"disableAllHooks": True}
    assert float(_flag(argv, "--max-budget-usd")) == pytest.approx(0.50 - 0.0123)
    assert float(_flag(triage["argv"], "--max-budget-usd")) == pytest.approx(0.50)
    assert "--bare" not in argv and "--bare" not in triage["argv"]
    assert _flag(argv, "--setting-sources") == "project" and "--strict-mcp-config" in argv
    capture_dir = os.path.realpath(cap.store / ".okfmem" / "capture")
    assert os.path.realpath(capture["cwd"]).startswith(capture_dir) and capture["cwd_files"] == []
    assert not (cap.store / ".okfmem" / "capture" / "work" / cap.jobs()[0]["request_id"]).exists()


def _existing_page(cap):
    text = ("---\nname: Runner image pinning\ndescription: pin the runner image\ntype: project\n"
            "labels: [repo:proj]\n---\n\n# Runner image pinning\n\n" + "runner image detail\n" * 20)
    (cap.store / "pages" / "runner-image.md").write_text(text)


def _reply_file(cap):
    return json.loads(next((cap.store / ".okfmem" / "capture" / "jobs").glob("*.result.json")).read_text())


@pytest.mark.parametrize("bad", ["traversal", "excerpt", "ninth", "big"])
def test_reply_with_an_invalid_page_keeps_the_valid_pages_and_state_and_records_the_drop(cap, bad):
    _existing_page(cap)
    cap.config(pages_cap_bytes=10)
    state = {k: "x" for k in mc.STATE_SECTIONS}
    pages = {
        "traversal": [page(), page(slug="../x")],
        "excerpt": [page(), page(slug="runner-image", action="update")],
        "ninth": [page(slug=f"p{i}") for i in range(9)],
        "big": [page(), page(slug="huge", body="x" * 30 * 1024)],
    }[bad]
    path = cap.transcript([user("the runner image pinning rule changed", cap.repo)])
    cap.job(path, focus="runner image pinning")
    cap.respond([{"reply": reply(*pages, state=state), "cost": 0.1}])
    mc.run_worker(str(cap.store))
    [job] = cap.jobs()
    assert job["status"] == "captured", job.get("error")
    result = _reply_file(cap)
    assert len(result["reply"]["pages"]) == len(pages) - 1 and result["reply"]["state"] == state
    assert len(job["dropped"]) == 1 and result["dropped"] == job["dropped"]
    if bad == "excerpt":
        assert "excerpt" in job["dropped"][0]


def test_reply_with_nothing_usable_is_rejected_whole(cap):
    path = cap.transcript([user("decided X", cap.repo)])
    cap.job(path, focus="X")
    cap.respond([{"reply": reply(page(slug="../x"), state=None), "cost": 0.1}])
    mc.run_worker(str(cap.store))
    [job] = cap.jobs()
    assert job["status"] == "queued" and job["attempts"] == 1 and "rejected" in job["error"]
    assert not list((cap.store / ".okfmem" / "capture" / "jobs").glob("*.result.json"))
    assert cap.ledger_offset() is None


def test_create_of_a_full_candidate_is_applied_as_an_update(cap):
    _existing_page(cap)
    path = cap.transcript([user("the runner image pinning rule changed", cap.repo)])
    cap.job(path, focus="runner image pinning")
    state = {k: "x" for k in mc.STATE_SECTIONS}
    cap.respond([{"reply": reply(page(slug="runner-image", action="create"), state=state), "cost": 0.1}])
    mc.run_worker(str(cap.store))
    [job] = cap.jobs()
    assert job["status"] == "captured" and not job["dropped"]
    result = _reply_file(cap)
    assert [(p["slug"], p["action"]) for p in result["reply"]["pages"]] == [("runner-image", "update")]
    assert result["reply"]["state"] == state


def test_capture_input_lists_non_candidate_slugs_and_create_of_one_is_dropped_alone(cap):
    unrelated = ("---\nname: Zebra notes\ndescription: zebra\ntype: project\n"
                 "labels: [repo:other]\n---\n\n# Zebra notes\n\nzebra\n")
    (cap.store / "pages" / "runner-image-pin.md").write_text(unrelated)
    path = cap.transcript([user("we decided to drop the cache", cap.repo)])
    cap.job(path, focus="drop the cache")
    cap.respond([{"reply": reply(page(slug="runner-image-pin"), page(slug="cache-drop")), "cost": 0.1}])
    mc.run_worker(str(cap.store))
    [call] = cap.calls()
    candidates, others = call["stdin"].split("## Candidate pages", 1)[1].split(
        "## Other existing page slugs", 1)
    assert "runner-image-pin" not in candidates
    assert "runner-image-pin" in others.split("## Transcript slice", 1)[0]
    [job] = cap.jobs()
    assert job["status"] == "captured" and "overwrite an existing page" in job["dropped"][0]
    assert [p["slug"] for p in _reply_file(cap)["reply"]["pages"]] == ["cache-drop"]
    assert (cap.store / "pages" / "runner-image-pin.md").read_text() == unrelated


def test_focus_naming_an_existing_page_feeds_it_in_full(cap):
    _existing_page(cap)
    path = cap.transcript([user("zebra quokka", cap.repo)])
    cap.job(path, focus="- update runner-image with the new pin rule")
    cap.respond([{"reply": reply(page(slug="runner-image", action="update")), "cost": 0.1}])
    mc.run_worker(str(cap.store))
    assert "### runner-image (full)" in cap.calls()[0]["stdin"]
    assert cap.jobs()[0]["status"] == "captured"


def test_focus_job_gets_the_focus_budget_and_a_plain_job_keeps_the_default(cap):
    path = cap.transcript([user("decided X", cap.repo)])
    cap.job(path, focus="X")
    cap.respond([{"reply": reply(), "cost": 0.45}])
    mc.run_worker(str(cap.store))
    assert float(_flag(cap.calls()[0]["argv"], "--max-budget-usd")) == pytest.approx(
        mc.DEFAULTS["focus_budget_usd"])
    assert mc.DEFAULTS["focus_budget_usd"] > 1.0 and cap.jobs()[0]["status"] == "captured"


def test_budget_exceeded_retries_once_on_the_focus_and_the_last_turns(cap):
    turns = [user(f"turn-{i:03d} decided things", cap.repo) for i in range(mc.NARROW_TURNS + 20)]
    path = cap.transcript(turns)
    cap.job(path, focus="keep this")
    cap.config(focus_budget_usd=0.5)
    cap.respond([{"subtype": "error_max_budget_usd", "exit": 1, "cost": 0.49},
                 {"reply": reply(), "cost": 0.2}])
    mc.run_worker(str(cap.store))
    first, second = cap.calls()
    assert "turn-001" in first["stdin"] and "turn-001" not in second["stdin"]
    assert "turn-059" in second["stdin"] and "keep this" in second["stdin"]
    [job] = cap.jobs()
    assert job["status"] == "captured" and job["narrowed"] is True


def test_a_second_budget_overrun_is_not_retried_again(cap):
    path = cap.transcript([user("decided X", cap.repo)])
    cap.job(path, focus="X")
    cap.respond([{"subtype": "error_max_budget_usd", "exit": 1, "cost": 0.1}])
    mc.run_worker(str(cap.store))
    assert len(cap.calls()) == 2
    assert cap.jobs()[0]["status"] == "queued" and cap.jobs()[0]["attempts"] == 1


def _per_byte_runner(monkeypatch, per_byte=0.000008):
    """Synthetic rates, not provider prices: triage costs $0.01, capture $0.01 plus `per_byte`."""
    calls = []

    def run(model, prompt, input_file, schema, budget_usd, cwd):
        if schema is mc.TRIAGE_SCHEMA:
            return TRIAGE_SAVE["reply"], 0.01
        text = Path(input_file).read_text(encoding="utf-8")
        cost = 0.01 + per_byte * len(text.encode("utf-8"))
        calls.append(SimpleNamespace(text=text, cap=budget_usd))
        if cost > budget_usd:
            raise mc.BudgetExceeded("claude failed: error_max_budget_usd", budget_usd)
        return reply(page(slug="fresh-note")), cost

    monkeypatch.setitem(mc.RUNNERS, "claude", run)
    return calls


def _small_slice_with_large_candidates(cap):
    """A 13,000-byte slice and four matching pages of 15,000 bytes each, queued by SessionEnd."""
    for i in range(4):
        text = (f"---\nname: Runner image pinning {i}\ndescription: pin the runner image\ntype: project\n"
                "labels: [repo:proj]\n---\n\n" + "runner image pinning detail\n" * 600)
        (cap.store / "pages" / f"runner-image-{i}.md").write_bytes(text.encode()[:15_000])
    opener = "pin the runner image"
    long = ("runner image pinning decision " * 500)[:12_999 - len(f"USER: {opener}\nUSER: ")] + "x"
    path = cap.transcript([user(opener, cap.repo), user(long, cap.repo)])
    turns, _, _ = mt.read_since("claude-code", path, 0, mc.DEFAULTS["cap_bytes"])
    assert len(mt.render_slice(turns).encode()) == 13_000
    _session_end_job(cap, path)


def _candidate_section(text):
    return text.split("## Candidate pages", 1)[1].split("## Other existing page slugs", 1)[0]


def test_small_slice_with_60kb_of_candidates_completes_inside_the_base_budget(cap, monkeypatch):
    _small_slice_with_large_candidates(cap)
    calls = _per_byte_runner(monkeypatch)
    mc.run_worker(str(cap.store))
    [job] = cap.jobs()
    assert job["status"] == "captured", job.get("error")
    assert job["cost_usd"] <= mc.DEFAULTS["budget_usd"]
    [call] = calls
    assert len(_candidate_section(call.text).encode()) < mc.UNPRICED_PAGES_BYTES + 1000
    assert "runner-image-3" in call.text
    log = (cap.store / ".okfmem" / "capture" / "capture.log").read_text(encoding="utf-8")
    assert "no model_rates for 'sonnet'" in log


def test_priced_model_raises_the_allowance_to_the_estimate_and_keeps_every_candidate(cap, monkeypatch):
    cap.config(model_rates={"sonnet": {"input_usd_per_mtok": 24, "output_usd_per_mtok": 2}})
    _small_slice_with_large_candidates(cap)
    calls = _per_byte_runner(monkeypatch)
    mc.run_worker(str(cap.store))
    [job] = cap.jobs()
    assert job["status"] == "captured", job.get("error")
    [call] = calls
    assert call.text.count("(full)") == 4
    assert mc.DEFAULTS["budget_usd"] < call.cap < mc.DEFAULTS["max_budget_usd"]
    assert job["cost_usd"] <= mc.DEFAULTS["max_budget_usd"]


def test_automatic_overrun_retries_once_with_fewer_candidate_bytes_inside_the_ceiling(cap, monkeypatch):
    _small_slice_with_large_candidates(cap)
    calls = _per_byte_runner(monkeypatch, per_byte=0.00002)
    mc.run_worker(str(cap.store))
    [job] = cap.jobs()
    assert job["status"] == "captured", job.get("error")
    first, second = calls
    assert len(_candidate_section(second.text)) < len(_candidate_section(first.text)) / 2
    assert first.cap + 0.01 == pytest.approx(mc.DEFAULTS["budget_usd"])
    assert 0.01 + first.cap + second.cap == pytest.approx(mc.DEFAULTS["max_budget_usd"])
    assert job["cost_usd"] <= mc.DEFAULTS["max_budget_usd"]
    assert _result(cap, job)["inputs"]["pages"]["runner-image-0"]["excerpt_only"] is True


def test_automatic_job_that_cannot_fit_after_the_retry_fails_naming_the_limitation(cap, monkeypatch):
    _small_slice_with_large_candidates(cap)
    calls = _per_byte_runner(monkeypatch, per_byte=0.001)
    mc.run_worker(str(cap.store))
    [job] = cap.jobs()
    assert job["status"] == "failed" and "budget limitation" in job["error"]
    assert len(calls) == 2 and job["cost_usd"] == pytest.approx(mc.DEFAULTS["max_budget_usd"])


def test_priced_input_that_cannot_fit_the_ceiling_fails_without_a_capture_call(cap, monkeypatch):
    cap.config(model_rates={"sonnet": {"input_usd_per_mtok": 3000, "output_usd_per_mtok": 15}})
    _small_slice_with_large_candidates(cap)
    calls = _per_byte_runner(monkeypatch)
    mc.run_worker(str(cap.store))
    [job] = cap.jobs()
    assert job["status"] == "failed" and "budget limitation" in job["error"]
    assert calls == [] and job["cost_usd"] == 0.01


def test_priced_input_over_the_ceiling_is_shrunk_before_the_call(cap, monkeypatch):
    cap.config(model_rates={"sonnet": {"input_usd_per_mtok": 24, "output_usd_per_mtok": 2}},
               max_budget_usd=0.5)
    _small_slice_with_large_candidates(cap)
    calls = _per_byte_runner(monkeypatch)
    mc.run_worker(str(cap.store))
    [job] = cap.jobs()
    assert job["status"] == "captured", job.get("error")
    [call] = calls
    assert call.text.count("(full)") == 1 and job["cost_usd"] <= 0.5


def test_overrun_capped_by_the_run_budget_leaves_the_job_queued(cap, monkeypatch):
    cap.config(run_budget_usd=0.2)
    _small_slice_with_large_candidates(cap)
    _per_byte_runner(monkeypatch)
    mc.run_worker(str(cap.store))
    [job] = cap.jobs()
    assert job["status"] == "queued" and "error" not in job
    assert not job.get("narrowed") and not job.get("budget_grant") and not job.get("attempts")


def test_priced_estimate_over_the_remaining_run_budget_leaves_the_job_queued_without_a_call(cap, monkeypatch):
    cap.config(model_rates={"sonnet": {"input_usd_per_mtok": 24, "output_usd_per_mtok": 2}})
    _small_slice_with_large_candidates(cap)
    calls = _per_byte_runner(monkeypatch)
    [(path, job)] = list(mc.iter_jobs(str(cap.store)))
    mc.process_job(str(cap.store), mc.load_config(str(cap.store)), {}, path, job, 0.29)
    [job] = cap.jobs()
    assert job["status"] == "queued" and "error" not in job and calls == []
    assert not job.get("narrowed") and not job.get("attempts")


def test_priced_estimate_over_the_whole_run_budget_shrinks_the_input_instead_of_waiting(cap, monkeypatch):
    cap.config(model_rates={"sonnet": {"input_usd_per_mtok": 24, "output_usd_per_mtok": 2}},
               run_budget_usd=0.3)
    _small_slice_with_large_candidates(cap)
    calls = _per_byte_runner(monkeypatch)
    mc.run_worker(str(cap.store))
    [job] = cap.jobs()
    assert job["status"] == "captured", job.get("error")
    [call] = calls
    assert call.cap <= 0.3 and len(_candidate_section(call.text).encode()) < 20_000


def test_bounded_candidates_count_long_line_excerpts_and_drop_pages_with_no_room(cap):
    for i in range(3):
        (cap.store / "pages" / f"zebra-{i}.md").write_text("zebra quokka " * 5000, encoding="utf-8")
    store = str(cap.store)
    bounded = mc.gather_candidates(store, "proj", "zebra quokka", 6000, bound_excerpts=True)
    assert [len(c["text"].encode()) for c in bounded] == [mc.EXCERPT_BYTES, 6000 - mc.EXCERPT_BYTES]
    assert all(c["excerpt_only"] for c in bounded)
    assert mc.gather_candidates(store, "proj", "zebra quokka", 0, bound_excerpts=True) == []


def test_config_keeps_the_ceiling_at_least_the_base_and_ignores_a_bad_rate(cap):
    cap.config(budget_usd=2.0, model_rates={"sonnet": {"input_usd_per_mtok": 3}})
    cfg = mc.load_config(str(cap.store))
    assert cfg["max_budget_usd"] == 2.0 and cfg["model_rates"] == {}


def test_job_and_status_show_cost_and_a_retry_keeps_it_with_a_new_allowance(cap, capsys):
    path = cap.transcript([user("decided X", cap.repo)])
    cap.job(path)
    cap.respond([{**TRIAGE_SAVE, "cost": 0.495}, TRIAGE_SKIP])
    mc.run_worker(str(cap.store))
    rid = cap.jobs()[0]["request_id"]
    assert mc.main(["--job", rid, "--store", str(cap.store)]) == 0
    assert json.loads(capsys.readouterr().out)["cost_usd"] == 0.495
    assert f"capture     spent $0.49 over 1 job(s); last {rid}: $0.49" in mc.status_lines(str(cap.store))
    assert mc.main(["--retry", rid, "--store", str(cap.store)]) == 0
    mc.run_worker(str(cap.store))
    [job] = cap.jobs()
    assert job["status"] == "skipped" and job["cost_usd"] == pytest.approx(0.505)
    assert float(_flag(cap.calls()[-1]["argv"], "--max-budget-usd")) == pytest.approx(0.50)


def _fail(cap, job_path, error="job budget exhausted"):
    data = json.loads(Path(job_path).read_text())
    data.update(status="failed", error=error)
    Path(job_path).write_text(json.dumps(data))
    return data["request_id"]


def test_a_failed_focus_job_is_announced_once_naming_project_time_reason_and_retry(cap):
    path = cap.transcript([user("decided X", cap.repo)])
    job, jpath = cap.job(path, focus="X")
    plain, ppath = cap.job(path)
    rid = _fail(cap, jpath)
    _fail(cap, ppath)
    [line] = mc.failed_notices(str(cap.store))
    assert "proj" in line and job["created"] in line and "job budget exhausted" in line
    assert f"okfmem capture --retry {rid}" in line
    [reminder] = mc.failed_notices(str(cap.store))
    assert "1 failed save " in reminder and "okfmem capture --retry-failed" in reminder


def test_a_retried_failed_job_ends_the_reminder(cap):
    path = cap.transcript([user("decided X", cap.repo)])
    job, jpath = cap.job(path, focus="X")
    _fail(cap, jpath)
    mc.failed_notices(str(cap.store))
    assert mc.main(["--retry", job["request_id"], "--store", str(cap.store)]) == 0
    assert mc.failed_notices(str(cap.store)) == []


def test_statusline_prints_nothing_when_no_save_failed(cap, capsys):
    path = cap.transcript([user("decided X", cap.repo)])
    cap.job(path, focus="X")
    assert mc.main(["--statusline", "--store", str(cap.store)]) == 0
    assert capsys.readouterr().out.strip() == ""


def test_statusline_counts_failed_focus_jobs_only_and_does_not_announce_them(cap, capsys):
    path = cap.transcript([user("decided X", cap.repo)])
    for _ in range(3):
        _fail(cap, cap.job(path, focus="X")[1])
    _fail(cap, cap.job(path)[1])
    assert mc.main(["--statusline", "--store", str(cap.store)]) == 0
    assert capsys.readouterr().out.strip() == "okfmem ⚠ 3 failed saves"
    assert all(not j.get("announced") for j in cap.jobs())


def test_statusline_goes_quiet_once_the_failed_save_is_retried(cap, capsys):
    path = cap.transcript([user("decided X", cap.repo)])
    job, jpath = cap.job(path, focus="X")
    _fail(cap, jpath)
    assert mc.main(["--retry", job["request_id"], "--store", str(cap.store)]) == 0
    capsys.readouterr()
    assert mc.main(["--statusline", "--store", str(cap.store)]) == 0
    assert capsys.readouterr().out.strip() == ""


def test_statusline_wrap_runs_the_users_command_then_appends_the_piece(cap, capsys, monkeypatch):
    path = cap.transcript([user("decided X", cap.repo)])
    _fail(cap, cap.job(path, focus="X")[1])
    monkeypatch.setattr(sys, "stdin", io.StringIO("payload"))
    wrap = f'"{sys.executable}" -c "import sys; print(\'mine:\' + sys.stdin.read())"'
    assert mc.main(["--statusline", "--wrap", wrap, "--store", str(cap.store)]) == 0
    assert capsys.readouterr().out.strip() == "mine:payload okfmem ⚠ 1 failed save"


def test_okfmem_statusline_dispatches_to_the_failed_save_piece(cap):
    path = cap.transcript([user("decided X", cap.repo)])
    _fail(cap, cap.job(path, focus="X")[1])
    result = subprocess.run([sys.executable, OKFMEM, "statusline", "--store", str(cap.store)],
                            capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "okfmem ⚠ 1 failed save"


def _run_pull(cap, monkeypatch, payload, *extra):
    import memory_pull

    monkeypatch.setattr(sys, "argv", ["okfmem-pull", *extra, "--store", str(cap.store)])
    monkeypatch.setattr(memory_pull, "_read_stdin_session_payload", lambda: payload)
    with pytest.raises(SystemExit):
        memory_pull.main()


def test_pull_as_the_session_start_hook_prints_json_with_a_user_visible_system_message(
        cap, capsys, monkeypatch):
    path = cap.transcript([user("decided X", cap.repo)])
    rid = _fail(cap, cap.job(path, focus="X")[1])
    _run_pull(cap, monkeypatch, {"hook_event_name": "SessionStart"})
    doc = json.loads(capsys.readouterr().out)
    assert "proj" in doc["systemMessage"] and f"okfmem capture --retry {rid}" in doc["systemMessage"]
    context = doc["hookSpecificOutput"]
    assert context["hookEventName"] == "SessionStart"
    assert doc["systemMessage"] in context["additionalContext"]
    assert "okfmem pull:" in context["additionalContext"]
    assert "okfmem pull:" not in doc["systemMessage"]


def test_pull_as_the_session_start_hook_puts_other_lines_in_additional_context_only(
        cap, capsys, monkeypatch):
    import memory_inbox
    import memory_pull

    monkeypatch.setattr(memory_pull, "unlinked_repo_notice", lambda store: "unlinked notice")
    pending = memory_inbox.DEFAULT_THRESHOLD + 1
    monkeypatch.setattr(memory_inbox, "count_pending", lambda store: pending)
    _run_pull(cap, monkeypatch, {"hook_event_name": "SessionStart"})
    doc = json.loads(capsys.readouterr().out)
    context = doc["hookSpecificOutput"]["additionalContext"]
    assert "okfmem pull:" in context and "unlinked notice" in context
    assert memory_inbox.nudge_line(pending) in context
    assert "systemMessage" not in doc


def test_pull_run_by_hand_keeps_plain_failed_save_lines(cap, capsys, monkeypatch):
    path = cap.transcript([user("decided X", cap.repo)])
    rid = _fail(cap, cap.job(path, focus="X")[1])
    _run_pull(cap, monkeypatch, {}, "--quiet")
    out = capsys.readouterr().out
    assert "okfmem: your save of proj" in out and f"--retry {rid}" in out
    assert "systemMessage" not in out and "hookSpecificOutput" not in out


def test_many_failed_saves_are_capped_with_a_tally(cap):
    path = cap.transcript([user("decided X", cap.repo)])
    for _ in range(mc.MAX_NOTICES + 2):
        _fail(cap, cap.job(path, focus="X")[1])
    lines = mc.failed_notices(str(cap.store))
    assert len(lines) == mc.MAX_NOTICES + 1 and "2 more" in lines[-1] and "--retry-failed" in lines[-1]


def test_pull_prints_the_failed_save_notice_even_when_quiet(cap, capsys, monkeypatch):
    import memory_pull

    path = cap.transcript([user("decided X", cap.repo)])
    _fail(cap, cap.job(path, focus="X")[1])
    monkeypatch.setattr(sys, "argv", ["okfmem-pull", "--quiet", "--store", str(cap.store)])
    monkeypatch.setattr(memory_pull, "_read_stdin_session_payload", lambda: {})
    with pytest.raises(SystemExit):
        memory_pull.main()
    assert "your save of proj" in capsys.readouterr().out


def test_the_codex_session_start_pull_leaves_a_failed_save_notice_unconsumed(
        cap, capsys, monkeypatch):
    import memory_codex
    import memory_pull

    path = cap.transcript([user("decided X", cap.repo)])
    rid = _fail(cap, cap.job(path, focus="X")[1])
    calls = []
    with monkeypatch.context() as hook:
        hook.chdir(cap.repo)
        hook.delenv("OKFMEM_INTERNAL", raising=False)
        hook.setattr(sys, "argv", ["memory_codex.py", "--event", "SessionStart",
                                   "--store", str(cap.store)])
        hook.setattr(sys, "stdin", io.StringIO(json.dumps({"cwd": str(cap.repo)})))
        hook.setattr(memory_codex.subprocess, "run", lambda argv, **kw: calls.append(argv))
        memory_codex.main()
    [argv] = calls
    assert argv[1].endswith("memory_pull.py")
    monkeypatch.setattr(sys, "argv", argv[1:])
    monkeypatch.setattr(memory_pull, "_read_stdin_session_payload", lambda: {})
    with pytest.raises(SystemExit) as done:
        memory_pull.main()
    assert done.value.code == 0
    assert "your save of" not in capsys.readouterr().out
    assert "announced" not in cap.jobs()[0]
    [line] = mc.failed_notices(str(cap.store))
    assert "your save of proj" in line and f"--retry {rid}" in line


def test_retry_requeues_a_failed_job_with_its_focus_and_a_replay_writes_no_duplicate(cap, capsys):
    _existing_page(cap)
    path = cap.transcript([user("zebra quokka", cap.repo)])
    _, jpath = cap.job(path, focus="- update runner-image")
    rid = _fail(cap, jpath)
    assert mc.main(["--retry", rid, "--store", str(cap.store)]) == 0
    assert json.loads(capsys.readouterr().out)["request_ids"] == [rid]
    [job] = cap.jobs()
    assert job["status"] == "queued" and job["focus"] == "- update runner-image" and job["attempts"] == 0
    cap.respond([{"reply": reply(page(slug="runner-image", action="create")), "cost": 0.1}])
    mc.run_worker(str(cap.store))
    assert cap.jobs()[0]["status"] == "captured"
    assert [(p["slug"], p["action"]) for p in _reply_file(cap)["reply"]["pages"]] == [("runner-image", "update")]


def _replay_after_a_later_capture_moved_the_ledger(cap, capsys, **job_fields):
    path = cap.transcript([user("zebra quokka alpha", cap.repo), assistant("noted", cap.repo)])
    job, jpath = cap.job(path, focus="zebra quokka")
    data = json.loads(Path(jpath).read_text())
    data.update(job_fields)
    Path(jpath).write_text(json.dumps(data))
    rid = _fail(cap, jpath)
    with open(path, "ab") as f:
        f.write(json.dumps(user("later turn", cap.repo)).encode() + b"\n")
    mt.ledger_put(str(cap.store), job["ledger_key"], transcript=job["transcript"],
                  fingerprint=job["fingerprint"], offset=path.stat().st_size, outcome="saved")
    assert mc.main(["--retry", rid, "--store", str(cap.store)]) == 0
    capsys.readouterr()
    cap.respond([{"reply": reply(page(slug="quokka-notes")), "cost": 0.1}])
    mc.run_worker(str(cap.store))
    return cap.jobs()[0]


def test_replay_of_a_job_the_ledger_moved_past_still_sends_its_transcript_slice(cap, capsys):
    job = _replay_after_a_later_capture_moved_the_ledger(cap, capsys)
    assert job["status"] == "captured", job.get("error")
    assert "alpha" in cap.calls()[0]["stdin"]


def test_replay_starts_at_a_recorded_start_at_of_zero(cap, capsys):
    # A cap just over the first record puts the `upto - cap_bytes` fallback inside it, past
    # "alpha", so only an honoured start_at=0 puts the first turn in the transcript slice.
    cap.config(cap_bytes=len(json.dumps(user("zebra quokka alpha", cap.repo)).encode()) + 51)
    job = _replay_after_a_later_capture_moved_the_ledger(cap, capsys, start_at=0)
    assert job["status"] == "captured", job.get("error")
    assert job["start_at"] == 0
    assert "alpha" in cap.calls()[0]["stdin"].split("## Transcript slice", 1)[1]


def test_a_replay_never_lowers_the_session_ledger_offset(cap, capsys):
    _replay_after_a_later_capture_moved_the_ledger(cap, capsys)
    job = cap.jobs()[0]
    mc._advance_ledger(str(cap.store), job, 10, "x")
    assert cap.ledger_offset(job["ledger_key"]) == Path(job["transcript"]).stat().st_size


def test_retry_failed_requeues_focus_then_automatic_jobs_of_the_named_project(cap, capsys):
    path = cap.transcript([user("decided X", cap.repo)])
    automatic = _fail(cap, cap.job(path)[1])
    mine = _fail(cap, cap.job(path, focus="X")[1])
    other, opath = cap.job(path, focus="Y")
    data = json.loads(Path(opath).read_text())
    data.update(status="failed", project="elsewhere")
    Path(opath).write_text(json.dumps(data))
    assert mc.main(["--retry-failed", "--project", "proj", "--store", str(cap.store)]) == 0
    assert json.loads(capsys.readouterr().out)["request_ids"] == [mine, automatic]
    assert mc.main(["--retry", other["request_id"] + "x", "--store", str(cap.store)]) == 4


def test_worker_runs_a_requeued_focus_job_before_an_older_automatic_job(cap, capsys):
    path = cap.transcript([user("decided X", cap.repo)])
    _fail(cap, cap.job(path)[1])
    _fail(cap, cap.job(path, focus="zebra-focus")[1])
    assert mc.main(["--retry-failed", "--project", "proj", "--store", str(cap.store)]) == 0
    capsys.readouterr()
    cap.respond([{"reply": reply(page(slug="first-note")), "cost": 0.1},
                 {"reply": reply(page(slug="second-note")), "cost": 0.1}])
    mc.run_worker(str(cap.store))
    assert "zebra-focus" in cap.calls()[0]["stdin"]


def _focus_jobs_costing_ninety_cents(cap, fail=False, count=4, failing=()):
    for n in range(count):
        path = cap.transcript([user("decided X", cap.repo, sid=f"s{n}")], sid=f"s{n}")
        _, jpath = cap.job(path, focus=f"focus-{n}")
        if fail or n in failing:
            _fail(cap, jpath)
    cap.respond([{"reply": reply(page(slug=f"note-{n}")), "cost": 0.9} for n in range(count)])


def test_retry_failed_batch_above_the_run_budget_finishes_without_another_trigger(cap, capsys):
    _focus_jobs_costing_ninety_cents(cap, fail=True)
    assert mc.main(["--retry-failed", "--store", str(cap.store)]) == 0
    assert "worst case $9.00, capped at $9.00" in capsys.readouterr().err
    mc.run_worker(str(cap.store))
    assert sorted(j["status"] for j in cap.jobs()) == ["captured"] * 4
    assert sum(j["cost_usd"] for j in cap.jobs()) > mc.DEFAULTS["run_budget_usd"]


def test_retry_budget_caps_a_requeued_batch_and_leaves_the_rest_queued(cap):
    _focus_jobs_costing_ninety_cents(cap, fail=True)
    cap.config(retry_budget_usd=1.5)
    assert mc.main(["--retry-failed", "--store", str(cap.store)]) == 0
    mc.run_worker(str(cap.store))
    assert sorted(j["status"] for j in cap.jobs()) == ["captured", "captured", "queued", "queued"]


def test_retry_budget_holds_across_worker_runs(cap):
    _focus_jobs_costing_ninety_cents(cap, fail=True)
    cap.config(retry_budget_usd=1.5)
    assert mc.main(["--retry-failed", "--store", str(cap.store)]) == 0
    mc.run_worker(str(cap.store))
    mc.run_worker(str(cap.store))
    assert sorted(j["status"] for j in cap.jobs()) == ["captured", "captured", "queued", "queued"]


@pytest.mark.parametrize("earlier_still_queued", [False, True])
def test_a_new_retry_batch_carries_allowance_only_for_earlier_jobs_still_queued(cap, capsys, earlier_still_queued):
    _focus_jobs_costing_ninety_cents(cap, fail=True, count=2)
    assert mc.main(["--retry-failed", "--store", str(cap.store)]) == 0
    if not earlier_still_queued:
        mc.run_worker(str(cap.store))
        assert [(j["status"], j.get("error")) for j in cap.jobs()] == [("captured", None)] * 2
    path = cap.transcript([user("decided Y", cap.repo, sid="later")], sid="later")
    _fail(cap, cap.job(path, focus="later")[1])
    capsys.readouterr()
    assert mc.main(["--retry-failed", "--store", str(cap.store)]) == 0
    err = capsys.readouterr().err
    left = mc.retry_left(str(cap.store), mc.load_config(str(cap.store)))
    assert "capped at $2.25 (retry_budget_usd)" in err
    if earlier_still_queued:
        assert "workers may spend up to $6.75, counting $4.50 left for earlier retried jobs" in err
        assert left == pytest.approx(6.75)
    else:
        assert "workers may spend" not in err
        assert left == pytest.approx(2.25)


def test_retried_jobs_finish_next_to_ordinary_jobs_that_stop_at_the_run_budget(cap):
    _focus_jobs_costing_ninety_cents(cap, count=7, failing={4, 5, 6})
    assert mc.main(["--retry-failed", "--store", str(cap.store)]) == 0
    for path in sorted((cap.store / ".okfmem" / "capture" / "jobs").glob("*.json")):
        job = json.loads(path.read_text())
        if not job.get("retry"):
            job["updated"] = "9999-01-01T00:00:00+00:00"
            path.write_text(json.dumps(job))
    store = str(cap.store)
    # One pass only: `run_worker` loops again and would hide a pass that stopped at the first used-up pool.
    mc.drain(store, mc.load_config(store), mc.acquire_lock(store), set(), {"run": 0.0, "retry": 0.0})
    by_focus = {j["focus"]: j["status"] for j in cap.jobs()}
    assert all(by_focus[f"focus-{n}"] == "captured" for n in (4, 5, 6))
    assert sorted(by_focus[f"focus-{n}"] for n in range(4)) == ["captured"] * 3 + ["queued"]


def test_a_retried_job_out_of_allowance_mid_job_logs_the_retry_budget(cap):
    _, jpath = cap.job(cap.transcript([user("decided X", cap.repo)]))
    rid = _fail(cap, jpath)
    cap.config(retry_budget_usd=0.5)
    assert mc.main(["--retry-failed", "--store", str(cap.store)]) == 0
    cap.respond([{**TRIAGE_SAVE, "cost": 0.6}])
    mc.run_worker(str(cap.store))
    log = (cap.store / ".okfmem" / "capture" / "capture.log").read_text(encoding="utf-8")
    assert f"{rid}: retry budget reached, stays queued" in log
    assert [j["status"] for j in cap.jobs()] == ["queued"]


def test_jobs_not_requeued_stay_under_the_run_budget(cap):
    _focus_jobs_costing_ninety_cents(cap)
    mc.run_worker(str(cap.store))
    assert sorted(j["status"] for j in cap.jobs()) == ["captured", "captured", "captured", "queued"]


def test_status_names_the_worker_command_while_jobs_sit_queued_with_no_worker(cap):
    cap.job(cap.transcript([user("decided X", cap.repo)]))
    line = mc.status_lines(str(cap.store))[0]
    assert "queued 1 (no worker running; `okfmem capture --worker` runs up to $2.00 of it)" in line


def test_status_has_no_worker_hint_while_a_live_worker_holds_the_lock(cap):
    cap.job(cap.transcript([user("decided X", cap.repo)]))
    assert mc.acquire_lock(str(cap.store)) is not None
    line = mc.status_lines(str(cap.store))[0]
    assert "no worker running" not in line and "queued 1," in line


def test_status_quotes_a_project_name_with_spaces_in_the_retry_command(cap):
    path = cap.transcript([user("decided X", cap.repo)])
    _, jpath = cap.job(path)
    data = json.loads(Path(jpath).read_text())
    data.update(status="failed", project="my project")
    Path(jpath).write_text(json.dumps(data))
    line = mc.status_lines(str(cap.store))[0]
    assert '--retry-failed "--project=my project"`' in line


def test_status_keeps_a_leading_hyphen_project_as_the_flag_value(cap):
    path = cap.transcript([user("decided X", cap.repo)])
    _, jpath = cap.job(path)
    data = json.loads(Path(jpath).read_text())
    data.update(status="failed", project="-notes")
    Path(jpath).write_text(json.dumps(data))
    line = mc.status_lines(str(cap.store))[0]
    assert "--retry-failed --project=-notes`" in line
    assert mc._parser().parse_args(
        ["--retry-failed", "--project=-notes"]).project == "-notes"


def test_status_names_a_store_that_is_not_the_default_in_the_retry_command(cap, monkeypatch, tmp_path):
    path = cap.transcript([user("decided X", cap.repo)])
    _fail(cap, cap.job(path)[1])
    monkeypatch.setenv("OKFMEM_STORE", str(tmp_path / "other store"))
    line = mc.status_lines(str(cap.store))[0]
    import memory_inbox as mx
    assert f"--retry-failed --store {mx._quote_arg(str(cap.store))} --project=proj`" in line


def test_status_names_the_retry_command_next_to_a_failed_count(cap):
    path = cap.transcript([user("decided X", cap.repo)])
    _fail(cap, cap.job(path)[1])
    line = mc.status_lines(str(cap.store))[0]
    assert "failed 1 (`okfmem capture --retry-failed --project=proj`)" in line


def test_job_prints_the_status_of_one_job(cap, capsys):
    path = cap.transcript([user("decided X", cap.repo)])
    _, jpath = cap.job(path, focus="X")
    rid = _fail(cap, jpath, "boom")
    assert mc.main(["--job", rid, "--store", str(cap.store)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "failed" and out["error"] == "boom"


def test_update_of_a_candidate_given_in_full_is_accepted_with_its_hash(cap):
    _existing_page(cap)
    path = cap.transcript([user("the runner image pinning rule changed", cap.repo)])
    cap.job(path, focus="runner image pinning")
    cap.respond([{"reply": reply(page(slug="runner-image", action="update")), "cost": 0.1}])
    mc.run_worker(str(cap.store))
    [job] = cap.jobs()
    assert job["status"] == "captured", job.get("error")
    result = json.loads(next((cap.store / ".okfmem" / "capture" / "jobs").glob("*.result.json")).read_text())
    assert result["inputs"]["pages"]["runner-image"]["excerpt_only"] is False
    assert "runner-image" in cap.calls()[0]["stdin"]


def _lock(cap, pid, heartbeat=None):
    lock = cap.store / ".okfmem" / "capture" / "lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    beat = heartbeat or datetime.now(timezone.utc).isoformat()
    lock.write_text(json.dumps({"pid": pid, "host": mc.HOST, "started": beat, "heartbeat": beat}))
    return lock


def test_held_lock_with_fresh_heartbeat_leaves_jobs_intact(cap):
    path = cap.transcript([user("decided X", cap.repo)])
    cap.job(path, focus="X")
    lock = _lock(cap, os.getpid())
    cap.respond([{"reply": reply(), "cost": 0.1}])
    assert mc.run_worker(str(cap.store)) == 0
    assert cap.calls() == [] and cap.jobs()[0]["status"] == "queued"
    assert lock.exists()


def test_lock_owned_by_a_dead_pid_is_taken_over(cap):
    path = cap.transcript([user("decided X", cap.repo)])
    cap.job(path, focus="X")
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    lock = _lock(cap, proc.pid)
    cap.respond([{"reply": reply(), "cost": 0.1}])
    mc.run_worker(str(cap.store))
    assert len(cap.calls()) == 1 and cap.jobs()[0]["status"] == "captured"
    assert not lock.exists()


def test_lock_with_an_old_heartbeat_is_stale_even_for_a_live_pid(cap):
    old = datetime.fromtimestamp(time.time() - mc.LOCK_STALE_S - 60, timezone.utc).isoformat()
    assert mc.lock_stale({"pid": os.getpid(), "host": mc.HOST, "heartbeat": old}, time.time())
    now = datetime.now(timezone.utc).isoformat()
    assert not mc.lock_stale({"pid": os.getpid(), "host": mc.HOST, "heartbeat": now}, time.time())


def test_job_failing_three_times_is_marked_failed_and_not_retried(cap):
    path = cap.transcript([user("decided X", cap.repo)])
    cap.job(path, focus="X")
    cap.respond([{"subtype": "error_during_execution", "exit": 1, "cost": 0.01}])
    for _ in range(3):
        mc.run_worker(str(cap.store))
    [job] = cap.jobs()
    assert job["status"] == "failed" and job["attempts"] == 3
    mc.run_worker(str(cap.store))
    assert len(cap.calls()) == 3
    assert any("failed 1" in line and "error_during_execution" in line
               for line in mc.status_lines(str(cap.store)))


def test_job_budget_is_shared_by_triage_and_capture_across_attempts(cap):
    path = cap.transcript([user("decided X", cap.repo)])
    cap.job(path)
    cap.respond([{**TRIAGE_SAVE, "cost": 0.495}])
    mc.run_worker(str(cap.store))
    [job] = cap.jobs()
    assert job["status"] == "failed" and "budget" in job["error"]
    assert len(cap.calls()) == 1


def test_status_lines_show_per_project_counts_and_latest_outcome(cap, capsys):
    assert mc.status_lines(str(cap.store)) == ["capture   never run"]
    path = cap.transcript([assistant("done", cap.repo)])
    cap.job(path)
    cap.job(path)
    mc.run_worker(str(cap.store))
    cap.job(path)
    assert mc.acquire_lock(str(cap.store)) is not None
    lines = mc.status_lines(str(cap.store))
    assert len(lines) == 2
    assert lines[0].startswith("capture   proj: queued 1, failed 0; last skipped")
    mi.cmd_status(str(cap.store))
    assert "capture   proj: queued 1, failed 0; last skipped" in capsys.readouterr().out


def test_status_prints_one_spend_line_for_a_project_with_fifty_jobs(cap):
    _, jpath = cap.job(cap.transcript([user("decided X", cap.repo)]))
    seed = json.loads(Path(jpath).read_text())
    for i in range(50):
        rid = f"job-{i:02d}"
        data = {**seed, "request_id": rid, "status": "skipped", "cost_usd": 0.25,
                "updated": f"2026-01-01T00:00:{i:02d}+00:00"}
        Path(jpath).with_name(f"{rid}.json").write_text(json.dumps(data))
    Path(jpath).unlink()
    lines = mc.status_lines(str(cap.store))
    assert [line for line in lines if "$0.25" in line or "cost_usd" in line] == [
        "capture     spent $12.50 over 50 job(s); last job-49: $0.25"]
    assert len(lines) == 2


def test_status_spend_line_names_no_latest_job_while_none_has_finished(cap):
    cap.job(cap.transcript([user("decided X", cap.repo)]))
    assert mc.status_lines(str(cap.store))[1] == "capture     spent $0.00 over 1 job(s)"


def test_catch_up_queues_idle_uncaptured_sessions_once(cap):
    path = cap.transcript([user("decided X", cap.repo)])
    old = time.time() - mc.CATCHUP_IDLE_S - 60
    os.utime(path, (old, old))
    ledger = cap.store / ".okfmem" / "capture" / "ledger.json"
    ledger.parent.mkdir(parents=True)
    ledger.write_text(json.dumps({"catchup_floor": "1970-01-01T00:00:00+00:00", "entries": {}}))
    assert mc.main(["--catch-up", "--store", str(cap.store)]) == 0
    assert mc.main(["--catch-up", "--store", str(cap.store)]) == 0
    [job] = cap.jobs()
    assert job["trigger"] == "catch-up" and job["ledger_key"] == "claude-code:s1"
    assert cap.spawned == [str(cap.store)]


def test_catch_up_resolves_project_from_cwd_after_claude_metadata(cap):
    path = cap.transcript([
        {"type": "session-owner", "sessionId": "s1"},
        {"type": "queue-operation", "sessionId": "s1"},
        {"type": "attachment", "sessionId": "s1", "cwd": str(cap.repo)},
    ])
    old = time.time() - mc.CATCHUP_IDLE_S - 60
    os.utime(path, (old, old))
    ledger = cap.store / ".okfmem" / "capture" / "ledger.json"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(json.dumps({"catchup_floor": "1970-01-01T00:00:00+00:00", "entries": {}}))

    assert mc.main(["--catch-up", "--store", str(cap.store)]) == 0

    [job] = cap.jobs()
    assert job["trigger"] == "catch-up" and job["project"] == "proj"
    assert job["cwd"] == str(cap.repo)
    assert cap.spawned == [str(cap.store)]
    capture_log = cap.store / ".okfmem" / "capture" / "capture.log"
    assert "no project resolves" not in capture_log.read_text(encoding="utf-8")


def _idle(path, age=mc.CATCHUP_IDLE_S + 60):
    old = time.time() - age
    os.utime(path, (old, old))


def _open_floor(cap):
    ledger = cap.store / ".okfmem" / "capture" / "ledger.json"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(json.dumps({"catchup_floor": "1970-01-01T00:00:00+00:00", "entries": {}}))


def _sweep(cap):
    """Run one sweep; return the log lines it added."""
    log = cap.store / ".okfmem" / "capture" / "capture.log"
    before = len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0
    assert mc.main(["--catch-up", "--store", str(cap.store)]) == 0
    return log.read_text(encoding="utf-8").splitlines()[before:] if log.exists() else []


def _record(cap, key="claude-code:s1"):
    return mc._unresolvable_entries(str(cap.store))[key]


def _count_resolves(monkeypatch):
    resolved = []
    real = mc.resolve_identity

    def counting(*args, **kwargs):
        resolved.append(kwargs.get("transcript"))
        return real(*args, **kwargs)

    monkeypatch.setattr(mc, "resolve_identity", counting)
    return resolved


def test_catch_up_retries_an_unresolvable_transcript_only_after_it_grows(cap, monkeypatch):
    gone = cap.tmp / "deleted-worktree"
    path = cap.transcript([user("decided X", gone)])
    _idle(path)
    _open_floor(cap)
    resolved = _count_resolves(monkeypatch)

    [line] = _sweep(cap)
    assert "catch-up: claude-code:s1 not queued: no project resolves" in line
    assert _record(cap)["size"] == path.stat().st_size
    assert _record(cap)["cwd"] == str(gone) and _record(cap)["transcript"] == str(path)

    _idle(path, mc.CATCHUP_IDLE_S + 30)  # a touch adds nothing to capture
    [line] = _sweep(cap)
    assert line.endswith("catch-up: 1 unresolvable skipped")
    assert len(resolved) == 1

    path.write_bytes(path.read_bytes() * 2)
    _idle(path)
    [line] = _sweep(cap)
    assert line.endswith("catch-up: 1 unresolvable skipped")
    assert len(resolved) == 2 and _record(cap)["size"] == path.stat().st_size
    assert cap.jobs() == []


def test_catch_up_retries_a_recorded_key_after_registry_changes_and_forgets_it(cap, monkeypatch):
    path = cap.transcript([user("decided X", cap.repo)])
    _idle(path)
    _open_floor(cap)
    registry = cap.store / "registry.json"
    registry.write_text("{}", encoding="utf-8")
    os.utime(registry, (0, 0))
    with monkeypatch.context() as patch:
        patch.setattr(mc, "_project_for", lambda _store, _cwd: None)
        _sweep(cap)
        _sweep(cap)
    assert cap.jobs() == []

    later = time.time() + 5
    os.utime(registry, (later, later))
    _sweep(cap)

    assert [job["ledger_key"] for job in cap.jobs()] == ["claude-code:s1"]
    assert mc._unresolvable_entries(str(cap.store)) == {}


def test_catch_up_upgrades_a_record_without_a_size_and_does_not_log_it_again(cap):
    path = cap.transcript([user("decided X", cap.tmp / "gone")])
    _idle(path)
    _open_floor(cap)
    mc._write_unresolvable(str(cap.store), {"claude-code:s1": {"project": "unknown", "updated": "x"}})

    [line] = _sweep(cap)

    assert line.endswith("catch-up: 1 unresolvable skipped")
    assert _record(cap)["size"] == path.stat().st_size


@pytest.mark.parametrize("main_is_larger", [True, False])
def test_catch_up_attempts_one_session_with_two_files_once_on_the_main_file(
    cap, monkeypatch, main_is_larger
):
    gone = cap.tmp / "gone"
    long, short = [user("x" * 500, gone)], [user("x", gone)]
    main = cap.transcript(long if main_is_larger else short)
    other = cap.transcript(short if main_is_larger else long, name="agent-1")
    _idle(main, mc.CATCHUP_IDLE_S + 90)
    _idle(other)
    _open_floor(cap)
    resolved = _count_resolves(monkeypatch)

    assert len(_sweep(cap)) == 1
    assert resolved == [str(main)]


def test_uncaptured_without_a_main_file_yields_the_largest(cap):
    small = cap.transcript([user("x", cap.repo)], name="agent-1")
    large = cap.transcript([user("x" * 500, cap.repo)], name="agent-2")
    _idle(large, mc.CATCHUP_IDLE_S + 90)
    _idle(small)
    _open_floor(cap)

    found = mt.uncaptured(str(cap.store), "claude-code", [cap.sessions], mc.CATCHUP_IDLE_S)

    assert [path for _, path, _ in found] == [str(large)]


def test_uncaptured_skips_a_session_whose_main_file_is_still_active(cap):
    cap.transcript([user("x", cap.repo)])
    _idle(cap.transcript([user("x" * 500, cap.repo)], name="agent-1"))
    _open_floor(cap)

    assert list(mt.uncaptured(str(cap.store), "claude-code", [cap.sessions], mc.CATCHUP_IDLE_S)) == []


def test_status_counts_a_recorded_session_once_and_its_dismiss_command_settles_it(cap):
    path = cap.transcript([user("decided X", cap.tmp / "gone")])
    _idle(path)
    _open_floor(cap)
    assert "backlog 1" in mc.hook_status_lines(str(cap.store))[0]
    _sweep(cap)

    first, summary, hint = mc.hook_status_lines(str(cap.store))

    assert "backlog 0" in first and summary == "capture skipped unresolved: unknown 1"
    command = hint.split("`")[1]
    assert f"--upto {path.stat().st_size} --outcome skipped" in command
    # Default store, so the command names none. A path with a space is double-quoted.
    argv = [quoted or bare for quoted, bare in re.findall(r'"([^"]*)"|(\S+)', command)]
    assert argv[:2] == ["okfmem", "capture"] and mc.main(argv[2:]) == 0
    assert len(mc.hook_status_lines(str(cap.store))) == 1


def test_status_keeps_listing_a_recorded_transcript_that_moved(cap):
    path = cap.transcript([user("decided X", cap.tmp / "gone")])
    _idle(path)
    _open_floor(cap)
    _sweep(cap)
    moved = cap.sessions.parent / "-moved" / path.name
    moved.parent.mkdir()
    path.rename(moved)

    _, summary, hint = mc.hook_status_lines(str(cap.store))

    assert summary == "capture skipped unresolved: unknown 1"
    assert moved.parent.name in hint


def test_status_hints_okfmem_init_for_a_recorded_folder_that_exists(cap, monkeypatch):
    _idle(cap.transcript([user("decided X", cap.repo)]))
    _open_floor(cap)
    monkeypatch.setattr(mc, "_project_for", lambda _store, _cwd: None)
    _sweep(cap)

    hint = mc.hook_status_lines(str(cap.store))[-1]

    assert "run `okfmem init` in" in hint and cap.repo.name in hint


def test_status_offers_dismissal_for_a_recorded_folder_outside_git(cap, monkeypatch):
    plain = cap.tmp / "plain"
    plain.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(cap.tmp))
    _idle(cap.transcript([user("decided X", plain)]))
    _open_floor(cap)
    _sweep(cap)

    hint = mc.hook_status_lines(str(cap.store))[-1]

    assert "okfmem init" not in hint and "--outcome skipped" in hint


def test_job_left_running_by_a_dead_worker_counts_as_an_attempt(cap):
    path = cap.transcript([user("decided X", cap.repo)])
    job, job_path = cap.job(path, focus="X")
    Path(job_path).write_text(json.dumps({**job, "status": "running", "attempts": 2}))
    cap.respond([{"reply": reply(), "cost": 0.1}])
    mc.run_worker(str(cap.store))
    assert cap.calls() == []
    [job] = cap.jobs()
    assert job["status"] == "failed" and job["attempts"] == 3


def test_catch_up_does_not_requeue_a_session_whose_job_failed(cap):
    path = cap.transcript([user("decided X", cap.repo)])
    job, job_path = cap.job(path)
    Path(job_path).write_text(json.dumps({**job, "status": "failed", "attempts": 3}))
    old = time.time() - mc.CATCHUP_IDLE_S - 60
    os.utime(path, (old, old))
    ledger = cap.store / ".okfmem" / "capture" / "ledger.json"
    ledger.write_text(json.dumps({"catchup_floor": "1970-01-01T00:00:00+00:00", "entries": {}}))
    assert mc.main(["--catch-up", "--store", str(cap.store)]) == 0
    assert len(cap.jobs()) == 1 and cap.spawned == []


def test_worker_rescans_for_jobs_queued_while_it_held_the_lock(cap, monkeypatch):
    path = cap.transcript([assistant("done", cap.repo)])
    cap.job(path)
    real = mc.process_job
    late = []

    def process_and_enqueue(*args):
        if not late:
            late.append(cap.job(path))
        return real(*args)

    monkeypatch.setattr(mc, "process_job", process_and_enqueue)
    mc.run_worker(str(cap.store))
    assert [j["status"] for j in cap.jobs()] == ["skipped", "skipped"]


def test_read_since_upto_stops_before_later_records(cap):
    records = [user("one", cap.repo), user("two", cap.repo)]
    path = cap.transcript(records)
    first_end = len(json.dumps(records[0]).encode()) + 1
    turns, end, _ = mt.read_since("claude-code", path, 0, 10_000, upto=first_end)
    assert [t["text"] for t in turns] == ["one"] and end == first_end


def _result(cap, job):
    return json.loads((cap.store / ".okfmem" / "capture" / "jobs" / f"{job['request_id']}.result.json").read_text())


def test_one_turn_no_tool_session_with_a_focus_file_reaches_the_capture_call(cap, capsys):
    cap.transcript([user("keep this: we always pin the runner image", cap.repo)])
    focus = cap.tmp / "focus.md"
    focus.write_text("- pin the runner image: drift broke CI twice\n", encoding="utf-8")
    argv = ["--now", "--harness", "claude-code", "--session", "s1", "--cwd", str(cap.repo),
            "--focus", str(focus), "--trigger", "manual", "--store", str(cap.store)]
    assert mc.main(argv) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "queued"
    assert cap.spawned == [str(cap.store)]
    focus.write_text("- a later save's notes\n", encoding="utf-8")
    cap.respond([{"reply": reply(), "cost": 0.1}])
    mc.run_worker(str(cap.store))
    [call] = cap.calls()
    assert _flag(call["argv"], "--model") == "sonnet"
    assert "drift broke CI twice" in call["stdin"] and "a later save" not in call["stdin"]
    [job] = cap.jobs()
    assert job["status"] == "captured" and job["trigger"] == "manual"


def test_record_after_a_fallback_save_makes_a_later_now_start_there(cap, capsys):
    first = [user("we decided to drop the cache because it hid stale reads", cap.repo)]
    path = cap.transcript(first)
    upto = path.stat().st_size
    assert mc.main(["--record", "--harness", "claude-code", "--session", "s1", "--upto", str(upto),
                    "--outcome", "saved", "--store", str(cap.store)]) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "recorded", "ledger_key": "claude-code:s1",
                                                   "offset": upto}
    assert cap.ledger_offset() == upto
    cap.transcript(first + [user("from now on prefer tabs in the Makefile", cap.repo)])
    assert mc.main(["--now", "--harness", "claude-code", "--session", "s1"]) == 0
    cap.respond([TRIAGE_SAVE, {"reply": reply(), "cost": 0.1}])
    mc.run_worker(str(cap.store))
    slices = [c["stdin"].split("## Transcript slice", 1)[1] for c in cap.calls()]
    assert len(slices) == 2
    assert all("prefer tabs" in s and "drop the cache" not in s for s in slices)
    [job] = cap.jobs()
    assert _result(cap, job)["start"] == upto


def test_record_refuses_an_offset_inside_a_record_and_never_moves_the_ledger_back(cap, capsys):
    records = [user("one", cap.repo), user("two", cap.repo)]
    path = cap.transcript(records)
    first_end, size = len(json.dumps(records[0]).encode()) + 1, path.stat().st_size
    record = ["--record", "--harness", "claude-code", "--session", "s1", "--upto"]
    assert mc.main(record + [str(size)]) == 0
    assert mc.main(record + [str(first_end)]) == 0
    assert cap.ledger_offset() == size
    for bad in (first_end + 2, size + 10, 0):
        assert mc.main(record + [str(bad)]) == 4
    assert "not recorded" in capsys.readouterr().err
    assert mc.main(["--record", "--session", "s1", "--upto", str(size)]) == 4
    assert cap.ledger_offset() == size


def test_record_works_for_codex_which_has_no_runner(cap, capsys):
    rollout = cap.tmp / "rollout.jsonl"
    rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": "c1", "cwd": str(cap.repo)}}) + "\n")
    assert mc.main(["--now", "--harness", "codex", "--transcript", str(rollout)]) == 3
    upto = json.loads(capsys.readouterr().out)["upto"]
    assert mc.main(["--record", "--harness", "codex", "--transcript", str(rollout), "--upto", str(upto)]) == 0
    assert cap.ledger_offset("codex:c1") == upto


def _popen_kwargs(monkeypatch, tmp_path, os_name):
    seen = {}
    monkeypatch.setattr(os, "name", os_name)
    monkeypatch.setattr(mc, "capture_dir", lambda store: str(tmp_path))
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kw: seen.update(kw))
    mc.spawn_worker(str(tmp_path))
    return seen


def test_windows_worker_gets_a_hidden_console_not_detached(monkeypatch, tmp_path):
    kw = _popen_kwargs(monkeypatch, tmp_path, "nt")
    assert kw["creationflags"] == 0x08000000 | 0x00000200
    assert not kw["creationflags"] & 0x00000008  # DETACHED_PROCESS
    assert "start_new_session" not in kw


def test_posix_worker_starts_a_new_session_without_creationflags(monkeypatch, tmp_path):
    kw = _popen_kwargs(monkeypatch, tmp_path, "posix")
    assert kw["start_new_session"] is True
    assert "creationflags" not in kw
