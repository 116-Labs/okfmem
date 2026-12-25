#!/usr/bin/env python3
"""okfmem P3 — sleep-time consolidation job (Component 3).

Runs at Claude Code session end (Stop hook) — or by hand — to keep the OKF
store self-maintaining without `/memory-curate`:

  1. Access tracking. Parse the session transcript for reads/greps of pages
     in the flat `pages/` pool; bump `last_accessed`/`access_count`. The bump
     is page-level, so a page shared by several repos decays only when no
     repo's session has touched it.
  2. Decay scoring. `R = exp(-t_days / S)`, `S = access_count + 1`,
     `t_days` = days since `last_accessed` (MemoryBank Ebbinghaus).
  3. Graceful archival (never delete). Move page →
     `pages/archive/<year>/<slug>.md`, set `status: archived`, iff:
       not pinned AND type not in {user,feedback} AND scope != evergreen
       AND t_days > 30 AND R < 0.40 AND age > 14d
     Cap: <= N archives/run (default 20).
  4. Commit + push the store (guarded; reuses git, no daemon).

Guardrails: `--dry-run` prints the plan and writes nothing; never `rm` (archive
+ git history are the backstop); never touch `type: user|feedback`,
`pinned: true` or `scope: evergreen`; refuses an un-migrated `projects/` store
(no `layout: labels` marker) and, in apply mode, a store working tree that
already has uncommitted changes (unless --force / --no-commit) so it never
sweeps unrelated edits into its commit.

Store location: --store, else $OKFMEM_STORE, else ~/okfmem-store.

Access tracking is Claude-Code-only in v1 (Antigravity has no Stop hook); it is
best-effort — if the transcript is missing or unreadable, decay proceeds on
pure age (no LRU reinforcement), which is still correct.
"""
import argparse
import glob
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

# Shared git commit+push path (pull-rebase + lock) lives beside this script.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from memory_sync import sync_store  # noqa: E402
# Re-exported: memory_graduate and memory_inbox import these names from here.
from memory_frontmatter import find_frontmatter, parse_fields, parse_scope  # noqa: E402,F401

SKIP_NAMES = {"MEMORY.md", "STATE.md", "CONTEXT.md"}
DECAY_EXEMPT_TYPES = {"user", "feedback"}

# The cutover to the flat pool is big-bang: a store that still has `projects/`
# and no `layout: labels` marker is refused, pointing at the migration (#100).
MIGRATE_CMD = "okfmem migrate-to-labels"

ARCHIVE_R_MAX = 0.40      # R below this is a decay candidate
ARCHIVE_T_DAYS = 30       # untouched-for-a-month plain-language gate
ARCHIVE_AGE_DAYS = 14     # never archive a page younger than this
ARCHIVE_CAP = 20          # max archives per run (mass-sweep backstop)


# ---------------------------------------------------------------------------
# frontmatter writing (parsing is the shared memory_frontmatter module)
# ---------------------------------------------------------------------------
def update_fields(text, fm, updates):
    """Return text with each key in `updates` replaced in place (or appended
    just before the closing `---`), preserving EOL style and all other bytes."""
    eol, body_start, body_end = fm
    head, body, tail = text[:body_start], text[body_start:body_end], text[body_end:]
    remaining = dict(updates)
    out_lines = []
    for ln in body.split(eol):
        m = re.match(r"^([A-Za-z_][\w-]*):", ln)
        if m and m.group(1) in remaining:
            key = m.group(1)
            out_lines.append(f"{key}: {remaining.pop(key)}")
        else:
            out_lines.append(ln)
    new_body = eol.join(out_lines)
    appended = "".join(f"{k}: {v}{eol}" for k, v in remaining.items())
    return head + new_body + appended + tail


# ---------------------------------------------------------------------------
# access tracking
# ---------------------------------------------------------------------------
def build_alias_index(store):
    """Map each symlink target dir -> list of Claude-Code symlink alias dirs.

    A page at `<store>/pages/<rel>` may be read by the agent through a symlink
    `~/.claude/projects/<enc>/memory/<rel>` resolving to `pages/`, so both
    spellings must be matched in the transcript. Returns {real dir: [alias dir, ...]}.
    """
    aliases = {}
    pattern = os.path.expanduser("~/.claude/projects/*/memory")
    for link in glob.glob(pattern):
        if not os.path.islink(link):
            continue
        try:
            target = os.path.realpath(link)
        except OSError:
            continue
        aliases.setdefault(target, []).append(os.path.abspath(link))
    return aliases


_LAST_HOOK_PAYLOAD = {}


