"""Unit coverage for memory_pull.pull_store's fail-open branches.

pull_store is what the #16 SessionStart pull-hook rests on: it must NEVER raise
and must exit non-zero (via main) ONLY on a rebase conflict or a failed or
withheld caller-supplied token (`auth_failed`, `token_clash`, #140). These tests drive
each branch with throwaway git repos + local bare "remotes" so the fail-open
contract is locked in rather than only smoke-verified by hand.
"""
import os
import shutil
import subprocess
import sys

import pytest

import memory_pull as mp

pytestmark = pytest.mark.skipif(shutil.which("git") is None,
                                reason="git binary not available")


# --------------------------------------------------------------------------
# git helpers — real repos, no network
# --------------------------------------------------------------------------

def _git(cwd, *args, check=True):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed (rc={r.returncode}): "
                             f"{r.stderr}")
    return r


def _config(repo):
    _git(repo, "config", "user.email", "t@e.st")
    _git(repo, "config", "user.name", "tester")
    _git(repo, "config", "commit.gpgsign", "false")


def _commit(repo, name, content):
    os.makedirs(os.path.dirname(os.path.join(repo, name)), exist_ok=True)
    with open(os.path.join(repo, name), "w", encoding="utf-8") as f:
        f.write(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"c-{name}")


def _bare(tmp_path, name="origin.git"):
    origin = str(tmp_path / name)
    _git(str(tmp_path), "init", "--bare", "-q", origin)
    return origin


def _clone(origin, dest):
    _git(os.path.dirname(dest) or ".", "clone", "-q", origin, dest)
    _config(dest)
    return dest


def _seed(tmp_path):
    """Bare origin + a `store` clone that tracks it and is up to date."""
    origin = _bare(tmp_path)
    store = _clone(origin, str(tmp_path / "store"))
    _commit(store, "a.txt", "1")
    _git(store, "push", "-q", "-u", "origin", "HEAD")  # -u sets @{u}
    return origin, store


def _advance_remote(tmp_path, origin, name, content, fname="a.txt"):
    """Push a new commit to `origin` from a throwaway clone."""
    w = str(tmp_path / f"w-{name}")
    _clone(origin, w)
    _commit(w, fname, content)
    _git(w, "push", "-q", "origin", "HEAD")


# --------------------------------------------------------------------------
# pull_store branches
# --------------------------------------------------------------------------

def test_not_a_git_repo(tmp_path):
    plain = str(tmp_path / "plain")
    os.makedirs(plain)
    res = mp.pull_store(plain)
    assert res == {"pulled": False, "up_to_date": False, "conflict": False,
                   "offline": False, "auth_failed": False, "reason": res["reason"]}
    assert "not a git repo" in res["reason"]


def test_no_upstream_configured(tmp_path):
    # Valid remote so `git fetch` SUCCEEDS, but no branch tracking so @{u}
    # fails -> the "no upstream configured" no-op (distinct from offline).
    origin = _bare(tmp_path)
    repo = str(tmp_path / "repo")
    os.makedirs(repo)
    _git(repo, "init", "-q")
    _config(repo)
    _commit(repo, "a.txt", "1")
    _git(repo, "remote", "add", "origin", origin)  # fetchable, but no @{u}
    res = mp.pull_store(repo)
    assert res["up_to_date"] is False
    assert res["pulled"] is False
    assert res["conflict"] is False
    assert res["offline"] is False
    assert "no upstream" in res["reason"]


def test_offline_dead_remote(tmp_path):
    repo = str(tmp_path / "repo")
    os.makedirs(repo)
    _git(repo, "init", "-q")
    _config(repo)
    _commit(repo, "a.txt", "1")
    _git(repo, "remote", "add", "origin", str(tmp_path / "does-not-exist.git"))
    res = mp.pull_store(repo, timeout=10)
    assert res["offline"] is True
    assert res["conflict"] is False


def test_up_to_date(tmp_path):
    _origin, store = _seed(tmp_path)
    res = mp.pull_store(store)
    assert res["up_to_date"] is True
    assert res["pulled"] is False
    assert res["conflict"] is False


def test_fast_forward_when_clean(tmp_path):
    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "ff", "2")  # remote moves ahead
    res = mp.pull_store(store)
    assert res["pulled"] is True
    assert res["conflict"] is False
    with open(os.path.join(store, "a.txt"), encoding="utf-8") as f:
        assert f.read() == "2"


def test_dirty_tree_autostash_never_raises(tmp_path):
    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "adv", "2", fname="a.txt")
    # Local uncommitted edit to a DIFFERENT file -> dirty tree forces the
    # rebase --autostash path; the edit must survive and nothing must raise.
    with open(os.path.join(store, "local.txt"), "w", encoding="utf-8") as f:
        f.write("wip")
    res = mp.pull_store(store)
    assert res["conflict"] is False
    assert res["pulled"] is True
    assert os.path.exists(os.path.join(store, "local.txt"))  # autostash restored
    with open(os.path.join(store, "local.txt"), encoding="utf-8") as f:
        assert f.read() == "wip"


def test_rebase_conflict_exits_clean(tmp_path):
    origin, store = _seed(tmp_path)
    # Remote and local both change a.txt divergently -> rebase conflicts.
    _advance_remote(tmp_path, origin, "remote", "REMOTE", fname="a.txt")
    _commit(store, "a.txt", "LOCAL")
    res = mp.pull_store(store)
    assert res["conflict"] is True
    assert res["pulled"] is False
    # Rebase aborted -> tree left clean, not mid-rebase.
    assert not mp._rebase_in_progress(store)
    status = subprocess.run(["git", "status", "--porcelain"], cwd=store,
                            capture_output=True, text=True)
    assert status.stdout.strip() == ""


def _tracked(store, path):
    return _git(store, "ls-files", "--", path).stdout.strip() == path


def test_identical_untracked_blocker_fast_forwards_and_becomes_tracked(tmp_path):
    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "new", "same", fname="state.md")
    with open(os.path.join(store, "state.md"), "w", encoding="utf-8") as f:
        f.write("same")
    res = mp.pull_store(store)
    assert res["pulled"] is True
    assert res["conflict"] is False
    assert _tracked(store, "state.md")
    assert _git(store, "status", "--porcelain").stdout.strip() == ""


def test_identical_untracked_blocker_rebases_over_local_commit(tmp_path):
    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "new", "same", fname="sub/state.md")
    _commit(store, "local.txt", "mine")
    os.makedirs(os.path.join(store, "sub"))
    with open(os.path.join(store, "sub", "state.md"), "w", encoding="utf-8") as f:
        f.write("same")
    res = mp.pull_store(store)
    assert res["pulled"] is True
    assert res["conflict"] is False
    assert _tracked(store, "sub/state.md")
    assert os.path.exists(os.path.join(store, "local.txt"))


