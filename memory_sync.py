#!/usr/bin/env python3
"""okfmem sync — the single git commit+push path for the store.

Both callers share this one code path so the pull-rebase + lock logic lives in
exactly one place instead of being duplicated (and drifting) between them:

  - `memory_consolidate.py` (P3 Stop-hook job) imports `sync_store` in-process.
  - the `/okfmem-save` skill shells `okfmem sync -m "<summary>"`.

Sequence:  fetch + rebase --autostash onto origin (if do_push and do_pull)
           →  add -A  →  commit (if staged)  →  push

The pull moved BEFORE the commit (#26): folding in remote changes first means
this machine's commit lands on top of the latest shared history, instead of
being replayed over it during a post-commit rebase where it can collide with
a concurrent edit from another machine. See `memory_pull.py`'s `pull_store`
(the standalone `okfmem pull` primitive, #17) for the fetch/rebase/autostash
pattern this mirrors — that logic isn't imported here (it acquires its own
copy of this same lock, which would deadlock a caller that already holds it),
so the fetch+rebase steps are re-implemented locally against the lock this
function already holds.

`do_pull` only takes effect when `do_push` is also true — matching the prior
behavior where `do_push=False` meant "fully offline, no network calls at
all" (used by callers that want a local-only commit).

Guards:
  - A lockfile (`<store>/.git/okfmem-sync.lock`, #27 -- outside the worktree,
    so it is never staged regardless of `.gitignore` state) serializes
    concurrent windows so two sessions never race on the same working tree.
    It's a single pure-
    stdlib path on every platform (POSIX and Windows alike): `os.open` with
    `O_CREAT | O_EXCL` is atomic everywhere, so there is no fcntl/msvcrt
    branching. A lock older than `LOCK_STALE_SECONDS` is assumed to be left
    over from a process that died without releasing it and is broken rather
    than deadlocking forever.
  - A pre-commit rebase conflict confined to per-project STATE.md snapshots
    is auto-resolved (#25): STATE.md is a whole-file last-write-wins snapshot,
    so the newer `modified:` frontmatter timestamp wins (tie → the local,
    actively-saving side); registry.json and bookkeeping-only page conflicts
    are merged too (#80). Any other conflict on a durable page or MEMORY.md
    aborts the half-done rebase, commits nothing, and refuses to push (never
    force) — the caller surfaces it to the user. A rebase already in progress
    at call time (a human hand-resolving one) makes the whole sync bail early
    before any add/commit/push — fail-open, tree left untouched — so marker
    text is never staged as "resolved" and committed onto a detached HEAD.
  - Fetch failure (offline) is swallowed — falls through to add/commit/push
    as if `do_pull` were false, matching `pull_store`'s fail-open contract.
  - No-op + clean return when nothing is staged (no empty commits) and
    nothing was remote-ahead (no spurious rebase).

Caller-supplied credentials (#140): `$OKFMEM_GIT_TOKEN` authenticates the
store's HTTPS fetch and push through a one-shot credential helper, and
`--author "name <email>"` (else `$OKFMEM_GIT_AUTHOR`) authors that one commit.
Neither is ever written to `.git/config` or a credential store.

Store location: --store, else $OKFMEM_STORE, else ~/okfmem-store.
"""

import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone

from memory_frontmatter import is_stub_state_text

# A lock older than this is treated as abandoned (owning process died without
# releasing it) and is broken rather than left to deadlock future syncs.
LOCK_STALE_SECONDS = 600  # 10 minutes
PUSH_RACE_ATTEMPTS = 3
GIT_LOCK_STALE_SECONDS = 3600  # 1 hour; git holds its own locks for seconds
_GIT_LOCK_NAMES = ("index.lock", "HEAD.lock", "config.lock", "packed-refs.lock", "shallow.lock")
_REBASE_MARKER = "okfmem-rebase"
_REBASE_REFLOG_ACTION = "okfmem-rebase"
_REBASE_START_WINDOW_SECONDS = 120


def _git(store, *args, env=None, timeout=120, encoding=None, binary=False):
    cmd_env = None
    if env is not None:
        cmd_env = {**os.environ, **env}
    return subprocess.run(
        ["git", "-C", store, *args],
        capture_output=True,
        text=not binary,
        encoding=None if binary else encoding,
        timeout=timeout,
        env=cmd_env,
    )


NO_CHANGES_REASON = "no changes to commit."
TOKEN_ENV = "OKFMEM_GIT_TOKEN"
AUTHOR_ENV = "OKFMEM_GIT_AUTHOR"
# The token reaches the helper through this variable, so it never sits in argv.
_CREDENTIAL_ENV = "OKFMEM_GIT_CREDENTIAL"
# Answers `get` only: git's `store` after a good login has nowhere to persist the token.
_CREDENTIAL_HELPER = (
    '!f() { test "$1" = get || return 0; echo username=x-access-token; '
    f'printf "password=%s\\n" "${_CREDENTIAL_ENV}"; }}; f'
)
_AUTHOR_RE = re.compile(r"^\s*([^<>]*?)\s*<([^<>\s]+)>\s*$")


def token_env_name(name=None):
    """`OKFMEM_GIT_TOKEN`, or `OKFMEM_GIT_TOKEN_<NAME>` for the attached store
    <NAME> (non-alphanumerics become `_`, so distinct names can share one)."""
    if not name:
        return TOKEN_ENV
    return TOKEN_ENV + "_" + re.sub(r"[^A-Za-z0-9]", "_", name).upper()


def store_token(name=None, environ=None):
    """The caller's token for one store (#140), read from `token_env_name(name)`.
    None when unset or empty."""
    env = os.environ if environ is None else environ
    return env.get(token_env_name(name)) or None


def git_auth(token):
    """`(args, env)` that make one git call authenticate HTTP(S) with `token`.
    The empty `credential.helper` first drops every configured helper, so the
    user's keychain or manager is neither asked nor written."""
    if not token:
        return [], None
    return (
        ["-c", "credential.helper=", "-c", f"credential.helper={_CREDENTIAL_HELPER}"],
        {_CREDENTIAL_ENV: token, "GIT_TERMINAL_PROMPT": "0"},
    )


