#!/usr/bin/env python3
"""okfmem pull — the read-side sync primitive.

`okfmem sync` (memory_sync.py) only reaches its `pull --rebase` step because
something local got staged first — a machine that only *reads* memory
(loads STATE.md/MEMORY.md, never edits) has nothing to stage, so `sync` is a
clean no-op and never pulls. `okfmem pull` is the standalone counterpart:
fetch + integrate the resolved store regardless of local changes.

Sequence:  fetch  →  no-op if already up to date  →
           (clean tree) pull --ff-only, else pull --rebase --autostash

Fail-open contract (this is the part #16's SessionStart hook depends on):
  - Offline / fetch failure: swallowed. Never raises, never exits non-zero.
  - Rebase conflict confined to per-project STATE.md snapshots or
    registry.json: auto-resolved (#25, #80) — STATE.md is a whole-file
    last-write-wins snapshot, so the newer `modified:` frontmatter timestamp
    wins (tie → the incoming side; a read-side pull is consuming, not saving).
    registry.json is a union of native-path maps from both sides (incoming wins
    on key collisions). A durable page where one side changed only its
    `last_accessed`/`access_count` bookkeeping keeps the other side's content
    with the later date and higher count. Any other conflict on a durable page,
    or one on MEMORY.md: the half-done rebase is aborted (tree left clean) and
    reported; `okfmem pull` run manually exits 1 so a human notices and
    resolves the store by hand. Besides a failed caller-supplied token (below),
    this is the ONLY non-zero exit case.
  - No upstream configured: if the remote has the same branch sharing
    history, connect it and pull (can exit 1 on a conflict); otherwise clean
    no-op, exit 0. Already up to date: clean no-op, exit 0.
  - `$OKFMEM_GIT_TOKEN` (the --store store) and `$OKFMEM_GIT_TOKEN_<NAME>` (an
    attached store) authenticate HTTPS through a one-shot credential helper
    (#140). A fetch that fails with one exits 1 with one line naming the store;
    so does a token withheld because two attached names map to its variable.
    The token is never printed or written to `.git/config` or a credential store.
A caller that must never block (a SessionStart hook) can invoke this command
as-is and either ignore its exit code entirely or treat 1 as "needs a human,
but don't fail the session" — it never hangs and never leaves a half-done
rebase behind.

Shares its lockfile (`<store>/.git/okfmem-sync.lock`, #27) and git helpers with
memory_sync.py so a concurrent `okfmem sync` and `okfmem pull` on the same
store serialize instead of racing.

A pull that brought in commits recompiles views/* afterwards (#249); --no-views
skips that.

Store location: --store, else $OKFMEM_STORE, else ~/okfmem-store. Every store
attached in its registry.json `stores` list (#139) is pulled the same way
afterwards, each on its own: one failing store never stops the others.
"""
import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import select
import shlex
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timezone

import memory_sync as ms  # reuse _git / lock helpers — one lock, one lock file

# Keep network calls short: this may run on a SessionStart hook path and must
# never make a session wait meaningfully long for a dead network.
DEFAULT_TIMEOUT = 30

# Seconds to wait for stdin's first byte, and the cap on the whole stdin read:
# an open pipe with no writer must never hang the pull (#247).
STDIN_READ_TIMEOUT = 0.2
STDIN_READ_DEADLINE = 1.0


def _safe_git(store, *args, timeout=DEFAULT_TIMEOUT, env=None):
    """Like memory_sync._git but never raises. Offline networks, a missing
    git binary, or a hung remote all collapse into a synthetic non-zero
    CompletedProcess so every caller here can fail open uniformly instead of
    each needing its own try/except."""
    try:
        return ms._git(store, *args, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 1, stdout="",
                                           stderr="git timed out (offline?)")
    except OSError as e:
        return subprocess.CompletedProcess(args, 1, stdout="", stderr=str(e))


def _rebase_in_progress(store):
    """True if `store` is mid-rebase (an interactive/manual rebase the user is
    hand-resolving). Resolves the real git dir so a worktree `.git` *file* is
    handled too, but falls back to `<store>/.git` for a normal clone."""
    git_dir = None
    gd = _safe_git(store, "rev-parse", "--git-dir")
    if gd.returncode == 0 and gd.stdout.strip():
        git_dir = gd.stdout.strip()
        if not os.path.isabs(git_dir):
            git_dir = os.path.join(store, git_dir)
    if git_dir is None:
        git_dir = os.path.join(store, ".git")
    return (os.path.isdir(os.path.join(git_dir, "rebase-merge"))
            or os.path.isdir(os.path.join(git_dir, "rebase-apply")))


def _parse_json_dict(text):
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except (ValueError, TypeError):
        return None


