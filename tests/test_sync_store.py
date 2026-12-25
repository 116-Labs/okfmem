"""Unit coverage for the #26 pull-before-commit reorder in memory_sync.sync_store.

Mirrors tests/test_pull.py's real-repo-no-network approach: throwaway bare
"remotes" plus real git clones, so the fail-open + no-op + pre-commit-rebase
contract is locked in rather than only smoke-verified by hand.
"""
import os
import shutil
import subprocess

import pytest

import memory_sync as ms

pytestmark = pytest.mark.skipif(shutil.which("git") is None,
                                reason="git binary not available")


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
    """Bare origin + a `store` clone that tracks it and is up to date.

    Ships a `.gitignore` for `.okfmem-sync.lock` — a real okfmem-store repo
    ignores its own sync lockfile; without this, `add -A` inside sync_store
    would pick up the lockfile that's still open mid-sync as a spurious
    tracked change."""
    origin = _bare(tmp_path)
    store = _clone(origin, str(tmp_path / "store"))
    _commit(store, ".gitignore", ".okfmem-sync.lock\n")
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
# clean no-op: nothing local changed, nothing remote-ahead
# --------------------------------------------------------------------------

def test_noop_when_nothing_changed_and_not_remote_ahead(tmp_path):
    _origin, store = _seed(tmp_path)
    res = ms.sync_store(store, "msg")
    assert res["committed"] is False
    assert res["pushed"] is False
    assert res["conflict"] is False
    assert res["reason"] == "no changes to commit."
    # No empty commit was created, no rebase happened.
    log = _git(store, "log", "--oneline")
    assert len(log.stdout.strip().splitlines()) == 2  # gitignore, a.txt seed


# --------------------------------------------------------------------------
# pull-before-commit: remote changes are folded in before the local commit
# --------------------------------------------------------------------------

def test_remote_changes_integrated_before_local_commit(tmp_path):
    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "adv", "2")  # origin moves ahead

    with open(os.path.join(store, "b.txt"), "w", encoding="utf-8") as f:
        f.write("new local file")

    res = ms.sync_store(store, "local change")
    assert res["conflict"] is False
    assert res["committed"] is True
    assert res["pushed"] is True

    # Remote's change landed (rebase folded it in before our commit).
    with open(os.path.join(store, "a.txt"), encoding="utf-8") as f:
        assert f.read() == "2"
    # Our local addition also made it through.
    assert os.path.exists(os.path.join(store, "b.txt"))

    # The local commit is a normal descendant of origin's advance — not a
    # replay-on-top produced by a POST-commit rebase.
    log = _git(store, "log", "--oneline")
    assert len(log.stdout.strip().splitlines()) == 4  # gitignore, seed, remote advance, ours


def test_pre_commit_rebase_conflict_aborts_and_commits_nothing(tmp_path):
    origin, store = _seed(tmp_path)
    # Remote changes a.txt; local also stages a conflicting edit to a.txt
    # (uncommitted — this is the realistic okfmem-save shape: new/edited
    # pages sitting in the working tree when sync runs).
    _advance_remote(tmp_path, origin, "remote", "REMOTE")
    with open(os.path.join(store, "a.txt"), "w", encoding="utf-8") as f:
        f.write("LOCAL")

    res = ms.sync_store(store, "conflicting change")
    assert res["conflict"] is True
    assert res["committed"] is False
    assert res["pushed"] is False
    # Rebase aborted -> not left mid-rebase.
    assert not ms._rebase_in_progress(store)
    # Local edit survived the aborted autostash (nothing lost).
    with open(os.path.join(store, "a.txt"), encoding="utf-8") as f:
        assert f.read() == "LOCAL"