def redact(text, token):
    return text.replace(token, "***") if token and text else text


def error_line(stderr, token=None):
    """The one line of git's stderr worth reporting, with `token` redacted."""
    lines = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip()]
    pick = next((ln for ln in lines if ln.startswith(("fatal:", "error:"))),
                lines[0] if lines else "no output from git")
    return redact(pick, token)


def parse_author(value):
    """`(name, email)` from `name <email>`, or None when it is not that shape."""
    m = _AUTHOR_RE.match(value or "")
    if not m or not m.group(1):
        return None
    return m.group(1), m.group(2)


def _author_env(author):
    if author is None:
        return None
    name, email = author
    return {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}


def _show_blob(store, stage, path):
    """`git show :<stage>:<path>` decoded as UTF-8 (not the locale code page,
    since the merged text is written back as UTF-8), with CRLF and lone CR
    normalised to LF. None on a missing blob or undecodable bytes."""
    r = _git(store, "show", f":{stage}:{path}", binary=True)
    if r.returncode != 0:
        return None
    try:
        return r.stdout.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError:
        return None


def _git_dir(store):
    """Resolve the real git dir for `store` so the lockfile can live outside
    the worktree (never stageable, regardless of `.gitignore` state). `.git`
    is a directory for a normal clone but a FILE (a gitdir pointer) for a
    worktree/submodule, so this asks git rather than assuming -- the store is
    always a top-level clone in practice (never a worktree), but resolving it
    properly costs nothing and removes the assumption. Falls back to
    `<store>/.git` if git can't answer (e.g. `store` isn't a repo yet)."""
    gd = _git(store, "rev-parse", "--git-dir")
    if gd.returncode == 0 and gd.stdout.strip():
        git_dir = gd.stdout.strip()
        if not os.path.isabs(git_dir):
            git_dir = os.path.join(store, git_dir)
        return git_dir
    return os.path.join(store, ".git")


def _lock_path(store):
    # #27: lives inside `.git/` (never staged by `add -A`, never visible to
    # `git status`), so a missing/incomplete store `.gitignore` can no longer
    # cause a per-machine lockfile (this machine's PID + wall-clock) to be
    # committed into shared history. Belt-and-suspenders alongside the
    # `.gitignore` managed block `memory_init.py` now maintains (which still
    # covers `*.db` and future artifacts).
    #
    # `_git_dir` only resolves to something real when `store` is an actual
    # git repo; a plain directory (e.g. a bare `tmp_path` in a unit test, or
    # a caller that hasn't `git init`-ed yet) has no `.git` to nest under, so
    # fall back to the pre-#27 store-root path rather than a nonexistent
    # nested one.
    git_dir = _git_dir(store)
    if not os.path.isdir(git_dir):
        return os.path.join(store, ".okfmem-sync.lock")
    return os.path.join(git_dir, "okfmem-sync.lock")


def _lock_age(path):
    """Seconds since the lockfile was created, or None if it's gone already."""
    try:
        return time.time() - os.path.getmtime(path)
    except OSError:
        return None