def _extract_local_registry_additions(base_reg, target_reg):
    """Return (added_map, added_stores) present in target_reg vs base_reg."""
    base_map = base_reg.get("map") if isinstance(base_reg.get("map"), dict) else {}
    target_map = target_reg.get("map") if isinstance(target_reg.get("map"), dict) else {}
    added_map = {k: v for k, v in target_map.items() if base_map.get(k) != v}

    base_stores = base_reg.get("stores") if isinstance(base_reg.get("stores"), list) else []
    target_stores = target_reg.get("stores") if isinstance(target_reg.get("stores"), list) else []
    base_by_name = {
        e["name"].casefold(): e
        for e in base_stores
        if isinstance(e, dict) and isinstance(e.get("name"), str)
    }
    added_stores = [
        e for e in target_stores
        if isinstance(e, dict) and isinstance(e.get("name"), str)
        and base_by_name.get(e["name"].casefold()) != e
    ]
    return added_map, added_stores


def _save_local_registry_additions(store, added_map, added_stores, prefer_existing=False):
    """Merge added map/stores entries into <store>/.okfmem/registry.local.json."""
    if not added_map and not added_stores:
        return
    import memory_init as mi

    local_existing = mi._load_local_registry(store)
    existing_map = dict(local_existing.get("map")) if isinstance(local_existing.get("map"), dict) else {}
    if prefer_existing:
        local_map = dict(added_map)
        local_map.update(existing_map)
    else:
        local_map = existing_map
        local_map.update(added_map)
    local_new = {"map": dict(sorted(local_map.items()))}
    if added_stores or isinstance(local_existing.get("stores"), list):
        if prefer_existing:
            local_new["stores"] = mi._merge_stores(added_stores, local_existing.get("stores"))
        else:
            local_new["stores"] = mi._merge_stores(local_existing.get("stores"), added_stores)
    mi._write_local_registry(store, local_new, dry_run=False)


def _shared_registry_differs(base_reg, target_reg):
    """True when any shared key (overrides, version, default_rule, layout, etc.) differs."""
    if base_reg.get("version", 1) != target_reg.get("version", 1):
        return True
    if (base_reg.get("default_rule", "basename(git-root)")
            != target_reg.get("default_rule", "basename(git-root)")):
        return True
    keys = (set(base_reg.keys()) | set(target_reg.keys())) - {"map", "stores", "version", "default_rule"}
    return any(base_reg.get(k) != target_reg.get(k) for k in keys)


def _migrate_dirty_registry(store):
    """Move dirty map/stores edits from registry.json to registry.local.json."""
    head_out = _safe_git(store, "show", "HEAD:registry.json")
    if head_out.returncode != 0:
        return
    head_reg = _parse_json_dict(head_out.stdout)
    reg_path = os.path.join(store, "registry.json")
    try:
        with open(reg_path, "r", encoding="utf-8") as f:
            work_reg = _parse_json_dict(f.read())
    except OSError:
        return
    if head_reg is None or work_reg is None:
        return
    added_map, added_stores = _extract_local_registry_additions(head_reg, work_reg)
    if not added_map and not added_stores:
        return
    _save_local_registry_additions(store, added_map, added_stores)
    if "map" in head_reg:
        work_reg["map"] = head_reg["map"]
    else:
        work_reg.pop("map", None)
    if "stores" in head_reg:
        work_reg["stores"] = head_reg["stores"]
    else:
        work_reg.pop("stores", None)
    if work_reg == head_reg:
        _safe_git(store, "reset", "-q", "HEAD", "--", "registry.json")
        _safe_git(store, "checkout", "--", "registry.json")
    else:
        with open(reg_path, "w", encoding="utf-8") as f:
            f.write(json.dumps(work_reg, indent=2) + "\n")


def _reset_registry_only_unpushed(store):
    """If every unpushed commit changes only registry.json (and no shared key),
    move added map/stores to registry.local.json and reset HEAD to merge-base."""
    rev_list = _safe_git(store, "rev-list", "@{u}..HEAD")
    if rev_list.returncode != 0 or not rev_list.stdout.strip():
        return
    commits = rev_list.stdout.strip().splitlines()
    for c in commits:
        dt = _safe_git(store, "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", c)
        if dt.returncode != 0:
            return
        files = set(dt.stdout.strip().splitlines())
        if files != {"registry.json"}:
            return
    mb = _safe_git(store, "merge-base", "@{u}", "HEAD")
    if mb.returncode != 0 or not mb.stdout.strip():
        return
    base_sha = mb.stdout.strip()
    base_out = _safe_git(store, "show", f"{base_sha}:registry.json")
    if base_out.returncode != 0:
        return
    head_out = _safe_git(store, "show", "HEAD:registry.json")
    base_reg = _parse_json_dict(base_out.stdout)
    head_reg = _parse_json_dict(head_out.stdout) if head_out.returncode == 0 else None
    if base_reg is None or head_reg is None:
        return
    if _shared_registry_differs(base_reg, head_reg):
        return
    added_map, added_stores = _extract_local_registry_additions(base_reg, head_reg)
    _save_local_registry_additions(store, added_map, added_stores, prefer_existing=True)
    rs = _safe_git(store, "reset", "--soft", base_sha)
    if rs.returncode == 0:
        _safe_git(store, "reset", "-q", "HEAD", "--", "registry.json")
        _safe_git(store, "checkout", "--", "registry.json")


