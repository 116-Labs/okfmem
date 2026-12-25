"""Tests for okfmem doctor (memory_doctor.py)."""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import memory_consolidate as mc
import memory_doctor as md
import memory_init as mi
import memory_pull as mp
import memory_sync as ms
import memory_update as mu

REPO_ROOT = Path(__file__).resolve().parent.parent


def _git(repo, *args, env=None):
    run_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if env:
        run_env.update(env)
    r = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, env=run_env,
    )
    assert r.returncode == 0, f"git {' '.join(args)} failed: {r.stderr}"
    return r.stdout.strip()


def _init_git_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.com")


def _write_page(store, slug, labels="[repo:demo]", extra_fm=""):
    pages = store / "pages"
    pages.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"name: {slug}", f"description: Page {slug}", "type: concept"]
    if labels is not None:
        lines.append(f"labels: {labels}")
    if extra_fm:
        lines.append(extra_fm)
    lines.extend(["---", "", f"# {slug}", "", "Body text.", ""])
    p = pages / f"{slug}.md"
    p.write_text("\n".join(lines), encoding="utf-8")
    return p


def _make_healthy_store(tmp_path, with_remote=True, project="demo"):
    store = tmp_path / "store"
    _init_git_repo(store)
    (store / "layout.yml").write_text("layout: labels\n", encoding="utf-8")
    (store / "registry.json").write_text(
        json.dumps({"version": 1, "default_rule": "basename(git-root)",
                    "map": {}, "overrides": {}}, indent=2) + "\n",
        encoding="utf-8",
    )
    (store / ".gitignore").write_text(
        ".okfmem/\nviews/\n*.db\n", encoding="utf-8",
    )
    _write_page(store, "alpha")
    _git(store, "add", "-A")
    _git(store, "commit", "-m", "initial store")

    bare = None
    if with_remote:
        bare = tmp_path / "remote.git"
        _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
        _git(store, "remote", "add", "origin", str(bare))
        _git(store, "push", "-u", "origin", "main")

    # Compile a view and record views.json so views check starts healthy.
    mi.compile_view(str(store), project, reg=mi._load_registry(str(store / "registry.json")))
    mc._write_views_state(str(store))

    if with_remote:
        mp.record_pull_health(
            str(store),
            {"pulled": False, "up_to_date": True, "reason": "already up to date."},
        )

    return store, bare


def _snapshot_tree(root):
    """Capture every file path, sha256-like raw bytes, and mtime_ns under root."""
    snap = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for fname in sorted(filenames):
            p = Path(dirpath) / fname
            st = p.lstat()
            if p.is_symlink():
                content = ("symlink", os.readlink(p))
            else:
                content = ("file", p.read_bytes())
            snap[str(p.relative_to(root))] = (st.st_mtime_ns, content)
    return snap


def test_healthy_store_prints_one_line_per_check_and_exits_0(tmp_path, capsys):
    store, _ = _make_healthy_store(tmp_path)
    code = md.main(["--store", str(store)])
    out = capsys.readouterr().out
    lines = out.strip().splitlines()
    assert code == 0
    assert len(lines) == len(md.CHECKS)
    ids = [cid for cid, _ in md.CHECKS]
    for cid, line in zip(ids, lines):
        assert cid in line
        assert line.startswith(("ok", "warn"))


def test_doctor_is_strictly_read_only(tmp_path):
    store, _ = _make_healthy_store(tmp_path)
    before = _snapshot_tree(store)
    results = md.run_doctor(str(store), fix=False)
    after = _snapshot_tree(store)
    assert md.exit_code(results) == 0
    assert after == before


def test_stale_pull_fails_fresh_and_fix_pulls(tmp_path):
    store, bare = _make_healthy_store(tmp_path)

    # Push a new commit to the remote from a sibling clone.
    other = tmp_path / "other"
    _git(tmp_path, "clone", str(bare), str(other))
    _git(other, "config", "user.name", "Other")
    _git(other, "config", "user.email", "other@example.com")
    _write_page(other, "beta")
    _git(other, "add", "-A")
    _git(other, "commit", "-m", "add beta")
    _git(other, "push", "origin", "main")

    # Age health.json past 24 hours.
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%SZ")
    health = store / ".okfmem" / "health.json"
    health.write_text(json.dumps({
        "last_ok": old_ts, "failing_since": old_ts, "reason": "offline",
    }), encoding="utf-8")

    before = md.run_doctor(str(store), fix=False)
    by_id = {r["id"]: r for r in before}
    assert by_id["fresh"]["status"] == "fail"
    assert md.exit_code(before) == 1

    after = md.run_doctor(str(store), fix=True)
    by_id_after = {r["id"]: r for r in after}
    assert by_id_after["fresh"]["status"] == "ok"
    assert by_id_after["views"]["status"] == "ok"
    assert (store / "pages" / "beta.md").is_file()
    assert md.exit_code(after) == 0