def _lock_owner_pid(path):
    """Best-effort read of the PID recorded in the lockfile body. Returns the
    int PID, or None if the file is missing, empty, or its first token isn't a
    parseable PID (a partial/corrupt write) — callers then judge by age alone."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            tokens = f.readline().split()
        if tokens:
            return int(tokens[0])
    except (OSError, ValueError):
        pass
    return None


def _pid_alive(pid):
    """Best-effort liveness probe for a lockfile's owner. Returns True if the
    process looks alive, False if it looks gone, None if we can't tell (the
    caller then falls back to the age heuristic alone). Never raises.

    POSIX: `os.kill(pid, 0)` delivers no signal — it only probes existence and
    permission. On Windows `os.kill` maps signal 0 to CTRL_C_EVENT (it would
    signal the process group, not probe it), so we deliberately don't use it
    there and return None, deferring to the age check."""
    if pid is None or pid <= 0 or os.name == "nt":
        return None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False  # no such process — genuinely gone
    except PermissionError:
        return True  # exists but owned by another user
    except OSError:
        return None  # can't determine — defer to age


def _acquire_lock(store, timeout=60):
    """Acquire the per-store lockfile. `os.O_CREAT | os.O_EXCL` atomically
    creates-or-fails on POSIX and Windows alike, so this one code path
    serializes concurrent syncs on every platform — no conditional imports.
    The file body (PID + timestamp) is diagnostic only; staleness is judged by
    the file's own mtime (so clock skew between writer and reader doesn't
    matter) plus a best-effort liveness check on the recorded PID. Returns the
    open fd (keep it alive until the sync finishes) or None if the lock can't
    be taken within `timeout` seconds."""
    path = _lock_path(store)
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, f"{os.getpid()} {time.time()}\n".encode())
            except OSError:
                # Write failed after we won the create race — don't leak the fd
                # or leave an unbreakable-until-stale lockfile behind.
                os.close(fd)
                os.remove(path)
                raise
            return fd
        except FileExistsError:
            # Held by someone. Break it only if it's genuinely stale: older
            # than the threshold AND not owned by a still-running process (a
            # long sync is old but alive, not dead). A corrupt/empty lockfile
            # yields no PID, so age alone decides.
            age = _lock_age(path)
            owner_alive = _pid_alive(_lock_owner_pid(path))
            if age is not None and age > LOCK_STALE_SECONDS and owner_alive is not True:
                try:
                    os.remove(path)
                    continue  # broke it — retry acquisition immediately
                except OSError:
                    pass  # can't remove (raced, or Windows holds it open) —
                    # fall through to the shared timeout/backoff tail below
        # Shared tail for every non-acquire branch (fresh lock held, OR a
        # stale lock we couldn't break): honor the overall timeout, else back
        # off and retry. This is the ONLY sleep/deadline site, so a failed
        # stale-break can never busy-loop.
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.5)


def _active_rebase_dir(store):
    """Path to `rebase-merge` or `rebase-apply` if `store` is mid-rebase."""
    git_dir = None
    gd = _git(store, "rev-parse", "--git-dir")
    if gd.returncode == 0 and gd.stdout.strip():
        git_dir = gd.stdout.strip()
        if not os.path.isabs(git_dir):
            git_dir = os.path.join(store, git_dir)
    if git_dir is None:
        git_dir = os.path.join(store, ".git")
    for name in ("rebase-merge", "rebase-apply"):
        candidate = os.path.join(git_dir, name)
        if os.path.isdir(candidate):
            return candidate
    return None


def _rebase_in_progress(store):
    """True if `store` is mid-rebase (a human hand-resolving a conflict).
    Resolves the real git dir so a worktree `.git` *file* is handled too,
    falling back to `<store>/.git` for a normal clone. Mirrors
    `memory_pull._rebase_in_progress` — duplicated rather than imported to
    avoid a circular import (`memory_pull` imports this module for the
    shared `_git`/lock helpers)."""
    return _active_rebase_dir(store) is not None


def _rebase_marker_path(store):
    return os.path.join(_git_dir(store), _REBASE_MARKER)


def _write_rebase_marker(store, onto_ref=None):
    path = _rebase_marker_path(store)
    if not os.path.isdir(os.path.dirname(path)):
        return
    head = _git(store, "rev-parse", "HEAD")
    if head.returncode != 0 or not head.stdout.strip():
        return
    sym = _git(store, "symbolic-ref", "-q", "HEAD")
    head_name = sym.stdout.strip() if sym.returncode == 0 and sym.stdout.strip() else "detached HEAD"
    onto = None
    if onto_ref:
        r = _git(store, "rev-parse", onto_ref)
        if r.returncode == 0 and r.stdout.strip():
            onto = r.stdout.strip()
    meta = {"orig_head": head.stdout.strip(), "head_name": head_name, "onto": onto}
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"{os.getpid()} {time.time()}\n")
            f.write(json.dumps(meta) + "\n")
    except OSError:
        pass


def _read_rebase_file(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


def _rebase_started_by_okfmem(store):
    """True when HEAD's most recent rebase-start reflog entry is okfmem's."""
    r = _git(store, "log", "-g", "-n", "50", "--format=%gs", "HEAD")
    if r.returncode != 0:
        return False
    prefix = f"{_REBASE_REFLOG_ACTION} (start):"
    for line in r.stdout.splitlines():
        if line.startswith(prefix):
            return True
        if " (start):" in line:
            return False
    return False


def _marker_matches_rebase(store, marker, rebase_dir):
    """Prove `marker` belongs to `rebase_dir` before aborting (#318)."""
    try:
        with open(marker, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
        if len(lines) < 2:
            return False
        meta = json.loads(lines[1])
    except (OSError, ValueError, TypeError):
        return False
    if not isinstance(meta, dict):
        return False
    orig_head = meta.get("orig_head")
    head_name = meta.get("head_name")
    if not orig_head or not head_name:
        return False
    if _read_rebase_file(os.path.join(rebase_dir, "orig-head")) != orig_head:
        return False
    if _read_rebase_file(os.path.join(rebase_dir, "head-name")) != head_name:
        return False
    onto = meta.get("onto")
    if onto is not None and _read_rebase_file(os.path.join(rebase_dir, "onto")) != onto:
        return False
    try:
        marker_mtime = os.path.getmtime(marker)
        orig_path = os.path.join(rebase_dir, "orig-head")
        rebase_mtime = os.path.getmtime(orig_path)
    except OSError:
        return False
    if rebase_mtime - marker_mtime > _REBASE_START_WINDOW_SECONDS:
        return False
    return _rebase_started_by_okfmem(store)


def _remove_rebase_marker(store):
    try:
        os.remove(_rebase_marker_path(store))
    except OSError:
        pass


def clear_stale_git_state(store):
    """Remove >1h git lockfiles and abort any abandoned okfmem-started rebase.
    Never aborts a rebase without an `okfmem-rebase` marker (#318)."""
    git_dir = _git_dir(store)
    if not os.path.isdir(git_dir):
        return

    candidates = [os.path.join(git_dir, name) for name in _GIT_LOCK_NAMES]
    refs_dir = os.path.join(git_dir, "refs")
    if os.path.isdir(refs_dir):
        for root, _dirs, files in os.walk(refs_dir):
            for name in files:
                if name.endswith(".lock"):
                    candidates.append(os.path.join(root, name))

    for path in candidates:
        age = _lock_age(path)
        if age is not None and age > GIT_LOCK_STALE_SECONDS:
            try:
                os.remove(path)
            except OSError:
                pass

    marker = os.path.join(git_dir, _REBASE_MARKER)
    if not os.path.exists(marker):
        return
    alive = _pid_alive(_lock_owner_pid(marker))
    age = _lock_age(marker)
    abandoned = alive is False or (alive is None and age is not None and age > LOCK_STALE_SECONDS)
    if not abandoned:
        return
    rebase_dir = _active_rebase_dir(store)
    if rebase_dir is not None:
        if _marker_matches_rebase(store, marker, rebase_dir):
            abort = _git(store, "rebase", "--abort")
            if abort.returncode == 0 or not _rebase_in_progress(store):
                _remove_rebase_marker(store)
        else:
            _remove_rebase_marker(store)
    else:
        _remove_rebase_marker(store)


_UNMERGED_CODES = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}


def _has_unmerged_paths(store):
    """True if `git status --porcelain` shows any unmerged path. Used to catch
    the case where `git rebase --autostash` reports success (returncode 0 —
    the rebase itself completed) but the trailing autostash-pop it runs
    internally left conflict markers behind: git does NOT fold that failure
    into the rebase's exit code, so a bare `returncode != 0` check misses it
    and would let conflict markers get silently `add -A`'d and committed."""
    st = _git(store, "status", "--porcelain")
    if st.returncode != 0:
        return False
    return any(line[:2] in _UNMERGED_CODES for line in st.stdout.splitlines())


def _is_stub_state_file(full, rel_path):
    """True only when `rel_path` is `state/<name>.md`, readable, and stub-only."""
    parts = rel_path.split("/")
    if len(parts) != 2 or parts[0] != "state" or not parts[1].endswith(".md"):
        return False
    if os.path.islink(full) or not os.path.isfile(full):
        return False
    name = parts[1][:-3]
    try:
        with open(full, "r", encoding="utf-8", newline="") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError):
        return False
    return is_stub_state_text(text, name)