def test_preexisting_rebase_in_progress_bails_without_committing(tmp_path):
    """A human (or another session) is mid hand-resolve — `.git/rebase-merge`
    present, conflict markers in the tree. sync_store must bail BEFORE any
    add/commit/push, fail-open, and never stage marker text as resolved.
    Regression: the `_rebase_in_progress` guard used to gate only the pull
    sub-step, so add -A/commit ran anyway and committed markers on a detached
    HEAD reporting success."""
    origin, store = _seed(tmp_path)
    # Local COMMIT that conflicts with an incoming remote commit, so a manual
    # rebase stops mid-flight with conflict markers left in the tree.
    _commit(store, "a.txt", "LOCAL")
    _advance_remote(tmp_path, origin, "remote", "REMOTE")
    _git(store, "fetch", "-q")
    _git(store, "rebase", "@{u}", check=False)  # conflicts, leaves rebase-merge
    assert ms._rebase_in_progress(store)  # precondition
    with open(os.path.join(store, "a.txt"), encoding="utf-8") as f:
        assert "<<<<<<<" in f.read()  # markers present before the call

    res = ms.sync_store(store, "auto save")

    # Bailed fail-open: nothing committed, not flagged as this call's conflict.
    assert res["committed"] is False
    assert res["sha"] is None
    assert res["pushed"] is False
    assert "rebase is already in progress" in res["reason"]
    # The human's in-progress rebase is left exactly as it was.
    assert ms._rebase_in_progress(store)
    # Marker text was neither resolved-away nor committed.
    with open(os.path.join(store, "a.txt"), encoding="utf-8") as f:
        assert "<<<<<<<" in f.read()
    assert "auto save" not in _git(store, "log", "--oneline", "--all").stdout


# --------------------------------------------------------------------------
# fail-open: offline / no-upstream never blocks the commit
# --------------------------------------------------------------------------

def test_offline_fetch_failure_still_commits_locally(tmp_path):
    repo = str(tmp_path / "repo")
    os.makedirs(repo)
    _git(repo, "init", "-q")
    _config(repo)
    _commit(repo, "a.txt", "1")
    _git(repo, "remote", "add", "origin", str(tmp_path / "does-not-exist.git"))

    with open(os.path.join(repo, "b.txt"), "w", encoding="utf-8") as f:
        f.write("wip")

    res = ms.sync_store(repo, "offline commit", do_push=True)
    assert res["conflict"] is False
    assert res["committed"] is True
    # push will fail (dead remote) but that must not be reported as a conflict.
    assert res["pushed"] is False
    assert res["push_error"] is not None


def test_no_upstream_configured_still_commits(tmp_path):
    origin = _bare(tmp_path)
    repo = str(tmp_path / "repo")
    os.makedirs(repo)
    _git(repo, "init", "-q")
    _config(repo)
    _commit(repo, "a.txt", "1")
    _git(repo, "remote", "add", "origin", origin)  # fetchable, no @{u} set

    with open(os.path.join(repo, "b.txt"), "w", encoding="utf-8") as f:
        f.write("wip")

    res = ms.sync_store(repo, "no-upstream commit", do_push=False)
    assert res["conflict"] is False
    assert res["committed"] is True


# --------------------------------------------------------------------------
# do_pull=False / do_push=False must still behave correctly
# --------------------------------------------------------------------------

def test_do_pull_false_skips_rebase_but_still_pushes(tmp_path):
    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "adv", "2")

    with open(os.path.join(store, "b.txt"), "w", encoding="utf-8") as f:
        f.write("wip")

    res = ms.sync_store(store, "no pull", do_pull=False)
    # No pre-commit rebase happened, so origin's advance is NOT in our tree...
    with open(os.path.join(store, "a.txt"), encoding="utf-8") as f:
        assert f.read() == "1"
    assert res["committed"] is True
    # ...and push is rejected (non-fast-forward) rather than silently forced.
    assert res["pushed"] is False
    assert res["push_error"] is not None


def test_do_push_false_is_fully_offline_local_commit_only(tmp_path):
    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "adv", "2")

    with open(os.path.join(store, "b.txt"), "w", encoding="utf-8") as f:
        f.write("wip")

    res = ms.sync_store(store, "local only", do_push=False)
    assert res["committed"] is True
    assert res["pushed"] is False
    assert res["push_error"] is None
    assert res["conflict"] is False
    # No network touched -> origin's advance still not integrated.
    with open(os.path.join(store, "a.txt"), encoding="utf-8") as f:
        assert f.read() == "1"


