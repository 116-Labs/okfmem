#!/usr/bin/env python3
"""okfmem doctor — check a machine's memory and repair what is safe (#325).

Read-only by default: reports one line per check and exits 0 (all ok/warn),
1 (any fail), or 2 (command cannot run). `--fix` applies safe repairs (never
deletes a page, pushes, or replaces a store) and re-runs all checks.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone

import memory_consolidate as mc
import memory_frontmatter as mf
import memory_init as mi
import memory_pull as mp
import memory_reindex as mr
import memory_sync as ms
import memory_update as mu

STALE_HOURS = 24
STALE_SECONDS = STALE_HOURS * 3600
CHECK_IDS = (
    "store",
    "remote",
    "git-state",
    "fresh",
    "unpushed",
    "objects",
    "views",
    "labels",
    "attached",
    "link",
    "engine",
)


def _default_store():
    return os.environ.get("OKFMEM_STORE", os.path.expanduser("~/okfmem-store"))


def _one_line(text):
    return " ".join(str(text).splitlines()).strip()


def _result(check_id, status, detail, fix=None):
    return {
        "id": check_id,
        "status": status,
        "detail": _one_line(detail),
        "fix": fix if fix else None,
    }


def _as_utc(dt):
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_utc(raw):
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return _as_utc(dt)


def _format_duration(seconds):
    secs = max(0, int(seconds))
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m"
    return mp._format_age(secs)


def _git_ro(path, *args, timeout=30):
    """Run git read-only without optional locks so `.git/` is never modified."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        return subprocess.run(
            ["git", "--no-optional-locks", "-C", path, *args],
            capture_output=True, text=True, timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="git timed out")
    except OSError as exc:
        return subprocess.CompletedProcess(args, 1, stdout="", stderr=str(exc))


def _is_git_repo(path):
    if not path or not os.path.isdir(path):
        return False
    r = _git_ro(path, "rev-parse", "--is-inside-work-tree")
    return r.returncode == 0 and r.stdout.strip() == "true"


def _git_dir_ro(path):
    r = _git_ro(path, "rev-parse", "--git-dir")
    if r.returncode == 0 and r.stdout.strip():
        gd = r.stdout.strip()
        return gd if os.path.isabs(gd) else os.path.join(path, gd)
    return os.path.join(path, ".git")


def _remotes_ro(path):
    r = _git_ro(path, "remote")
    if r.returncode != 0:
        return []
    return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]