def _unique_displaced_dir(store):
    base = os.path.join(store, ".okfmem", "displaced")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = stamp
    idx = 1
    while os.path.exists(os.path.join(base, candidate)):
        candidate = f"{stamp}-{idx}"
        idx += 1
    return candidate, os.path.join(base, candidate)


def clear_untracked_blockers(store, upstream="@{u}"):
    """Clear untracked files that `upstream` also tracks so pull can proceed.

    Deletes files identical to the incoming blob and readable `state/<name>.md`
    seed stubs; moves any other blocker byte-for-byte under
    `<store>/.okfmem/displaced/<UTC timestamp>/<rel_path>`. Returns
    `(deleted, blocked, moved)` path lists, and `([], [], [])` mid-rebase,
    when `upstream` has no incoming commits, or when git state cannot be read.
    """
    if _rebase_in_progress(store):
        return [], [], []
    anc = _git(store, "merge-base", "--is-ancestor", upstream, "HEAD")
    if anc.returncode != 1:
        return [], [], []
    other = _git(store, "ls-files", "-z", "--others", "--exclude-standard")
    tree = _git(store, "ls-tree", "-r", "-z", "--full-tree", upstream)
    if other.returncode != 0 or tree.returncode != 0:
        return [], [], []
    untracked = {p for p in other.stdout.split("\0") if p}
    if not untracked:
        return [], [], []
    incoming = {}
    for entry in tree.stdout.split("\0"):
        meta, _, path = entry.partition("\t")
        if path in untracked:
            parts = meta.split()
            if len(parts) == 3:
                incoming[path] = (parts[0], parts[2])
    deleted, blocked, moved = [], [], []
    stamp = None
    dest_root = None
    for path in sorted(incoming):
        mode, blob = incoming[path]
        full = os.path.join(store, *path.split("/"))
        same = False
        if mode in ("100644", "100755") and not os.path.islink(full):
            h = _git(store, "hash-object", "--", path)
            same = h.returncode == 0 and h.stdout.strip() == blob
        if same or _is_stub_state_file(full, path):
            try:
                os.remove(full)
            except OSError:
                blocked.append(path)
                continue
            deleted.append(path)
        else:
            if dest_root is None:
                stamp, dest_root = _unique_displaced_dir(store)
            dest = os.path.join(dest_root, *path.split("/"))
            try:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.move(full, dest)
            except OSError:
                blocked.append(path)
                continue
            moved.append(f".okfmem/displaced/{stamp}/{path}")
    return deleted, blocked, moved


def displaced_note(moved):
    """One-line summary naming how many untracked files moved and the folder."""
    if not moved:
        return ""
    folder = "/".join(moved[0].split("/")[:3])
    noun = "file" if len(moved) == 1 else "files"
    return f"moved {len(moved)} untracked {noun} to {folder}"


def untracked_blocker_reason(paths):
    """The one-line reason for untracked files the pull would overwrite."""
    names = ", ".join(paths)
    return (
        f"untracked {names} blocks the pull: it differs from the incoming "
        "copy (not a rebase conflict); move it aside and run okfmem pull."
    )


def _unmerged_paths(store):
    """The current unmerged paths (repo-relative, '/'-separated as git prints
    them), or [] if there are none / they can't be enumerated. Callers treat
    an empty answer as "nothing safely auto-resolvable" — enumeration failure
    fails closed, never open."""
    r = _git(store, "diff", "--name-only", "--diff-filter=U")
    if r.returncode != 0:
        return []
    return [p for p in r.stdout.splitlines() if p.strip()]


# `modified:` inside YAML frontmatter. The STATE.md template stamps it at the
# top level (`modified: <ISO-8601 UTC>`); the `^\s*` also tolerates an indented
# form (e.g. nested under `metadata:` on older pages). Optionally quoted. Value
# must start with a digit so non-timestamps (`modified: null`) fall through to
# the git-time fallback / abort path.
_FRONTMATTER_MODIFIED = re.compile(r"^\s*modified:\s*[\"']?(\d[^\s\"']*)", re.MULTILINE)


def _state_modified_ts(text):
    """Parse the `modified:` timestamp out of a STATE.md blob's YAML
    frontmatter. Returns an aware datetime (naive values are assumed UTC so
    cross-side comparison never raises), or None when the frontmatter block
    or the timestamp is missing/malformed — callers then refuse to
    auto-resolve and fall back to the human path."""
    text = text.lstrip("\ufeff")
    if not text.startswith("---"):
        return None
    end = text.find("\n---", 3)
    if end == -1:
        return None
    m = _FRONTMATTER_MODIFIED.search(text[:end])
    if m is None:
        return None
    try:
        ts = datetime.fromisoformat(m.group(1))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def _side_commit_ts(store, path, ref):
    """Git commit time (last commit touching `path` reachable from `ref`) as an
    aware datetime, or None when `ref` can't be resolved / doesn't touch `path`.
    The fallback timestamp for a STATE.md side whose frontmatter has no
    parseable `modified:` (a legacy page, or one not yet re-saved under the
    `modified:`-stamping template). `%cI` is strict ISO-8601 with a timezone
    offset (e.g. `2026-07-23T13:43:47-07:00`), so `fromisoformat` (3.11+)
    always yields an aware datetime; the naive-guard is belt-and-suspenders."""
    r = _git(store, "log", "-1", "--format=%cI", ref, "--", path)
    if r.returncode != 0:
        return None
    s = r.stdout.strip()
    if not s:
        return None
    try:
        ts = datetime.fromisoformat(s)
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


_NOOP_EDITOR = "true"


