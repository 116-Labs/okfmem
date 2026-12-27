#!/usr/bin/env python3
"""okfmem — engine self-update (latest release tag + re-run init).

The engine is a git clone on its default branch. Updating it fetches tags from
origin and fast-forwards to the highest `vX.Y.Z` release tag on
`origin/<default>`, then re-runs `init` so any new or changed skills relink and
the managed pointer blocks refresh. install.sh / install.ps1 bootstrap the first
time; `okfmem update` is every time after.

  okfmem update            # fast-forward to latest release tag, then re-run init
  okfmem update --check    # report whether a newer release exists; change nothing
  okfmem update --main     # fast-forward to origin/<default> instead of a tag

Fast-forward only: if you have committed local engine changes that diverge from
the target, the merge refuses rather than clobbering them. Save them on a branch
and move the default branch back to the target, then update again:

  git -C "<ENGINE>" branch local-engine-work-<short-sha>
  git -C "<ENGINE>" reset --keep <target>
  okfmem update

A dirty working tree is likewise refused up front, before anything is fetched.

Store passthrough: --store (else $OKFMEM_STORE, else ~/okfmem-store) is forwarded
to the init step, which resolves it the same way every other subcommand does.
"""
import argparse
import os
import re
import subprocess
import sys

# realpath: the CLI is reached through a symlink/wrapper; resolve to the real
# engine dir so git operates on the clone, not on ~/.local/bin.
ENGINE = os.path.dirname(os.path.realpath(__file__))
KEEP_BRANCH_PREFIX = "local-engine-work-"
_RELEASE_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


def _git(*args, check=False):
    return subprocess.run(["git", "-C", ENGINE, *args],
                          capture_output=True, text=True, check=check)


def _short(ref="HEAD"):
    r = _git("rev-parse", "--short", ref)
    return r.stdout.strip() if r.returncode == 0 else "?"


def _count(rev_range):
    r = _git("rev-list", "--count", rev_range)
    return (r.stdout.strip() or "0") if r.returncode == 0 else "0"


def _upstream():
    """The current branch's upstream (e.g. `origin/main`), or None if unset."""
    r = _git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    return r.stdout.strip() if r.returncode == 0 else None


def _ensure_git_repo():
    r = _git("rev-parse", "--is-inside-work-tree")
    if r.returncode != 0 or r.stdout.strip() != "true":
        print(f"error: engine dir is not a git clone: {ENGINE}", file=sys.stderr)
        print("  okfmem update expects the engine installed via `git clone`; "
              "re-clone to enable updates.", file=sys.stderr)
        sys.exit(2)