def _connect_shared_upstream(store):
    """Connect branch to <remote>/<branch> when both exist and share history (#319)."""
    branch_cp = _safe_git(store, "symbolic-ref", "--short", "HEAD")
    branch = branch_cp.stdout.strip() if branch_cp.returncode == 0 else ""
    if not branch:
        return False
    remotes_cp = _safe_git(store, "remote")
    remotes = ([r.strip() for r in remotes_cp.stdout.splitlines() if r.strip()]
               if remotes_cp.returncode == 0 else [])
    remote = ("origin" if "origin" in remotes
              else (remotes[0] if len(remotes) == 1 else None))
    if not remote:
        return False
    remote_ref = f"{remote}/{branch}"
    if _safe_git(store, "rev-parse", "--verify", f"refs/remotes/{remote_ref}").returncode != 0:
        return False
    if _safe_git(store, "merge-base", "HEAD", f"refs/remotes/{remote_ref}").returncode != 0:
        return False
    return _safe_git(store, "branch", "--set-upstream-to", remote_ref, branch).returncode == 0


def pull_store(store, timeout=DEFAULT_TIMEOUT, token=None):
    """Fetch + integrate remote changes into `store`. Returns a dict:

        {pulled: bool, up_to_date: bool, conflict: bool, offline: bool,
         auth_failed: bool, reason: str}

    Never raises. Exactly one of pulled/up_to_date/conflict/offline/auth_failed
    is the "headline" outcome; reason is always a short human-readable string.
    `token` authenticates the network steps (#140); with it a failed fetch is
    auth_failed, not offline, and its reason is one redacted line naming the
    store.
    """
    store = os.path.abspath(os.path.expanduser(store))
    res = {"pulled": False, "up_to_date": False, "conflict": False,
           "offline": False, "auth_failed": False, "reason": ""}
    auth_args, auth_env = ms.git_auth(token)

    if not os.path.isdir(os.path.join(store, ".git")):
        res["reason"] = f"{store} is not a git repo — nothing to pull."
        return res

    lock = None
    registry_note = ""
    moved = []
    try:
        # Short lock timeout: this may run on the SessionStart path and must
        # never make a session wait meaningfully long. A concurrent okfmem
        # sync/pull (a just-ended session's Stop hook, or a second window)
        # holding the lock is a clean no-op skip, not a 60s stall.
        lock = ms._acquire_lock(store, timeout=2)
        if lock is None:
            res["reason"] = "another okfmem sync/pull holds the lock; skipped."
            return res

        ms.clear_stale_git_state(store)

        # Check before fetch/rev-parse @{u}: a mid-rebase store has a detached
        # HEAD, so @{u} would otherwise fail as "no upstream configured".
        if _rebase_in_progress(store):
            res["reason"] = ("a rebase is already in progress in the store; "
                             "skipped.")
            return res

        fetch = _safe_git(store, *auth_args, "fetch", timeout=timeout, env=auth_env)
        if fetch.returncode != 0 and token:
            res["auth_failed"] = True
            res["reason"] = f"{store}: fetch failed: {ms.error_line(fetch.stderr, token)}"
            return res
        if fetch.returncode != 0:
            res["offline"] = True
            res["reason"] = fetch.stderr.strip() or "fetch failed (offline?)."
            return res

        upstream = _safe_git(store, "rev-parse", "@{u}")
        if upstream.returncode != 0 and _connect_shared_upstream(store):
            upstream = _safe_git(store, "rev-parse", "@{u}")
        if upstream.returncode != 0:
            res["reason"] = "no upstream configured — nothing to pull."
            return res

        # #80: On read-only machines (e.g. gaal workers), `okfmem init --yes` writes
        # this machine's roots into registry.json but never commits them. A trailing
        # uncommitted registry edit causes every later `pull --rebase --autostash`
        # to conflict when popping the stash after remote changes.
        # Commit the pending registry.json edit locally before integrating so the
        # edit becomes a normal commit that rebases cleanly over upstream.
        # Never while a human is mid-rebase: `add` would mark a conflicted
        # registry.json resolved (the guard below skips the pull itself).
        if not _rebase_in_progress(store):
            reg_st = _safe_git(store, "status", "--porcelain", "--", "registry.json")
            if reg_st.returncode == 0 and reg_st.stdout.strip():
                _migrate_dirty_registry(store)
                reg_st = _safe_git(store, "status", "--porcelain", "--", "registry.json")
            if reg_st.returncode == 0 and reg_st.stdout.strip():
                add = _safe_git(store, "add", "--", "registry.json")
                commit = None
                if add.returncode == 0:
                    commit = _safe_git(store, "commit", "-m",
                                       "chore(registry): update registry.json",
                                       "--", "registry.json")
                if commit is None or commit.returncode != 0:
                    _safe_git(store, "reset", "-q", "--", "registry.json")
                    failed = add if commit is None else commit
                    detail = (failed.stderr or failed.stdout or "").strip()
                    registry_note = ("could not commit the pending registry.json"
                                     + (f": {detail.splitlines()[0]}" if detail else ""))
            if not registry_note:
                _reset_registry_only_unpushed(store)

        local = _safe_git(store, "rev-parse", "HEAD")
        if local.returncode == 0 and local.stdout.strip() == upstream.stdout.strip():
            res["up_to_date"] = True
            res["reason"] = "already up to date."
            return res

        # An untracked file the incoming commits also track blocks the pull and
        # git's refusal is indistinguishable from a rebase conflict (#245).
        # Skipped mid-rebase: the guard below must still win, and a human's
        # in-progress store is not ours to delete from.
        blocked = []
        if not _rebase_in_progress(store):
            _, blocked, moved = ms.clear_untracked_blockers(store)
        if blocked:
            res["conflict"] = True
            res["reason"] = ms.untracked_blocker_reason(blocked)
            return res

        # A clean tree can take the cheap fast-forward path. A dirty tree (or
        # a history that isn't a fast-forward) falls back to rebase, stashing
        # any local edits around it so they survive the rebase.
        status = _safe_git(store, "status", "--porcelain")
        clean = status.returncode == 0 and not status.stdout.strip()

        if clean:
            ff = _safe_git(store, *auth_args, "pull", "--ff-only", timeout=timeout,
                           env=auth_env)
            if ff.returncode == 0:
                res["pulled"] = True
                res["reason"] = "fast-forwarded."
                return res
            # Not a fast-forward (diverged history) — fall through to rebase.

        # If the store is ALREADY mid-rebase, a user is hand-resolving a
        # conflict in it. `pull --rebase` would fail instantly ("a rebase is
        # in progress") and the self-conflict `rebase --abort` below would
        # then discard their partial resolution. Bail out fail-open instead:
        # don't pull, don't abort.
        if _rebase_in_progress(store):
            res["reason"] = ("a rebase is already in progress in the store; "
                             "skipped.")
            return res

        ms._write_rebase_marker(store)
        try:
            rebase_env = {
                **(auth_env or {}),
                "GIT_REFLOG_ACTION": ms._REBASE_REFLOG_ACTION,
            }
            rb = _safe_git(store, *auth_args, "pull", "--rebase", "--autostash",
                           timeout=timeout, env=rebase_env)
            if rb.returncode != 0:
                if not ms._has_unmerged_paths(store):
                    if _rebase_in_progress(store):
                        _safe_git(store, "rebase", "--abort")
                    res["reason"] = ms.error_line(rb.stderr, token)
                    return res
                # #25, #80: a conflict confined to STATE.md snapshots, registry.json
                # or page bookkeeping is auto-resolved (prefer_local=False — a
                # read-side pull prefers the incoming snapshot on a tie; registry.json
                # takes union of maps); real page content or MEMORY.md falls through
                # to the normal abort so a human reconciles it. Post-fetch the
                # rebase is local-only, so ms helpers (no _safe_git wrapper)
                # are fine here.
                if not ms._finish_rebase_with_autoresolve(
                        store, prefer_local=False):
                    _safe_git(store, "rebase", "--abort")
                    res["conflict"] = True
                    res["reason"] = ("pull --rebase conflict — resolve the store "
                                     "by hand; tree left clean (rebase aborted).")
                    return res
            if ms._has_unmerged_paths(store):
                # The rebase completed (branch moved) but the trailing
                # autostash-pop conflicted — git exits 0 for that, so it must be
                # caught here (same latent gap #26 closed in memory_sync). #25/#80:
                # a STATE.md-, registry.json- or bookkeeping-only pop conflict is
                # resolved in place
                # and the retained autostash dropped; the mixed reset then unstages
                # the resolution so surviving local edits sit in the working tree
                # exactly as a clean autostash-pop would have left them.
                # Anything else: undo the rebase (ORIG_HEAD) and re-apply the
                # stash, restoring the original dirty tree for a human.
                if ms._auto_resolve_conflicts(store, prefer_local=False):
                    _safe_git(store, "stash", "drop")
                    _safe_git(store, "reset", "-q")
                else:
                    _safe_git(store, "reset", "--hard", "ORIG_HEAD")
                    _safe_git(store, "stash", "pop")
                    res["conflict"] = True
                    res["reason"] = ("pull --rebase autostash conflict — resolve "
                                     "the store by hand; original tree restored "
                                     "(rebase undone).")
                    return res
        finally:
            if not _rebase_in_progress(store):
                ms._remove_rebase_marker(store)
        res["pulled"] = True
        res["reason"] = "rebased onto remote."
        return res
    except (OSError, subprocess.TimeoutExpired) as e:
        # "Never raises" contract: a lock-acquire or git-region OSError
        # (perm-denied, disk full, ...) must not surface as a SessionStart
        # traceback — nor a TimeoutExpired from the unwrapped ms._git calls
        # the #25 auto-resolve region makes. Collapse to a clean fail-open
        # no-op result.
        res["pulled"] = False
        res["up_to_date"] = False
        res["conflict"] = False
        res["offline"] = False
        res["auth_failed"] = False
        res["reason"] = ms.redact(f"unexpected error; skipped ({e}).", token)
        return res
    finally:
        if lock is not None:
            ms._release_lock(store, lock)
        # Every return path above carries the failed pre-pull commit's cause.
        if registry_note:
            res["reason"] = f"{res['reason']} ({registry_note})"
        if moved:
            note = ms.displaced_note(moved)
            res["reason"] = f"{res['reason']}\n{note}" if res["reason"] else note