def _merge_registry_conflict(incoming_text, local_text):
    """Merge stage 2 (incoming) and stage 3 (local) registry JSON content (#80).
    The registry is a map whose keys are per-machine native paths, so a union
    of both sides is always the right answer. Where both sides set the same key,
    the incoming value wins, and the local value is reported to stderr.
    Sections ('map', 'overrides') are sorted by key.
    Returns formatted JSON string with trailing newline, or None if either side
    is malformed (including a non-object section), so no side's entries are lost."""
    try:
        incoming = json.loads(incoming_text)
        local = json.loads(local_text)
    except (ValueError, TypeError):
        return None
    if not isinstance(incoming, dict) or not isinstance(local, dict):
        return None

    def merge_section(key):
        out = {}
        inc_sec = incoming.get(key, {})
        loc_sec = local.get(key, {})
        if not isinstance(inc_sec, dict) or not isinstance(loc_sec, dict):
            return None
        for root, proj in loc_sec.items():
            out[root] = proj
        for root, proj in inc_sec.items():
            if root in out and out[root] != proj:
                print(
                    f"okfmem: registry.json conflict on '{root}': "
                    f"incoming '{proj}' wins (local was '{out[root]}')",
                    file=sys.stderr,
                )
            out[root] = proj
        return dict(sorted(out.items()))

    merged = dict(local)
    merged.update(incoming)
    for key in ("map", "overrides"):
        section = merge_section(key)
        if section is None:
            return None
        merged[key] = section
    return json.dumps(merged, indent=2) + "\n"


# Per-machine access bookkeeping the Stop hook bumps (memory_consolidate
# apply_bumps) on every machine, including pull-only workers that never sync.
_BOOKKEEPING_KEYS = ("last_accessed", "access_count")
_BOOKKEEPING_LINE = re.compile(r"^(last_accessed|access_count):[ \t]*(.*?)[ \t]*$")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _frontmatter_span(text):
    """(start, end) of the frontmatter body lines, or None without frontmatter."""
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---", 3)
    if end == -1:
        return None
    return 4, end + 1


def _split_bookkeeping(text):
    """(text minus the bookkeeping frontmatter lines, {key: raw value}), or None
    when the page has no frontmatter."""
    span = _frontmatter_span(text)
    if span is None:
        return None
    start, end = span
    kept, values = [], {}
    for ln in text[start:end].splitlines(keepends=True):
        m = _BOOKKEEPING_LINE.match(ln.rstrip("\n"))
        if m:
            values[m.group(1)] = m.group(2)
        else:
            kept.append(ln)
    return text[:start] + "".join(kept) + text[end:], values


def _merge_bookkeeping_conflict(base_text, incoming_text, local_text):
    """Resolve a durable-page conflict where one side changed only the access
    bookkeeping (#80): keep the other side's content, with the later
    `last_accessed` and the higher `access_count`. Returns the merged text, or
    None when both sides changed real content (a human's job)."""
    inc = _split_bookkeeping(incoming_text)
    loc = _split_bookkeeping(local_text)
    if inc is None or loc is None:
        return None
    base = _split_bookkeeping(base_text) if base_text is not None else None
    if inc[0] == loc[0] or (base is not None and loc[0] == base[0]):
        chosen = incoming_text
    elif base is not None and inc[0] == base[0]:
        chosen = local_text
    else:
        return None

    merged = {}
    dates = [v["last_accessed"] for v in (inc[1], loc[1]) if "last_accessed" in v]
    if dates:
        if not all(_ISO_DATE.match(d) for d in dates):
            return None
        merged["last_accessed"] = max(dates)
    counts = [v["access_count"] for v in (inc[1], loc[1]) if "access_count" in v]
    if counts:
        if not all(c.isdigit() for c in counts):
            return None
        merged["access_count"] = str(max(int(c) for c in counts))

    start, end = _frontmatter_span(chosen)
    lines = []
    for ln in chosen[start:end].splitlines(keepends=True):
        m = _BOOKKEEPING_LINE.match(ln.rstrip("\n"))
        if m and m.group(1) in merged:
            lines.append(f"{m.group(1)}: {merged.pop(m.group(1))}\n")
        else:
            lines.append(ln)
    lines.extend(f"{k}: {merged[k]}\n" for k in _BOOKKEEPING_KEYS if k in merged)
    return chosen[:start] + "".join(lines) + chosen[end:]


def _is_state_path(path):
    """True if path is a state file: basename == 'STATE.md' or 'state/*.md'."""
    p = path.replace("\\", "/")
    name = p.rsplit("/", 1)[-1]
    if name == "STATE.md":
        return True
    return name.endswith(".md") and (p.startswith("state/") or "/state/" in p)


def _is_bookkeeping_page(path):
    """A durable page that carries access bookkeeping: any `.md` but the
    MEMORY*.md indexes and state files."""
    name = path.rsplit("/", 1)[-1]
    return name.endswith(".md") and not name.startswith("MEMORY") and not _is_state_path(path)