def test_differing_untracked_blocker_is_moved_to_displaced(tmp_path):
    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "new", "theirs", fname="state.md")
    mine = os.path.join(store, "state.md")
    with open(mine, "wb") as f:
        f.write(b"mine\x00\xff")
    res = mp.pull_store(store)
    assert res["pulled"] is True
    assert res["conflict"] is False
    assert _tracked(store, "state.md")
    with open(mine, encoding="utf-8") as f:
        assert f.read() == "theirs"
    displaced_root = os.path.join(store, ".okfmem", "displaced")
    stamps = os.listdir(displaced_root)
    assert len(stamps) == 1
    moved_copy = os.path.join(displaced_root, stamps[0], "state.md")
    with open(moved_copy, "rb") as f:
        assert f.read() == b"mine\x00\xff"
    assert f".okfmem/displaced/{stamps[0]}" in res["reason"]


def test_unmovable_untracked_blocker_is_kept_and_refuses_pull(tmp_path, monkeypatch):
    import memory_sync as ms

    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "new", "theirs", fname="state.md")
    mine = os.path.join(store, "state.md")
    with open(mine, "w", encoding="utf-8") as f:
        f.write("mine")

    def fail_move(*_a, **_kw):
        raise OSError("permission denied")

    monkeypatch.setattr(ms.shutil, "move", fail_move)
    res = mp.pull_store(store)
    assert res["pulled"] is False
    assert res["conflict"] is True
    assert "state.md" in res["reason"]
    assert "not a rebase conflict" in res["reason"]
    with open(mine, encoding="utf-8") as f:
        assert f.read() == "mine"
    assert not _tracked(store, "state.md")


@pytest.mark.parametrize("modified_line", ["modified: 2026-12-24\n", ""])
def test_stub_state_untracked_blocker_is_replaced(tmp_path, modified_line):
    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "new", "real state\n", fname="state/demo.md")
    os.makedirs(os.path.join(store, "state"), exist_ok=True)
    stub = (
        "---\n"
        "name: demo-state\n"
        "description: Active-state snapshot for demo\n"
        "type: state\n"
        f"{modified_line}"
        "---\n\n"
        "# STATE — demo\n\n"
    )
    local_state = os.path.join(store, "state", "demo.md")
    with open(local_state, "w", encoding="utf-8") as f:
        f.write(stub)
    res = mp.pull_store(store)
    assert res["pulled"] is True
    assert res["conflict"] is False
    assert _tracked(store, "state/demo.md")
    with open(local_state, encoding="utf-8") as f:
        assert f.read() == "real state\n"
    assert not os.path.exists(os.path.join(store, ".okfmem", "displaced"))


def test_unreadable_stub_state_is_not_treated_as_stub(tmp_path, monkeypatch):
    import memory_sync as ms

    missing = tmp_path / "state" / "demo.md"
    assert ms._is_stub_state_file(str(missing), "state/demo.md") is False

    missing.parent.mkdir(parents=True)
    missing.write_text("# anything\n", encoding="utf-8")

    def fail_open(*_a, **_kw):
        raise OSError("unreadable")

    monkeypatch.setattr("builtins.open", fail_open)
    assert ms._is_stub_state_file(str(missing), "state/demo.md") is False


def test_untracked_archive_copy_differing_in_archived_on_is_moved(tmp_path):
    origin, store = _seed(tmp_path)
    theirs = "---\narchived_on: 2026-12-23\n---\nbody\n"
    mine = "---\narchived_on: 2026-12-24\n---\nbody\n"
    _advance_remote(tmp_path, origin, "new", theirs, fname="pages/archive/2026/note.md")
    local_archive = os.path.join(store, "pages", "archive", "2026", "note.md")
    os.makedirs(os.path.dirname(local_archive), exist_ok=True)
    with open(local_archive, "w", encoding="utf-8") as f:
        f.write(mine)
    res = mp.pull_store(store)
    assert res["pulled"] is True
    assert res["conflict"] is False
    with open(local_archive, encoding="utf-8") as f:
        assert f.read() == theirs
    displaced_root = os.path.join(store, ".okfmem", "displaced")
    stamps = os.listdir(displaced_root)
    assert len(stamps) == 1
    moved_copy = os.path.join(
        displaced_root, stamps[0], "pages", "archive", "2026", "note.md"
    )
    with open(moved_copy, encoding="utf-8") as f:
        assert f.read() == mine


def test_pull_cli_prints_displaced_folder_and_exits_zero(tmp_path, monkeypatch, capsys):
    import io

    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "new", "theirs", fname="state.md")
    with open(os.path.join(store, "state.md"), "w", encoding="utf-8") as f:
        f.write("mine")
    monkeypatch.setattr(sys, "argv", ["memory_pull.py", "--store", store, "--no-views", "--no-failed-notices"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    with pytest.raises(SystemExit) as exc:
        mp.main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    stamps = os.listdir(os.path.join(store, ".okfmem", "displaced"))
    assert len(stamps) == 1
    assert f".okfmem/displaced/{stamps[0]}" in out


def test_mid_rebase_store_skips_blocker_check_and_keeps_files(tmp_path, monkeypatch):
    import memory_sync as ms

    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "new", "theirs", fname="state.md")
    mine = os.path.join(store, "state.md")
    with open(mine, "w", encoding="utf-8") as f:
        f.write("mine")
    monkeypatch.setattr(mp, "_rebase_in_progress", lambda _store: True)
    res = mp.pull_store(store)
    assert res["conflict"] is False
    assert "rebase is already in progress" in res["reason"]
    assert os.path.exists(mine)
    assert not os.path.exists(os.path.join(store, ".okfmem", "displaced"))
    monkeypatch.setattr(ms, "_rebase_in_progress", lambda _store: True)
    assert ms.clear_untracked_blockers(store) == ([], [], [])
    assert os.path.exists(mine)


def test_sync_drops_identical_untracked_blocker_before_commit(tmp_path):
    import memory_sync as ms

    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "new", "same", fname="state.md")
    for name, body in (("state.md", "same"), ("extra.txt", "x")):
        with open(os.path.join(store, name), "w", encoding="utf-8") as f:
            f.write(body)
    res = ms.sync_store(store, "msg")
    assert res["conflict"] is False
    assert _tracked(store, "state.md")
    assert _tracked(store, "extra.txt")


def test_sync_moves_differing_untracked_blocker(tmp_path):
    import memory_sync as ms

    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "new", "theirs", fname="state.md")
    with open(os.path.join(store, "state.md"), "w", encoding="utf-8") as f:
        f.write("mine")
    res = ms.sync_store(store, "msg")
    assert res["conflict"] is False
    assert _tracked(store, "state.md")
    stamps = os.listdir(os.path.join(store, ".okfmem", "displaced"))
    assert len(stamps) == 1
    assert f".okfmem/displaced/{stamps[0]}" in res["reason"]