def test_sync_moves_differing_untracked_blocker_without_committing_it(tmp_path):
    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "adv", "theirs", fname="state.md")

    with open(os.path.join(store, "state.md"), "w", encoding="utf-8") as f:
        f.write("mine")
    with open(os.path.join(store, "local.txt"), "w", encoding="utf-8") as f:
        f.write("keep")

    res = ms.sync_store(store, "sync local")
    assert res["conflict"] is False
    assert res["committed"] is True
    assert res["pushed"] is True
    stamps = os.listdir(os.path.join(store, ".okfmem", "displaced"))
    assert len(stamps) == 1
    assert f".okfmem/displaced/{stamps[0]}" in res["reason"]
    with open(os.path.join(store, ".okfmem", "displaced", stamps[0], "state.md"), encoding="utf-8") as f:
        assert f.read() == "mine"
    with open(os.path.join(store, "state.md"), encoding="utf-8") as f:
        assert f.read() == "theirs"
    assert _git(store, "ls-files", "--", ".okfmem").stdout.strip() == ""


def test_sync_pushes_changed_page_with_ignored_local_registry(tmp_path):
    origin, store = _seed(tmp_path)
    _commit(store, ".gitignore", ".okfmem-sync.lock\n.okfmem/\n")
    _commit(store, "pages/demo.md", "# Original\n")
    _git(store, "push", "-q", "origin", "HEAD")
    local_dir = tmp_path / "store" / ".okfmem"
    local_dir.mkdir()
    registry = local_dir / "registry.local.json"
    registry.write_text("{}", encoding="utf-8")
    page = tmp_path / "store" / "pages" / "demo.md"
    page.write_text("# Updated\n", encoding="utf-8")

    res = ms.sync_store(store, "update page")

    assert res["committed"] is True, res["reason"]
    assert res["pushed"] is True, res["push_error"]
    assert _git(origin, "show", "HEAD:pages/demo.md").stdout == "# Updated\n"
    assert _git(store, "ls-files", "--", ".okfmem").stdout == ""
    assert registry.read_text(encoding="utf-8") == "{}"


def test_sync_replaces_stub_state_blocker(tmp_path):
    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "adv", "real state\n", fname="state/demo.md")

    os.makedirs(os.path.join(store, "state"), exist_ok=True)
    with open(os.path.join(store, "state", "demo.md"), "w", encoding="utf-8") as f:
        f.write(
            "---\n"
            "name: demo-state\n"
            "description: Active-state snapshot for demo\n"
            "type: state\n"
            "modified: 2026-12-24\n"
            "---\n\n"
            "# STATE — demo\n\n"
        )
    with open(os.path.join(store, "local.txt"), "w", encoding="utf-8") as f:
        f.write("keep")

    res = ms.sync_store(store, "sync local")
    assert res["conflict"] is False
    assert res["committed"] is True
    assert res["pushed"] is True
    with open(os.path.join(store, "state", "demo.md"), encoding="utf-8") as f:
        assert f.read() == "real state\n"
    assert not os.path.exists(os.path.join(store, ".okfmem", "displaced"))


def test_sync_mid_rebase_skips_blocker_check(tmp_path, monkeypatch):
    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "adv", "theirs", fname="state.md")
    mine = os.path.join(store, "state.md")
    with open(mine, "w", encoding="utf-8") as f:
        f.write("mine")

    monkeypatch.setattr(ms, "_rebase_in_progress", lambda _store: True)
    res = ms.sync_store(store, "sync local")
    assert res["committed"] is False
    assert "rebase is already in progress" in res["reason"]
    assert os.path.exists(mine)
    assert not os.path.exists(os.path.join(store, ".okfmem", "displaced"))


# --------------------------------------------------------------------------
# push-race retry (#324)
# --------------------------------------------------------------------------