def _auto_resolve_conflicts(store, prefer_local):
    """Resolve the CURRENT unmerged set if it is confined to per-project
    STATE.md snapshots, registry.json and/or bookkeeping-only durable pages
    (#25, #80). Returns True with every
    path resolved + staged, or False having decided nothing is safe to touch
    (callers then unwind exactly as before — abort the rebase / reset + stash pop).

    STATE.md is a whole-file last-write-wins snapshot, so "which side wins"
    is decided by the newer `modified:` frontmatter timestamp; `prefer_local`
    only breaks an exact tie (sync — this machine is actively saving — passes
    True; read-side pull passes False).

    registry.json (#80) is a union of native-path maps from both sides, with
    incoming winning on key collision and local reported to stderr.

    A durable page (#80) resolves only when one side changed nothing but its
    `last_accessed`/`access_count` bookkeeping (see _merge_bookkeeping_conflict).

    Stage mapping (verified empirically; identical at both conflict points
    this hooks — a rebase content conflict and a post-rebase autostash-pop
    conflict): stage 2 (`--ours`) is the incoming/upstream side, stage 3
    (`--theirs`) is this machine's side (the replayed local commit, or the
    stashed local working-tree edit).

    Abort-safety guard: this function returns False — resolving NOTHING —
    unless every one of these holds for the ENTIRE unmerged set:
      - the set is non-empty and enumerable;
      - every path is `registry.json`, a `STATE.md`, or a durable page (a
        `MEMORY*.md` index or any other file in the set reaches the human);
      - both sides' blobs exist (no add/delete conflicts);
      - STATE.md sides yield timestamps; registry.json sides yield valid JSON;
        durable pages differ on one side only in bookkeeping.
    All decisions are made before the first write, so a refusal never leaves a
    half-resolved tree behind."""
    paths = _unmerged_paths(store)
    if not paths:
        return False
    for p in paths:
        if (p != "registry.json" and not _is_state_path(p)
                and not _is_bookkeeping_page(p)):
            return False  # an index or unknown file is in dispute — a human's job

    local_ref = "REBASE_HEAD" if _rebase_in_progress(store) else "stash@{0}"
    state_picks = []
    written_resolutions = []
    for p in paths:
        incoming = _show_blob(store, 2, p)
        local = _show_blob(store, 3, p)
        if incoming is None or local is None:
            return False  # add/delete conflict or non-UTF-8 — no safe snapshot

        if p == "registry.json":
            merged_json = _merge_registry_conflict(incoming, local)
            if merged_json is None:
                return False
            written_resolutions.append((p, merged_json))
        elif _is_bookkeeping_page(p):
            merged_page = _merge_bookkeeping_conflict(
                _show_blob(store, 1, p), incoming, local)
            if merged_page is None:
                return False  # durable memory content is in dispute — a human's job
            written_resolutions.append((p, merged_page))
        elif _is_state_path(p):
            t_inc = _state_modified_ts(incoming)
            if t_inc is None:
                t_inc = _side_commit_ts(store, p, "HEAD")
            t_loc = _state_modified_ts(local)
            if t_loc is None:
                t_loc = _side_commit_ts(store, p, local_ref)
            if t_inc is None or t_loc is None:
                return False  # neither frontmatter nor git time — human path
            if t_loc != t_inc:
                local_wins = t_loc > t_inc
            else:
                local_wins = prefer_local
            side = "--theirs" if local_wins else "--ours"
            discarded_ref = "HEAD" if local_wins else local_ref
            discarded_stage = 2 if local_wins else 3
            discarded_sha = None
            r_log = _git(store, "log", "-1", "--format=%h", discarded_ref, "--", p)
            if r_log.returncode == 0 and r_log.stdout.strip():
                discarded_sha = r_log.stdout.strip()
            if not discarded_sha:
                r_rev = _git(store, "rev-parse", "--short", f":{discarded_stage}:{p}")
                if r_rev.returncode == 0 and r_rev.stdout.strip():
                    discarded_sha = r_rev.stdout.strip()
            state_picks.append((p, side, discarded_sha or "unknown", "local" if local_wins else "incoming"))
        else:
            return False

    for p, side, discarded_sha, winner in state_picks:
        if _git(store, "checkout", side, "--", p).returncode != 0:
            return False
        if _git(store, "add", "--", p).returncode != 0:
            return False
        discarded_label = "incoming" if winner == "local" else "local"
        print(
            f"okfmem: auto-resolved conflict on '{p}' ({winner} wins; "
            f"discarded {discarded_label} side {discarded_sha}, recover with 'git show {discarded_sha}:{p}')",
            file=sys.stderr,
        )

    for p, content in written_resolutions:
        full_path = os.path.join(store, *p.split("/"))
        try:
            with open(full_path, "w", encoding="utf-8", newline="") as f:
                f.write(content)
        except OSError:
            return False
        if _git(store, "add", "--", p).returncode != 0:
            return False

    return True


_auto_resolve_state_conflicts = _auto_resolve_conflicts


def _finish_rebase_with_autoresolve(store, prefer_local):
    """We just saw `rebase` fail mid-flight. If (and only if) every stop is an
    auto-resolvable conflict (STATE.md, registry.json or a bookkeeping-only
    durable page), resolve each and drive
    the rebase to completion. Returns True when the rebase fully finished;
    False when anything wasn't safely auto-resolvable — the caller then runs
    the same `rebase --abort` unwind as before #25 (which also re-applies the
    autostash, so a partial walk loses nothing)."""
    if not _rebase_in_progress(store):
        return False  # rebase failed without leaving a conflict to resolve
    for _ in range(100):  # hard bound: a rebase replays finitely many commits
        if not _rebase_in_progress(store):
            return True
        if _unmerged_paths(store):
            if not _auto_resolve_conflicts(store, prefer_local):
                return False
        cont = _git(
            store,
            "-c",
            f"core.editor={_NOOP_EDITOR}",
            "rebase",
            "--continue",
            env={"GIT_EDITOR": _NOOP_EDITOR},
        )
        if cont.returncode != 0:
            blob = ((cont.stdout or "") + (cont.stderr or "")).lower()
            if "--skip" in blob and not _unmerged_paths(store):
                # The resolved pick became empty (incoming side won and the
                # commit carried nothing else) — old-git stops; drop it.
                if _git(
                    store, "rebase", "--skip"
                ).returncode != 0 and not _unmerged_paths(store):
                    return False
            elif not _unmerged_paths(store):
                return False  # failed for some non-conflict reason — unwind
            # else: --continue/--skip surfaced the NEXT commit's conflict —
            # loop back and try to resolve that one too.
    return False


_finish_rebase_with_state_autoresolve = _finish_rebase_with_autoresolve


def _release_lock(store, fd):
    """Close the fd and remove the lockfile. Quietly tolerates the file
    already being gone (e.g. a racing stale-lock break) — release must never
    raise, since it runs in a `finally`."""
    try:
        os.close(fd)
    except OSError:
        pass
    try:
        os.remove(_lock_path(store))
    except OSError:
        pass