def test_sync_reports_unmovable_untracked_blocker(tmp_path, monkeypatch):
    import memory_sync as ms

    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "new", "theirs", fname="state.md")
    with open(os.path.join(store, "state.md"), "w", encoding="utf-8") as f:
        f.write("mine")

    def fail_move(*_a, **_kw):
        raise OSError("permission denied")

    monkeypatch.setattr(ms.shutil, "move", fail_move)
    res = ms.sync_store(store, "msg")
    assert res["committed"] is False
    assert "state.md" in res["reason"]
    assert "not a rebase conflict" in res["reason"]


def test_never_raises_on_garbage_store(tmp_path):
    # A .git that is a file pointing nowhere is malformed; pull_store must
    # still return a dict, never raise.
    repo = str(tmp_path / "repo")
    os.makedirs(repo)
    with open(os.path.join(repo, ".git"), "w", encoding="utf-8") as f:
        f.write("gitdir: /nonexistent\n")
    # .git is a file, not a dir -> treated as "not a git repo", clean no-op.
    res = mp.pull_store(repo)
    assert isinstance(res, dict)
    assert res["conflict"] is False


# --------------------------------------------------------------------------
# main() exit-code mapping — conflict, auth_failed and token_clash are the ONLY
# non-zero exits
# --------------------------------------------------------------------------

def _run_main(monkeypatch, canned):
    monkeypatch.setattr(mp, "pull_store", lambda *a, **k: canned)
    monkeypatch.setattr(sys, "argv",
                        ["okfmem", "--quiet", "--store", "/whatever"])
    with pytest.raises(SystemExit) as e:
        mp.main()
    return e.value.code


def test_main_exit_zero_on_offline(monkeypatch):
    code = _run_main(monkeypatch, {"pulled": False, "up_to_date": False,
                                   "conflict": False, "offline": True,
                                   "reason": "offline"})
    assert code == 0


def test_main_exit_zero_on_up_to_date(monkeypatch):
    code = _run_main(monkeypatch, {"pulled": False, "up_to_date": True,
                                   "conflict": False, "offline": False,
                                   "reason": "up to date"})
    assert code == 0


def test_main_exit_one_only_on_conflict(monkeypatch):
    code = _run_main(monkeypatch, {"pulled": False, "up_to_date": False,
                                   "conflict": True, "offline": False,
                                   "reason": "conflict"})
    assert code == 1


# --------------------------------------------------------------------------
# unlinked_repo_notice — the SessionStart reminder to run `okfmem init`
# --------------------------------------------------------------------------

def test_notice_fires_only_when_unlinked(monkeypatch):
    import memory_init as mi

    monkeypatch.setattr(mi, "project_link_state", lambda store: ("unlinked", "proj"))
    msg = mp.unlinked_repo_notice("/any/store")
    assert msg and "okfmem init" in msg and "proj" in msg

    for state in ("linked", "not-a-repo", "no-claude"):
        monkeypatch.setattr(mi, "project_link_state",
                            lambda store, _s=state: (_s, "proj"))
        assert mp.unlinked_repo_notice("/any/store") is None


def test_notice_never_raises(monkeypatch):
    # Fail-open: this runs on the SessionStart path, so a broken probe must
    # degrade to "no reminder", never a traceback that fails the hook.
    import memory_init as mi

    monkeypatch.setattr(mi, "project_link_state",
                        lambda store: (_ for _ in ()).throw(RuntimeError("boom")))
    assert mp.unlinked_repo_notice("/any/store") is None


# --------------------------------------------------------------------------
# stdin handling — an open pipe must never hang `okfmem pull` (#247)
# --------------------------------------------------------------------------

_PULL = [sys.executable, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "memory_pull.py")]


def _spawn_pull(store, cwd, **popen_kw):
    return subprocess.Popen([*_PULL, "--quiet", "--store", str(store)], cwd=cwd,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            **popen_kw)


@pytest.mark.os_real
def test_pull_open_idle_stdin_pipe_exits_zero(tmp_path):
    _, store = _seed(tmp_path)
    p = _spawn_pull(store, str(tmp_path), stdin=subprocess.PIPE)
    try:
        assert p.wait(timeout=20) == 0
    finally:
        p.kill()
        p.communicate()


@pytest.mark.os_real
def test_pull_unclosed_partial_stdin_exits_zero(tmp_path):
    _, store = _seed(tmp_path)
    p = _spawn_pull(store, str(tmp_path), stdin=subprocess.PIPE)
    try:
        p.stdin.write(b'{"session_id": "s1", "cw')
        p.stdin.flush()
        assert p.wait(timeout=20) == 0
    finally:
        p.kill()
        p.communicate()


@pytest.mark.os_real
def test_pull_devnull_and_file_stdin_exit_zero(tmp_path):
    _, store = _seed(tmp_path)
    p = _spawn_pull(store, str(tmp_path), stdin=subprocess.DEVNULL)
    assert p.wait(timeout=20) == 0
    p.communicate()
    payload = tmp_path / "in.json"
    payload.write_text("{}", encoding="utf-8")
    with open(payload, "rb") as f:
        p = _spawn_pull(store, str(tmp_path), stdin=f)
        assert p.wait(timeout=20) == 0
        p.communicate()


@pytest.mark.os_real
def test_pull_closed_json_payload_records_session_start(tmp_path, monkeypatch):
    import json as _json

    seen = []
    monkeypatch.setattr(mp, "pull_store", lambda *a, **k: {
        "conflict": False, "reason": "ok"})
    monkeypatch.setattr(mp, "pull_attached", lambda *a, **k: [])
    monkeypatch.setattr(mp, "unlinked_repo_notice", lambda *a, **k: None)
    monkeypatch.setattr(mp, "check_inbox_nudge", lambda *a, **k: None)
    monkeypatch.setattr(mp, "record_session_start",
                        lambda store, sid, cwd=None: seen.append((sid, cwd)))
    r, w = os.pipe()
    os.write(w, _json.dumps({"session_id": "s1", "cwd": "/x"}).encode())
    os.close(w)
    with os.fdopen(r, "r", encoding="utf-8") as stream:
        monkeypatch.setattr(sys, "stdin", stream)
        monkeypatch.setattr(sys, "argv", ["memory_pull", "--quiet",
                                          "--store", str(tmp_path)])
        with pytest.raises(SystemExit) as exc:
            mp.main()
    assert exc.value.code == 0
    assert seen == [("s1", "/x")]


def test_read_stdin_session_payload_parses_stringio(monkeypatch):
    import io

    monkeypatch.setattr(sys, "stdin", io.StringIO('{"session_id": "s1"}'))
    assert mp._read_stdin_session_payload() == {"session_id": "s1"}