def _engine_branch_state():
    """(current branch or None when detached, default branch; `main` if unset)."""
    cur = _git("symbolic-ref", "--short", "-q", "HEAD")
    branch = cur.stdout.strip() if cur.returncode == 0 else ""
    head = _git("symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    default = head.stdout.strip() if head.returncode == 0 else ""
    default = default.removeprefix("origin/") or "main"
    return (branch or None), default


def _latest_release(default=None):
    """Highest vX.Y.Z tag on origin/<default> (local refs only), or None."""
    if default is None:
        _, default = _engine_branch_state()
    r = _git("tag", "--merged", f"origin/{default}")
    if r.returncode != 0:
        return None
    best = None
    best_ver = None
    for line in r.stdout.splitlines():
        tag = line.strip()
        m = _RELEASE_TAG_RE.match(tag)
        if not m:
            continue
        ver = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if best_ver is None or ver > best_ver:
            best_ver = ver
            best = tag
    return best


def _keep_and_reset_hint(target, use_main=False):
    # Stash skips commits and update refuses other branches: reset the default (#174).
    # The sha suffix avoids a name clash failing `branch` while a pasted `reset` runs.
    cmd = "okfmem update --main" if use_main else "okfmem update"
    return (f"  to keep those commits and update, save them on a branch, then move this\n"
            f"  branch back to {target}:\n"
            f'    git -C "{ENGINE}" branch {KEEP_BRANCH_PREFIX}{_short()}\n'
            f'    git -C "{ENGINE}" reset --keep {target}\n'
            f"    {cmd}")


def _engine_version():
    try:
        with open(os.path.join(ENGINE, "VERSION"), encoding="utf-8") as f:
            return f.read().strip() or "unknown"
    except OSError:
        return "unknown"


def cmd_check(use_main=False):
    """Report behind/ahead relative to release tag (or upstream with --main)."""
    branch, default = _engine_branch_state()
    if branch != default:
        print(f"note: engine checkout is on '{branch or 'a detached HEAD'}', "
              f"not '{default}'; okfmem update will refuse until you switch")
    if use_main:
        up = _upstream()
        if not up:
            print("cannot check: current branch has no upstream tracking branch")
            sys.exit(1)
        fetch = _git("fetch", "--quiet")
        if fetch.returncode != 0:
            print(f"error: git fetch failed:\n{fetch.stderr.strip()}", file=sys.stderr)
            sys.exit(1)
        target = up
    else:
        fetch = _git("fetch", "--quiet", "--tags", "origin")
        if fetch.returncode != 0:
            print(f"error: git fetch failed:\n{fetch.stderr.strip()}", file=sys.stderr)
            sys.exit(1)
        target = _latest_release(default)
        if not target:
            print(
                f"error: no release tag (vX.Y.Z) found on origin/{default}; "
                f"run `okfmem update --check --main` to check {default}",
                file=sys.stderr,
            )
            sys.exit(1)
    behind = _count(f"HEAD..{target}")
    ahead = _count(f"{target}..HEAD")
    if behind == "0" and ahead == "0":
        print(f"up to date ({_short()}, tracking {target})")
    elif behind != "0":
        print(f"update available: {behind} commit(s) behind {target} "
              f"(local {_short()} -> {_short(target)})")
        if ahead != "0":
            print(f"  note: also {ahead} local commit(s) ahead — the update will "
                  f"refuse (diverged history)")
            if branch == default:
                print(_keep_and_reset_hint(target, use_main=use_main))
        print("  run: okfmem update" + (" --main" if use_main else ""))
    else:
        print(f"ahead of {target} by {ahead} commit(s); nothing to update")


def cmd_update(store_args, yes=False, use_main=False):
    """Fast-forward the engine, then re-run init. Exits with init's code."""
    # Only the default branch is updated: pulling a feature branch's upstream
    # would leave the engine off the default branch while reporting success.
    branch, default = _engine_branch_state()
    if branch != default:
        where = f"branch\n  '{branch}'" if branch else f"a detached HEAD at {_short()}"
        print(f"error: the okfmem engine is the git checkout at {ENGINE}, and it is on "
              f"{where}, not '{default}' — okfmem update only updates '{default}'.\n"
              f"  okfmem --version reports this checkout ({_engine_version()} at {_short()}).\n"
              f"  To update: commit or park the branch's work, then\n"
              f'    git -C "{ENGINE}" switch {default}\n'
              f"    okfmem update", file=sys.stderr)
        sys.exit(1)

    # Refuse on a dirty tree: a ff pull can fail partway or conflict, and we
    # must never clobber a user's local engine edits.
    dirty = [ln for ln in _git("status", "--porcelain").stdout.splitlines() if ln.strip()]
    if dirty:
        paths = ", ".join(ln[3:] for ln in dirty[:3])
        more = ", …" if len(dirty) > 3 else ""
        print(f"error: the okfmem engine is the git checkout at {ENGINE}, and it has\n"
              f"  uncommitted changes ({len(dirty)} file(s): {paths}{more}) — refusing to update.\n"
              f"  Commit them on a branch, or stash them:  "
              f'git -C "{ENGINE}" stash -u', file=sys.stderr)
        sys.exit(1)

    before = _short()
    if use_main:
        pull = _git("pull", "--ff-only")
        sys.stdout.write(pull.stdout)
        if pull.returncode != 0:
            print(pull.stderr.strip(), file=sys.stderr)
            print("error: fast-forward pull failed (diverged history or no upstream).",
                  file=sys.stderr)
            target = f"origin/{default}"
            ahead, behind = _count(f"{target}..HEAD"), _count(f"HEAD..{target}")
            # Only a diverged branch is unblocked by the reset; an ahead-only pull failed elsewhere.
            if ahead != "0" and behind != "0":
                print(f"  '{default}' has {ahead} local commit(s) not on {target}.",
                      file=sys.stderr)
                print(_keep_and_reset_hint(target, use_main=True), file=sys.stderr)
            sys.exit(1)
    else:
        fetch = _git("fetch", "--tags", "origin")
        if fetch.returncode != 0:
            print(fetch.stderr.strip(), file=sys.stderr)
            print("error: git fetch --tags origin failed.", file=sys.stderr)
            sys.exit(1)
        tag = _latest_release(default)
        if not tag:
            print(
                f"error: no release tag (vX.Y.Z) found on origin/{default}.\n"
                f"  To update from {default} instead, run: okfmem update --main",
                file=sys.stderr,
            )
            sys.exit(1)
        merge = _git("merge", "--ff-only", tag)
        sys.stdout.write(merge.stdout)
        if merge.returncode != 0:
            print(merge.stderr.strip(), file=sys.stderr)
            print("error: fast-forward update failed (diverged history or missing ref).",
                  file=sys.stderr)
            ahead, behind = _count(f"{tag}..HEAD"), _count(f"HEAD..{tag}")
            if ahead != "0" and behind != "0":
                print(f"  '{default}' has {ahead} local commit(s) not on {tag}.",
                      file=sys.stderr)
                print(_keep_and_reset_hint(tag), file=sys.stderr)
            sys.exit(1)
    after = _short()

    if before == after:
        print(f"=> engine already up to date ({after})")
    else:
        print(f"=> engine updated {before} -> {after}")

    if not yes and not sys.stdin.isatty():
        print(
            "error: non-interactive update needs consent; re-run `okfmem update --yes`",
            file=sys.stderr,
        )
        sys.exit(2)

    # Re-run init: relink new/changed skills, refresh managed pointer blocks.
    # Idempotent — the same flow install runs, safe to repeat.
    print("=> re-running init (relink skills, refresh pointers)...")
    init = os.path.join(ENGINE, "memory_init.py")
    init_args = [sys.executable, init, *store_args]
    if yes:
        init_args.append("--yes")
    r = subprocess.run(init_args)
    sys.exit(r.returncode)


def main():
    ap = argparse.ArgumentParser(prog="okfmem update")
    ap.add_argument("--check", action="store_true",
                    help="report whether a newer release exists; change nothing")
    ap.add_argument("--main", action="store_true",
                    help="target origin/<default> instead of the latest release tag")
    ap.add_argument("--yes", action="store_true",
                    help="pass consent to the init step for non-interactive updates")
    ap.add_argument("--store", help="store path, forwarded to the init step "
                    "(else $OKFMEM_STORE, else ~/okfmem-store)")
    args = ap.parse_args()

    _ensure_git_repo()
    if args.check:
        cmd_check(use_main=args.main)
    else:
        store_args = ["--store", args.store] if args.store else []
        cmd_update(store_args, yes=args.yes, use_main=args.main)


if __name__ == "__main__":
    main()