def _upstream_ro(path):
    r = _git_ro(path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def _store_page_paths(store):
    paths = mf.page_paths(store)
    if not paths:
        pages_dir = os.path.join(store, "pages")
        if os.path.isdir(pages_dir):
            paths = [os.path.join(pages_dir, p) for p in mr.page_files(pages_dir)]
    return paths


def _read_health(store):
    path = os.path.join(store, ".okfmem", "health.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _last_fetch_dt(store):
    r = _git_ro(store, "rev-parse", "--git-path", "FETCH_HEAD")
    if r.returncode != 0 or not r.stdout.strip():
        return None
    fh = r.stdout.strip()
    if not os.path.isabs(fh):
        fh = os.path.join(store, fh)
    try:
        return datetime.fromtimestamp(os.path.getmtime(fh), timezone.utc)
    except OSError:
        return None


def check_store(store, now=None):
    """Check that the store exists, is a git repository, and holds pages."""
    if not os.path.isdir(store):
        return _result("store", "fail", f"store directory does not exist: {store}",
                       "okfmem init")
    if not _is_git_repo(store):
        return _result("store", "fail", f"not a git repo: {store}", "okfmem init")
    pages = _store_page_paths(store)
    if not pages:
        return _result("store", "fail", f"store has no pages ({store})", None)
    return _result("store", "ok", f"{len(pages)} page(s) in {store}", None)


def check_remote(store, now=None):
    """Check remote and upstream tracking branch configuration."""
    if not _is_git_repo(store):
        return _result("remote", "warn", "skipped: store is not a git repo", None)
    remotes = _remotes_ro(store)
    if not remotes:
        quoted = mp._quote_store_arg(store)
        return _result("remote", "warn", "no git remote configured",
                       f"git -C {quoted} remote add origin <url>")
    up = _upstream_ro(store)
    if up:
        return _result("remote", "ok", f"tracking {up}", None)
    quoted = mp._quote_store_arg(store)
    sym = _git_ro(store, "symbolic-ref", "--short", "HEAD")
    branch = sym.stdout.strip() if sym.returncode == 0 else ""
    if not branch:
        return _result(
            "remote", "fail",
            "no upstream tracking branch (detached HEAD; --fix cannot set it)",
            f"git -C {quoted} checkout <branch>",
        )
    remote = ("origin" if "origin" in remotes
              else (remotes[0] if len(remotes) == 1 else None))
    if not remote:
        return _result(
            "remote", "fail",
            "no upstream tracking branch (multiple remotes without origin; "
            "--fix cannot set it)",
            f"git -C {quoted} branch --set-upstream-to <remote>/{branch} {branch}",
        )
    remote_ref = f"{remote}/{branch}"
    if _git_ro(store, "rev-parse", "--verify", f"refs/remotes/{remote_ref}").returncode != 0:
        return _result(
            "remote", "fail",
            f"no upstream tracking branch ({remote_ref} missing; --fix cannot set it)",
            f"git -C {quoted} push -u {remote} {branch}",
        )
    if _git_ro(store, "merge-base", "HEAD", f"refs/remotes/{remote_ref}").returncode != 0:
        return _result(
            "remote", "fail",
            f"no upstream tracking branch ({branch} shares no history with {remote_ref}; "
            "--fix cannot set it)",
            f"git -C {quoted} branch --set-upstream-to {remote_ref} {branch}",
        )
    return _result("remote", "fail", "no upstream tracking branch",
                   "okfmem doctor --fix")


def _stale_git_locks(git_dir):
    candidates = [os.path.join(git_dir, name) for name in ms._GIT_LOCK_NAMES]
    refs_dir = os.path.join(git_dir, "refs")
    if os.path.isdir(refs_dir):
        for root, _dirs, files in os.walk(refs_dir):
            for name in files:
                if name.endswith(".lock"):
                    candidates.append(os.path.join(root, name))
    stale = []
    for path in candidates:
        age = ms._lock_age(path)
        if age is not None and age > ms.GIT_LOCK_STALE_SECONDS:
            stale.append(os.path.relpath(path, git_dir))
    return sorted(stale)


def _active_rebase_dir_ro(git_dir):
    for name in ("rebase-merge", "rebase-apply"):
        candidate = os.path.join(git_dir, name)
        if os.path.isdir(candidate):
            return candidate
    return None


def check_git_state(store, now=None):
    """Check for stale git locks or an abandoned rebase."""
    if not _is_git_repo(store):
        return _result("git-state", "warn", "skipped: store is not a git repo", None)
    git_dir = _git_dir_ro(store)
    stale = _stale_git_locks(git_dir)
    rebase_dir = _active_rebase_dir_ro(git_dir)

    problems = []
    auto_fixable = False
    manual_rebase = False
    active_okfmem_rebase = False

    if stale:
        problems.append(f"stale git lock(s): {', '.join(stale)}")
        auto_fixable = True

    if rebase_dir is not None:
        marker = os.path.join(git_dir, ms._REBASE_MARKER)
        if os.path.exists(marker) and ms._marker_matches_rebase(store, marker, rebase_dir):
            alive = ms._pid_alive(ms._lock_owner_pid(marker))
            age = ms._lock_age(marker)
            abandoned = alive is False or (
                alive is None and age is not None and age > ms.LOCK_STALE_SECONDS
            )
            if abandoned:
                problems.append("abandoned okfmem rebase in progress")
                auto_fixable = True
            else:
                active_okfmem_rebase = True
        else:
            problems.append("rebase in progress (started outside okfmem)")
            manual_rebase = True

    if problems:
        quoted = mp._quote_store_arg(store)
        if auto_fixable and not manual_rebase:
            fix = "okfmem doctor --fix"
        elif manual_rebase and not auto_fixable:
            fix = f"git -C {quoted} rebase --abort"
        else:
            fix = f"okfmem doctor --fix && git -C {quoted} rebase --abort"
        return _result("git-state", "fail", "; ".join(problems), fix)
    if active_okfmem_rebase:
        return _result("git-state", "warn", "okfmem rebase currently in progress", None)
    return _result("git-state", "ok", "clean", None)


def check_fresh(store, now=None):
    """Check that the last successful pull is within 24 hours."""
    if not _is_git_repo(store):
        return _result("fresh", "warn", "skipped: store is not a git repo", None)
    if not _remotes_ro(store):
        return _result("fresh", "ok", "no remote configured; pull not applicable", None)
    now_dt = _as_utc(now)
    health = _read_health(store)
    if health is not None:
        last_ok = _parse_utc(health.get("last_ok"))
        failing_since = _parse_utc(health.get("failing_since"))
        reason = _one_line(health.get("reason") or "")
        if last_ok is not None:
            age = (now_dt - last_ok).total_seconds()
            if age > STALE_SECONDS:
                suffix = f" ({reason})" if reason else ""
                return _result(
                    "fresh", "fail",
                    f"last ok pull was {_format_duration(age)} ago{suffix}",
                    "okfmem pull",
                )
            if failing_since is not None:
                return _result(
                    "fresh", "warn",
                    f"last pull failed ({reason or 'unknown'}); "
                    f"last ok {_format_duration(age)} ago",
                    "okfmem pull",
                )
            return _result("fresh", "ok", f"last ok pull {_format_duration(age)} ago", None)
        suffix = f" ({reason})" if reason else ""
        if failing_since is not None:
            age = (now_dt - failing_since).total_seconds()
            return _result(
                "fresh", "fail",
                f"no successful pull recorded; failing for {_format_duration(age)}{suffix}",
                "okfmem pull",
            )
        return _result("fresh", "fail", f"no successful pull recorded{suffix}",
                       "okfmem pull")

    fetch_dt = _last_fetch_dt(store)
    if fetch_dt is not None:
        age = (now_dt - fetch_dt).total_seconds()
        if age > STALE_SECONDS:
            return _result(
                "fresh", "fail",
                f"last fetch was {_format_duration(age)} ago (no pull health recorded)",
                "okfmem pull",
            )
        return _result("fresh", "ok", f"last fetch {_format_duration(age)} ago", None)
    return _result("fresh", "fail", "no pull recorded yet", "okfmem pull")


def check_unpushed(store, now=None):
    """Warn when local commits have remained unpushed for over 24 hours."""
    if not _is_git_repo(store):
        return _result("unpushed", "warn", "skipped: store is not a git repo", None)
    if not _remotes_ro(store):
        return _result("unpushed", "ok", "no remote configured", None)
    if not _upstream_ro(store):
        return _result("unpushed", "ok", "no upstream configured; skipped", None)
    r = _git_ro(store, "log", "--format=%ct", "@{u}..HEAD")
    if r.returncode != 0:
        return _result("unpushed", "warn", "could not inspect unpushed commits", None)
    stamps = []
    for ln in r.stdout.splitlines():
        s = ln.strip()
        if s.isdigit():
            stamps.append(int(s))
    if not stamps:
        return _result("unpushed", "ok", "all commits pushed", None)
    now_ts = _as_utc(now).timestamp()
    age = now_ts - min(stamps)
    if age > STALE_SECONDS:
        return _result(
            "unpushed", "warn",
            f"{len(stamps)} unpushed commit(s); oldest is {_format_duration(age)} old",
            "okfmem sync",
        )
    return _result("unpushed", "ok", f"{len(stamps)} unpushed commit(s) (under 24h old)", None)


def check_objects(store, now=None):
    """Verify git object connectivity with `git fsck --connectivity-only`."""
    if not _is_git_repo(store):
        return _result("objects", "warn", "skipped: store is not a git repo", None)
    r = _git_ro(store, "fsck", "--connectivity-only", "--no-dangling", timeout=60)
    combined = (r.stderr or "") + "\n" + (r.stdout or "")
    lines = [
        ln.strip() for ln in combined.splitlines()
        if ln.strip() and not ln.strip().startswith("Checking ")
    ]
    bad = [
        ln for ln in lines
        if r.returncode != 0
        or ln.startswith(("missing ", "broken ", "corrupt ", "error:", "fatal:"))
    ]
    if r.returncode != 0 or bad:
        first = bad[0] if bad else "git fsck reported broken or missing objects"
        detail = first if len(bad) <= 1 else f"{len(bad)} object error(s): {first}"
        return _result("objects", "fail", detail, None)
    return _result("objects", "ok", "git objects intact", None)


def _scan_link_issues(mem_dir):
    # Exclude Scan.unlabeled here: unlabeled pages belong to the `labels` warn check.
    scan = mr.Scan(mem_dir)
    issues = []
    if scan.dangling:
        issues.append(f"{len(scan.dangling)} dangling")
    if scan.orphans:
        issues.append(f"{len(scan.orphans)} orphan(s)")
    if scan.orphan_indexes:
        issues.append(f"{len(scan.orphan_indexes)} orphan index(es)")
    return issues


def check_views(store, now=None):
    """Check view freshness and index link integrity across all views."""
    views_dir = os.path.join(store, "views")
    if os.path.isdir(views_dir):
        names = sorted(
            n for n in os.listdir(views_dir)
            if os.path.isdir(os.path.join(views_dir, n))
        )
        stale = mc.views_need_refresh(store)
        broken = []
        for name in names:
            vdir = os.path.join(views_dir, name)
            if not os.path.isfile(os.path.join(vdir, mr.ROOT_INDEX)):
                broken.append(f"{name} (missing {mr.ROOT_INDEX})")
                continue
            issues = _scan_link_issues(vdir)
            if issues:
                broken.append(f"{name} ({', '.join(issues)})")
        if stale or broken:
            parts = []
            if stale:
                parts.append("views out of date")
            if broken:
                parts.append("broken links in " + ", ".join(broken))
            return _result("views", "fail", "; ".join(parts), "okfmem reindex --rebuild")
        return _result("views", "ok", f"{len(names)} view(s) up to date and intact", None)

    projects_dir = os.path.join(store, "projects")
    if os.path.isdir(projects_dir):
        names = sorted(
            n for n in os.listdir(projects_dir)
            if os.path.isdir(os.path.join(projects_dir, n))
        )
        broken = []
        for name in names:
            issues = _scan_link_issues(os.path.join(projects_dir, name))
            if issues:
                broken.append(f"{name} ({', '.join(issues)})")
        if broken:
            return _result("views", "fail", "broken links in " + ", ".join(broken),
                           "okfmem reindex --verify")
        return _result("views", "ok", f"{len(names)} project index(es) intact", None)

    return _result("views", "ok", "no views compiled yet", None)


def check_labels(store, now=None):
    """Warn when any durable page has no usable labels."""
    paths = _store_page_paths(store)
    if not paths:
        return _result("labels", "ok", "no pages to check", None)
    unlabeled = []
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
        except (OSError, UnicodeDecodeError):
            unlabeled.append(os.path.basename(path))
            continue
        fm = mf.find_frontmatter(text)
        if not (fm and mf.parse_labels(text, fm, warn=None)):
            unlabeled.append(os.path.basename(path))
    if unlabeled:
        shown = ", ".join(unlabeled[:3])
        extra = f" (+{len(unlabeled) - 3} more)" if len(unlabeled) > 3 else ""
        return _result(
            "labels", "warn",
            f"{len(unlabeled)} page(s) have no usable label: {shown}{extra}",
            None,
        )
    return _result("labels", "ok", f"all {len(paths)} page(s) have usable labels", None)


def check_attached(store, now=None):
    """Check that every attached store is cloned and its pulls succeed."""
    attached = mi.attached_stores(store)
    if not attached:
        return _result("attached", "ok", "no attached stores", None)
    now_dt = _as_utc(now)
    var_counts = Counter(ms.token_env_name(a["name"]) for a in attached)
    problems = []
    fixes = []
    for a in attached:
        name, apath = a["name"], a["path"]
        if not os.path.isdir(apath):
            url = mi.store_remote_url(a["remote"])
            if url:
                cmd = f"git clone {mp._quote_store_arg(url)} {mp._quote_store_arg(apath)}"
                problems.append(f"{name} is not cloned ({apath})")
                fixes.append(cmd)
            else:
                problems.append(f"{name} is not cloned ({apath}; no remote configured)")
            continue
        if not _is_git_repo(apath):
            problems.append(f"{name} is not a git repo ({apath})")
            continue
        var = ms.token_env_name(name)
        if ms.store_token(name) is not None and var_counts[var] > 1:
            problems.append(f"{name}: token env {var} clashes with another attached store")
        health = _read_health(apath)
        if health is not None:
            failing_since = _parse_utc(health.get("failing_since"))
            last_ok = _parse_utc(health.get("last_ok"))
            reason = _one_line(health.get("reason") or "")
            if failing_since is not None:
                problems.append(f"{name}: pull failed ({reason or 'unknown'})")
                fixes.append("okfmem pull")
            elif (last_ok is not None
                  and (now_dt - last_ok).total_seconds() > STALE_SECONDS
                  and _remotes_ro(apath)):
                age = (now_dt - last_ok).total_seconds()
                problems.append(f"{name}: last ok pull was {_format_duration(age)} ago")
                fixes.append("okfmem pull")
    if problems:
        fix_str = " && ".join(dict.fromkeys(fixes)) if fixes else None
        return _result("attached", "fail", "; ".join(problems), fix_str)
    return _result("attached", "ok", f"{len(attached)} attached store(s) ok", None)


def check_link(store, now=None):
    """Check whether the current repo is linked to the store."""
    state, name = mi.project_link_state(store)
    if state == "unlinked":
        return _result("link", "fail", f"current repo '{name}' is not linked",
                       "okfmem init")
    if state == "linked":
        return _result("link", "ok", f"current repo '{name}' is linked", None)
    if state == "not-a-repo":
        return _result("link", "ok", "cwd is not inside a git repo", None)
    return _result("link", "ok", "no Claude Code harness detected", None)


def _engine_last_fetch_dt(engine, upstream):
    fetch_dt = _last_fetch_dt(engine)
    if fetch_dt is not None:
        return fetch_dt
    r = _git_ro(engine, "log", "-g", "-1", "--date=unix", "--format=%gd", upstream)
    if r.returncode == 0:
        raw = r.stdout.strip()
        if raw.endswith("}") and "@{" in raw:
            ts = raw.rsplit("@{", 1)[1][:-1]
            if ts.isdigit():
                return datetime.fromtimestamp(int(ts), timezone.utc)
    return None


def check_engine(store, now=None):
    """Warn when the local okfmem engine clone is behind or its ref is stale."""
    engine = mu.ENGINE
    if not _is_git_repo(engine):
        return _result("engine", "ok", "engine is not a git clone; skipped", None)
    up = _upstream_ro(engine)
    if not up:
        return _result("engine", "ok", "engine has no upstream configured", None)
    tag = mu._latest_release()
    if not tag:
        return _result("engine", "ok", "no release tag found on engine", None)
    cnt = _git_ro(engine, "rev-list", "--count", f"HEAD..{tag}")
    behind = int(cnt.stdout.strip() or "0") if cnt.returncode == 0 else 0
    if behind > 0:
        return _result("engine", "warn", f"engine is {behind} commit(s) behind {tag}",
                       "okfmem update")
    fetch_dt = _engine_last_fetch_dt(engine, up)
    if fetch_dt is None:
        return _result(
            "engine", "warn",
            f"engine not compared with {up} (last fetch unknown)",
            "okfmem update --check",
        )
    age = (_as_utc(now) - fetch_dt).total_seconds()
    if age > STALE_SECONDS:
        return _result(
            "engine", "warn",
            f"engine not compared with {up} since {_format_duration(age)} ago",
            "okfmem update --check",
        )
    short_cp = _git_ro(engine, "rev-parse", "--short", "HEAD")
    short = short_cp.stdout.strip() if short_cp.returncode == 0 else "?"
    return _result("engine", "ok", f"engine up to date ({short}, at {tag})", None)


CHECKS = [
    ("store", check_store),
    ("remote", check_remote),
    ("git-state", check_git_state),
    ("fresh", check_fresh),
    ("unpushed", check_unpushed),
    ("objects", check_objects),
    ("views", check_views),
    ("labels", check_labels),
    ("attached", check_attached),
    ("link", check_link),
    ("engine", check_engine),
]


def run_checks(store, now=None, checks=None):
    """Run every check in order; any raised exception becomes a `fail` result."""
    store = os.path.abspath(os.path.expanduser(store))
    results = []
    for check_id, fn in (CHECKS if checks is None else checks):
        try:
            res = fn(store, now=now)
        except Exception as exc:
            msg = _one_line(str(exc))
            detail = f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__
            res = _result(check_id, "fail", detail, None)
        results.append(res)
    return results


def _fix_remote(store):
    if _upstream_ro(store):
        return
    if mp._connect_shared_upstream(store):
        return
    if not _remotes_ro(store):
        return
    auth_args, auth_env = ms.git_auth(ms.store_token())
    mp._safe_git(store, *auth_args, "fetch", timeout=mp.DEFAULT_TIMEOUT, env=auth_env)
    mp._connect_shared_upstream(store)


def _fix_fresh(store, now=None):
    res = mp.pull_store(store, token=ms.store_token())
    mp.record_pull_health(store, res, now=now)


def _fix_attached(store, now=None):
    attached = mp.pull_attached(store)
    for a, r in attached:
        apath = a.get("path")
        if not apath or not os.path.isdir(apath):
            continue
        health_res = r
        if r.get("token_clash"):
            health_res = {**r, "pulled": False, "up_to_date": False}
        mp.record_pull_health(apath, health_res, now=now)
        if r.get("pulled") or mc.views_need_refresh(apath):
            mc._refresh_all_views(apath)


def _fix_views(store):
    if os.path.isdir(os.path.join(store, "views")):
        mc._refresh_all_views(store)


def apply_fixes(store, results, now=None):
    """Apply safe repairs for failed fixable checks; never deletes pages or pushes."""
    store = os.path.abspath(os.path.expanduser(store))
    failed_ids = {r["id"] for r in results if r["status"] == "fail"}
    # Never mutate a store with missing or broken git objects (#325).
    home_intact = "objects" not in failed_ids and "store" not in failed_ids

    if home_intact and "git-state" in failed_ids:
        try:
            ms.clear_stale_git_state(store)
        except Exception:
            pass

    if home_intact and "remote" in failed_ids:
        try:
            _fix_remote(store)
        except Exception:
            pass

    if home_intact and "fresh" in failed_ids:
        try:
            _fix_fresh(store, now=now)
        except Exception:
            pass

    if "attached" in failed_ids:
        try:
            _fix_attached(store, now=now)
        except Exception:
            pass

    if home_intact and (
        "views" in failed_ids
        or (("fresh" in failed_ids or "attached" in failed_ids)
            and mc.views_need_refresh(store))
    ):
        try:
            _fix_views(store)
        except Exception:
            pass


def run_doctor(store, fix=False, now=None, checks=None):
    """Run all checks; when `fix` is True, apply safe repairs and re-check."""
    results = run_checks(store, now=now, checks=checks)
    if fix:
        apply_fixes(store, results, now=now)
        results = run_checks(store, now=now, checks=checks)
    return results


def exit_code(results):
    return 1 if any(r["status"] == "fail" for r in results) else 0


def render_text(results):
    lines = []
    for r in results:
        suffix = f" (fix: {r['fix']})" if r["status"] != "ok" and r["fix"] else ""
        lines.append(f"{r['status']:<5} {r['id']:<10} {r['detail']}{suffix}")
    return "\n".join(lines)


def build_parser():
    p = argparse.ArgumentParser(
        prog="okfmem doctor",
        description="Check a machine's memory store, views and links, and "
                    "optionally apply safe repairs.",
    )
    p.add_argument("--store", default=None,
                   help="store path (else $OKFMEM_STORE, else ~/okfmem-store)")
    p.add_argument("--fix", action="store_true",
                   help="apply safe repairs and re-run all checks")
    p.add_argument("--json", action="store_true", dest="as_json",
                   help="print check results as a JSON list")
    return p


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "doctor":
        argv = argv[1:]
    args = build_parser().parse_args(argv)

    if shutil.which("git") is None:
        print("okfmem doctor: git executable not found on PATH", file=sys.stderr)
        return 2

    store = args.store if args.store is not None else _default_store()
    if not str(store).strip():
        print("okfmem doctor: --store path cannot be empty", file=sys.stderr)
        return 2

    results = run_doctor(store, fix=args.fix)
    if args.as_json:
        print(json.dumps(results, indent=2, sort_keys=True))
    else:
        print(render_text(results))
    return exit_code(results)


if __name__ == "__main__":
    sys.exit(main())