@pytest.mark.os_real
def test_stdin_has_data_false_for_idle_pipe_true_for_written():
    r, w = os.pipe()
    try:
        with os.fdopen(r, "rb", closefd=False) as stream:
            assert mp._stdin_has_data(stream, timeout=0.05) is False
            os.write(w, b"x")
            assert mp._stdin_has_data(stream, timeout=0.05) is True
    finally:
        os.close(r)
        os.close(w)


def test_ahead_only_pull_keeps_recreated_untracked_file(tmp_path):
    origin, store = _seed(tmp_path)
    _git(store, "rm", "-q", "a.txt")
    _git(store, "commit", "-qm", "delete a.txt locally")
    recreated = os.path.join(store, "a.txt")
    with open(recreated, "w", encoding="utf-8") as f:
        f.write("new local content")
    res = mp.pull_store(store)
    assert res["conflict"] is False
    assert os.path.exists(recreated)
    with open(recreated, encoding="utf-8") as f:
        assert f.read() == "new local content"
    assert not os.path.exists(os.path.join(store, ".okfmem", "displaced"))


def _seed_pull_store(tmp_path):
    import json
    from pathlib import Path

    origin = str(tmp_path / "origin.git")
    subprocess.run(["git", "init", "--bare", "-q", origin], check=True)
    store = str(tmp_path / "store")
    subprocess.run(["git", "clone", "-q", origin, store], check=True)
    for args in (
        ("config", "user.email", "t@e.st"),
        ("config", "user.name", "tester"),
        ("config", "commit.gpgsign", "false"),
    ):
        subprocess.run(["git", "-C", store, *args], check=True)
    (Path(store) / ".gitignore").write_text(".okfmem/\n.okfmem-sync.lock\n", encoding="utf-8")
    (Path(store) / "registry.json").write_text(
        json.dumps({"version": 1, "default_rule": "basename(git-root)",
                    "map": {"/initial/path": "initial"}, "overrides": {}}, indent=2) + "\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", store, "add", "-A"], check=True)
    subprocess.run(["git", "-C", store, "commit", "-qm", "seed"], check=True)
    subprocess.run(["git", "-C", store, "push", "-q", "-u", "origin", "HEAD"], check=True)
    return origin, store


def test_pull_migrates_dirty_stores_and_map_from_registry_json(tmp_path):
    import json
    from pathlib import Path
    import memory_init as mi

    _, store = _seed_pull_store(tmp_path)
    team = tmp_path / "team"
    team.mkdir()
    reg_path = Path(store) / "registry.json"
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["stores"] = [{"name": "team", "path": str(team)}]
    reg["map"]["/tool/repo"] = "repo"
    reg_path.write_text(json.dumps(reg, indent=2) + "\n", encoding="utf-8")

    res = mp.pull_store(store)
    assert res["up_to_date"] is True

    # registry.json is restored clean; entries moved to registry.local.json
    st = subprocess.run(["git", "-C", store, "status", "--porcelain"],
                        capture_output=True, text=True, check=True)
    assert st.stdout.strip() == ""
    shared = json.loads(reg_path.read_text(encoding="utf-8"))
    assert "stores" not in shared
    assert "/tool/repo" not in shared["map"]

    local = json.loads((Path(store) / ".okfmem" / "registry.local.json").read_text(encoding="utf-8"))
    assert local["stores"] == [{"name": "team", "path": str(team)}]
    assert local["map"]["/tool/repo"] == "repo"
    assert [a["name"] for a in mi.attached_stores(store)] == ["team"]


def test_pull_resets_registry_only_unpushed_commits_and_keeps_roots(tmp_path):
    import json
    from pathlib import Path
    import memory_init as mi

    origin, store = _seed_pull_store(tmp_path)
    repo1 = tmp_path / "r1"
    repo2 = tmp_path / "r2"
    team = tmp_path / "team"
    for d in (repo1, repo2, team):
        d.mkdir()
    subprocess.run(["git", "init", "-q", str(repo1)], check=True)
    subprocess.run(["git", "init", "-q", str(repo2)], check=True)

    reg_path = Path(store) / "registry.json"
    for idx, repo in ((1, repo1), (2, repo2)):
        reg = json.loads(reg_path.read_text(encoding="utf-8"))
        reg["map"][str(repo)] = f"custom-r{idx}"
        if idx == 2:
            reg["stores"] = [{"name": "team", "path": str(team)}]
        reg_path.write_text(json.dumps(reg, indent=2) + "\n", encoding="utf-8")
        subprocess.run(["git", "-C", store, "commit", "-am", f"reg {idx}"], check=True)

    remote = str(tmp_path / "remote")
    subprocess.run(["git", "clone", "-q", origin, remote], check=True)
    for args in (
        ("config", "user.email", "t@e.st"),
        ("config", "user.name", "tester"),
        ("config", "commit.gpgsign", "false"),
    ):
        subprocess.run(["git", "-C", remote, *args], check=True)
    (Path(remote) / "pages").mkdir(exist_ok=True)
    (Path(remote) / "pages" / "p.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", remote, "add", "-A"], check=True)
    subprocess.run(["git", "-C", remote, "commit", "-qm", "remote page"], check=True)
    subprocess.run(["git", "-C", remote, "push", "-q", "origin", "HEAD"], check=True)

    res = mp.pull_store(store)
    assert res["pulled"] is True

    ahead = subprocess.run(["git", "-C", store, "rev-list", "--count", "@{u}..HEAD"],
                           capture_output=True, text=True, check=True)
    assert ahead.stdout.strip() == "0"
    assert mi.resolve_project(store, cwd=str(repo1))["project"] == "custom-r1"
    assert mi.resolve_project(store, cwd=str(repo2))["project"] == "custom-r2"
    assert [a["name"] for a in mi.attached_stores(store)] == ["team"]