def read_hook_payload(args):
    """Read the Stop-hook JSON from stdin ONCE (stdin can't be re-read).

    Returns {} when not in --stdin-hook mode (a manual/--transcript run) or on
    any parse error. Callers pull `transcript_path` / `cwd` out of the result.
    """
    global _LAST_HOOK_PAYLOAD
    if args.transcript or not args.stdin_hook:
        _LAST_HOOK_PAYLOAD = {}
        return {}
    try:
        data = json.loads(sys.stdin.read() or "{}")
        if not isinstance(data, dict) or "cursor_version" in data:
            _LAST_HOOK_PAYLOAD = {}
            return {}
        _LAST_HOOK_PAYLOAD = data
        return _LAST_HOOK_PAYLOAD
    except (ValueError, OSError):
        _LAST_HOOK_PAYLOAD = {}
        return {}


def _refresh_view(store, payload=None):
    compiled = None
    try:
        from memory_init import resolve_project
        hook_cwd = payload.get("cwd") if isinstance(payload, dict) else None
        cwd = hook_cwd or os.getcwd()
        resolved = resolve_project(store, cwd=cwd)
        project = resolved.get("project")
        view_path = resolved.get("view_path")
        if project and view_path and os.path.isdir(view_path):
            compiled = resolve_project(store, cwd=cwd, compile=True).get("project")
    except Exception:
        pass
    _refresh_all_views(store, skip=compiled)


def _view_context(store, reg, name):
    """org/stack for view `name` from the first local root that resolves to it.
    Map values are matched case-insensitively and confirmed through identity,
    as `canonical_project_name` maps a case-variant entry to the store's name."""
    from memory_init import _resolve_overrides, resolve_project
    roots = sorted(r for r, p in reg["map"].items()
                   if isinstance(p, str) and p.casefold() == name.casefold()
                   and os.path.isdir(r))
    for root in roots:
        try:
            resolved = resolve_project(store, cwd=root)
        except Exception:
            continue
        if resolved.get("project") == name:
            return resolved["org"], resolved["stack"]
    return _resolve_overrides(reg, None, name, None, [])


def _views_state_path(store):
    return os.path.join(store, ".okfmem", "views.json")