@pytest.mark.os_real
def test_stale_index_lock_fails_git_state_and_fix_clears(tmp_path):
    store, _ = _make_healthy_store(tmp_path)
    lock = store / ".git" / "index.lock"
    lock.write_text("", encoding="utf-8")
    two_hours_ago = time.time() - 7200
    os.utime(lock, (two_hours_ago, two_hours_ago))

    before = md.run_doctor(str(store), fix=False)
    by_id = {r["id"]: r for r in before}
    assert by_id["git-state"]["status"] == "fail"
    assert "index.lock" in by_id["git-state"]["detail"]
    assert lock.exists()  # read-only mode did not touch it

    after = md.run_doctor(str(store), fix=True)
    by_id_after = {r["id"]: r for r in after}
    assert by_id_after["git-state"]["status"] == "ok"
    assert not lock.exists()
    assert md.exit_code(after) == 0


def test_out_of_date_view_fails_views_and_fix_rebuilds(tmp_path):
    store, _ = _make_healthy_store(tmp_path)
    view_mem = store / "views" / "demo" / "MEMORY.md"
    view_mem.write_text("# Stale\n\n- [broken](pages/nonexistent.md) — missing\n",
                        encoding="utf-8")

    before = md.run_doctor(str(store), fix=False)
    by_id = {r["id"]: r for r in before}
    assert by_id["views"]["status"] == "fail"
    assert md.exit_code(before) == 1

    after = md.run_doctor(str(store), fix=True)
    by_id_after = {r["id"]: r for r in after}
    assert by_id_after["views"]["status"] == "ok"
    assert "alpha.md" in view_mem.read_text(encoding="utf-8")
    assert md.exit_code(after) == 0


def test_store_without_remote_warns_and_exits_0(tmp_path):
    store, _ = _make_healthy_store(tmp_path, with_remote=False)
    results = md.run_doctor(str(store), fix=False)
    by_id = {r["id"]: r for r in results}
    assert by_id["remote"]["status"] == "warn"
    assert by_id["fresh"]["status"] == "ok"
    assert md.exit_code(results) == 0


def test_missing_object_fails_objects_and_fix_leaves_store_untouched(tmp_path):
    store, _ = _make_healthy_store(tmp_path)
    # Delete the loose blob object for pages/alpha.md.
    blob_sha = _git(store, "rev-parse", "HEAD:pages/alpha.md")
    obj_path = store / ".git" / "objects" / blob_sha[:2] / blob_sha[2:]
    assert obj_path.is_file()
    obj_path.chmod(0o644)
    obj_path.unlink()

    before_snap = _snapshot_tree(store)
    before = md.run_doctor(str(store), fix=False)
    by_id = {r["id"]: r for r in before}
    assert by_id["objects"]["status"] == "fail"
    assert md.exit_code(before) == 1

    after = md.run_doctor(str(store), fix=True)
    after_snap = _snapshot_tree(store)
    by_id_after = {r["id"]: r for r in after}
    assert by_id_after["objects"]["status"] == "fail"
    assert md.exit_code(after) == 1
    assert after_snap == before_snap


def test_json_output_shape_and_fields(tmp_path, capsys):
    store, _ = _make_healthy_store(tmp_path)
    code = md.main(["--store", str(store), "--json"])
    out = capsys.readouterr().out
    assert code == 0
    data = json.loads(out)
    assert isinstance(data, list)
    assert [row["id"] for row in data] == [cid for cid, _ in md.CHECKS]
    for row in data:
        assert set(row.keys()) == {"id", "status", "detail", "fix"}
        assert row["status"] in ("ok", "warn", "fail")
        assert isinstance(row["detail"], str) and row["detail"]
        assert "\n" not in row["detail"]
        assert row["fix"] is None or isinstance(row["fix"], str)