def _failed(reason):
    return {"pulled": False, "up_to_date": False, "conflict": False,
            "offline": False, "auth_failed": False, "reason": reason}


def pull_attached(store, timeout=DEFAULT_TIMEOUT):
    """Pull every store attached beside `store` (#139), in registry order.
    Returns [(attached_store, result)]; one store's failure never stops the
    next, and like `pull_store` this never raises. Each store takes only its
    own `$OKFMEM_GIT_TOKEN_<NAME>` (#140): a token meant for the home store
    never goes to another store's remote. Stores whose names map to one
    variable (`team-a`, `team.a`) are pulled without it, and their results carry
    `token_clash: True`."""
    try:
        engine = os.path.dirname(os.path.realpath(__file__))
        if engine not in sys.path:
            sys.path.insert(0, engine)
        import memory_init as mi

        attached = mi.attached_stores(os.path.abspath(os.path.expanduser(store)))
    except Exception as e:
        return [({"name": "?", "path": "", "remote": None},
                 _failed(f"could not read attached stores; skipped ({e})."))]
    var_counts = Counter(ms.token_env_name(a["name"]) for a in attached)
    out = []
    for a in attached:
        if not os.path.isdir(a["path"]):
            url = mi.store_remote_url(a["remote"])
            hint = f" — git clone {url} {a['path']}" if url else ""
            out.append((a, _failed(f"{a['path']} is not cloned{hint}.")))
            continue
        var = ms.token_env_name(a["name"])
        token = ms.store_token(a["name"])
        shared = token is not None and var_counts[var] > 1
        try:
            res = pull_store(a["path"], timeout=timeout,
                             token=None if shared else token)
            if shared:
                res["token_clash"] = True
                res["reason"] = (f"{res['reason']} ({var} not used: another "
                                 f"attached store's name maps to it too; rename one.)")
            out.append((a, res))
        except Exception as e:
            out.append((a, _failed(f"unexpected error; skipped ({e}).")))
    return out