def test_push_race_retries_and_lands_both_commits(tmp_path, monkeypatch):
    origin, store = _seed(tmp_path)
    with open(os.path.join(store, "b.txt"), "w", encoding="utf-8") as f:
        f.write("local")

    real_git = ms._git
    push_calls = []

    def spy_git(repo, *args, **kwargs):
        if "push" in args:
            push_calls.append(args)
            if len(push_calls) == 1:
                _advance_remote(tmp_path, origin, "racer", "remote", fname="other.txt")
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr(ms, "_git", spy_git)
    monkeypatch.setattr(ms.time, "sleep", lambda _s: None)

    res = ms.sync_store(store, "local save")
    assert res["committed"] is True
    assert res["pushed"] is True
    assert res["push_error"] is None
    assert res["conflict"] is False
    assert len(push_calls) == 2

    verify = _clone(origin, str(tmp_path / "verify"))
    with open(os.path.join(verify, "b.txt"), encoding="utf-8") as f:
        assert f.read() == "local"
    with open(os.path.join(verify, "other.txt"), encoding="utf-8") as f:
        assert f.read() == "remote"


def test_push_race_stops_after_three_lost_races(tmp_path, monkeypatch):
    origin, store = _seed(tmp_path)
    with open(os.path.join(store, "b.txt"), "w", encoding="utf-8") as f:
        f.write("local")

    real_git = ms._git
    push_calls = []

    def spy_git(repo, *args, **kwargs):
        if "push" in args:
            n = len(push_calls) + 1
            push_calls.append(args)
            _advance_remote(tmp_path, origin, f"racer-{n}", str(n), fname=f"r{n}.txt")
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr(ms, "_git", spy_git)
    monkeypatch.setattr(ms.time, "sleep", lambda _s: None)

    res = ms.sync_store(store, "local save")
    assert res["committed"] is True
    assert res["pushed"] is False
    assert res["push_error"] is not None
    assert res["conflict"] is False
    assert len(push_calls) == 3
    assert "local save" in _git(store, "log", "--oneline").stdout
    assert os.path.exists(os.path.join(store, "b.txt"))


def test_push_refused_without_upstream_move_tried_once(tmp_path, monkeypatch):
    _origin, store = _seed(tmp_path)
    with open(os.path.join(store, "b.txt"), "w", encoding="utf-8") as f:
        f.write("local")

    real_git = ms._git
    push_calls = []

    def spy_git(repo, *args, **kwargs):
        if "push" in args:
            push_calls.append(args)
            return subprocess.CompletedProcess(
                ["git", *args], 1, stdout="", stderr="remote: hook rejected\n"
            )
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr(ms, "_git", spy_git)
    monkeypatch.setattr(ms.time, "sleep", lambda _s: None)

    res = ms.sync_store(store, "local save")
    assert res["committed"] is True
    assert res["pushed"] is False
    assert res["push_error"] is not None
    assert len(push_calls) == 1


def test_push_race_content_conflict_keeps_commit_and_aborts_rebase(tmp_path, monkeypatch):
    origin, store = _seed(tmp_path)
    with open(os.path.join(store, "a.txt"), "w", encoding="utf-8") as f:
        f.write("LOCAL")

    real_git = ms._git
    push_calls = []

    def spy_git(repo, *args, **kwargs):
        if "push" in args:
            push_calls.append(args)
            if len(push_calls) == 1:
                _advance_remote(tmp_path, origin, "conflict", "REMOTE", fname="a.txt")
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr(ms, "_git", spy_git)
    monkeypatch.setattr(ms.time, "sleep", lambda _s: None)

    res = ms.sync_store(store, "local conflict")
    assert res["committed"] is True
    assert res["pushed"] is False
    assert res["conflict"] is True
    assert not ms._rebase_in_progress(store)
    assert _git(store, "log", "-1", "--pretty=%s").stdout.strip() == "local conflict"
    assert "conflict" in res["reason"].lower()