def test_uncloned_attached_store_named_with_clone_command(tmp_path, capsys):
    store, _ = _make_healthy_store(tmp_path)
    missing_path = tmp_path / "team-store"
    local_reg = store / ".okfmem" / "registry.local.json"
    local_reg.parent.mkdir(parents=True, exist_ok=True)
    local_reg.write_text(
        json.dumps({
            "map": {},
            "stores": [
                {"name": "team", "path": str(missing_path), "remote": "org/team-memory"},
            ],
        }, indent=2) + "\n",
        encoding="utf-8",
    )
    # Refresh views.json so views stays ok and only attached fails.
    mc._write_views_state(str(store))

    code = md.main(["--store", str(store), "--json"])
    out = capsys.readouterr().out
    assert code == 1
    data = {r["id"]: r for r in json.loads(out)}
    att = data["attached"]
    assert att["status"] == "fail"
    assert "team" in att["detail"]
    assert att["fix"] is not None
    assert "git clone" in att["fix"]
    assert "https://github.com/org/team-memory.git" in att["fix"]
    assert str(missing_path) in att["fix"]


def test_raising_check_reports_fail_and_runs_remaining_checks(tmp_path):
    store, _ = _make_healthy_store(tmp_path)

    def boom(_store, now=None):
        raise RuntimeError("synthetic probe error")

    custom = [(cid, boom if cid == "fresh" else fn) for cid, fn in md.CHECKS]
    results = md.run_checks(str(store), checks=custom)
    assert len(results) == len(md.CHECKS)
    by_id = {r["id"]: r for r in results}
    assert by_id["fresh"]["status"] == "fail"
    assert "synthetic probe error" in by_id["fresh"]["detail"]
    assert by_id["store"]["status"] == "ok"
    assert by_id["objects"]["status"] == "ok"
    assert by_id["engine"]["status"] in ("ok", "warn")


def test_no_upstream_shared_history_fix_sets_upstream(tmp_path):
    store, _ = _make_healthy_store(tmp_path)
    _git(store, "branch", "--unset-upstream", "main")

    before = {r["id"]: r for r in md.run_doctor(str(store), fix=False)}
    assert before["remote"]["status"] == "fail"
    assert before["remote"]["fix"] == "okfmem doctor --fix"

    after = md.run_doctor(str(store), fix=True)
    by_id = {r["id"]: r for r in after}
    assert by_id["remote"]["status"] == "ok"
    assert "origin/main" in by_id["remote"]["detail"]
    assert md.exit_code(after) == 0


def test_no_upstream_missing_remote_branch_names_manual_push(tmp_path):
    store, _ = _make_healthy_store(tmp_path, with_remote=False)
    empty_bare = tmp_path / "empty-remote.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(empty_bare))
    _git(store, "remote", "add", "origin", str(empty_bare))

    res = md.check_remote(str(store))
    assert res["status"] == "fail"
    assert "--fix cannot set it" in res["detail"]
    assert res["fix"] != "okfmem doctor --fix"
    assert "push -u origin main" in res["fix"]


def test_no_upstream_detached_head_names_manual_checkout(tmp_path):
    store, _ = _make_healthy_store(tmp_path)
    head_sha = _git(store, "rev-parse", "HEAD")
    _git(store, "checkout", "--detach", head_sha)

    res = md.check_remote(str(store))
    assert res["status"] == "fail"
    assert "detached HEAD" in res["detail"]
    assert "--fix cannot set it" in res["detail"]
    assert res["fix"] != "okfmem doctor --fix"