def test_pull_does_not_reset_when_other_unpushed_commit_exists(tmp_path):
    import json
    from pathlib import Path

    _, store = _seed_pull_store(tmp_path)
    reg_path = Path(store) / "registry.json"
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["map"]["/local/r1"] = "r1"
    reg_path.write_text(json.dumps(reg, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["git", "-C", store, "commit", "-am", "reg 1"], check=True)

    (Path(store) / "note.md").write_text("keep me\n", encoding="utf-8")
    subprocess.run(["git", "-C", store, "add", "note.md"], check=True)
    subprocess.run(["git", "-C", store, "commit", "-qm", "add note"], check=True)

    res = mp.pull_store(store)
    assert res["conflict"] is False
    ahead = subprocess.run(["git", "-C", store, "rev-list", "--count", "@{u}..HEAD"],
                           capture_output=True, text=True, check=True)
    assert ahead.stdout.strip() == "2"
    assert (Path(store) / "note.md").exists()


def test_pull_does_not_reset_when_unpushed_commit_changes_overrides(tmp_path):
    import json
    from pathlib import Path

    _, store = _seed_pull_store(tmp_path)
    reg_path = Path(store) / "registry.json"
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["overrides"]["/local/r1"] = "custom-name"
    reg_path.write_text(json.dumps(reg, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["git", "-C", store, "commit", "-am", "override"], check=True)

    mp.pull_store(store)
    ahead = subprocess.run(["git", "-C", store, "rev-list", "--count", "@{u}..HEAD"],
                           capture_output=True, text=True, check=True)
    assert ahead.stdout.strip() == "1"
    shared = json.loads(reg_path.read_text(encoding="utf-8"))
    assert shared["overrides"]["/local/r1"] == "custom-name"


def test_pull_commits_overrides_change_but_moves_map_to_local(tmp_path):
    import json
    from pathlib import Path

    _, store = _seed_pull_store(tmp_path)
    reg_path = Path(store) / "registry.json"
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["overrides"]["/local/r1"] = "custom-name"
    reg["map"]["/local/r1"] = "custom-name"
    reg_path.write_text(json.dumps(reg, indent=2) + "\n", encoding="utf-8")

    mp.pull_store(store)
    shared = json.loads(reg_path.read_text(encoding="utf-8"))
    assert shared["overrides"]["/local/r1"] == "custom-name"
    assert "/local/r1" not in shared["map"]
    local = json.loads((Path(store) / ".okfmem" / "registry.local.json").read_text(encoding="utf-8"))
    assert local["map"]["/local/r1"] == "custom-name"
    st = subprocess.run(["git", "-C", store, "status", "--porcelain"],
                        capture_output=True, text=True, check=True)
    assert st.stdout.strip() == ""


def test_overrides_change_is_committed_and_synced(tmp_path):
    import json
    from pathlib import Path
    import memory_init as mi
    import memory_sync as ms

    origin, store = _seed_pull_store(tmp_path)
    mi.write_registry(
        store,
        {"map": {"/local/only": "only"}, "overrides": {"/local/only": "renamed"}},
        dry_run=False,
    )
    res = ms.sync_store(store, message="update overrides")
    assert res["pushed"] is True

    other = str(tmp_path / "other")
    subprocess.run(["git", "clone", "-q", origin, other], check=True)
    remote_reg = json.loads((Path(other) / "registry.json").read_text(encoding="utf-8"))
    assert remote_reg["overrides"]["/local/only"] == "renamed"
    assert "/local/only" not in remote_reg["map"]
    assert not (Path(other) / ".okfmem" / "registry.local.json").exists()


# --------------------------------------------------------------------------
# Pull health tracking, stale-store notices, and upstream auto-repair (#319)
# --------------------------------------------------------------------------

def test_record_pull_health_success_writes_last_ok_and_clears_failure(tmp_path):
    import json as _json
    from datetime import datetime, timezone

    store = str(tmp_path / "store")
    os.makedirs(store)
    t0 = datetime(2026, 12, 24, 10, 0, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 24, 13, 0, 0, tzinfo=timezone.utc)

    mp.record_pull_health(store, {"offline": True, "reason": "net down\ndetails"}, now=t0)
    health_path = os.path.join(store, ".okfmem", "health.json")
    with open(health_path, encoding="utf-8") as f:
        data = _json.load(f)
    assert data == {
        "last_ok": None,
        "failing_since": "2026-12-24T10:00:00Z",
        "reason": "net down",
    }

    mp.record_pull_health(store, {"pulled": True, "reason": "fast-forwarded."}, now=t1)
    with open(health_path, encoding="utf-8") as f:
        data = _json.load(f)
    assert data == {
        "last_ok": "2026-12-24T12:00:00Z",
        "failing_since": None,
        "reason": None,
    }

    mp.record_pull_health(store, {"up_to_date": True, "reason": "already up to date."}, now=t2)
    with open(health_path, encoding="utf-8") as f:
        data = _json.load(f)
    assert data["last_ok"] == "2026-12-24T13:00:00Z"
    assert data["failing_since"] is None
    assert data["reason"] is None


def test_record_pull_health_preserves_first_failing_since_and_ignores_lock_skip(tmp_path):
    import json as _json
    from datetime import datetime, timezone

    store = str(tmp_path / "store")
    os.makedirs(store)
    t0 = datetime(2026, 12, 24, 10, 0, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 12, 24, 15, 0, 0, tzinfo=timezone.utc)

    mp.record_pull_health(
        store, {"reason": "another okfmem sync/pull holds the lock; skipped."}, now=t0
    )
    health_path = os.path.join(store, ".okfmem", "health.json")
    assert not os.path.exists(health_path)

    mp.record_pull_health(store, {"offline": True, "reason": "first failure"}, now=t0)
    mp.record_pull_health(store, {"offline": True, "reason": "second failure"}, now=t1)
    mp.record_pull_health(
        store, {"reason": "another okfmem sync/pull holds the lock; skipped."}, now=t1
    )

    with open(health_path, encoding="utf-8") as f:
        data = _json.load(f)
    assert data["failing_since"] == "2026-12-24T10:00:00Z"
    assert data["reason"] == "second failure"


def test_stale_store_notice_after_24h_quiet_once_a_day(tmp_path, monkeypatch, capsys):
    import json as _json
    from datetime import datetime, timedelta, timezone

    _origin, store = _seed(tmp_path)
    _git(store, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    failing_since = (datetime.now(timezone.utc) - timedelta(hours=25)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    os.makedirs(os.path.join(store, ".okfmem"), exist_ok=True)
    with open(os.path.join(store, ".okfmem", "health.json"), "w", encoding="utf-8") as f:
        _json.dump({"last_ok": None, "failing_since": failing_since, "reason": "old"}, f)

    monkeypatch.setattr(mp, "pull_attached", lambda *a, **k: [])
    monkeypatch.setattr(mp, "unlinked_repo_notice", lambda *a, **k: None)
    monkeypatch.setattr(mp, "check_inbox_nudge", lambda *a, **k: None)
    monkeypatch.setattr(sys, "argv", ["okfmem", "--quiet", "--store", store])

    with pytest.raises(SystemExit) as exc:
        mp.main()
    assert exc.value.code == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1
    assert "okfmem pull" in out[0]
    assert ("1 day" in out[0] or "25h" in out[0])

    # Second run on the same day is suppressed.
    with pytest.raises(SystemExit) as exc:
        mp.main()
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == ""


def test_stale_store_notice_hook_mode_json(tmp_path, monkeypatch, capsys):
    import io
    import json as _json
    from datetime import datetime, timedelta, timezone

    _origin, store = _seed(tmp_path)
    _git(store, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    failing_since = (datetime.now(timezone.utc) - timedelta(hours=50)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    os.makedirs(os.path.join(store, ".okfmem"), exist_ok=True)
    with open(os.path.join(store, ".okfmem", "health.json"), "w", encoding="utf-8") as f:
        _json.dump({"last_ok": None, "failing_since": failing_since, "reason": "old"}, f)

    monkeypatch.setattr(mp, "pull_attached", lambda *a, **k: [])
    monkeypatch.setattr(mp, "unlinked_repo_notice", lambda *a, **k: None)
    monkeypatch.setattr(mp, "check_inbox_nudge", lambda *a, **k: None)
    monkeypatch.setattr(mp, "record_session_start", lambda *a, **k: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"hook_event_name": "SessionStart", "session_id": "s1"}'))
    monkeypatch.setattr(sys, "argv", ["okfmem", "--quiet", "--store", store])

    with pytest.raises(SystemExit) as exc:
        mp.main()
    assert exc.value.code == 0
    doc = _json.loads(capsys.readouterr().out)
    ctx = doc["hookSpecificOutput"]["additionalContext"]
    sys_msg = doc["systemMessage"]
    assert "2 days" in ctx
    assert "okfmem pull --store" in ctx
    assert "2 days" in sys_msg
    assert "okfmem pull --store" in sys_msg


def test_stale_store_notice_no_remote_once_a_week(tmp_path):
    import json as _json
    from datetime import datetime, timedelta, timezone

    store = str(tmp_path / "local-only")
    os.makedirs(store)
    _git(store, "init", "-q")
    _config(store)
    _commit(store, "a.txt", "1")

    t0 = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
    failing_since = (t0 - timedelta(hours=26)).strftime("%Y-%m-%dT%H:%M:%SZ")
    os.makedirs(os.path.join(store, ".okfmem"), exist_ok=True)
    with open(os.path.join(store, ".okfmem", "health.json"), "w", encoding="utf-8") as f:
        _json.dump(
            {
                "last_ok": None,
                "failing_since": failing_since,
                "reason": "no upstream configured — nothing to pull.",
            },
            f,
        )

    assert mp.stale_store_notice(store, now=t0) is not None
    assert mp.stale_store_notice(store, now=t0 + timedelta(days=2)) is None
    assert mp.stale_store_notice(store, now=t0 + timedelta(days=7)) is not None


def test_pull_sets_upstream_when_remote_branch_shares_history(tmp_path):
    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "adv", "2")
    _git(store, "branch", "--unset-upstream")
    assert _git(store, "rev-parse", "@{u}", check=False).returncode != 0

    res = mp.pull_store(store)
    assert res["pulled"] is True
    assert res["conflict"] is False
    assert _git(store, "rev-parse", "@{u}", check=False).returncode == 0
    with open(os.path.join(store, "a.txt"), encoding="utf-8") as f:
        assert f.read() == "2"


def test_pull_does_not_connect_unrelated_history(tmp_path):
    origin, seeded = _seed(tmp_path)
    branch = _git(seeded, "symbolic-ref", "--short", "HEAD").stdout.strip()

    local = str(tmp_path / "unrelated")
    os.makedirs(local)
    _git(local, "init", "-q", "-b", branch)
    _config(local)
    _commit(local, "b.txt", "unrelated")
    _git(local, "remote", "add", "origin", origin)

    res = mp.pull_store(local)
    assert res["pulled"] is False
    assert res["conflict"] is False
    assert "no upstream" in res["reason"]
    assert _git(local, "rev-parse", "@{u}", check=False).returncode != 0


def test_attached_store_stale_notice_in_own_line(tmp_path, monkeypatch, capsys):
    import json as _json
    from datetime import datetime, timedelta, timezone

    _origin, home = _seed(tmp_path)
    attached_dir = str(tmp_path / "team")
    os.makedirs(os.path.join(attached_dir, ".okfmem"), exist_ok=True)
    failing_since = (datetime.now(timezone.utc) - timedelta(hours=30)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    with open(os.path.join(attached_dir, ".okfmem", "health.json"), "w", encoding="utf-8") as f:
        _json.dump({"last_ok": None, "failing_since": failing_since, "reason": "offline"}, f)

    monkeypatch.setattr(
        mp,
        "pull_attached",
        lambda *a, **k: [
            (
                {"name": "team", "path": attached_dir, "remote": None},
                {
                    "pulled": False,
                    "up_to_date": False,
                    "conflict": False,
                    "offline": True,
                    "auth_failed": False,
                    "reason": "fetch failed",
                },
            )
        ],
    )
    monkeypatch.setattr(mp, "unlinked_repo_notice", lambda *a, **k: None)
    monkeypatch.setattr(mp, "check_inbox_nudge", lambda *a, **k: None)
    monkeypatch.setattr(sys, "argv", ["okfmem", "--quiet", "--store", home])

    with pytest.raises(SystemExit) as exc:
        mp.main()
    assert exc.value.code == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert any("[team]" in line and "okfmem pull --store" in line for line in out)


def test_stale_store_notice_quotes_store_path_with_spaces(tmp_path):
    import json as _json
    from datetime import datetime, timedelta, timezone

    store = str(tmp_path / "team store")
    os.makedirs(os.path.join(store, ".okfmem"), exist_ok=True)
    failing_since = (datetime.now(timezone.utc) - timedelta(hours=30)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    with open(os.path.join(store, ".okfmem", "health.json"), "w", encoding="utf-8") as f:
        _json.dump({"last_ok": None, "failing_since": failing_since, "reason": "offline"}, f)

    notice = mp.stale_store_notice(store)
    assert notice is not None
    assert "okfmem pull --store " in notice
    assert f"'{store}'" in notice or f'"{store}"' in notice


def test_main_ignores_okfmem_dir_in_store_without_gitignore(tmp_path, monkeypatch):
    _origin, store = _seed(tmp_path)
    monkeypatch.setattr(mp, "pull_attached", lambda *a, **k: [])
    monkeypatch.setattr(mp, "unlinked_repo_notice", lambda *a, **k: None)
    monkeypatch.setattr(mp, "check_inbox_nudge", lambda *a, **k: None)
    monkeypatch.setattr(sys, "argv", ["okfmem", "--quiet", "--store", store])

    with pytest.raises(SystemExit) as exc:
        mp.main()
    assert exc.value.code == 0
    assert os.path.isfile(os.path.join(store, ".okfmem", "health.json"))
    assert _git(store, "status", "--porcelain").stdout.strip() == ""


def test_main_skips_empty_attached_path_for_health_and_notice(tmp_path, monkeypatch):
    _origin, home = _seed(tmp_path)
    cwd_dir = tmp_path / "project"
    cwd_dir.mkdir()
    _git(str(cwd_dir), "init", "-q")
    monkeypatch.chdir(cwd_dir)

    monkeypatch.setattr(
        mp,
        "pull_attached",
        lambda *a, **k: [
            (
                {"name": "?", "path": "", "remote": None},
                {
                    "pulled": False,
                    "up_to_date": False,
                    "conflict": False,
                    "offline": False,
                    "auth_failed": False,
                    "reason": "could not read attached stores",
                },
            )
        ],
    )
    monkeypatch.setattr(mp, "unlinked_repo_notice", lambda *a, **k: None)
    monkeypatch.setattr(mp, "check_inbox_nudge", lambda *a, **k: None)
    monkeypatch.setattr(sys, "argv", ["okfmem", "--quiet", "--store", home])

    with pytest.raises(SystemExit) as exc:
        mp.main()
    assert exc.value.code == 0
    assert not (cwd_dir / ".okfmem").exists()


def test_main_handles_non_utf8_exclude_file(tmp_path, monkeypatch):
    _origin, store = _seed(tmp_path)
    excl = os.path.join(store, ".git", "info", "exclude")
    os.makedirs(os.path.dirname(excl), exist_ok=True)
    with open(excl, "wb") as f:
        f.write(b"# caf\xe9\n")

    monkeypatch.setattr(mp, "pull_attached", lambda *a, **k: [])
    monkeypatch.setattr(mp, "unlinked_repo_notice", lambda *a, **k: None)
    monkeypatch.setattr(mp, "check_inbox_nudge", lambda *a, **k: None)
    monkeypatch.setattr(sys, "argv", ["okfmem", "--quiet", "--store", store])

    with pytest.raises(SystemExit) as exc:
        mp.main()
    assert exc.value.code == 0
    assert os.path.isfile(os.path.join(store, ".okfmem", "health.json"))
    with open(excl, "rb") as f:
        raw = f.read()
    assert b"# caf\xe9\n" in raw
    assert b".okfmem/" in raw.splitlines()


def test_stale_store_notice_concurrent_calls_emit_once(tmp_path):
    import concurrent.futures
    import json as _json
    import threading
    from datetime import datetime, timedelta, timezone

    store = str(tmp_path / "concurrent")
    os.makedirs(os.path.join(store, ".okfmem"), exist_ok=True)
    t0 = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
    failing_since = (t0 - timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(os.path.join(store, ".okfmem", "health.json"), "w", encoding="utf-8") as f:
        _json.dump({"last_ok": None, "failing_since": failing_since, "reason": "offline"}, f)

    barrier = threading.Barrier(4)

    def _call():
        barrier.wait()
        return mp.stale_store_notice(store, now=t0)

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(lambda _: _call(), range(4)))
    emitted = [r for r in results if r is not None]
    assert len(emitted) == 1


def test_quote_store_arg_windows_always_double_quoted():
    assert mp._quote_store_arg(r"C:\Stores\R&D", is_windows=True) == r'"C:\Stores\R&D"'
    assert mp._quote_store_arg(r"C:\Stores\team store", is_windows=True) == r'"C:\Stores\team store"'


def _dead_pid():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def _current_branch(repo):
    return _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()


def _write_bound_marker(store, pid):
    import json
    rebase_dir = os.path.join(store, ".git", "rebase-merge")
    with open(os.path.join(rebase_dir, "orig-head"), encoding="utf-8") as f:
        orig_head = f.read().strip()
    with open(os.path.join(rebase_dir, "head-name"), encoding="utf-8") as f:
        head_name = f.read().strip()
    marker = os.path.join(store, ".git", "okfmem-rebase")
    with open(marker, "w", encoding="utf-8") as f:
        f.write(f"{pid}\n")
        f.write(json.dumps({"orig_head": orig_head, "head_name": head_name, "onto": None}) + "\n")
    return marker


@pytest.mark.os_real
def test_stale_index_lock_removed_and_pull_exits_zero(tmp_path, monkeypatch):
    import time
    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "adv", "2")
    lock = os.path.join(store, ".git", "index.lock")
    with open(lock, "w", encoding="utf-8") as f:
        f.write("")
    old = time.time() - 7200
    os.utime(lock, (old, old))

    monkeypatch.setattr(sys, "stdin", open(os.devnull, "r", encoding="utf-8"))
    monkeypatch.setattr(sys, "argv", ["memory_pull", "--quiet", "--no-views",
                                      "--store", store])
    with pytest.raises(SystemExit) as exc:
        mp.main()
    assert exc.value.code == 0
    assert not os.path.exists(lock)
    with open(os.path.join(store, "a.txt"), encoding="utf-8") as f:
        assert f.read() == "2"


@pytest.mark.os_real
def test_stale_refs_lock_removed_and_pull_succeeds(tmp_path):
    import time
    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "adv", "2")
    branch = _current_branch(store)
    lock = os.path.join(store, ".git", "refs", "remotes", "origin", f"{branch}.lock")
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    with open(lock, "w", encoding="utf-8") as f:
        f.write("")
    old = time.time() - 7200
    os.utime(lock, (old, old))

    res = mp.pull_store(store)
    assert res["pulled"] is True
    assert res["conflict"] is False
    assert not os.path.exists(lock)
    with open(os.path.join(store, "a.txt"), encoding="utf-8") as f:
        assert f.read() == "2"


@pytest.mark.os_real
def test_young_index_lock_stays_and_reason_names_lock_not_conflict(tmp_path):
    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "adv", "2")
    lock = os.path.join(store, ".git", "index.lock")
    with open(lock, "w", encoding="utf-8") as f:
        f.write("")

    res = mp.pull_store(store)
    assert os.path.exists(lock)
    assert res["pulled"] is False
    assert res["conflict"] is False
    assert "index.lock" in res["reason"]
    assert "conflict" not in res["reason"].lower()


@pytest.mark.os_real
def test_abandoned_okfmem_rebase_dead_pid_aborted_and_pull_continues(
    tmp_path, start_mid_rebase
):
    import time
    import memory_sync as ms

    origin, store = _seed(tmp_path)
    _commit(store, "b.txt", "1")
    _git(store, "push", "-q", "origin", "HEAD")
    _advance_remote(tmp_path, origin, "adv", "remote", fname="c.txt")
    _commit(store, "d.txt", "local")
    with open(os.path.join(store, "b.txt"), "w", encoding="utf-8") as f:
        f.write("wip")

    start_mid_rebase(store, reflog_action=ms._REBASE_REFLOG_ACTION)
    assert mp._rebase_in_progress(store)
    marker = _write_bound_marker(store, _dead_pid())
    if os.name == "nt":
        old = time.time() - ms.LOCK_STALE_SECONDS - 60
        os.utime(marker, (old, old))
        os.utime(os.path.join(store, ".git", "rebase-merge", "orig-head"), (old, old))

    res = mp.pull_store(store)
    assert res["pulled"] is True
    assert res["conflict"] is False
    assert not mp._rebase_in_progress(store)
    assert not os.path.exists(marker)
    with open(os.path.join(store, "b.txt"), encoding="utf-8") as f:
        assert f.read() == "wip"
    with open(os.path.join(store, "c.txt"), encoding="utf-8") as f:
        assert f.read() == "remote"


@pytest.mark.os_real
def test_abandoned_okfmem_rebase_windows_age_fallback(
    tmp_path, monkeypatch, start_mid_rebase
):
    import time
    import memory_sync as ms

    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "adv", "remote", fname="c.txt")
    _commit(store, "d.txt", "local")
    start_mid_rebase(store, reflog_action=ms._REBASE_REFLOG_ACTION)
    assert mp._rebase_in_progress(store)

    marker = _write_bound_marker(store, 12345)
    monkeypatch.setattr(ms, "_pid_alive", lambda _pid: None)

    young = mp.pull_store(store)
    assert young["pulled"] is False
    assert "rebase is already in progress" in young["reason"]
    assert mp._rebase_in_progress(store)

    old = time.time() - ms.LOCK_STALE_SECONDS - 60
    os.utime(marker, (old, old))
    os.utime(os.path.join(store, ".git", "rebase-merge", "orig-head"), (old, old))
    res = mp.pull_store(store)
    assert res["pulled"] is True
    assert not mp._rebase_in_progress(store)


@pytest.mark.os_real
def test_rebase_without_marker_is_left_alone(tmp_path, start_mid_rebase):
    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "adv", "remote", fname="c.txt")
    _commit(store, "d.txt", "local")
    start_mid_rebase(store)
    assert mp._rebase_in_progress(store)

    res = mp.pull_store(store)
    assert res["pulled"] is False
    assert res["conflict"] is False
    assert "rebase is already in progress" in res["reason"]
    assert mp._rebase_in_progress(store)


@pytest.mark.os_real
def test_orphan_marker_does_not_abort_later_manual_rebase(
    tmp_path, monkeypatch, start_mid_rebase
):
    import memory_sync as ms

    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "adv", "remote", fname="c.txt")
    _commit(store, "d.txt", "local")

    ms._write_rebase_marker(store)
    monkeypatch.setattr(ms, "_pid_alive", lambda _pid: False)

    start_mid_rebase(store)
    assert mp._rebase_in_progress(store)
    with open(os.path.join(store, "d.txt"), "w", encoding="utf-8") as f:
        f.write("uncommitted manual resolution")

    res = mp.pull_store(store)
    assert res["pulled"] is False
    assert "rebase is already in progress" in res["reason"]
    assert mp._rebase_in_progress(store)
    with open(os.path.join(store, "d.txt"), encoding="utf-8") as f:
        assert f.read() == "uncommitted manual resolution"


@pytest.mark.os_real
def test_pull_keeps_marker_when_abort_is_blocked_by_index_lock(
    tmp_path, monkeypatch
):
    import time
    import memory_sync as ms

    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "remote", "REMOTE", fname="a.txt")
    _commit(store, "a.txt", "LOCAL")

    real_safe_git = mp._safe_git
    lock = os.path.join(store, ".git", "index.lock")

    def locking_safe_git(s, *args, **kwargs):
        if args[:2] == ("rebase", "--abort"):
            with open(lock, "w", encoding="utf-8") as f:
                f.write("")
        return real_safe_git(s, *args, **kwargs)

    monkeypatch.setattr(mp, "_safe_git", locking_safe_git)
    res = mp.pull_store(store)
    assert res["conflict"] is True
    assert mp._rebase_in_progress(store)
    marker = ms._rebase_marker_path(store)
    assert os.path.exists(marker)

    os.remove(lock)
    monkeypatch.setattr(mp, "_safe_git", real_safe_git)
    monkeypatch.setattr(ms, "_pid_alive", lambda _pid: False)
    if os.name == "nt":
        old = time.time() - ms.LOCK_STALE_SECONDS - 60
        os.utime(marker, (old, old))
        os.utime(os.path.join(store, ".git", "rebase-merge", "orig-head"), (old, old))

    retry = mp.pull_store(store)
    assert retry["conflict"] is True
    assert not mp._rebase_in_progress(store)
    assert not os.path.exists(marker)