def refresh_pulled_views(store, res, attached):
    """Recompile views/* of every store a pull changed or whose views are out
    of date (#249, #323). A home view also lists attached stores' pages, so an
    attached pull or an out-of-date home record refreshes it too."""
    store = os.path.abspath(os.path.expanduser(store))
    changed = [a["path"] for a, r in attached if r.get("pulled")]
    try:
        engine = os.path.dirname(os.path.realpath(__file__))
        if engine not in sys.path:
            sys.path.insert(0, engine)
        from memory_consolidate import _refresh_all_views, views_need_refresh

        targets = []
        if res.get("pulled") or changed or views_need_refresh(store):
            targets.append(store)
        for a, r in attached:
            apath = a["path"]
            if r.get("pulled") or views_need_refresh(apath):
                targets.append(apath)
        for path in dict.fromkeys(targets):
            _refresh_all_views(path)
    except Exception:
        pass  # fail-open: a view refresh never fails a pull


def unlinked_repo_notice(store):
    """Return a one-shot reminder when the session's repo has no memory link
    yet, else None.

    This runs on the SessionStart path, which is the ONLY okfmem surface that
    fires in a repo the user never ran `okfmem init` in -- and an unlinked repo
    fails invisibly (the agent simply never remembers anything), so silence is
    the wrong default. Deliberately printed even under `--quiet`: SessionStart
    stdout reaches the agent as context, and this is the one line worth the
    interruption. Never raises -- the fail-open contract covers this too.
    """
    try:
        engine = os.path.dirname(os.path.realpath(__file__))
        if engine not in sys.path:
            sys.path.insert(0, engine)
        import memory_init as mi

        state, name = mi.project_link_state(store)
        if state != "unlinked":
            return None
        return (
            f"okfmem: this repo ('{name}') is NOT wired to the memory store, "
            "so nothing said here will be remembered next session. Tell the "
            "user to run `okfmem init` once from this repo -- then continue "
            "with their request."
        )
    except Exception:
        return None


def failed_save_notices(store):
    """One line per failed user-requested save, once each; printed even under `--quiet`
    because a silent failed save loses the user's notes. Never raises."""
    try:
        engine = os.path.dirname(os.path.realpath(__file__))
        if engine not in sys.path:
            sys.path.insert(0, engine)
        import memory_capture as mc

        return mc.failed_notices(os.path.abspath(os.path.expanduser(store)))
    except Exception:
        return []


def prune_sessions(store, max_age_days=7, now=None):
    """Prune session records in <store>/.okfmem/sessions older than max_age_days."""
    sess_dir = os.path.join(store, ".okfmem", "sessions")
    if not os.path.isdir(sess_dir):
        return 0
    now_ts = time.time() if now is None else now
    cutoff = now_ts - (max_age_days * 86400)
    pruned = 0
    try:
        for entry in os.listdir(sess_dir):
            if not entry.endswith(".json"):
                continue
            path = os.path.join(sess_dir, entry)
            try:
                mtime = os.path.getmtime(path)
                if mtime < cutoff:
                    os.remove(path)
                    pruned += 1
            except OSError:
                continue
    except OSError:
        pass
    return pruned