def test_unpushed_over_24h_warns_and_fix_does_not_push(tmp_path):
    store, bare = _make_healthy_store(tmp_path)
    old_date = (datetime.now(timezone.utc) - timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_page(store, "local-only")
    _git(store, "add", "pages/local-only.md")
    _git(store, "commit", "-m", "old local commit",
         env={"GIT_AUTHOR_DATE": old_date, "GIT_COMMITTER_DATE": old_date})
    mc._write_views_state(str(store))

    remote_before = _git(bare, "rev-parse", "main")
    before = md.run_doctor(str(store), fix=False)
    by_id = {r["id"]: r for r in before}
    assert by_id["unpushed"]["status"] == "warn"
    assert md.exit_code(before) == 0

    md.run_doctor(str(store), fix=True)
    assert _git(bare, "rev-parse", "main") == remote_before


def test_unlabeled_page_warns_labels_without_failing_views(tmp_path):
    store, _ = _make_healthy_store(tmp_path)
    _write_page(store, "orphan-label", labels=None)
    mc._write_views_state(str(store))

    results = md.run_doctor(str(store), fix=False)
    by_id = {r["id"]: r for r in results}
    assert by_id["labels"]["status"] == "warn"
    assert "orphan-label.md" in by_id["labels"]["detail"]
    assert by_id["views"]["status"] == "ok"
    assert md.exit_code(results) == 0


def test_nested_metadata_labels_pass_labels_check(tmp_path):
    store, _ = _make_healthy_store(tmp_path)
    _write_page(
        store,
        "nested",
        labels=None,
        extra_fm="metadata:\n  labels: [repo:demo]",
    )
    mc._write_views_state(str(store))

    results = md.run_doctor(str(store), fix=False)
    by_id = {r["id"]: r for r in results}
    assert by_id["labels"]["status"] == "ok"


def test_engine_behind_warns_with_update_hint(tmp_path, monkeypatch):
    store, _ = _make_healthy_store(tmp_path)
    engine_remote = tmp_path / "engine-remote.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(engine_remote))
    engine_clone = tmp_path / "engine"
    _init_git_repo(engine_clone)
    (engine_clone / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    _git(engine_clone, "add", "-A")
    _git(engine_clone, "commit", "-m", "v1")
    _git(engine_clone, "remote", "add", "origin", str(engine_remote))
    _git(engine_clone, "push", "-u", "origin", "main")

    # Advance upstream by 1 commit and fetch into engine_clone without merging.
    upstream_work = tmp_path / "engine-up"
    _git(tmp_path, "clone", str(engine_remote), str(upstream_work))
    _git(upstream_work, "config", "user.name", "Up")
    _git(upstream_work, "config", "user.email", "up@example.com")
    (upstream_work / "VERSION").write_text("1.0.1\n", encoding="utf-8")
    _git(upstream_work, "add", "-A")
    _git(upstream_work, "commit", "-m", "v1.0.1")
    _git(upstream_work, "tag", "v1.0.1")
    _git(upstream_work, "push", "--tags", "origin", "main")
    _git(engine_clone, "fetch", "--tags", "origin")

    monkeypatch.setattr(mu, "ENGINE", str(engine_clone))
    res = md.check_engine(str(store))
    assert res["status"] == "warn"
    assert "behind" in res["detail"]
    assert res["fix"] == "okfmem update"


def test_engine_stale_fetch_head_warns_with_update_check(tmp_path, monkeypatch):
    store, _ = _make_healthy_store(tmp_path)
    engine_remote = tmp_path / "engine-remote.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(engine_remote))
    engine_clone = tmp_path / "engine"
    _init_git_repo(engine_clone)
    (engine_clone / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    _git(engine_clone, "add", "-A")
    _git(engine_clone, "commit", "-m", "v1")
    _git(engine_clone, "tag", "v1.0.0")
    _git(engine_clone, "remote", "add", "origin", str(engine_remote))
    _git(engine_clone, "push", "--tags", "-u", "origin", "main")
    _git(engine_clone, "fetch", "--tags", "origin")

    monkeypatch.setattr(mu, "ENGINE", str(engine_clone))
    fresh = md.check_engine(str(store))
    assert fresh["status"] == "ok"
    assert "up to date" in fresh["detail"]

    fetch_head = engine_clone / ".git" / "FETCH_HEAD"
    old = time.time() - (48 * 3600)
    os.utime(fetch_head, (old, old))

    stale = md.check_engine(str(store))
    assert stale["status"] == "warn"
    assert "engine not compared with origin/main since" in stale["detail"]
    assert stale["fix"] == "okfmem update --check"


def test_engine_ok_when_only_unreleased_commits_are_newer(tmp_path, monkeypatch):
    store, _ = _make_healthy_store(tmp_path)
    engine_remote = tmp_path / "engine-remote.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(engine_remote))
    engine_clone = tmp_path / "engine"
    _init_git_repo(engine_clone)
    (engine_clone / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    _git(engine_clone, "add", "-A")
    _git(engine_clone, "commit", "-m", "v1")
    _git(engine_clone, "tag", "v1.0.0")
    _git(engine_clone, "remote", "add", "origin", str(engine_remote))
    _git(engine_clone, "push", "--tags", "-u", "origin", "main")

    upstream_work = tmp_path / "engine-up"
    _git(tmp_path, "clone", str(engine_remote), str(upstream_work))
    _git(upstream_work, "config", "user.name", "Up")
    _git(upstream_work, "config", "user.email", "up@example.com")
    (upstream_work / "unrel.txt").write_text("unreleased\n", encoding="utf-8")
    _git(upstream_work, "add", "-A")
    _git(upstream_work, "commit", "-m", "unreleased")
    _git(upstream_work, "push", "origin", "main")
    _git(engine_clone, "fetch", "--tags", "origin")

    monkeypatch.setattr(mu, "ENGINE", str(engine_clone))
    res = md.check_engine(str(store))
    assert res["status"] == "ok"


def test_engine_ok_when_no_release_tag_exists(tmp_path, monkeypatch):
    store, _ = _make_healthy_store(tmp_path)
    engine_remote = tmp_path / "engine-remote.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(engine_remote))
    engine_clone = tmp_path / "engine"
    _init_git_repo(engine_clone)
    (engine_clone / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    _git(engine_clone, "add", "-A")
    _git(engine_clone, "commit", "-m", "v1")
    _git(engine_clone, "remote", "add", "origin", str(engine_remote))
    _git(engine_clone, "push", "-u", "origin", "main")
    _git(engine_clone, "fetch", "origin")

    monkeypatch.setattr(mu, "ENGINE", str(engine_clone))
    res = md.check_engine(str(store))
    assert res["status"] == "ok"
    assert "no release tag" in res["detail"]


def test_unlinked_repo_fails_link_with_init_hint(tmp_path, monkeypatch):
    store, _ = _make_healthy_store(tmp_path)
    monkeypatch.setattr(mi, "project_link_state", lambda _s: ("unlinked", "demo"))
    res = md.check_link(str(store))
    assert res["status"] == "fail"
    assert "demo" in res["detail"]
    assert res["fix"] == "okfmem init"


@pytest.mark.os_real
def test_abandoned_okfmem_rebase_fails_git_state_and_fix_aborts(
    tmp_path, start_mid_rebase,
):
    store, bare = _make_healthy_store(tmp_path)
    # Create a remote commit and a local commit so rebase pauses on edit.
    other = tmp_path / "other"
    _git(tmp_path, "clone", str(bare), str(other))
    _git(other, "config", "user.name", "Other")
    _git(other, "config", "user.email", "other@example.com")
    _write_page(other, "remote-page")
    _git(other, "add", "-A")
    _git(other, "commit", "-m", "remote page")
    _git(other, "push", "origin", "main")

    _write_page(store, "local-page")
    _git(store, "add", "-A")
    _git(store, "commit", "-m", "local page")

    ms._write_rebase_marker(store)
    start_mid_rebase(str(store), reflog_action=ms._REBASE_REFLOG_ACTION)
    # Age marker and orig-head together so Windows (_pid_alive -> None) and POSIX agree it is abandoned.
    marker = Path(ms._rebase_marker_path(str(store)))
    lines = marker.read_text(encoding="utf-8").splitlines()
    old = time.time() - ms.LOCK_STALE_SECONDS - 60
    marker.write_text(f"99999999 {old}\n{lines[1]}\n", encoding="utf-8")
    os.utime(marker, (old, old))
    os.utime(store / ".git" / "rebase-merge" / "orig-head", (old, old))

    before = md.check_git_state(str(store))
    assert before["status"] == "fail"
    assert "abandoned okfmem rebase" in before["detail"]
    assert before["fix"] == "okfmem doctor --fix"

    md.run_doctor(str(store), fix=True)
    after = md.check_git_state(str(store))
    assert after["status"] == "ok"
    assert not ms._rebase_in_progress(str(store))


@pytest.mark.os_real
def test_fresh_okfmem_rebase_with_unknown_pid_liveness_warns(
    tmp_path, start_mid_rebase, monkeypatch,
):
    store, bare = _make_healthy_store(tmp_path)
    other = tmp_path / "other"
    _git(tmp_path, "clone", str(bare), str(other))
    _git(other, "config", "user.name", "Other")
    _git(other, "config", "user.email", "other@example.com")
    _write_page(other, "remote-page")
    _git(other, "add", "-A")
    _git(other, "commit", "-m", "remote page")
    _git(other, "push", "origin", "main")

    _write_page(store, "local-page")
    _git(store, "add", "-A")
    _git(store, "commit", "-m", "local page")

    ms._write_rebase_marker(store)
    start_mid_rebase(str(store), reflog_action=ms._REBASE_REFLOG_ACTION)
    monkeypatch.setattr(ms, "_pid_alive", lambda _pid: None)

    res = md.check_git_state(str(store))
    assert res["status"] == "warn"
    assert "in progress" in res["detail"]
    assert "outside okfmem" not in res["detail"]
    assert res["fix"] is None


def test_exit_2_when_git_unavailable_or_bad_args(tmp_path, monkeypatch):
    store, _ = _make_healthy_store(tmp_path)
    monkeypatch.setattr(md.shutil, "which", lambda _cmd: None)
    assert md.main(["--store", str(store)]) == 2

    with pytest.raises(SystemExit) as exc:
        md.main(["--unknown-flag"])
    assert exc.value.code == 2


@pytest.mark.os_real
def test_dispatcher_routes_okfmem_doctor(tmp_path):
    store, _ = _make_healthy_store(tmp_path)
    r = subprocess.run(
        [sys.executable, str(REPO_ROOT / "okfmem"), "doctor",
         "--store", str(store), "--json"],
        capture_output=True, text=True,
    )
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert [row["id"] for row in data] == [cid for cid, _ in md.CHECKS]


def test_store_not_a_git_repo_and_empty_store_fail_store_check(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    res_plain = md.check_store(str(plain))
    assert res_plain["status"] == "fail"
    assert "not a git repo" in res_plain["detail"]

    empty = tmp_path / "empty-store"
    _init_git_repo(empty)
    res_empty = md.check_store(str(empty))
    assert res_empty["status"] == "fail"
    assert "no pages" in res_empty["detail"]


@pytest.mark.os_real
def test_fresh_index_lock_is_not_flagged_or_deleted(tmp_path):
    store, _ = _make_healthy_store(tmp_path)
    lock = store / ".git" / "index.lock"
    lock.write_text("", encoding="utf-8")

    results = md.run_doctor(str(store), fix=True)
    by_id = {r["id"]: r for r in results}
    assert by_id["git-state"]["status"] == "ok"
    assert lock.exists()


def test_attached_store_failed_pull_fails_and_fix_pulls(tmp_path):
    store, _ = _make_healthy_store(tmp_path)
    att_store, att_bare = _make_healthy_store(tmp_path / "att")

    # Push a new commit to the attached store's remote.
    other = tmp_path / "att-other"
    _git(tmp_path, "clone", str(att_bare), str(other))
    _git(other, "config", "user.name", "Other")
    _git(other, "config", "user.email", "other@example.com")
    _write_page(other, "team-note")
    _git(other, "add", "-A")
    _git(other, "commit", "-m", "add team note")
    _git(other, "push", "origin", "main")

    # Record a failed pull in the attached store's health.json.
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    (att_store / ".okfmem" / "health.json").write_text(
        json.dumps({"last_ok": old_ts, "failing_since": old_ts, "reason": "offline"}),
        encoding="utf-8",
    )

    local_reg = store / ".okfmem" / "registry.local.json"
    local_reg.parent.mkdir(parents=True, exist_ok=True)
    local_reg.write_text(
        json.dumps({
            "map": {},
            "stores": [{"name": "team", "path": str(att_store), "remote": str(att_bare)}],
        }, indent=2) + "\n",
        encoding="utf-8",
    )
    mc._write_views_state(str(store))

    before = md.run_doctor(str(store), fix=False)
    by_id = {r["id"]: r for r in before}
    assert by_id["attached"]["status"] == "fail"
    assert "team" in by_id["attached"]["detail"]
    assert md.exit_code(before) == 1

    after = md.run_doctor(str(store), fix=True)
    by_id_after = {r["id"]: r for r in after}
    assert by_id_after["attached"]["status"] == "ok"
    assert by_id_after["views"]["status"] == "ok"
    assert (att_store / "pages" / "team-note.md").is_file()
    assert md.exit_code(after) == 0