def _integrate_upstream(store, before_commit=True):
    """Integrate @{u} into HEAD if they differ, auto-resolving state/registry
    conflicts. Returns `(ok, moved, conflict_reason)`."""
    upstream = _git(store, "rev-parse", "@{u}")
    if upstream.returncode != 0:
        return True, [], ""
    local = _git(store, "rev-parse", "HEAD")
    if local.returncode != 0 or local.stdout.strip() == upstream.stdout.strip():
        return True, [], ""

    _, blocked, moved = clear_untracked_blockers(store)
    suffix = " NOT committed, NOT pushed." if before_commit else " NOT pushed."
    if blocked:
        return False, moved, untracked_blocker_reason(blocked) + suffix

    when = "before commit" if before_commit else "during push retry"
    conflict_msg = (
        f"pull --rebase conflict {when} — "
        "resolve ~/okfmem-store by hand;"
        + suffix
    )
    _write_rebase_marker(store, onto_ref="@{u}")
    try:
        rb = _git(
            store,
            "rebase",
            "--autostash",
            "@{u}",
            env={"GIT_REFLOG_ACTION": _REBASE_REFLOG_ACTION},
        )
        if rb.returncode != 0:
            if not _finish_rebase_with_autoresolve(store, prefer_local=True):
                _git(store, "rebase", "--abort")
                return False, moved, conflict_msg
        if _has_unmerged_paths(store):
            if _auto_resolve_conflicts(store, prefer_local=True):
                _git(store, "stash", "drop")
            else:
                _git(store, "reset", "--hard", "ORIG_HEAD")
                _git(store, "stash", "pop")
                return False, moved, conflict_msg
    finally:
        if not _rebase_in_progress(store):
            _remove_rebase_marker(store)
    return True, moved, ""


def sync_store(store, message, do_push=True, do_pull=True, token=None, author=None,
               paths=None, prepare=None):
    """Stage everything, and if anything changed commit (+optionally pull-rebase
    + push). Returns a dict describing what happened:

        {committed: bool, sha: str|None, pushed: bool, reason: str,
         push_error: str|None, conflict: bool, auth_failed: bool}

    Never raises on the git operations themselves; the caller decides how loud
    to be. A rebase conflict returns conflict=True, pushed=False so the caller
    can tell the user to resolve `~/okfmem-store` by hand.

    `token` authenticates fetch and push (#140). With it, a failed fetch stops
    before the commit and a failed fetch or push sets auth_failed, its reason
    one redacted line naming the store. `author` is a `(name, email)` pair that
    authors and commits this sync's commit only.

    `prepare(store)` runs under the lock after the pull and before staging; it
    may return more store-relative paths to stage. `paths` limits staging and
    the commit to those paths (relative to the store), so unrelated dirty files
    stay out. `message` may be a callable, evaluated after `prepare`. A
    `prepare` error ends the sync with the reason set and nothing committed.
    """
    store = os.path.abspath(os.path.expanduser(store))
    res = {
        "committed": False,
        "sha": None,
        "pushed": False,
        "reason": "",
        "push_error": None,
        "conflict": False,
        "auth_failed": False,
    }
    auth_args, auth_env = git_auth(token)

    lock = _acquire_lock(store)
    if lock is None:
        res["reason"] = "another okfmem sync holds the lock; skipped."
        return res
    moved = []
    try:
        clear_stale_git_state(store)
        # A human (or another session) is mid hand-resolve of a store conflict
        # — `.git/rebase-merge` is present and the working tree may hold literal
        # conflict markers. Bail BEFORE any `add -A`/commit/push, fail-open, so
        # we never stage marker text as "resolved" and commit corrupted memory
        # onto a detached HEAD. This mirrors `pull_store`'s early return
        # (memory_pull.py) and must sit above every git mutation, not just the
        # pull sub-step below — the pull block is skipped on do_push=False /
        # offline / already-current, but the stage+commit path is not.
        if _rebase_in_progress(store):
            res["reason"] = (
                "a rebase is already in progress in the store; "
                "skipped (resolve ~/okfmem-store by hand)."
            )
            return res

        # Pull-before-commit (#26): fold in remote changes BEFORE staging/
        # committing local work, so this machine's commit is built on top of
        # the latest shared history rather than replayed over it afterward.
        # Only runs when do_push is also true — do_push=False means "fully
        # offline, no network calls at all," matching the prior behavior.
        if do_push and do_pull:
            fetch = _git(store, *auth_args, "fetch", env=auth_env)
            if fetch.returncode != 0 and token:
                res["auth_failed"] = True
                res["reason"] = (f"{store}: fetch failed: {error_line(fetch.stderr, token)}"
                                 " — NOT committed, NOT pushed.")
                return res
            if fetch.returncode == 0:
                ok, moved_now, conflict_reason = _integrate_upstream(
                    store, before_commit=True
                )
                moved.extend(moved_now)
                if not ok:
                    res["conflict"] = True
                    res["reason"] = conflict_reason
                    return res
                # no upstream configured — nothing to integrate, fall through.
            # fetch failure (offline) is swallowed — fall through and commit
            # locally; the push attempt below will surface as push_error.

        scope = None
        if prepare is not None:
            try:
                extra = prepare(store)
            except Exception as e:  # the caller's writes failed: commit nothing
                res["reason"] = f"prepare failed: {type(e).__name__}: {e}"
                return res
            if paths is not None:
                paths = list(paths) + list(extra or [])
        if paths is not None:
            scope = ["--", *[p for p in dict.fromkeys(paths)
                             if os.path.lexists(os.path.join(store, p))]]
        stage_error = None
        if scope is not None and len(scope) == 1:
            has_changes = False
        else:
            add_args = scope if scope is not None else ["--", "."]
            # The explicit exclusion can make git add reject an ignored directory.
            if (
                scope is None
                and _git(store, "check-ignore", "-q", ".okfmem/displaced").returncode != 0
            ):
                add_args.append(":!.okfmem/displaced")
            added = _git(store, "add", "-A", *add_args)
            if added.returncode != 0:
                # Commit nothing, but still fall through to push-when-ahead so
                # an earlier unpushed commit is not stranded by an unstageable
                # file. The reason stays "stage failed", never NO_CHANGES_REASON.
                err = (added.stderr or added.stdout or "").strip()
                stage_error = f"stage failed: {err}" if err else "stage failed."
                has_changes = False
            else:
                staged = _git(store, "diff", "--cached", "--quiet", *(scope or []))
                has_changes = staged.returncode != 0

        if has_changes:
            msg = message() if callable(message) else message
            c = _git(store, "commit", "-m", msg, *(scope or []), env=_author_env(author))
            if c.returncode != 0:
                res["reason"] = c.stdout.strip() or c.stderr.strip() or "commit failed."
                return res
            res["committed"] = True
            sha = _git(store, "rev-parse", "--short", "HEAD")
            res["sha"] = sha.stdout.strip() if sha.returncode == 0 else None
            res["reason"] = f"committed {res['sha']}: {msg}"
        else:
            res["reason"] = stage_error or NO_CHANGES_REASON

        if not do_push:
            return res

        if not has_changes:
            # Nothing new was committed this call — usually the pre-commit
            # pull above already brought us current, so skip the no-op `git
            # push` round-trip. But NOT always: an earlier offline sync may
            # have left a committed-but-unpushed local commit that the
            # rebase just replayed (e.g. its STATE.md conflict was
            # auto-resolved, #25) — HEAD is then ahead of @{u} with nothing
            # newly staged, and returning here would strand it locally.
            head = _git(store, "rev-parse", "HEAD")
            upstream = _git(store, "rev-parse", "@{u}")
            if (
                head.returncode != 0
                or upstream.returncode != 0
                or head.stdout.strip() == upstream.stdout.strip()
            ):
                return res
            if stage_error is None:
                res["reason"] = "no new changes; pushing existing unpushed local commit(s)."

        for attempt in range(PUSH_RACE_ATTEMPTS):
            before_u = _git(store, "rev-parse", "@{u}") if do_pull else None
            p = _git(store, *auth_args, "push", env=auth_env)
            if p.returncode == 0:
                res["pushed"] = True
                res["push_error"] = None
                break
            if token:
                res["auth_failed"] = True
                kept = f" (committed {res['sha']} locally)" if res["committed"] else ""
                res["push_error"] = f"{store}: push failed: {error_line(p.stderr, token)}{kept}"
            else:
                res["push_error"] = p.stderr.strip() or "push failed."

            if not do_pull or attempt + 1 >= PUSH_RACE_ATTEMPTS:
                break
            if before_u is None or before_u.returncode != 0:
                break

            fetch = _git(store, *auth_args, "fetch", env=auth_env)
            if fetch.returncode != 0:
                if token:
                    res["auth_failed"] = True
                    res["push_error"] = (
                        f"{store}: fetch failed: {error_line(fetch.stderr, token)}"
                    )
                break

            after_u = _git(store, "rev-parse", "@{u}")
            if (
                after_u.returncode != 0
                or after_u.stdout.strip() == before_u.stdout.strip()
            ):
                break

            res["auth_failed"] = False
            ok, moved_now, conflict_reason = _integrate_upstream(
                store, before_commit=False
            )
            moved.extend(moved_now)
            if not ok:
                res["conflict"] = True
                res["reason"] = conflict_reason
                res["push_error"] = conflict_reason
                break

            if res["committed"]:
                sha = _git(store, "rev-parse", "--short", "HEAD")
                if sha.returncode == 0:
                    res["sha"] = sha.stdout.strip()
                    res["reason"] = f"committed {res['sha']}: {msg}"

            time.sleep(random.uniform(0.1, 0.5))
        return res
    finally:
        if moved:
            note = displaced_note(moved)
            res["reason"] = f"{res['reason']}\n{note}" if res["reason"] else note
        _release_lock(store, lock)