def record_session_start(store, session_id, cwd=None):
    """Record session start baseline in <store>/.okfmem/sessions/<session_id>.json.
    Records per-repo modified timestamp and content hash of state file; a repo
    already in the record keeps its first baseline. Prunes records older than 7 days."""
    if not session_id:
        return None
    store = os.path.abspath(os.path.expanduser(store))
    sess_dir = os.path.join(store, ".okfmem", "sessions")
    os.makedirs(sess_dir, exist_ok=True)

    prune_sessions(store, max_age_days=7)

    try:
        import memory_init as mi
        mi.ensure_store_gitignore(os.path.join(store, ".gitignore"), dry_run=False)
    except Exception:
        pass

    repo = None
    try:
        import memory_init as mi
        resolved = mi.resolve_project(store, cwd=cwd or os.getcwd())
        repo = resolved.get("repo") or resolved.get("project")
    except Exception:
        repo = None

    if not repo:
        return None

    state_file = None
    candidates = [
        os.path.join(store, "state", f"{repo}.md"),
        os.path.join(store, "projects", repo, "STATE.md"),
    ]
    for c in candidates:
        if os.path.isfile(c):
            state_file = c
            break
    if state_file is None:
        try:
            import memory_init as mi
            if mi.has_layout_marker(store):
                state_file = candidates[0]
            else:
                state_file = candidates[1]
        except Exception:
            state_file = candidates[0]

    modified_ts = None
    content_hash = None
    if os.path.isfile(state_file):
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                content = f.read()
            content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            m = re.search(r"^\s*modified:\s*[\"']?([^\r\n\"']+)", content, re.MULTILINE)
            if m:
                modified_ts = m.group(1).strip()
        except OSError:
            pass

    safe_id = re.sub(r"[^a-zA-Z0-9_\-\.]", "_", session_id)
    session_path = os.path.join(sess_dir, f"{safe_id}.json")

    data = {}
    if os.path.isfile(session_path):
        try:
            with open(session_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    data = loaded
        except (OSError, ValueError):
            pass

    repos = data.setdefault("repos", {})
    # A resumed session re-fires SessionStart with the same id; keeping the first
    # baseline is what lets `state check` see a save made while it was paused.
    record = repos.get(repo)
    if not isinstance(record, dict):
        record = {"modified": modified_ts, "hash": content_hash}
    repos[repo] = record
    data[repo] = record
    if "created_at" not in data:
        data["created_at"] = datetime.now(timezone.utc).isoformat()

    tmp_path = session_path + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp_path, session_path)
    except OSError:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return None
    return session_path


def _stdin_fd(stream):
    try:
        return stream.fileno()
    except (AttributeError, OSError, ValueError):  # io.UnsupportedOperation is an OSError
        return None


def _stdin_has_data(stream, timeout=STDIN_READ_TIMEOUT):
    """True when a read would not block forever: data is ready, or the stream
    has no descriptor / is a file. An idle open pipe returns False (#247)."""
    fd = _stdin_fd(stream)
    if fd is None:
        return True
    if os.name == "nt":
        try:
            import ctypes
            import msvcrt
            from ctypes import wintypes
            kernel32 = ctypes.windll.kernel32
            kernel32.GetFileType.argtypes = [wintypes.HANDLE]
            kernel32.PeekNamedPipe.argtypes = [
                wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
            handle = msvcrt.get_osfhandle(fd)
            if kernel32.GetFileType(handle) != 3:  # not a pipe: disk/char never hang
                return True
            avail = wintypes.DWORD(0)
            end = time.monotonic() + timeout
            while True:
                if not kernel32.PeekNamedPipe(handle, None, 0, None,
                                              ctypes.byref(avail), None):
                    return False  # broken pipe: nothing more will arrive
                if avail.value > 0:
                    return True
                if time.monotonic() >= end:
                    return False
                time.sleep(0.015)
        except (OSError, ValueError, AttributeError):
            return False
    try:
        ready, _, _ = select.select([fd], [], [], timeout)
    except (OSError, ValueError):
        return False
    return bool(ready)


def _read_stdin_bounded(stream, deadline=STDIN_READ_DEADLINE):
    fd = _stdin_fd(stream)
    if fd is None:
        return stream.read()
    end = time.monotonic() + deadline
    chunks = []
    while time.monotonic() < end and _stdin_has_data(stream):
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks).decode("utf-8", errors="replace")


def _read_stdin_session_payload():
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    try:
        if not _stdin_has_data(sys.stdin):
            return {}
        raw = _read_stdin_bounded(sys.stdin)
        if not raw:
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _format_utc(dt):
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _ensure_okfmem_ignored(store):
    if not os.path.isdir(os.path.join(store, ".git")):
        return
    if _safe_git(store, "check-ignore", "-q", ".okfmem").returncode == 0:
        return
    cp = _safe_git(store, "rev-parse", "--git-path", "info/exclude")
    if cp.returncode != 0 or not cp.stdout.strip():
        return
    excl = cp.stdout.strip()
    if not os.path.isabs(excl):
        excl = os.path.join(store, excl)
    try:
        os.makedirs(os.path.dirname(excl), exist_ok=True)
        existing = b""
        if os.path.isfile(excl):
            with open(excl, "rb") as f:
                existing = f.read()
        if b".okfmem/" not in existing.splitlines():
            with open(excl, "ab") as f:
                if existing and not existing.endswith((b"\n", b"\r")):
                    f.write(b"\n")
                f.write(b".okfmem/\n")
    except OSError:
        pass