def _clean_git_env():
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git_head(path):
    """Return `HEAD` SHA for a git repo at `path`, else empty string."""
    if not path or not os.path.isdir(path):
        return ""
    try:
        r = subprocess.run(
            ["git", "-C", path, "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10, env=_clean_git_env(),
        )
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _engine_stamp():
    """Return (version, commit) for the running okfmem engine."""
    engine = os.path.dirname(os.path.realpath(__file__))
    try:
        with open(os.path.join(engine, "VERSION"), encoding="utf-8") as f:
            version = f.read().strip()
    except OSError:
        version = ""
    commit = ""
    try:
        r = subprocess.run(
            ["git", "-C", engine, "rev-parse", "--show-toplevel", "HEAD"],
            capture_output=True, text=True, timeout=10, env=_clean_git_env(),
        )
        lines = r.stdout.splitlines()
        root = os.path.normcase(os.path.realpath(lines[0])) if lines else ""
        if r.returncode == 0 and len(lines) == 2 and root == os.path.normcase(engine):
            commit = lines[1].strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return version, commit


def _file_sha256(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def _current_views_state(store, reg=None):
    """Snapshot of store HEAD, attached store HEADs, engine stamp, and view hashes."""
    from memory_init import _load_registry, attached_stores

    if reg is None:
        reg = _load_registry(os.path.join(store, "registry.json"))
    version, commit = _engine_stamp()
    views_dir = os.path.join(store, "views")
    views = {}
    if os.path.isdir(views_dir):
        for name in sorted(os.listdir(views_dir)):
            if os.path.isdir(os.path.join(views_dir, name)):
                views[name] = _file_sha256(os.path.join(views_dir, name, "MEMORY.md"))
    attached = {a["name"]: _git_head(a["path"]) for a in attached_stores(store, reg)}
    return {
        "head": _git_head(store),
        "engine_version": version,
        "engine_commit": commit,
        "attached": attached,
        "views": views,
    }


def _exclude_views_state(store):
    if not os.path.exists(os.path.join(store, ".git")):
        return
    git = ["git", "-C", store]
    kwargs = {"capture_output": True, "text": True, "timeout": 10, "env": _clean_git_env()}
    record = [".okfmem/views.json"]
    ignored = subprocess.run(git + ["check-ignore", "--"] + record, **kwargs)
    if ignored.returncode == 0:
        return
    if ignored.returncode != 1:
        ignored.check_returncode()
    exclude = subprocess.run(git + ["rev-parse", "--git-path", "info/exclude"],
                             check=True, **kwargs).stdout.rstrip("\n")
    exclude = os.path.join(store, exclude)
    os.makedirs(os.path.dirname(exclude), exist_ok=True)
    # Keep the per-machine record out of sync without changing tracked files.
    rule = b"/.okfmem/views.json"
    with open(exclude, "a+b") as f:
        f.seek(0)
        if rule not in f.read().splitlines():
            f.write(b"\n" + rule + b"\n")
    if subprocess.run(git + ["check-ignore", "--"] + record, **kwargs).returncode != 0:
        raise OSError(".okfmem/views.json must be untracked and ignored")


def _write_views_state(store, reg=None):
    _exclude_views_state(store)
    path = _views_state_path(store)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = json.dumps(_current_views_state(store, reg=reg), indent=2, sort_keys=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(data + "\n")


def views_need_refresh(store):
    """True when views/ exists and .okfmem/views.json is missing or stale (#323)."""
    if not os.path.isdir(os.path.join(store, "views")):
        return False
    try:
        with open(_views_state_path(store), encoding="utf-8") as f:
            recorded = json.load(f)
    except (OSError, ValueError):
        return True
    if not isinstance(recorded, dict):
        return True
    try:
        return recorded != _current_views_state(store)
    except Exception:
        return True


def _refresh_all_views(store, skip=None):
    """Return view names, per-view failures and any setup or record error."""
    views_dir = os.path.join(store, "views")
    try:
        from memory_init import _load_registry, _resolve_aliases, compile_view
        names = sorted(n for n in os.listdir(views_dir)
                       if os.path.isdir(os.path.join(views_dir, n)))
        reg = _load_registry(os.path.join(store, "registry.json"))
    except Exception as exc:
        return [], {}, f"Could not load views or registry: {exc}"
    failed = {}
    for name in names:
        if name == skip:
            continue
        try:
            org, stack = _view_context(store, reg, name)
            compile_view(store, name, org=org, stack=stack,
                         aliases=_resolve_aliases(reg, name), reg=reg)
        except Exception as exc:
            failed[name] = str(exc)
    if not failed:
        try:
            _write_views_state(store, reg=reg)
        except Exception as exc:
            return names, failed, f"Could not write .okfmem/views.json: {exc}"
    return names, failed, None


def load_transcript(args, payload):
    """Resolve transcript text from --transcript, or the Stop-hook payload."""
    path = args.transcript or payload.get("transcript_path")
    if not path:
        return None
    path = os.path.expanduser(path)
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read()
    except OSError:
        return None


# ---------------------------------------------------------------------------
# statusline save-state badge + session breadcrumb
# ---------------------------------------------------------------------------
# A persistent, ambient reminder that beats a per-turn nudge: the Stop hook
# writes a one-token save-state that the user's statusline renders as an
# [okfmem:unsaved] / [okfmem:saved] badge (see okfmem-statusline.sh). Both
# writes are best-effort and NON-fatal — a badge is a convenience, never a
# gate — and run BEFORE the dirty-tree skip so the badge stays fresh even on a
# turn where consolidation itself defers. Opt out with OKFMEM_NO_STATUS=1.
#
# Signals are read from the transcript's STRUCTURE (tool_use blocks, user-
# authored text), never from its raw bytes. An earlier version regexed the
# JSONL as flat text, which matched the same words wherever they appeared —
# in a user message, in assistant prose, or inside the contents of any file
# read into context. That was wrong in both directions, and badly so in one:
# a session whose last real edit was followed by the mere phrase
# "/okfmem-save" (this repo's own docs and CLAUDE.md both contain it) rendered
# the green "saved" badge over genuinely uncaptured work. Parsing structure
# fixes both, because prose can no longer reach any of these fields.
WORK_TOOLS = ("Edit", "Write", "NotebookEdit", "MultiEdit")


# Writes whose target lands in an ephemeral scratch/temp root are not durable
# work: issue-body drafts, intermediate scripts, scratch notes. Counting them
# flips the badge to 'unsaved' over a session that left nothing to capture.
# Kept tight on purpose — only unambiguous throwaway roots — so the nag-over-
# lose bias survives for every real path.
#
# Design tension: path-sniffing re-introduces a semantic guess. A user who
# DELIBERATELY saves durable notes into /tmp would have that write ignored — a
# genuine 'unsaved' silently becomes a no-op, the exact failure the badge's
# nag-over-lose bias exists to avoid. Mitigation is to keep this set tight (OS
# temp roots + the harness scratchpad only, never a broad "$HOME/*.md"
# heuristic); a durable save belongs in the store or a repo, not /tmp, so the
# residual risk is small and accepted.
def _ephemeral_roots():
    roots = [tempfile.gettempdir(), "/tmp", "/private/tmp"]
    # Claude Code scratchpad, when the harness exposes it. In practice the real
    # per-session scratchpad already lives UNDER a temp root
    # (/private/tmp/claude-.../scratchpad), so it is caught by the prefix check
    # above; this probe covers a harness that relocates the scratchpad outside
    # the temp roots and exports its path.
    scratch = os.environ.get("CLAUDE_SCRATCHPAD_DIR")
    if scratch:
        roots.append(scratch)
    return tuple(os.path.normpath(r) for r in roots if r)


def is_scratch_path(path):
    """True if `path` is under a known ephemeral temp/scratch root."""
    if not isinstance(path, str) or not path:
        return False
    p = os.path.normpath(path)
    for root in _ephemeral_roots():
        if p == root or p.startswith(root + os.sep):
            return True
    # Deliberately NO blanket "any segment named 'scratchpad'" fallback. That
    # would sweep in a PROJECT-INTERNAL scratchpad/ (a committed docs/scratchpad/
    # design-notes dir is a common pattern) — a durable edit there would classify
    # work=False, clear the badge, and silently lose a real uncaptured session,
    # the exact failure this badge exists to prevent. The real harness scratchpad
    # lives under a temp root and is already caught above; on any other ambiguity
    # we return False so the badge nags 'unsaved' (benign) rather than over-match
    # a durable path (silent loss).
    return False


SAVE_SKILLS = ("okfmem-save", "primer")
# A Bash command string is still free text: `grep 'git commit'` mentions a
# commit without making one. So these are matched only at the START of a
# pipeline segment, i.e. in command position, where the word is the program
# being run rather than an argument being searched for.
COMMIT_RE = re.compile(r"git(?:\s+-\S*(?:\s+[^\s-]\S*)?)*\s+commit\b")
# The save reaches the shell in several shapes, and only the bare one used to
# match: `okfmem` is an extensionless Python script, so the real invocation is
# `python3 ~/okfmem/okfmem sync`, and Windows goes through the .ps1/.cmd
# wrappers. Missing those made the badge sit amber over a session that saved
# and pushed — systematic, not incidental, since it fired on every real save.
# Command position is still required; the prefix is stripped, not the anchor.
SAVE_BASH_RE = re.compile(
    r"(?:\S*[/\\])?okfmem(?:\.(?:ps1|cmd))?\s+sync\b"
    r"|(?:\S*[/\\])?okfmem-save\b"
)
# Quoted spans are data, not code — blanked BEFORE segmenting, because a
# separator inside a quoted regex (`grep 'a\|b'`) would otherwise split there
# and leave the quote's tail sitting in apparent command position.
QUOTED_RE = re.compile(r"'[^']*'|\"[^\"]*\"")
# Split on shell separators, then strip leading `(`, env assignments, wrappers
# and an interpreter with its flags, so `cd x && FOO=1 git commit` resolves to
# a commit and `pwsh -File ./okfmem.ps1 sync` resolves to a save. Stripping an
# interpreter cannot manufacture a save: what follows it is still required to
# be the program, so the words as plain arguments (`py build.py okfmem sync`)
# do not match.
SEGMENT_RE = re.compile(r"\|\||&&|[;\n|]")
INTERPRETER = r"(?:python3?|py|pwsh|powershell|bash|sh|zsh)(?:\.exe)?"
LEAD_RE = re.compile(
    r"^[\s(]*(?:[A-Za-z_]\w*=\S*\s+)*(?:(?:sudo|command|nohup)\s+)*"
    r"(?:(?:\S*[/\\])?" + INTERPRETER + r"\s+(?:-\S+\s+)*)?"
)
# The user invoking the skill — as a bare slash command or via Claude Code's
# `<command-name>` envelope. Anchored so a mention mid-sentence never counts.
SAVE_CMD_RE = re.compile(r"(?:^|<command-name>)\s*/(?:okfmem-save|primer)\b",
                         re.MULTILINE)


def iter_tool_uses(node):
    """Yield (name, input_dict) for every tool_use block anywhere in a record.

    Walks the parsed structure at any depth, so it works on both a full
    Claude Code envelope ({"type":"assistant","message":{"content":[...]}})
    and a bare block. Recursion descends only into parsed dicts/lists, never
    into strings — which is precisely what isolates us from file contents: a
    tool_result carrying a file that happens to contain `"name": "Edit"` holds
    it as an opaque string, so it can never be mistaken for a real tool call.
    """
    if isinstance(node, dict):
        name = node.get("name")
        inp = node.get("input")
        if isinstance(name, str) and (node.get("type") == "tool_use"
                                      or isinstance(inp, dict)):
            yield name, inp if isinstance(inp, dict) else {}
        for value in node.values():
            yield from iter_tool_uses(value)
    elif isinstance(node, list):
        for value in node:
            yield from iter_tool_uses(value)


def user_text(rec):
    """Concatenate the plain-text blocks of a USER-authored message.

    Claude Code carries tool RESULTS in user-role messages too; those arrive as
    `tool_result` blocks and are deliberately skipped, so a command's own output
    echoing "/okfmem-save" can't be read as the user invoking it.
    """
    if not isinstance(rec, dict) or rec.get("type") != "user":
        return ""
    message = rec.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(b.get("text", "") for b in content
                     if isinstance(b, dict) and b.get("type") == "text"
                     and isinstance(b.get("text"), str))


def runs_command(command, pattern):
    """True if `pattern` matches in COMMAND POSITION of any pipeline segment.

    Anchoring at a segment start is what separates running something from
    merely naming it: `git commit -m x` matches, `grep -o 'git commit'` and
    `echo "run git commit"` do not. Quoting is not parsed, so a command buried
    in `bash -c "..."` is missed — deliberate, since the dominant work signal
    is the exact Edit/Write tool set and a miss here only costs a nag.
    """
    for segment in SEGMENT_RE.split(QUOTED_RE.sub(" ", command or "")):
        if pattern.match(LEAD_RE.sub("", segment)):
            return True
    return False


def classify_record(rec):
    """-> (is_work, is_save) for one parsed transcript record."""
    work = save = False
    for name, inp in iter_tool_uses(rec):
        command = inp.get("command")
        command = command if isinstance(command, str) else ""
        if name in WORK_TOOLS:
            path = inp.get("file_path") or inp.get("notebook_path")
            if not is_scratch_path(path):
                work = True
        elif name == "Bash":
            if runs_command(command, COMMIT_RE):
                work = True
            if runs_command(command, SAVE_BASH_RE):
                save = True
        elif name == "Skill" and inp.get("skill") in SAVE_SKILLS:
            save = True
    if SAVE_CMD_RE.search(user_text(rec)):
        save = True
    return work, save


def iter_records(transcript):
    """Yield (line_index, parsed record) for each JSONL line that parses.

    Unparseable lines are skipped rather than fatal — same best-effort spirit
    as access tracking; a truncated or garbled transcript degrades to less
    signal, never to a crash.
    """
    for index, line in enumerate((transcript or "").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        yield index, record


def compute_save_state(transcript):
    """Classify this session for the badge: 'unsaved' | 'saved' | None.

    'unsaved' — real work (an Edit/Write/NotebookEdit tool use or a Bash
    `git commit`) happened with no LATER save. 'saved' — a save ran after the
    last work. None — no work this session (badge cleared). Position-based on
    LINE INDEX (last work vs last save) so re-editing after a save flips
    correctly back to 'unsaved'.

    Work and save on the same record resolve to 'unsaved': the tie breaks
    toward nagging, because a false 'unsaved' costs a redundant save while a
    false 'saved' silently loses the session.
    """
    if not transcript:
        return None
    work_pos = save_pos = -1
    for index, record in iter_records(transcript):
        is_work, is_save = classify_record(record)
        if is_work:
            work_pos = index
        if is_save:
            save_pos = index
    if work_pos < 0:
        return None
    return "saved" if save_pos > work_pos else "unsaved"


def touched_files(transcript):
    """Sorted paths of files actually written this session, for the breadcrumb.

    Structural for the same reason as the badge: the old `"file_path": "..."`
    regex over raw text also matched paths quoted inside a file's contents or
    in prose, listing files the session never touched.
    """
    paths = set()
    for _, record in iter_records(transcript):
        for name, inp in iter_tool_uses(record):
            if name not in WORK_TOOLS:
                continue
            path = inp.get("file_path") or inp.get("notebook_path")
            if isinstance(path, str) and path and not is_scratch_path(path):
                paths.add(path)
    return sorted(paths)


def status_file_path():
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    return os.path.join(base, ".okfmem-status")


def write_status_badge(state):
    """Write the one-token save-state (or clear it). Best-effort, non-fatal.

    Refuses to follow a symlink at the target — a local attacker could otherwise
    aim it at a sensitive file; the reader (okfmem-statusline.sh) is hardened the
    same way. No Claude Code config dir -> nothing to badge, skip silently."""
    path = status_file_path()
    try:
        if os.path.islink(path):
            return
        if state is None:
            if os.path.isfile(path):
                os.remove(path)
            return
        if not os.path.isdir(os.path.dirname(path)):
            return
        with open(path, "w", encoding="utf-8") as f:
            f.write(state + "\n")
    except OSError:
        pass


def write_breadcrumb(store, cwd, transcript, today):
    """Write a git-ignored single-session trail so a forgotten `/okfmem-save`
    still leaves a same-machine record. Overwritten each turn (single-session
    snapshot, like STATE.md); never committed (store `.gitignore` covers
    `.session-trail.md`). Best-effort, non-fatal."""
    path = os.path.join(store, ".session-trail.md")
    try:
        if os.path.islink(path):
            return
        touched = touched_files(transcript)
        lines = [f"# okfmem session trail — {today.isoformat()}", ""]
        if cwd:
            lines.append(f"- cwd: {cwd}")
        if touched:
            lines.append(f"- files touched ({len(touched)}):")
            lines += [f"    - {p}" for p in touched[:40]]
            if len(touched) > 40:
                lines.append(f"    - … +{len(touched) - 40} more")
        else:
            lines.append("- files touched: none detected")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except OSError:
        pass


def update_statusline(args, store, today):
    """Compute + write the badge and breadcrumb, then return the transcript text
    for the caller to reuse (stdin is consumed exactly once, here). Writes are
    skipped under --dry-run ("writes nothing") and OKFMEM_NO_STATUS=1; the
    transcript is still loaded either way so the plan/summary stays accurate."""
    payload = read_hook_payload(args)
    transcript = load_transcript(args, payload)
    opted_out = os.environ.get("OKFMEM_NO_STATUS", "").lower() in ("1", "true", "yes")
    if not args.dry_run and not opted_out:
        write_status_badge(compute_save_state(transcript))
        write_breadcrumb(store, payload.get("cwd"), transcript, today)
    return transcript


def page_touched(transcript, real_path, alias_dirs, pages_dir):
    """True if the transcript references this page by store or symlink path."""
    if transcript is None:
        return False
    rel = os.path.relpath(real_path, pages_dir)
    candidates = [real_path]
    for adir in alias_dirs:
        candidates.append(os.path.join(adir, rel))
    return any(c in transcript for c in candidates)


# ---------------------------------------------------------------------------
# decay scoring
# ---------------------------------------------------------------------------
def parse_date(s, fallback):
    try:
        return datetime.strptime(s.strip(), "%Y-%m-%d").date()
    except (ValueError, AttributeError):
        return fallback


def resolve_epoch(store, today, dry_run):
    """Decay epoch = the day access-tracking went live for this store.

    Cold-start guard: backfill seeded `last_accessed = created` (git-creation
    date), so a page written months ago but never re-read looks maximally
    decayed the instant the system turns on — which would sweep the whole store
    into archive 20/run. The timer that actually matters is "untouched *since
    tracking began*", so archival compares against `max(last_accessed, epoch)`.
    Every page thus gets a fair 30-day window post-go-live to prove usage.

    Persisted in `<store>/decay_state.json`; created on first apply run.
    """
    path = os.path.join(store, "decay_state.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            ep = parse_date(json.load(f).get("epoch", ""), None)
            if ep:
                return ep
    except (OSError, ValueError):
        pass
    if not dry_run:
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"epoch": today.isoformat()}, f)
                f.write("\n")
        except OSError:
            pass
    return today


def retention(t_days, access_count):
    s = access_count + 1
    return math.exp(-max(t_days, 0) / s)


# ---------------------------------------------------------------------------
# MEMORY.md line removal
# ---------------------------------------------------------------------------
def drop_memory_lines(memory_path, slugs, dry_run):
    """Remove index lines pointing at any archived slug. Returns dropped count."""
    if not slugs or not os.path.isfile(memory_path):
        return 0
    with open(memory_path, "r", encoding="utf-8", newline="") as f:
        text = f.read()
    eol = "\r\n" if "\r\n" in text else "\n"
    # match `](slug.md)`, `](sub/slug.md)`, or a leading `- slug.md ` bullet
    pats = [re.compile(r"[(/]" + re.escape(s) + r"\.md\)") for s in slugs]
    pats += [re.compile(r"^\s*[-*]\s+" + re.escape(s) + r"\.md\b") for s in slugs]
    kept, dropped = [], 0
    for ln in text.split(eol):
        if any(p.search(ln) for p in pats):
            dropped += 1
            continue
        kept.append(ln)
    if dropped and not dry_run:
        with open(memory_path, "w", encoding="utf-8", newline="") as f:
            f.write(eol.join(kept))
    return dropped


# ---------------------------------------------------------------------------
# main pass
# ---------------------------------------------------------------------------
def is_exempt(pinned, typ, scope):
    """Decay exemption is additive (#101); an `org:*` label exempts nothing."""
    return pinned or typ in DECAY_EXEMPT_TYPES or scope == "evergreen"


def scan_pages(pages_dir, transcript, alias_dirs, today, epoch):
    """Return (bumps, candidates) for the flat `pages/` pool.

    bumps: [(path, fm-updates)] access-reinforced pages (write even if kept).
    candidates: [dict] archivable pages, each with r/t_days/slug for sorting.
    """
    bumps, candidates = [], []
    for path in sorted(glob.glob(os.path.join(glob.escape(pages_dir), "**", "*.md"),
                                 recursive=True)):
        base = os.path.basename(path)
        if (base in SKIP_NAMES or base.startswith("MEMORY")
                or base.startswith("ck_")):
            continue
        if "archive" in os.path.relpath(path, pages_dir).split(os.sep)[:-1]:
            continue
        try:
            with open(path, "r", encoding="utf-8", newline="") as f:
                text = f.read()
        except OSError:
            continue
        fm = find_frontmatter(text)
        if not fm:
            continue
        fields = parse_fields(text, fm)
        typ = fields.get("type")
        if typ is None:
            continue

        created = parse_date(fields.get("created", ""), today)
        last_acc = parse_date(fields.get("last_accessed", ""), created)
        try:
            access_count = int(fields.get("access_count", "0"))
        except ValueError:
            access_count = 0
        pinned = fields.get("pinned", "false").strip().lower() == "true"
        status = fields.get("status", "active").strip().lower()
        scope = parse_scope(text, fm, source=path)

        touched = page_touched(transcript, path, alias_dirs, pages_dir)
        if touched:
            last_acc, access_count = today, access_count + 1
            bumps.append((path, {
                "last_accessed": today.isoformat(),
                "access_count": str(access_count),
            }))

        # Exempt pages leave here, before the candidate list, so an evergreen
        # page can never consume a slot of `--cap`.
        if status != "active" or is_exempt(pinned, typ, scope):
            continue

        # untouched *since tracking began* (cold-start guard) — see resolve_epoch
        effective_seen = max(last_acc, epoch)
        t_days = (today - effective_seen).days
        age = (today - created).days
        r = retention(t_days, access_count)
        eligible = (t_days > ARCHIVE_T_DAYS and r < ARCHIVE_R_MAX
                    and age > ARCHIVE_AGE_DAYS)
        if eligible:
            candidates.append({
                "path": path, "slug": base[:-3], "r": r,
                "t_days": t_days, "age": age, "type": typ, "fm": fm,
                "text": text,
            })
    return bumps, candidates


def apply_bumps(bumps, dry_run):
    for path, updates in bumps:
        if dry_run:
            continue
        with open(path, "r", encoding="utf-8", newline="") as f:
            text = f.read()
        fm = find_frontmatter(text)
        if not fm:
            continue
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(update_fields(text, fm, updates))


def archive_dest(store, slug, year):
    """`pages/archive/<year>/<slug>.md`, numerically suffixed on a clash."""
    dest_dir = os.path.join(store, "pages", "archive", str(year))
    dest = os.path.join(dest_dir, f"{slug}.md")
    n = 2
    while os.path.lexists(dest):
        dest = os.path.join(dest_dir, f"{slug}-{n}.md")
        n += 1
    return dest


def archive_page(cand, today, dry_run, store):
    """Move a page into the year archive, stamp status: archived. Returns dest.

    The year is `archived_on`'s, i.e. today's; every other frontmatter byte
    (labels included) is carried over unchanged."""
    src = cand["path"]
    dest = archive_dest(store, os.path.basename(src)[:-3], today.year)
    if dry_run:
        return dest
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    text = cand["text"]
    fm = find_frontmatter(text)
    text = update_fields(text, fm, {"status": "archived",
                                    "archived_on": today.isoformat()})
    while True:
        try:
            with open(dest, "x", encoding="utf-8", newline="") as f:
                f.write(text)
            break
        except FileExistsError:
            dest = archive_dest(store, os.path.basename(src)[:-3], today.year)
    os.remove(src)  # archive/ + git history are the backstop; never lost
    return dest


def _project_dir_of(path):
    """The `<store>/projects/<name>` dir that contains `path`."""
    d = os.path.dirname(path)
    while d and os.path.basename(os.path.dirname(d)) != "projects":
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return d


def store_layout_migrated(store):
    """True if the store carries the `layout: labels` marker.

    One marker check for the whole engine: init/views (#105) and consolidate
    must agree on which stores are migrated, so this defers to memory_init.
    """
    from memory_init import has_layout_marker
    return has_layout_marker(store)


def _uncommitted_count(store):
    try:
        out = subprocess.run(["git", "-C", store, "status", "--porcelain",
                              "--untracked-files=all"],
                             capture_output=True, text=True, timeout=30)
        if out.returncode != 0:
            return None
        return len([ln for ln in out.stdout.splitlines() if ln.strip()])
    except Exception:
        return None


def git_clean(store):
    try:
        out = subprocess.run(["git", "-C", store, "status", "--porcelain"],
                             capture_output=True, text=True, timeout=30)
        return out.returncode == 0 and out.stdout.strip() == ""
    except Exception:
        return False


def git_commit_push(store, n_archived, n_bumped, do_push):
    """Commit + push via the shared `okfmem sync` path (pull-rebase + lock).
    Stages the whole tree so decay_state.json (store root) rides along too —
    the old `add -A projects` left it uncommitted."""
    msg = (f"chore(okfmem): consolidate — archived {n_archived}, "
           f"reinforced {n_bumped}")
    res = sync_store(store, msg, do_push=do_push)
    print(f"  {res['reason']}")
    if res["pushed"]:
        print("  pushed.")
    elif res["push_error"]:
        print(f"  push failed: {res['push_error']}")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="print the plan, write nothing")
    ap.add_argument("--store", default=os.environ.get("OKFMEM_STORE",
                    os.path.expanduser("~/okfmem-store")))
    ap.add_argument("--transcript", help="session transcript .jsonl path")
    ap.add_argument("--stdin-hook", action="store_true",
                    help="read Stop-hook JSON from stdin for transcript_path")
    ap.add_argument("--today", help="override today (YYYY-MM-DD) for testing")
    ap.add_argument("--cap", type=int, default=ARCHIVE_CAP,
                    help=f"max archives per run (default {ARCHIVE_CAP})")
    ap.add_argument("--no-commit", action="store_true",
                    help="apply file changes but do not git commit/push")
    ap.add_argument("--no-push", action="store_true",
                    help="commit but do not push")
    ap.add_argument("--force", action="store_true",
                    help="run apply even if the store working tree is dirty")
    args = ap.parse_args(argv)
    # A capture worker's `claude -p` child loads the user's hooks (#184).
    if args.stdin_hook and os.environ.get("OKFMEM_INTERNAL") == "1":
        sys.exit(0)

    store = os.path.abspath(os.path.expanduser(args.store))
    # Both refusals run before the badge/breadcrumb write: a refused store is
    # left exactly as it was. Exit 1, not 2: a Stop hook exiting 2 blocks the stop.
    if (os.path.isdir(os.path.join(store, "projects"))
            and not store_layout_migrated(store)):
        print(f"error: {store} still uses the per-project projects/ layout; "
              f"run `{MIGRATE_CMD}` to move it to the flat pages/ pool "
              "before consolidating.", file=sys.stderr)
        sys.exit(1)
    pages_dir = os.path.join(store, "pages")
    if not os.path.isdir(pages_dir):
        print(f"error: no pages/ under {store}", file=sys.stderr)
        sys.exit(1)

    today = (parse_date(args.today, None) if args.today
             else datetime.now(timezone.utc).date())
    if today is None:
        print(f"error: bad --today {args.today!r}", file=sys.stderr)
        sys.exit(2)

    # Statusline badge + breadcrumb first: reads stdin (once), and must run even
    # on a dirty tree where consolidation below defers, so the badge stays fresh.
    transcript = update_statusline(args, store, today)

    if not args.dry_run and not args.no_commit and not args.force:
        if not git_clean(store):
            # Consolidation is idempotent background maintenance; a dirty tree
            # just means uncommitted memory writes (STATE.md, pages,
            # decay_state.json) or an in-flight `okfmem sync` this session.
            # As a Stop hook, degrade gracefully — skip this run and exit 0
            # (it runs again next session on a clean tree). Only a manual
            # invocation gets the actionable error.
            if args.stdin_hook:
                print("okfmem consolidate: store working tree dirty — "
                      "skipping this run (uncommitted memory writes or an "
                      "in-flight `okfmem sync`); will retry next session.")
                if not args.dry_run:
                    _refresh_view(store, _LAST_HOOK_PAYLOAD)
                sys.exit(0)
            print("error: store working tree is dirty — commit/stash first, "
                  "or pass --force / --no-commit.", file=sys.stderr)
            sys.exit(3)

    epoch = resolve_epoch(store, today, args.dry_run)
    alias_index = build_alias_index(store)

    aliases = alias_index.get(os.path.realpath(pages_dir), [])
    all_bumps, all_cands = scan_pages(pages_dir, transcript, aliases, today, epoch)

    # apply global archive cap: lowest retention first
    all_cands.sort(key=lambda c: (c["r"], -c["t_days"]))
    to_archive = all_cands[:args.cap]
    skipped = all_cands[args.cap:]

    print(f"store: {store}")
    print(f"today: {today.isoformat()}   epoch: {epoch.isoformat()}   "
          f"transcript: {'yes' if transcript else 'none (age-only decay)'}")
    print(f"access reinforced: {len(all_bumps)} page(s)")
    print(f"archive candidates: {len(all_cands)} "
          f"(archiving {len(to_archive)}, cap {args.cap})")
    if skipped:
        print(f"  ! {len(skipped)} over cap deferred to next run")
    for c in to_archive:
        print(f"  archive  {os.path.relpath(c['path'], store)}  "
              f"R={c['r']:.3f} t={c['t_days']}d age={c['age']}d type={c['type']}")

    # apply
    apply_bumps(all_bumps, args.dry_run)

    # No index edit here: the per-repo MEMORY views are regenerated from the
    # pool (#99), so an archived page simply drops out of the next projection.
    for c in to_archive:
        archive_page(c, today, args.dry_run, store)

    print(f"mode: {'DRY-RUN' if args.dry_run else 'APPLY'}")

    if not args.dry_run:
        _refresh_view(store, _LAST_HOOK_PAYLOAD)

    if args.dry_run:
        return
    if args.no_commit:
        n_dirty = _uncommitted_count(store)
        if n_dirty:
            print(f"  (--no-commit: not committing; {n_dirty} uncommitted file(s) left in store; "
                  "use `okfmem reindex --rebuild` to rebuild views alone)")
        else:
            print("  (--no-commit: not committing; use `okfmem reindex --rebuild` "
                  "to rebuild views alone)")
        return
    if not to_archive and not all_bumps:
        print("  nothing changed; no commit.")
        return
    git_commit_push(store, len(to_archive), len(all_bumps),
                    do_push=not args.no_push)


if __name__ == "__main__":
    main()