def main():
    ap = argparse.ArgumentParser(description="Commit + push the okfmem store.")
    ap.add_argument(
        "--store",
        default=os.environ.get("OKFMEM_STORE", os.path.expanduser("~/okfmem-store")),
    )
    ap.add_argument("-m", "--message", help="commit subject (prompted for if omitted)")
    ap.add_argument("--no-push", action="store_true", help="commit but don't push")
    ap.add_argument(
        "--no-pull",
        action="store_true",
        help="don't pull --rebase before push (single-machine)",
    )
    ap.add_argument(
        "--author",
        default=os.environ.get(AUTHOR_ENV) or None,
        help=f'"name <email>" for this commit only (default ${AUTHOR_ENV})',
    )
    args = ap.parse_args()
    author = None
    if args.author is not None:
        author = parse_author(args.author)
        if author is None:
            ap.error(f'--author / ${AUTHOR_ENV} must look like "name <email>", '
                     f"got {args.author!r}")

    # A bare `okfmem sync` shouldn't be a usage error -- ask for the subject,
    # offering a timestamped default so Enter alone works. Only prompt on a
    # real terminal: a non-tty stdin that stays open (a pipe, a background
    # shell) would block input() forever, so there the default is taken with
    # a notice. EOFError is still handled for a tty that reaches EOF. Ctrl+C
    # aborts before anything is committed. In-process callers
    # (memory_consolidate) pass `message` to sync_store directly and never
    # reach this.
    message = args.message
    if not message:
        default = "okfmem sync " + datetime.now().strftime("%Y-%m-%d %H:%M")
        stdin = sys.stdin
        isatty = getattr(stdin, "isatty", None)
        try:
            interactive = bool(stdin and callable(isatty) and isatty())
        except (ValueError, OSError):
            interactive = False  # closed or detached stdin -- not a terminal
        if interactive:
            try:
                answer = input(f"Commit message [{default}]: ").strip()
            except EOFError:
                answer = ""  # tty closed -- take the default
            except KeyboardInterrupt:
                print("\nokfmem sync: aborted -- nothing committed.")
                sys.exit(130)
        else:
            print(
                "okfmem sync: non-interactive stdin, using default commit "
                f"message '{default}'"
            )
            answer = ""
        message = answer or default

    res = sync_store(
        args.store, message, do_push=not args.no_push, do_pull=not args.no_pull,
        token=store_token(), author=author,
    )
    if res.get("auth_failed"):
        print(f"okfmem sync: {res['push_error'] or res['reason']}")
        sys.exit(1)
    print(f"okfmem sync: {res['reason']}")
    if res["pushed"]:
        print("  pushed.")
    elif res["push_error"]:
        print(f"  push failed: {res['push_error']}")
    # Non-zero exit only on a conflict the user must resolve, or (above) when a
    # caller-supplied token could not reach the remote.
    sys.exit(1 if res["conflict"] else 0)


if __name__ == "__main__":
    main()