def test_push_race_autoresolves_state_conflict_and_pushes(tmp_path, monkeypatch):
    origin, store = _seed(tmp_path)
    state_rel = os.path.join("projects", "demo", "STATE.md")
    _commit(
        store,
        state_rel,
        "---\nname: demo-state\ntype: state\nmodified: 2026-12-24T10:00:00Z\n---\nseed\n",
    )
    _git(store, "push", "-q", "origin", "HEAD")

    with open(os.path.join(store, state_rel), "w", encoding="utf-8") as f:
        f.write("---\nname: demo-state\ntype: state\nmodified: 2026-12-24T12:00:00Z\n---\nlocal\n")

    real_git = ms._git
    push_calls = []

    def spy_git(repo, *args, **kwargs):
        if "push" in args:
            push_calls.append(args)
            if len(push_calls) == 1:
                _advance_remote(
                    tmp_path,
                    origin,
                    "state-racer",
                    "---\nname: demo-state\ntype: state\nmodified: 2026-12-24T11:00:00Z\n---\nremote\n",
                    fname=state_rel,
                )
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr(ms, "_git", spy_git)
    monkeypatch.setattr(ms.time, "sleep", lambda _s: None)

    res = ms.sync_store(store, "state save")
    assert res["committed"] is True
    assert res["pushed"] is True
    assert res["conflict"] is False
    assert res["push_error"] is None
    with open(os.path.join(store, state_rel), encoding="utf-8") as f:
        assert "local\n" in f.read()


def test_no_push_cli_makes_no_network_call(tmp_path, monkeypatch):
    _origin, store = _seed(tmp_path)
    with open(os.path.join(store, "b.txt"), "w", encoding="utf-8") as f:
        f.write("offline")

    real_git = ms._git
    git_calls = []

    def spy_git(repo, *args, **kwargs):
        git_calls.append(args)
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr(ms, "_git", spy_git)
    monkeypatch.setattr(ms.sys, "argv", ["okfmem sync", "--store", store, "-m", "offline", "--no-push"])

    with pytest.raises(SystemExit) as exc:
        ms.main()
    assert exc.value.code == 0
    assert not any("fetch" in args or "push" in args for args in git_calls)


def test_push_never_uses_force_flags(tmp_path, monkeypatch):
    origin, store = _seed(tmp_path)
    with open(os.path.join(store, "b.txt"), "w", encoding="utf-8") as f:
        f.write("local")

    real_git = ms._git
    push_calls = []

    def spy_git(repo, *args, **kwargs):
        if "push" in args:
            push_calls.append(args)
            if len(push_calls) == 1:
                _advance_remote(tmp_path, origin, "racer", "remote", fname="other.txt")
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr(ms, "_git", spy_git)
    monkeypatch.setattr(ms.time, "sleep", lambda _s: None)

    res = ms.sync_store(store, "local save")
    assert res["pushed"] is True
    assert len(push_calls) == 2
    for args in push_calls:
        assert "--force" not in args
        assert "--force-with-lease" not in args
        assert "-f" not in args