def record_pull_health(store, res, now=None):
    """Write <store>/.okfmem/health.json after a pull; lock-skips change nothing (#319)."""
    if not isinstance(res, dict) or not store or not str(store).strip():
        return None
    reason_raw = (res.get("reason") or "").strip()
    if "holds the lock" in reason_raw:
        return None
    store = os.path.abspath(os.path.expanduser(store))
    if not os.path.isdir(store):
        return None

    okfmem_dir = os.path.join(store, ".okfmem")
    health_path = os.path.join(okfmem_dir, "health.json")
    existing = {}
    if os.path.isfile(health_path):
        try:
            with open(health_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    existing = loaded
        except (OSError, ValueError):
            pass

    ts = _format_utc(now or datetime.now(timezone.utc))
    if res.get("pulled") or res.get("up_to_date"):
        data = {"last_ok": ts, "failing_since": None, "reason": None}
    else:
        first_line = reason_raw.splitlines()[0].strip() if reason_raw else "pull failed"
        data = {
            "last_ok": existing.get("last_ok"),
            "failing_since": existing.get("failing_since") or ts,
            "reason": first_line,
        }

    tmp_path = health_path + ".tmp"
    try:
        _ensure_okfmem_ignored(store)
        os.makedirs(okfmem_dir, exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp_path, health_path)
    except OSError:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return None
    return data


def _has_remote(store):
    if not os.path.isdir(os.path.join(store, ".git")):
        return True
    cp = _safe_git(store, "remote")
    return cp.returncode == 0 and bool(cp.stdout.strip())


def _format_age(seconds):
    days = int(seconds // 86400)
    if days >= 2:
        return f"{days} days"
    if days == 1:
        return "1 day"
    return f"{int(seconds // 3600)}h"


def _claim_nudge_stale(okfmem_dir, today_date, interval_days):
    """Atomically check and claim the stale-store cooldown under a per-store lock (#319)."""
    os.makedirs(okfmem_dir, exist_ok=True)
    lock_path = os.path.join(okfmem_dir, "nudge_stale.lock")
    nudge_file = os.path.join(okfmem_dir, "nudge_stale")
    deadline = time.monotonic() + 2.0
    fd = None
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock_path) > 30:
                    os.remove(lock_path)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
    try:
        if os.path.isfile(nudge_file):
            try:
                with open(nudge_file, "r", encoding="utf-8") as f:
                    last_date = datetime.strptime(f.read().strip(), "%Y-%m-%d").date()
                if (today_date - last_date).days < interval_days:
                    return False
            except (OSError, ValueError):
                pass
        tmp_path = f"{nudge_file}.{os.getpid()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(today_date.strftime("%Y-%m-%d"))
        os.replace(tmp_path, nudge_file)
        return True
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.remove(lock_path)
        except OSError:
            pass


def _quote_store_arg(store, is_windows=None):
    if is_windows is None:
        is_windows = os.name == "nt"
    if not is_windows:
        return shlex.quote(store)
    quoted = subprocess.list2cmdline([store])
    if quoted.startswith('"') and quoted.endswith('"'):
        return quoted
    escaped = store.replace('"', '\\"')
    if escaped.endswith("\\"):
        escaped += "\\"
    return f'"{escaped}"'


def stale_store_notice(store, label=None, now=None):
    """Return a one-line notice when <store> has failed for >24h (#319), rate-limited
    to once a day (once a week with no remote) via <store>/.okfmem/nudge_stale."""
    try:
        if not store or not str(store).strip():
            return None
        store = os.path.abspath(os.path.expanduser(store))
        okfmem_dir = os.path.join(store, ".okfmem")
        health_path = os.path.join(okfmem_dir, "health.json")
        if not os.path.isfile(health_path):
            return None
        with open(health_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None
        failing_since = data.get("failing_since")
        if not failing_since:
            return None
        failing_dt = datetime.fromisoformat(failing_since.replace("Z", "+00:00"))
        if failing_dt.tzinfo is None:
            failing_dt = failing_dt.replace(tzinfo=timezone.utc)
        now_dt = now or datetime.now(timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        age_secs = (now_dt - failing_dt).total_seconds()
        if age_secs <= 86400:
            return None

        interval_days = 7 if not _has_remote(store) else 1
        today_date = now_dt.astimezone(timezone.utc).date()
        if not _claim_nudge_stale(okfmem_dir, today_date, interval_days):
            return None

        age_str = _format_age(age_secs)
        reason = (data.get("reason") or "pull failed").splitlines()[0].strip()
        prefix = f"okfmem pull [{label}]" if label else "okfmem pull"
        quoted = _quote_store_arg(store)
        cmd = f"okfmem pull --store {quoted}"
        return (f"{prefix}: store has not updated for {age_str} ({reason}). "
                f"Run `{cmd}` to inspect.")
    except Exception:
        return None


def check_inbox_nudge(store, quiet=False):
    """Check pending inbox count and print nudge if over threshold.
    For quiet pulls, at most once per day per store, persisted in <store>/.okfmem/nudge_inbox."""
    try:
        from memory_inbox import count_pending, nudge_line, DEFAULT_THRESHOLD
        count = count_pending(store)
        if count <= DEFAULT_THRESHOLD:
            return
        if not quiet:
            print(nudge_line(count))
            return

        # Quiet mode: once per day per store
        okfmem_dir = os.path.join(store, ".okfmem")
        nudge_file = os.path.join(okfmem_dir, "nudge_inbox")
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if os.path.exists(nudge_file):
            try:
                with open(nudge_file, "r", encoding="utf-8") as f:
                    last_day = f.read().strip()
                if last_day == today:
                    return
            except OSError:
                pass
        try:
            import memory_init as mi
            mi.ensure_store_gitignore(os.path.join(store, ".gitignore"), dry_run=False)
            os.makedirs(okfmem_dir, exist_ok=True)
            with open(nudge_file, "w", encoding="utf-8") as f:
                f.write(today)
        except OSError:
            pass
        print(nudge_line(count))
    except Exception:
        pass


def emit_output(lines, failed_lines, hook_mode):
    """Print pull's lines: plain by hand, hook JSON under SessionStart. Claude Code shows the
    user only `systemMessage`; `additionalContext` goes to the model (#260)."""
    if not hook_mode:
        for line in lines:
            print(line)
        return
    if not lines:
        return
    doc = {"hookSpecificOutput": {"hookEventName": "SessionStart",
                                  "additionalContext": "\n".join(lines)}}
    if failed_lines:
        doc["systemMessage"] = "\n".join(failed_lines)
    print(json.dumps(doc))


def main():
    # A capture worker's `claude -p` child loads the user's hooks (#184).
    if os.environ.get("OKFMEM_INTERNAL") == "1":
        sys.exit(0)
    ap = argparse.ArgumentParser(
        description="Fetch + integrate remote changes into the okfmem store "
                    "(fast-forward when clean, rebase --autostash otherwise).")
    ap.add_argument("--store", default=os.environ.get("OKFMEM_STORE",
                    os.path.expanduser("~/okfmem-store")))
    ap.add_argument("--quiet", action="store_true",
                    help="suppress output (for hook/automation use) -- the "
                         "unlinked-repo reminder still prints, since a silent "
                         "unlinked repo is the failure it exists to catch")
    ap.add_argument("--session", default=None,
                    help="session ID for writing baseline record in .okfmem/sessions/<session_id>.json")
    ap.add_argument("--no-views", action="store_true",
                    help="fetch only: do not recompile views/ after new commits")
    ap.add_argument("--no-failed-notices", action="store_true",
                    help="leave failed saves unannounced, for a caller that discards stdout")
    args = ap.parse_args()

    payload = _read_stdin_session_payload()
    hook_mode = payload.get("hook_event_name") == "SessionStart"
    out, failed_lines = [], []

    def say(line, failed=False):
        out.append(line)
        if failed:
            failed_lines.append(line)

    res = pull_store(args.store, token=ms.store_token())
    record_pull_health(args.store, res)
    if not args.quiet or res.get("auth_failed"):
        say(f"okfmem pull: {res['reason']}")
    stale = stale_store_notice(args.store)
    if stale:
        say(stale, failed=True)
    attached = pull_attached(args.store)
    for a, r in attached:
        if not args.quiet or r.get("auth_failed") or r.get("token_clash"):
            say(f"okfmem pull [{a['name']}]: {r['reason']}")
        if not a.get("path"):
            continue
        record_pull_health(a["path"], r)
        a_stale = stale_store_notice(a["path"], label=a["name"])
        if a_stale:
            say(a_stale, failed=True)

    if not args.no_views:
        refresh_pulled_views(args.store, res, attached)

    notice = unlinked_repo_notice(args.store)
    if notice:
        say(notice)

    for line in [] if args.no_failed_notices else failed_save_notices(args.store):
        say(line, failed=True)

    nudge = io.StringIO()
    with contextlib.redirect_stdout(nudge):
        check_inbox_nudge(args.store, quiet=args.quiet)
    for line in nudge.getvalue().splitlines():
        say(line)

    emit_output(out, failed_lines, hook_mode)

    try:
        prune_sessions(args.store, max_age_days=7)
    except Exception:
        pass

    session_id = args.session or payload.get("session_id")
    hook_cwd = payload.get("cwd")
    if session_id:
        try:
            record_session_start(args.store, session_id, cwd=hook_cwd)
        except Exception:
            pass  # fail-open

    # Fail-open: non-zero ONLY on a rebase conflict a human must resolve, in
    # the home store or an attached one, or when a caller-supplied token
    # failed or was withheld for a name clash (#140). Offline / no-upstream /
    # already-up-to-date all exit 0 so an automated caller never trips on this.
    results = [res] + [r for _, r in attached]
    failed = any(r["conflict"] or r.get("auth_failed") or r.get("token_clash")
                 for r in results)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