@pytest.mark.os_real
def test_pull_writes_and_clears_rebase_marker_on_normal_rebase(
    tmp_path, monkeypatch
):
    import json
    import memory_sync as ms

    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "remote", "2", fname="b.txt")
    _commit(store, "c.txt", "local")

    real_safe_git = mp._safe_git
    seen = []

    def spying_safe_git(s, *args, **kwargs):
        if "pull" in args and "--rebase" in args:
            marker = ms._rebase_marker_path(s)
            assert os.path.exists(marker)
            lines = open(marker, encoding="utf-8").read().splitlines()
            meta = json.loads(lines[1])
            assert meta["orig_head"]
            assert meta["head_name"]
            seen.append(meta)
        return real_safe_git(s, *args, **kwargs)

    monkeypatch.setattr(mp, "_safe_git", spying_safe_git)
    res = mp.pull_store(store)
    assert res["pulled"] is True
    assert len(seen) == 1
    assert not os.path.exists(ms._rebase_marker_path(store))


@pytest.mark.os_real
def test_abandoned_okfmem_rebase_past_50_reflog_entries_is_recovered(
    tmp_path, monkeypatch, start_mid_rebase
):
    import time
    import memory_sync as ms

    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "adv", "remote", fname="c.txt")
    _commit(store, "d.txt", "local")
    start_mid_rebase(store, reflog_action=ms._REBASE_REFLOG_ACTION)
    assert mp._rebase_in_progress(store)

    for i in range(55):
        _git(store, "commit", "--allow-empty", "-qm", f"step {i}")

    marker = _write_bound_marker(store, 99999999)
    monkeypatch.setattr(ms, "_pid_alive", lambda _pid: False)
    if os.name == "nt":
        old = time.time() - ms.LOCK_STALE_SECONDS - 60
        os.utime(marker, (old, old))
        os.utime(os.path.join(store, ".git", "rebase-merge", "orig-head"), (old, old))

    reflog = _git(store, "log", "-g", "--format=%gs", "HEAD").stdout.splitlines()
    start_idx = next(
        i for i, entry in enumerate(reflog)
        if entry.startswith(f"{ms._REBASE_REFLOG_ACTION} (start):")
    )
    assert start_idx > 50, f"expected start entry past 50, got {start_idx}"

    res = mp.pull_store(store)
    assert res["pulled"] is True
    assert not mp._rebase_in_progress(store)
    assert os.path.exists(os.path.join(store, "c.txt"))
    assert os.path.exists(os.path.join(store, "d.txt"))


@pytest.mark.os_real
def test_real_content_conflict_still_exits_one(tmp_path, monkeypatch):
    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "remote", "REMOTE", fname="a.txt")
    _commit(store, "a.txt", "LOCAL")

    monkeypatch.setattr(sys, "stdin", open(os.devnull, "r", encoding="utf-8"))
    monkeypatch.setattr(sys, "argv", ["memory_pull", "--quiet", "--no-views",
                                      "--store", store])
    with pytest.raises(SystemExit) as exc:
        mp.main()
    assert exc.value.code == 1