@pytest.mark.os_real
def test_sync_clears_stale_locks_before_staging(tmp_path):
    import time
    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "adv", "2")
    branch = _git(store, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    locks = [
        os.path.join(store, ".git", "index.lock"),
        os.path.join(store, ".git", "refs", "remotes", "origin", f"{branch}.lock"),
    ]
    old = time.time() - 7200
    for lock in locks:
        os.makedirs(os.path.dirname(lock), exist_ok=True)
        with open(lock, "w", encoding="utf-8") as f:
            f.write("")
        os.utime(lock, (old, old))

    with open(os.path.join(store, "b.txt"), "w", encoding="utf-8") as f:
        f.write("wip")

    res = ms.sync_store(store, "sync after stale locks")
    assert res["conflict"] is False
    assert res["committed"] is True
    assert res["pushed"] is True
    for lock in locks:
        assert not os.path.exists(lock)
    with open(os.path.join(store, "a.txt"), encoding="utf-8") as f:
        assert f.read() == "2"


@pytest.mark.os_real
def test_sync_aborts_abandoned_okfmem_rebase_before_staging(
    tmp_path, start_mid_rebase
):
    import json
    import sys
    import time

    origin, store = _seed(tmp_path)
    _commit(store, "b.txt", "1")
    _git(store, "push", "-q", "origin", "HEAD")
    _advance_remote(tmp_path, origin, "adv", "remote", fname="c.txt")
    _commit(store, "d.txt", "local")
    with open(os.path.join(store, "b.txt"), "w", encoding="utf-8") as f:
        f.write("wip")

    start_mid_rebase(store, reflog_action=ms._REBASE_REFLOG_ACTION)
    assert ms._rebase_in_progress(store)

    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    rebase_dir = os.path.join(store, ".git", "rebase-merge")
    with open(os.path.join(rebase_dir, "orig-head"), encoding="utf-8") as f:
        orig_head = f.read().strip()
    with open(os.path.join(rebase_dir, "head-name"), encoding="utf-8") as f:
        head_name = f.read().strip()
    marker = os.path.join(store, ".git", "okfmem-rebase")
    with open(marker, "w", encoding="utf-8") as f:
        f.write(f"{p.pid}\n")
        f.write(json.dumps({"orig_head": orig_head, "head_name": head_name, "onto": None}) + "\n")
    if os.name == "nt":
        old = time.time() - ms.LOCK_STALE_SECONDS - 60
        os.utime(marker, (old, old))
        os.utime(os.path.join(store, ".git", "rebase-merge", "orig-head"), (old, old))

    res = ms.sync_store(store, "sync after abandoned rebase")
    assert res["conflict"] is False
    assert res["committed"] is True
    assert res["pushed"] is True
    assert not ms._rebase_in_progress(store)
    assert not os.path.exists(marker)
    with open(os.path.join(store, "b.txt"), encoding="utf-8") as f:
        assert f.read() == "wip"
    with open(os.path.join(store, "c.txt"), encoding="utf-8") as f:
        assert f.read() == "remote"


@pytest.mark.os_real
def test_sync_keeps_marker_when_abort_is_blocked_by_index_lock(
    tmp_path, monkeypatch
):
    import time

    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "remote", "REMOTE", fname="a.txt")
    _commit(store, "a.txt", "LOCAL")

    real_git = ms._git
    lock = os.path.join(store, ".git", "index.lock")

    def locking_git(s, *args, **kwargs):
        if args == ("rebase", "--abort"):
            with open(lock, "w", encoding="utf-8") as f:
                f.write("")
        return real_git(s, *args, **kwargs)

    monkeypatch.setattr(ms, "_git", locking_git)
    res = ms.sync_store(store, "sync conflict")
    assert res["conflict"] is True
    assert ms._rebase_in_progress(store)
    marker = ms._rebase_marker_path(store)
    assert os.path.exists(marker)

    os.remove(lock)
    monkeypatch.setattr(ms, "_git", real_git)
    monkeypatch.setattr(ms, "_pid_alive", lambda _pid: False)
    if os.name == "nt":
        old = time.time() - ms.LOCK_STALE_SECONDS - 60
        os.utime(marker, (old, old))
        os.utime(os.path.join(store, ".git", "rebase-merge", "orig-head"), (old, old))

    retry = ms.sync_store(store, "sync retry")
    assert retry["conflict"] is True
    assert not ms._rebase_in_progress(store)
    assert not os.path.exists(marker)


@pytest.mark.os_real
def test_sync_writes_and_clears_rebase_marker_on_normal_rebase(
    tmp_path, monkeypatch
):
    import json

    origin, store = _seed(tmp_path)
    _advance_remote(tmp_path, origin, "remote", "2", fname="b.txt")
    _commit(store, "c.txt", "local")

    real_git = ms._git
    seen = []

    def spying_git(s, *args, **kwargs):
        if args[:1] == ("rebase",) and "--autostash" in args:
            marker = ms._rebase_marker_path(s)
            assert os.path.exists(marker)
            lines = open(marker, encoding="utf-8").read().splitlines()
            meta = json.loads(lines[1])
            assert meta["orig_head"]
            assert meta["head_name"]
            assert meta["onto"]
            seen.append(meta)
        return real_git(s, *args, **kwargs)

    monkeypatch.setattr(ms, "_git", spying_git)
    res = ms.sync_store(store, "sync normal rebase")
    assert res["conflict"] is False
    assert res["pushed"] is True
    assert len(seen) == 1
    assert not os.path.exists(ms._rebase_marker_path(store))
