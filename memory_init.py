#!/usr/bin/env python3
"""okfmem P2 — init wrapper (one-time, idempotent, cross-platform).

Anchors the OKF memory store into every AI-coding harness on this machine and
records how a working directory maps to a memory project. Re-runnable to repair.

Does five things:

  1. Detect harnesses — Claude Code (`~/.claude/`), Antigravity (`~/.gemini/`
     and/or `agy` on PATH).
  2. Create/repair the CURRENT repo's per-project memory symlink --
     `~/.claude/projects/<encoded-root>/memory` -> `<store>/projects/<name>`
     -- when the store already has a project dir for it. Without this, a
     fresh machine leaves that dir an empty real directory forever: nothing
     for the harness to auto-load, and nothing for step 3 to discover.
  3. Build/refresh `<store>/registry.json` — absolute git-root -> project name.
     Source of truth is the set of `~/.claude/projects/<encoded>/memory`
     symlinks: the symlink target's basename is the project; the encoded dir
     name decodes (filesystem-probed) to the real git root. Default rule is
     `basename(git-root)`; anything that deviates is recorded as an override.
  4. Write a managed MEMORY-POINTER block (delimited by HTML-comment markers)
     into each detected harness's global slot, editing in place between the
     markers — never duplicating, never touching surrounding content:
       Claude Code  -> ~/.claude/CLAUDE.md
       Antigravity  -> ~/.gemini/config/AGENTS.md   (global user-rule)
  5. Stale-reference cleanup — scan registered project roots' CLAUDE.md /
     AGENTS.md / CLAUDE.local.md for retired-system references (memgraph, ck,
     projector, ...). DETECTION + report only by default; actual rewriting is
     gated behind --apply-cleanup (deferred — hand-review first).

`--status` prints what is wired and any drift. Nothing here ever deletes.

Store location: --store, else $OKFMEM_STORE, else ~/okfmem-store.
"""

import argparse
import filecmp
from datetime import datetime, timezone
import glob
import json
import ntpath
import os
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time

# The auto-load byte ceiling is defined once, in memory_reindex (issue #54),
# and reused here for the status trigger (issue #53) rather than restated as
# a second number. memory_reindex only imports memory_init lazily inside a
# function, so this top-level import does not create a cycle.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from memory_reindex import MEMORY_BUDGET_BYTES, page_files  # noqa: E402

# ---------------------------------------------------------------------------
# Output formatting — TTY-gated color + status glyphs, ASCII-safe when piped
# ---------------------------------------------------------------------------
_ANSI = {
    "reset": "\033[0m",
    "bold": "\033[1m",
    "dim": "\033[2m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "red": "\033[31m",
}


def _use_color():
    return (
        sys.stdout.isatty()
        and os.environ.get("NO_COLOR") is None
        and os.environ.get("TERM") != "dumb"
    )


def _c(s, style):
    return f"{_ANSI[style]}{s}{_ANSI['reset']}" if _use_color() else s


# kind -> (unicode glyph, ascii fallback, color)
_GLYPH = {
    "ok": ("✓", "ok", "green"),
    "chg": ("~", "~", "yellow"),
    "warn": ("!", "!", "red"),
}


def glyph(kind):
    uni, ascii_, color = _GLYPH[kind]
    ch = uni if _use_color() else ascii_
    return _c(ch, color)


def _short(path):
    """Collapse the home prefix to ~ for compact, portable-looking paths."""
    home = os.path.expanduser("~")
    return (
        "~" + path[len(home) :]
        if path == home or path.startswith(home + os.sep)
        else path
    )


# ---------------------------------------------------------------------------
# Managed pointer block
# ---------------------------------------------------------------------------
MARKER_OPEN = (
    "<!-- MEMORY-POINTER v1 (managed by memory-init — do not edit between markers) -->"
)
MARKER_CLOSE = "<!-- /MEMORY-POINTER -->"

POINTER_BODY = """## Memory
Durable project memory: `~/okfmem-store/views/<PROJECT>/` (pages live in `~/okfmem-store/pages/`)
`<PROJECT>` = basename of the git root, unless overridden in `~/okfmem-store/registry.json`.
- **At session start, eagerly read `STATE.md`** (bounded active-state snapshot) and
  `MEMORY.md` (the topic index) from that dir. Harnesses without native memory
  auto-load (e.g. Antigravity) MUST read both up front — do not wait to be asked.
- To recall a topic: run `okfmem find <terms>` (add `--repo <PROJECT>` to narrow), then
  open the matching page. MEMORY.md does not list every page.
  Do NOT eager-read every page.
- Pages are OKF markdown. Frontmatter (`pinned`/`importance`/`status`/`access_count`) is
  maintenance metadata — ignore it when reasoning."""

POINTER_BLOCK = f"{MARKER_OPEN}\n{POINTER_BODY}\n{MARKER_CLOSE}"

# ---------------------------------------------------------------------------
# Managed store .gitignore block (#27)
# ---------------------------------------------------------------------------
# The store is data the engine owns, so its git hygiene is the engine's job
# too -- a fresh store (new machine, `curl | bash`, CI) has no `.gitignore`
# until this runs. Marker-delimited like the pointer block above: idempotent,
# re-runnable, and never clobbers a user's hand-added rules living outside
# the markers.
GITIGNORE_MARKER_OPEN = "# BEGIN okfmem-managed v1 (do not edit between markers)"
GITIGNORE_MARKER_CLOSE = "# END okfmem-managed"

GITIGNORE_LINES = (".okfmem-sync.lock", ".session-trail.md", "*.db", "views/",
                   ".okfmem/", "__pycache__/", "*.pyc", ".DS_Store")

GITIGNORE_BODY = (
    "# okfmem per-machine runtime / rebuildable -- never synced\n"
    + "\n".join(GITIGNORE_LINES)
)

GITIGNORE_BLOCK = f"{GITIGNORE_MARKER_OPEN}\n{GITIGNORE_BODY}\n{GITIGNORE_MARKER_CLOSE}"

# Retired-system references the cleanup pass looks for. The ONLY legitimate
# surviving mention is the retirement-notice sentence in ~/.claude/CLAUDE.md.
STALE_PATTERNS = [
    r"\bclaude-memory\b",  # renamed to okfmem-store
    r"\bmemgraph\b",
    r"\bread_graph\b",
    r"\bsearch_nodes\b",
    r"\bcreate_entities\b",
    r"\badd_observations\b",
    r"\bprojector\b",
    r"\bpush-primer\b",
    r"source:\s*graph",
    r"\bcontext-keeper\b",
    r"/ck:save",
    r"\bcontext\.json\b",
    r"\bck/contexts\b",
]
STALE_RE = re.compile("|".join(STALE_PATTERNS), re.IGNORECASE)

# The old data repo was renamed claude-memory -> okfmem-store. A line that only
# references that path is a mechanical, unambiguous rewrite (the one thing
# --apply-cleanup edits automatically).
CLAUDE_MEMORY_RE = re.compile(r"claude-memory")

# A line that mentions a retired system only to say it is retired is a
# *notice* (tells agents to ignore leftovers) — same class as the preserved
# sentence in ~/.claude/CLAUDE.md. Never rewrite these.
NOTICE_RE = re.compile(r"retire|do not use|no longer|removed|deprecat", re.IGNORECASE)


def classify_line(text):
    """'path' = safe claude-memory→okfmem-store swap; 'notice' = leave as-is;
    'review' = flagged but needs a human (never auto-edited)."""
    if NOTICE_RE.search(text) and not (
        CLAUDE_MEMORY_RE.search(text) and "okfmem-store" not in text
    ):
        return "notice"
    if CLAUDE_MEMORY_RE.search(text):
        return "path"
    return "review"


# ---------------------------------------------------------------------------
# Harness detection
# ---------------------------------------------------------------------------
def codex_home():
    return os.path.abspath(os.path.expanduser(os.environ.get("CODEX_HOME", "~/.codex")))


def copilot_home():
    # An empty COPILOT_HOME counts as unset, as skill_dirs() reads it; "" would resolve to cwd.
    return os.path.abspath(os.path.expanduser(os.environ.get("COPILOT_HOME") or "~/.copilot"))


def cursor_config_dir():
    # An empty CURSOR_CONFIG_DIR counts as unset; "" would resolve to cwd.
    return os.path.abspath(os.path.expanduser(os.environ.get("CURSOR_CONFIG_DIR") or "~/.cursor"))


def cursor_installed():
    return bool(shutil.which("cursor-agent"))


def codex_instructions():
    override = os.path.join(codex_home(), "AGENTS.override.md")
    return override if os.path.isfile(override) and os.path.getsize(override) else os.path.join(codex_home(), "AGENTS.md")


def _lookup_reg(d, path):
    if not path or not isinstance(d, dict):
        return None
    if path in d:
        return d[path]
    norm = os.path.normpath(path)
    if norm in d:
        return d[norm]
    norm_case = os.path.normcase(norm)
    for k, v in d.items():
        if os.path.normcase(os.path.normpath(k)) == norm_case:
            return v
    return None


def _repo_name_from_remote(url):
    """Repository slug from a git remote URL (HTTPS, SSH scp-style, ssh://, or
    a local path), without a trailing `.git`. None when no usable name."""
    if not url:
        return None
    parts = [p for p in re.split(r"[/:\\]", url.strip()) if p]
    if not parts:
        return None
    name = parts[-1]
    if name.endswith(".git"):
        name = name[: -len(".git")]
    if not name or name in (".", "..") or "@" in name:
        return None
    return name


def _owner_from_remote(url):
    """Owner / organization slug from a git remote URL, or None."""
    if not url:
        return None
    url_str = url.strip()
    if url_str.startswith("/") or (len(url_str) >= 2 and url_str[1] == ":"):
        return None
    parts = [p for p in re.split(r"[/:\\]", url_str) if p]
    if len(parts) < 2:
        return None
    owner = parts[-2]
    if not owner or owner in (".", "..") or "@" in owner or owner.isdigit():
        return None
    if owner in ("http", "https", "ssh", "git"):
        return None
    if "." in owner and not owner.startswith("."):
        return None
    return owner.lower()


def _remote_repo_owner(root):
    """Owner / org from `remote.origin.url` of the repo at `root`, or None."""
    try:
        out = subprocess.run(
            ["git", "-C", root, "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if out.returncode != 0:
        return None
    return _owner_from_remote(out.stdout)


def _detect_stack(root):
    """Detect tech stack markers in `root`. Returns a sorted list of stack names."""
    if not root or not os.path.isdir(root):
        return []
    stacks = set()
    if os.path.isfile(os.path.join(root, "pyproject.toml")) or os.path.isfile(
        os.path.join(root, "requirements.txt")
    ):
        stacks.add("python")
    if os.path.isfile(os.path.join(root, "package.json")) or os.path.isfile(
        os.path.join(root, "tsconfig.json")
    ):
        stacks.add("typescript")
    if os.path.isfile(os.path.join(root, "go.mod")):
        stacks.add("go")
    if os.path.isfile(os.path.join(root, "Cargo.toml")):
        stacks.add("rust")
    return sorted(stacks)


def _resolve_overrides(reg, root, repo, detected_org, detected_stack):
    """Resolve org and stack honoring overrides in registry.json."""
    org = detected_org
    stack = list(detected_stack)
    if not isinstance(reg, dict):
        return org, stack
    overrides = reg.get("overrides", {})
    if not isinstance(overrides, dict):
        return org, stack

    cand = _lookup_reg(overrides, root)
    if not isinstance(cand, dict):
        cand = overrides.get(repo)

    if isinstance(cand, dict):
        if "org" in cand:
            org = str(cand["org"]).lower() if cand["org"] else None
        if "stack" in cand:
            s_val = cand["stack"]
            if isinstance(s_val, str):
                stack = [s_val.lower()]
            elif isinstance(s_val, (list, tuple, set)):
                stack = sorted(str(s).lower() for s in s_val)

    org_ov = overrides.get("org")
    if isinstance(org_ov, dict):
        val = _lookup_reg(org_ov, root) or org_ov.get(repo)
        if val is not None:
            org = str(val).lower() if val else None
    elif isinstance(org_ov, str):
        org = org_ov.lower()

    stack_ov = overrides.get("stack")
    if isinstance(stack_ov, dict):
        val = _lookup_reg(stack_ov, root) or stack_ov.get(repo)
        if val is not None:
            if isinstance(val, str):
                stack = [val.lower()]
            elif isinstance(val, (list, tuple, set)):
                stack = sorted(str(s).lower() for s in val)
    elif isinstance(stack_ov, str):
        stack = [stack_ov.lower()]
    elif isinstance(stack_ov, (list, tuple, set)):
        stack = sorted(str(s).lower() for s in stack_ov)

    return org, stack


def _resolve_aliases(reg, repo):
    """Resolve one-way, non-transitive repo aliases from registry.json."""
    if not isinstance(reg, dict):
        return []
    aliases_map = reg.get("aliases", {})
    if not isinstance(aliases_map, dict):
        return []
    raw = aliases_map.get(f"repo:{repo}") or aliases_map.get(repo) or []
    if isinstance(raw, str):
        raw = [raw]
    res = []
    for item in raw:
        if not isinstance(item, str):
            continue
        item_s = item.strip().lower()
        if not item_s:
            continue
        label = item_s if ":" in item_s else f"repo:{item_s}"
        if label not in res:
            res.append(label)
    return res


def has_layout_marker(store):
    """True if the store contains the 'layout: labels' marker."""
    reg_path = os.path.join(store, "registry.json")
    if os.path.isfile(reg_path):
        try:
            with open(reg_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and data.get("layout") == "labels":
                    return True
        except (OSError, ValueError):
            pass
    for fname in ("layout.yml", ".layout", ".okfmem-layout", "layout", ".okfmem", "okfmem.yaml"):
        fpath = os.path.join(store, fname)
        if os.path.isfile(fpath):
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    content = f.read()
                    if re.search(r"layout:\s*labels", content):
                        return True
            except (OSError, UnicodeDecodeError):
                pass
    return False


_STORE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def attached_stores(store, reg=None):
    """Read stores attached beside `store` in registry.json `stores` (#139), in
    order, as dicts {name, path, remote}. Attaching is the trust decision.
    A relative `path` is relative to the home store, never the caller's cwd."""
    if reg is None:
        reg = _load_registry(os.path.join(store, "registry.json"))
    raw = reg.get("stores") if isinstance(reg, dict) else None
    if not isinstance(raw, list):
        return []
    store_abs = os.path.abspath(store)
    home = os.path.normcase(os.path.realpath(store_abs))
    out, seen = [], set()
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        name, path = entry.get("name"), entry.get("path")
        if not (isinstance(name, str) and _STORE_NAME_RE.match(name)
                and isinstance(path, str) and path.strip()):
            continue
        path = os.path.abspath(os.path.join(store_abs, os.path.expanduser(path.strip())))
        if name.casefold() in seen or os.path.normcase(os.path.realpath(path)) == home:
            continue
        seen.add(name.casefold())
        remote = entry.get("remote")
        out.append({"name": name, "path": path,
                    "remote": remote if isinstance(remote, str) and remote else None})
    return out


def store_remote_url(remote):
    """Clone URL for an attached store's `remote`; `owner/repo` means GitHub."""
    if remote and re.match(r"^[\w.-]+/[\w.-]+$", remote):
        return f"https://github.com/{remote.removesuffix('.git')}.git"
    return remote


def _memory_target(store, name):
    """Where a repo's memory link should point: the compiled view on a
    flat-pool store, else the legacy project dir (#112, #118)."""
    sub = "views" if has_layout_marker(store) else "projects"
    return os.path.join(store, sub, name)


def check_store_layout(store):
    """Check that the store layout is valid.

    If 'projects/' is present and the 'layout: labels' marker is absent,
    raise ValueError pointing to 'okfmem migrate-to-labels'.
    """
    projects_dir = os.path.join(store, "projects")
    if os.path.isdir(projects_dir) and not has_layout_marker(store):
        raise ValueError(
            f"store at '{store}' uses legacy projects/ layout without 'layout: labels' marker; "
            "run 'okfmem migrate-to-labels'"
        )


def _page_title_fallback(text, slug):
    m = re.search(r"^#\s+(.+)$", text, re.MULTILINE)
    if m:
        return m.group(1).strip()
    return slug.replace("-", " ").replace("_", " ").title()


def _format_view_pointer(page):
    target = page.get("target") or f"pages/{page['slug']}.md"
    hook = page.get("hook") or ""
    if page.get("store"):
        tag = f"(store: {page['store']})"
        hook = f"{hook} {tag}" if hook else tag
    if hook:
        return f"- [{page['title']}]({target}) — {hook}"
    return f"- [{page['title']}]({target})"


def _check_view_budget(lines):
    text = "\n".join(lines) + "\n"
    return len(lines) <= 200 and len(text.encode("utf-8")) <= 8192


def _make_view_pages_link(store, view_dir):
    _make_dir_link(os.path.join(store, "pages"), os.path.join(view_dir, "pages"))


def _make_dir_link(pages_target, link_path):
    """Link `link_path` to the directory `pages_target`: relative symlink, else
    absolute symlink, else a junction on Windows, else a copy."""
    try:
        rel_target = os.path.relpath(pages_target, os.path.dirname(link_path))
    except ValueError:
        # Windows: an attached store on another drive has no relative path.
        rel_target = pages_target
    if os.path.islink(link_path) or _is_junction(link_path):
        if os.path.normcase(os.path.realpath(link_path)) == os.path.normcase(os.path.realpath(pages_target)):
            return
        try:
            if _is_junction(link_path):
                os.rmdir(link_path)
            else:
                os.unlink(link_path)
        except OSError:
            pass
    elif os.path.isdir(link_path):
        return

    try:
        os.symlink(rel_target, link_path, target_is_directory=True)
        return
    except OSError:
        if os.name != "nt":
            try:
                os.symlink(pages_target, link_path, target_is_directory=True)
                return
            except OSError:
                pass
    if os.name == "nt":
        try:
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", link_path, pages_target],
                capture_output=True,
                text=True,
                check=True,
            )
            return
        except (OSError, subprocess.CalledProcessError):
            pass
    if os.path.isdir(pages_target):
        shutil.copytree(pages_target, link_path)


def _newer_state(candidate, current):
    """True if STATE file `candidate` carries a later `modified:` than
    `current`. A file with no parseable `modified:` (e.g. a seed stub) is
    never newer."""
    import memory_sync as ms

    def ts(path):
        try:
            with open(path, encoding="utf-8") as f:
                return ms._state_modified_ts(f.read())
        except OSError:
            return None

    new, old = ts(candidate), ts(current)
    return new is not None and (old is None or new > old)


def _make_view_state_link(store, view_dir, repo):
    state_target = os.path.join(store, "state", f"{repo}.md")
    link_path = os.path.join(view_dir, "STATE.md")
    if not os.path.isfile(state_target):
        if os.path.islink(link_path):
            try:
                os.unlink(link_path)
            except OSError:
                return
        if not os.path.isfile(link_path):
            with open(link_path, "w", encoding="utf-8") as f:
                f.write(
                    "---\n"
                    f"name: {repo}-state\n"
                    f"description: Active-state snapshot for {repo}\n"
                    "type: state\n"
                    "---\n\n"
                    f"# STATE — {repo}\n\n"
                )
        return

    rel_state = os.path.relpath(state_target, view_dir)
    if os.path.islink(link_path):
        if os.path.normcase(os.path.realpath(link_path)) == os.path.normcase(os.path.realpath(state_target)):
            return
        try:
            os.unlink(link_path)
        except OSError:
            pass
    elif os.path.isfile(link_path):
        # #121: a plain STATE.md in a view is a stale copy (Windows fallback)
        # or a placeholder an earlier init wrote; either one shadows
        # state/<repo>.md, the synced source of truth. Keep its content only if
        # it is newer, then replace it with a fresh link (or copy).
        if _newer_state(link_path, state_target):
            shutil.copy2(link_path, state_target)
        os.remove(link_path)

    try:
        os.symlink(rel_state, link_path)
        return
    except OSError:
        if os.name != "nt":
            try:
                os.symlink(state_target, link_path)
                return
            except OSError:
                pass
    shutil.copy2(state_target, link_path)


def compile_view(store, repo, org=None, stack=None, aliases=None, reg=None):
    """Compile dynamic MEMORY.md projection and lane indexes into views/<repo>/."""
    view_dir = os.path.join(store, "views", repo)
    os.makedirs(view_dir, exist_ok=True)

    for fname in os.listdir(view_dir):
        if fname.startswith("MEMORY-") and fname.endswith(".md"):
            try:
                os.remove(os.path.join(view_dir, fname))
            except OSError:
                pass

    repo_pages = []
    org_pages = []
    stack_pages = []

    all_repo_labels = {f"repo:{repo}".lower()}
    for a in (aliases or []):
        all_repo_labels.add(a.lower())

    org_label = f"org:{org}" if org else None
    stack_labels = {f"stack:{s}" for s in (stack or [])}

    # Home first, so a slug already in this view is never repeated from an
    # attached store (#139: on a clash the home page wins).
    attached = [a for a in attached_stores(store, reg)
                if os.path.isdir(os.path.join(a["path"], "pages"))]
    sources = [(None, os.path.join(store, "pages"), "pages")]
    sources += [(a["name"], os.path.join(a["path"], "pages"), f"stores/{a['name']}")
                for a in attached]
    seen_slugs = set()

    for source, pages_dir, link_prefix in sources:
        if not os.path.isdir(pages_dir):
            continue
        for fname in sorted(os.listdir(pages_dir)):
            if not fname.endswith(".md") or fname in ("MEMORY.md", "STATE.md", "CONTEXT.md"):
                continue
            if fname[:-3] in seen_slugs:
                continue
            fpath = os.path.join(pages_dir, fname)
            if not os.path.isfile(fpath):
                continue
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    text = f.read()
            except (OSError, UnicodeDecodeError):
                continue

            from memory_frontmatter import find_frontmatter, parse_fields, parse_labels
            fm = find_frontmatter(text)
            fields = parse_fields(text, fm) if fm else {}
            labels = parse_labels(text, fm, warn=None) if fm else []

            slug = fname[:-3]
            try:
                importance = int(fields.get("importance", 1))
            except (ValueError, TypeError):
                importance = 1
            recency = fields.get("last_accessed") or fields.get("created") or ""
            title = fields.get("name") or fields.get("title") or _page_title_fallback(text, slug)
            hook = fields.get("description") or ""
            if hook == title:
                hook = ""

            page_info = {
                "slug": slug,
                "title": title,
                "hook": hook,
                "importance": importance,
                "recency": recency,
                "labels": labels,
                "store": source,
                "target": f"{link_prefix}/{slug}.md",
            }

            labels_set = set(labels)
            if labels_set & all_repo_labels:
                tier = repo_pages
            elif org_label and org_label in labels_set:
                tier = org_pages
            elif labels_set & stack_labels:
                tier = stack_pages
            else:
                continue
            tier.append(page_info)
            seen_slugs.add(slug)

    def sort_key(p):
        rec_clean = p["recency"].replace("-", "")
        rec_val = int(rec_clean) if rec_clean.isdigit() else 0
        return (-p["importance"], -rec_val, p["slug"])

    repo_pages.sort(key=sort_key)
    org_pages.sort(key=sort_key)
    stack_pages.sort(key=sort_key)

    header = [f"# MEMORY — {repo}", ""]

    def assemble(r_pages, o_pages, s_pages, lanes):
        lines = list(header)
        if r_pages:
            lines.extend([f"## {repo}", ""])
            lines.extend([_format_view_pointer(p) for p in r_pages])
            lines.append("")
        if "repo" in lanes and lanes["repo"]:
            lines.extend([
                f"- [Additional Project Memory](MEMORY-lane-overflow.md) — covers additional project memory for {repo}",
                ""
            ])
        if o_pages:
            lines.extend([f"## {org}", ""])
            lines.extend([_format_view_pointer(p) for p in o_pages])
            lines.append("")
        elif "org" in lanes and lanes["org"]:
            lines.extend([
                f"## {org}", "",
                f"- [Organization Memory](MEMORY-lane-org.md) — covers shared organization memory for {org}",
                ""
            ])
        if s_pages:
            lines.extend(["## Stack", ""])
            lines.extend([_format_view_pointer(p) for p in s_pages])
            lines.append("")
        elif "stack" in lanes and lanes["stack"]:
            s_desc = ", ".join(stack or [])
            lines.extend([
                "## Stack", "",
                f"- [Stack Memory](MEMORY-lane-stack.md) — covers stack standards and conventions for {s_desc}",
                ""
            ])
        return lines

    lanes = {}
    active_repo = list(repo_pages)
    active_org = list(org_pages)
    active_stack = list(stack_pages)

    lines = assemble(active_repo, active_org, active_stack, lanes)
    if not _check_view_budget(lines) and active_stack:
        lanes["stack"] = active_stack
        active_stack = []
        lines = assemble(active_repo, active_org, active_stack, lanes)

    if not _check_view_budget(lines) and active_org:
        lanes["org"] = active_org
        active_org = []
        lines = assemble(active_repo, active_org, active_stack, lanes)

    if not _check_view_budget(lines):
        spilled_repo = []
        lanes["repo"] = spilled_repo
        while active_repo and not _check_view_budget(assemble(active_repo, active_org, active_stack, lanes)):
            spilled_repo.insert(0, active_repo.pop())
        lines = assemble(active_repo, active_org, active_stack, lanes)

    memory_path = os.path.join(view_dir, "MEMORY.md")
    with open(memory_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines).rstrip() + "\n")

    if "stack" in lanes:
        stack_path = os.path.join(view_dir, "MEMORY-lane-stack.md")
        s_desc = ", ".join(stack or [])
        s_lines = [f"# MEMORY — Stack ({s_desc})", ""]
        s_lines.extend([_format_view_pointer(p) for p in lanes["stack"]])
        with open(stack_path, "w", encoding="utf-8") as f:
            f.write("\n".join(s_lines) + "\n")

    if "org" in lanes:
        org_path = os.path.join(view_dir, "MEMORY-lane-org.md")
        o_lines = [f"# MEMORY — {org}", ""]
        o_lines.extend([_format_view_pointer(p) for p in lanes["org"]])
        with open(org_path, "w", encoding="utf-8") as f:
            f.write("\n".join(o_lines) + "\n")

    if "repo" in lanes and lanes["repo"]:
        repo_path = os.path.join(view_dir, "MEMORY-lane-overflow.md")
        r_lines = [f"# MEMORY — {repo} (Overflow)", ""]
        r_lines.extend([_format_view_pointer(p) for p in lanes["repo"]])
        with open(repo_path, "w", encoding="utf-8") as f:
            f.write("\n".join(r_lines) + "\n")

    _make_view_pages_link(store, view_dir)
    _sync_copied_view_pages(
        store, view_dir,
        {p["slug"] for tier in (repo_pages, org_pages, stack_pages)
         for p in tier if not p["store"]})
    _make_view_store_links(view_dir, attached)
    _make_view_state_link(store, view_dir, repo)


def _sync_copied_view_pages(store, view_dir, included):
    """Make a copied views/<repo>/pages/ hold exactly the `included` home pages.
    A linked dir is the store's own pages/ and is never touched (#249)."""
    pages_dir = os.path.join(view_dir, "pages")
    src_dir = os.path.join(store, "pages")
    if (not os.path.isdir(pages_dir) or os.path.islink(pages_dir)
            or _is_junction(pages_dir)
            or os.path.normcase(os.path.realpath(pages_dir))
            == os.path.normcase(os.path.realpath(src_dir))):
        return
    wanted = {f"{s}.md" for s in included}
    for root, _dirs, files in os.walk(pages_dir):
        for fname in files:
            rel = os.path.relpath(os.path.join(root, fname), pages_dir)
            if rel.replace(os.sep, "/") in wanted:
                continue
            try:
                os.remove(os.path.join(root, fname))
            except OSError:
                pass
    for slug in included:
        src = os.path.join(src_dir, f"{slug}.md")
        try:
            shutil.copy2(src, os.path.join(pages_dir, f"{slug}.md"))
        except OSError:
            pass


def _make_view_store_links(view_dir, attached):
    """Link views/<repo>/stores/<name> to each attached store's pages/ and drop
    links for stores no longer attached. A copy fallback is left in place."""
    stores_dir = os.path.join(view_dir, "stores")
    wanted = {a["name"] for a in attached}
    if os.path.isdir(stores_dir):
        for entry in os.listdir(stores_dir):
            path = os.path.join(stores_dir, entry)
            if entry in wanted:
                continue
            try:
                if _is_junction(path):
                    os.rmdir(path)
                elif os.path.islink(path):
                    os.unlink(path)
            except OSError:
                pass
    if attached:
        os.makedirs(stores_dir, exist_ok=True)
        for a in attached:
            _make_dir_link(os.path.join(a["path"], "pages"),
                           os.path.join(stores_dir, a["name"]))
    else:
        try:
            os.rmdir(stores_dir)
        except OSError:
            pass


def _remote_repo_name(root):
    """Repo name from `remote.origin.url` of the repo at `root`, or None."""
    try:
        out = subprocess.run(
            ["git", "-C", root, "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if out.returncode != 0:
        return None
    return _repo_name_from_remote(out.stdout)


def canonical_project_name(root, reg, store=None):
    """Store project name for the git root `root`: explicit override, else the
    origin remote's repo name, else the registry map, else `basename(root)`.
    Given `store`, a remote name with no `projects/<name>` yet yields to an
    existing pre-remote project, so a pending move keeps resolving the pages."""
    override = _lookup_reg(reg.get("overrides", {}), root)
    if override:
        if isinstance(override, str):
            return override
        if isinstance(override, dict) and "repo" in override and override["repo"]:
            return str(override["repo"])
    pre_remote = _lookup_reg(reg.get("map", {}), root) or os.path.basename(root)
    remote = _remote_repo_name(root)
    if store:
        known = _store_project_names(store)
        candidate = remote or pre_remote
        spelled = _store_spelling(candidate, known)
        if spelled != candidate:
            return spelled
        if remote and remote != pre_remote:
            if remote not in known and pre_remote in known:
                return pre_remote
    return remote or pre_remote


def _store_project_names(store):
    """Exact-case names of the store's existing projects: `projects/<name>/`
    dirs plus flat-pool `state/<name>.md` files.

    Listed, never probed with isdir/isfile: on a case-insensitive filesystem
    (macOS, Windows) `projects/OfflineCV` "exists" whenever `projects/offlinecv`
    does, which let a case-only remote rename win over the existing project
    and compile an empty view (#115)."""
    names = set()
    for sub, suffix in (("projects", ""), ("state", ".md")):
        try:
            entries = os.listdir(os.path.join(store, sub))
        except OSError:
            continue
        for entry in entries:
            if suffix:
                if entry.endswith(suffix):
                    names.add(entry[: -len(suffix)])
            elif os.path.isdir(os.path.join(store, sub, entry)):
                names.add(entry)
    return names


def _store_spelling(name, known):
    """`known`'s spelling of `name` when exactly one store project differs from
    it only in case (#134, #138); otherwise `name` unchanged."""
    if name in known:
        return name
    matches = [k for k in known if k.casefold() == name.casefold()]
    return matches[0] if len(matches) == 1 else name


def _case_only_registry_name_groups(reg):
    """Distinct project-name spellings in registry map values, grouped by case."""
    groups = {}
    for name in reg.get("map", {}).values():
        if isinstance(name, str):
            groups.setdefault(name.casefold(), set()).add(name)
    return [sorted(names) for names in groups.values() if len(names) > 1]


def resolve_project(store, cwd=None, compile=False, check_layout=False):
    """Read-only harness-neutral identity; retain the main-checkout worktree rule."""
    if compile or check_layout:
        check_store_layout(store)

    if cwd:
        try:
            out = subprocess.run(
                ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            return {
                "state": "not-a-repo",
                "project": None,
                "repo": None,
                "org": None,
                "stack": [],
                "matched_labels": [],
                "labels": [],
                "memory_dir": None,
                "view_path": None,
                "view": None,
                "store": store,
            }
        root = (
            _shared_repo_root(os.path.normpath(out.stdout.strip()))
            if out.returncode == 0
            else None
        )
    else:
        root = _current_project_root()
    if not root:
        return {
            "state": "not-a-repo",
            "project": None,
            "repo": None,
            "org": None,
            "stack": [],
            "matched_labels": [],
            "labels": [],
            "memory_dir": None,
            "view_path": None,
            "view": None,
            "store": store,
        }
    root = os.path.normpath(root)
    reg = _load_registry(os.path.join(store, "registry.json"))
    repo = canonical_project_name(root, reg, store)
    detected_org = _remote_repo_owner(root)
    detected_stack = _detect_stack(root)
    org, stack = _resolve_overrides(reg, root, repo, detected_org, detected_stack)
    aliases = _resolve_aliases(reg, repo)

    matched_labels = [f"repo:{repo}"]
    for a in aliases:
        if a not in matched_labels:
            matched_labels.append(a)
    if org:
        matched_labels.append(f"org:{org}")
    for s in stack:
        matched_labels.append(f"stack:{s}")

    view_path = os.path.join(store, "views", repo)
    if compile:
        compile_view(store, repo, org=org, stack=stack, aliases=aliases, reg=reg)

    legacy_target = os.path.join(store, "projects", repo)
    view_ready = os.path.isfile(os.path.join(view_path, "MEMORY.md")) and (
        os.path.isfile(os.path.join(view_path, "STATE.md"))
        or os.path.islink(os.path.join(view_path, "STATE.md"))
    )
    if has_layout_marker(store):
        # #112: on the flat pool the view is the only memory dir. views/ is
        # per-machine and gitignored, so a machine that pulled a migrated store
        # has none until `init` compiles it -- report it uninitialized rather
        # than fall back to projects/<repo>, whose leftover index points at
        # pages migrate-to-labels moved away.
        ready = view_ready
        memory_dir = view_path
    else:
        legacy_ready = all(
            os.path.isfile(os.path.join(legacy_target, f))
            for f in ("STATE.md", "MEMORY.md")
        )
        ready = view_ready or legacy_ready
        memory_dir = (
            view_path
            if (os.path.isdir(view_path) or not os.path.isdir(legacy_target))
            else legacy_target
        )

    return {
        "state": "ready" if ready else "uninitialized",
        "project": repo,
        "repo": repo,
        "org": org,
        "stack": stack,
        "matched_labels": matched_labels,
        "labels": matched_labels,
        "view_path": view_path,
        "view": view_path,
        "memory_dir": memory_dir,
        "root": root,
        "store": store,
    }


def detect_harnesses():
    home = os.path.expanduser("~")
    claude_dir = os.path.join(home, ".claude")
    gemini_dir = os.path.join(home, ".gemini")
    found = {
        "codex": codex_instructions() if shutil.which("codex") else None,
        "claude_code": os.path.join(claude_dir, "CLAUDE.md")
        if os.path.isdir(claude_dir)
        else None,
        "antigravity": os.path.join(gemini_dir, "config", "AGENTS.md")
        if (os.path.isdir(gemini_dir) or shutil.which("agy"))
        else None,
    }
    # Present only when installed, so init output without Copilot stays as before (#284).
    if shutil.which("copilot"):
        found["copilot"] = os.path.join(copilot_home(), "copilot-instructions.md")
    return found


# ---------------------------------------------------------------------------
# Encoded-dir -> real path (filesystem-probed; dir names may contain '-')
# ---------------------------------------------------------------------------
def _windows_drive_root(tokens):
    """If `tokens` starts with a drive letter and that drive actually exists
    on this machine, return (root, consumed) so the probe can start from
    `C:\\` instead of `/`. `decode_root` canonicalises the name first, so the
    first token is the bare letter of Claude's `C--Users-…` (or the older
    `C-Users-…`); a `C:` token is accepted too. Returns None on POSIX or when
    the first token isn't a real drive letter."""
    if os.name != "nt" or not tokens:
        return None
    first = tokens[0]
    letter = first[:-1] if first.endswith(":") else first
    if len(letter) != 1 or not letter.isalpha():
        return None
    drive = f"{letter}:\\"
    if not os.path.isdir(drive):
        return None
    return drive, 1


_NON_ALNUM_RE = re.compile(r"[^A-Za-z0-9]")


def _encode_name(name):
    return _NON_ALNUM_RE.sub("-", name)


def _probe_encoded(path, rest, matches):
    """Walk `rest` (an encoded tail) down from `path`, matching each directory
    entry by its encoded name, longest first. Appends every full decoding to
    `matches`, and returns (deepest path reached, unmatched encoded tail)."""
    if not rest:
        matches.append(path)
        return path, ""
    best = (path, rest)
    try:
        entries = os.listdir(path)
    except OSError:
        return best
    key = os.path.normcase(rest)
    for name in sorted(entries, key=len, reverse=True):
        enc = os.path.normcase(_encode_name(name))
        if not (key == enc or key.startswith(enc + "-")):
            continue
        sub = os.path.join(path, name)
        if not os.path.isdir(sub):
            continue
        found = _probe_encoded(sub, rest[len(name) + 1 :], matches)
        if len(found[1]) < len(best[1]):
            best = found
    return best


def decode_root(encoded):
    """`-Users-you-worktree-autosync` -> `/Users/you/worktree-autosync`.

    `encode_root` maps every non-alphanumeric character to '-', so the name is
    lossy. Reverse it by probing the real filesystem: at each level, match the
    entries whose encoded name prefixes what is left. An older okfmem name
    (separators only) is canonicalised first, so it decodes the same way.

    On Windows, an encoded path like `C--Users-name-project` (or the bare
    `C-Users-name-project`) starts with a drive letter instead of a leading
    slash; the probe starts from `C:\\` for that case. An unresolvable tail is
    kept verbatim under the deepest directory found. A name `_resolve_encoded`
    cannot trust (no drive, or several directories match, #89) is returned as
    given, so callers never act on a guessed directory.
    """
    path, problem = _resolve_encoded(encoded)
    return encoded if path is None or problem else path


def _resolve_encoded(encoded):
    """Decode as `decode_root` does. Returns (path, problem): `problem` is None,
    or why `path` must not be recorded as the root, with `path` None when no
    root can be probed at all."""
    canonical = _encode_name(encoded)
    tokens = canonical.split("-")
    drive = _windows_drive_root(tokens)
    if drive is not None:
        path = drive[0]
        rest = canonical[len(tokens[0]) :]
        # Claude's `C--` stands for `C:\`, the older bare `C-` for `C\`; a
        # further dash belongs to the tail (`C:\.x` -> `C---x`).
        rest = rest[2:] if rest.startswith("--") else rest[1:]
    elif os.name == "nt":
        # A local Windows root always has a drive; a UNC share cannot be probed.
        return None, "names no drive (a UNC share?), so its root cannot be decoded"
    else:
        path = "/"
        rest = canonical[1:] if canonical.startswith("-") else canonical
    matches = []
    path, tail = _probe_encoded(path, rest, matches)
    if len(matches) > 1:
        # Only an older okfmem name, which kept ' ', '.' and '_', can tell
        # same-encoded siblings apart.
        spelled = [
            m for m in matches
            if os.path.normcase(_legacy_encode_root(m)) == os.path.normcase(encoded)
        ]
        if encoded != canonical and len(spelled) == 1:
            return os.path.normpath(spelled[0]), None
        listed = ", ".join(os.path.normpath(m) for m in matches)
        return os.path.normpath(matches[0]), f"matches several directories ({listed})"
    return os.path.normpath(os.path.join(path, tail) if tail else path), None


def encode_root(root):
    """Inverse of `decode_root`: turn an absolute git root into the on-disk
    Claude Code project-dir name (`~/.claude/projects/<encoded>/`).

    Claude Code replaces every character outside `[A-Za-z0-9]` with '-', on
    every OS: `/Users/you/Application Support/x` -> `-Users-you-Application-Support-x`,
    `/home/you/.local/x` -> `-home-you--local-x`, `C:\\Users\\you\\proj` ->
    `C--Users-you-proj` (observed 2026-10-16 on macOS, Linux and Windows, #81)."""
    return _encode_name(os.path.normpath(root))


def _legacy_encode_root(root):
    """The separator-only name okfmem used before #81. Kept only to find and
    retire links it created in a dir Claude Code never reads."""
    root = os.path.normpath(root)
    if os.name == "nt":
        root = root.replace(":", "-")
        return root.replace("\\", "-")
    return root.replace("/", "-")


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------
def build_registry(store, claude_projects):
    """Return (registry_dict, drift_notes) from the memory symlinks."""
    mapping = {}  # abs git-root -> project
    overrides = {}  # subset where project != basename(root)
    drift = []
    if not os.path.isdir(claude_projects):
        drift.append(f"no Claude Code projects dir at {claude_projects}")
        return _registry_shell(mapping, overrides), drift

    # A link into views/ (flat pool) is as much ours as one into projects/;
    # skipping it dropped every flat-pool mapping from the registry (#118).
    store_bases = [os.path.realpath(os.path.join(store, sub))
                   for sub in ("projects", "views")]
    known = _store_project_names(store)
    groups = {}
    for entry in sorted(os.listdir(claude_projects)):
        entry_dir = os.path.join(claude_projects, entry)
        link = os.path.join(entry_dir, "memory")
        if not os.path.islink(link):
            continue
        groups.setdefault(os.path.realpath(entry_dir), []).append(entry)

    for entries in groups.values():
        candidates = []
        for entry in entries:
            link = os.path.join(claude_projects, entry, "memory")
            target = os.path.realpath(link)
            if not any(target.startswith(base + os.sep) for base in store_bases):
                continue  # symlink points outside this store — not ours
            root, problem = _resolve_encoded(entry)
            candidates.append((entry, target, root, problem))

        valid = next((candidate for candidate in candidates
                      if candidate[3] is None and os.path.isdir(candidate[2])), None)
        if valid is None:
            for entry, _, root, problem in candidates:
                if problem:
                    drift.append(f"{entry}: {problem} — not recorded")
                else:
                    # A guessed root that isn't on disk is how
                    # `…/checkouts/116-Labs-gaal` reached a registry (#81).
                    drift.append(
                        f'{entry}: decodes to {root}, which does not exist — '
                        'not recorded; consider /okfmem-curate\'s "merge a retired repo" mode'
                    )
            continue

        entry, target, root, _ = valid
        # Windows realpath returns the on-disk spelling, so a stale `OfflineCV`
        # folder would flip the entry against `offlinecv` from name resolution (#138).
        project = _store_spelling(os.path.basename(target), known)
        mapping[root] = project
        # A link still on the pre-remote basename is a pending rename, not a
        # pin: an override would hide it from `_association_rename_candidate`.
        if project not in (_remote_repo_name(root), os.path.basename(root)):
            overrides[root] = project
    return _registry_shell(mapping, overrides), drift


def _registry_shell(mapping, overrides):
    return {
        "version": 1,
        "default_rule": "basename(git-root)",
        "map": dict(sorted(mapping.items())),
        "overrides": dict(sorted(overrides.items())),
    }


def _local_registry_path(store):
    return os.path.join(store, ".okfmem", "registry.local.json")


def _load_shared_registry(path):
    """Read an existing registry.json, tolerating absence or corruption.
    Always returns a dict with at least 'map' and 'overrides' keys."""
    if not os.path.exists(path):
        return {"map": {}, "overrides": {}}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("registry.json is not a JSON object")
        data.setdefault("map", {})
        data.setdefault("overrides", {})
        return data
    except (json.JSONDecodeError, ValueError, OSError):
        # A malformed registry shouldn't wedge init -- treat as empty and let
        # the merge rebuild from local symlinks + whatever we can preserve.
        return {"map": {}, "overrides": {}}


def _load_local_registry(store):
    """Read <store>/.okfmem/registry.local.json, treating missing or broken as {}."""
    path = _local_registry_path(store)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, ValueError, OSError):
        return {}


def _merge_stores(shared_stores, local_stores):
    """Merge store lists so local entries win by case-insensitive name."""
    shared_list = shared_stores if isinstance(shared_stores, list) else []
    local_list = local_stores if isinstance(local_stores, list) else []
    local_names = {
        e["name"].casefold()
        for e in local_list
        if isinstance(e, dict) and isinstance(e.get("name"), str)
    }
    return list(local_list) + [
        e for e in shared_list
        if not (isinstance(e, dict) and isinstance(e.get("name"), str)
                and e["name"].casefold() in local_names)
    ]


def _load_registry(path):
    """Read registry.json and overlay <store>/.okfmem/registry.local.json."""
    shared = _load_shared_registry(path)
    store = os.path.dirname(path) or "."
    local = _load_local_registry(store)
    if isinstance(local.get("map"), dict):
        merged_map = dict(shared["map"]) if isinstance(shared.get("map"), dict) else {}
        merged_map.update(local["map"])
        shared["map"] = dict(sorted(merged_map.items()))
    if isinstance(local.get("stores"), list):
        shared["stores"] = _merge_stores(shared.get("stores"), local.get("stores"))
    return shared


def _is_windows_path(p):
    if not p:
        return False
    drive, _ = ntpath.splitdrive(p)
    return bool(drive) or p.startswith(("\\\\", "//")) or "\\" in p


def _is_under_home(root, home):
    if not root or not home:
        return False
    if _is_windows_path(home):
        if not _is_windows_path(root):
            return False
        norm_home = ntpath.normcase(ntpath.normpath(home)).rstrip("\\/")
        norm_root = ntpath.normcase(ntpath.normpath(root))
        if not norm_home:
            return False
        if (
            norm_root == norm_home
            or norm_root.startswith(norm_home + "\\")
            or norm_root.startswith(norm_home + "/")
        ):
            return True
        if os.name == "nt":
            try:
                real_home = ntpath.normcase(os.path.realpath(norm_home)).rstrip("\\/")
                real_root = ntpath.normcase(os.path.realpath(norm_root))
                if real_home and (
                    real_root == real_home
                    or real_root.startswith(real_home + "\\")
                    or real_root.startswith(real_home + "/")
                ):
                    return True
            except (OSError, ValueError):
                pass
        return False

    if _is_windows_path(root) or not root.startswith("/"):
        return False
    norm_home = posixpath.normpath(home).rstrip("/")
    norm_root = posixpath.normpath(root)
    if not norm_home:
        return norm_root.startswith("/")
    if norm_root == norm_home or norm_root.startswith(norm_home + "/"):
        return True
    if os.name != "nt":
        try:
            real_home = os.path.realpath(norm_home).rstrip("/")
            real_root = os.path.realpath(norm_root)
            if real_home and (real_root == real_home or real_root.startswith(real_home + "/")):
                return True
        except (OSError, ValueError):
            pass
    return False


def _is_foreign_root(root, home=None):
    """True if root belongs to another machine sharing this store (#11, #113)."""
    if not root:
        return True
    if home is None:
        home = os.path.expanduser("~")
    return not _is_under_home(root, home)


def _has_local_registry_evidence(root, home=None):
    """Return whether this machine can verify a registry root (#133)."""
    if not root:
        return False
    if home is None:
        home = os.path.expanduser("~")
    link = os.path.join(home, ".claude", "projects", encode_root(root), "memory")
    return os.path.islink(link) or _is_junction(link) or os.path.exists(root)


def _unseen_registry_removals(existing, proposed, home=None):
    """List existing entries absent from a proposed write without local evidence."""
    missing = []
    for key in ("map", "overrides"):
        proposed_entries = proposed.get(key, {})
        for root in existing.get(key, {}):
            if root not in proposed_entries and not _has_local_registry_evidence(root, home):
                missing.append(root)
    return sorted(set(missing))


def _merge_registry(existing, derived, home=None):
    """Merge local registry evidence without dropping unseen roots (#133)."""

    def merge_section(key):
        # A root absent from this machine's view might belong to another
        # same-platform machine sharing the store, so retain it by default.
        out = dict(existing.get(key, {}))
        out.update(derived.get(key, {}))
        return dict(sorted(out.items()))

    merged = dict(existing)
    merged.update({
        key: value for key, value in derived.items()
        if key not in ("layout", "map", "overrides")
    })
    merged["version"] = 1
    merged["default_rule"] = "basename(git-root)"
    merged["map"] = merge_section("map")
    merged["overrides"] = merge_section("overrides")
    return merged


def _ensure_local_dir_ignored(store):
    """Keep .okfmem/ git-ignored via info/exclude when .gitignore lacks it."""
    if not os.path.exists(os.path.join(store, ".git")):
        return
    try:
        chk = subprocess.run(
            ["git", "-C", store, "check-ignore", "-q", ".okfmem/registry.local.json"],
            capture_output=True, text=True, check=False,
        )
        if chk.returncode == 0:
            return
        gp = subprocess.run(
            ["git", "-C", store, "rev-parse", "--git-path", "info/exclude"],
            capture_output=True, text=True, check=False,
        )
        if gp.returncode != 0 or not gp.stdout.strip():
            return
        exc = gp.stdout.strip()
        if not os.path.isabs(exc):
            exc = os.path.join(store, exc)
        existing = ""
        if os.path.isfile(exc):
            with open(exc, "r", encoding="utf-8") as f:
                existing = f.read()
        if ".okfmem/" in [ln.strip() for ln in existing.splitlines()]:
            return
        os.makedirs(os.path.dirname(exc), exist_ok=True)
        sep = "" if (not existing or existing.endswith("\n")) else "\n"
        with open(exc, "a", encoding="utf-8") as f:
            f.write(f"{sep}.okfmem/\n")
    except OSError:
        pass


def _write_local_registry(store, local_data, dry_run):
    """Persist machine-local map and stores to <store>/.okfmem/registry.local.json."""
    local_path = _local_registry_path(store)
    existing = _load_local_registry(store)
    has_content = bool(local_data.get("map") or local_data.get("stores"))
    if not has_content and not os.path.exists(local_path):
        return False
    changed = (not os.path.exists(local_path)) or (existing != local_data)
    if changed and not dry_run:
        _ensure_local_dir_ignored(store)
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        with open(local_path, "w", encoding="utf-8") as f:
            f.write(json.dumps(local_data, indent=2) + "\n")
    return changed


def write_registry(store, reg, dry_run, home=None):
    """Write local map/stores to registry.local.json; touch registry.json only on shared changes."""
    path = os.path.join(store, "registry.json")
    shared_existing = _load_shared_registry(path)
    local_existing = _load_local_registry(store)
    existing = _load_registry(path)
    merged = _merge_registry(existing, reg, home=home)
    if isinstance(reg.get("stores"), list) or isinstance(existing.get("stores"), list):
        merged["stores"] = _merge_stores(existing.get("stores"), reg.get("stores"))
    unseen = _unseen_registry_removals(existing, merged, home=home)
    if unseen:
        print(
            f"{glyph('warn')} registry write skipped; cannot verify "
            f"existing entries: {', '.join(unseen)}"
        )
        return path, False, existing

    local_map = dict(local_existing.get("map")) if isinstance(local_existing.get("map"), dict) else {}
    if isinstance(reg.get("map"), dict):
        local_map.update(reg["map"])
    local_new = {"map": dict(sorted(local_map.items()))}
    if isinstance(reg.get("stores"), list) or isinstance(local_existing.get("stores"), list):
        local_new["stores"] = _merge_stores(local_existing.get("stores"), reg.get("stores"))
    local_changed = _write_local_registry(store, local_new, dry_run)

    shared_new = dict(shared_existing)
    shared_new["version"] = merged.get("version", 1)
    shared_new["default_rule"] = merged.get("default_rule", "basename(git-root)")
    shared_new["overrides"] = merged.get("overrides", {})
    for k, v in merged.items():
        if k not in ("version", "default_rule", "layout", "map", "overrides", "stores"):
            shared_new[k] = v
    shared_same = (
        shared_existing.get("overrides", {}) == shared_new["overrides"]
        and all(
            shared_existing.get(k) == shared_new.get(k)
            for k in shared_new
            if k not in ("version", "default_rule", "map", "overrides", "stores")
        )
    )
    # A missing registry.json must be created even when empty (bootstrap);
    # otherwise only a shared-key change touches the tracked file.
    shared_changed = (not os.path.exists(path)) or (not shared_same)
    if shared_changed and not dry_run:
        with open(path, "w", encoding="utf-8") as f:
            f.write(json.dumps(shared_new, indent=2) + "\n")
    return path, (shared_changed or local_changed), merged


# ---------------------------------------------------------------------------
# Pointer upsert
# ---------------------------------------------------------------------------
def pointer_text(store=None):
    """Return the managed pointer block for `store` (or default `POINTER_BLOCK`)."""
    return POINTER_BLOCK if store is None else (
        f"{MARKER_OPEN}\n## Memory\n"
        f'Use the private store at "{store}". At session start, run okfmem pull --quiet with --store set to that exact path (fail open), then okfmem init --resolve-project with the same --store. Quote the path using your current shell.\n'
        "Read only STATE.md and MEMORY.md from the returned memory_dir before starting work; open durable pages on demand.\n"
        f'To recall a topic, run okfmem find <terms> --store "{store}" before answering; MEMORY.md does not list every page.\n'
        "If uninitialized, run okfmem init from this repository. Use okfmem-save to save active state and durable insights.\n"
        f"{MARKER_CLOSE}"
    )


def upsert_pointer(path, dry_run, store=None):
    """Insert or replace the managed pointer block in `path`. Returns action."""
    existing = ""
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            existing = f.read()

    pointer = pointer_text(store)
    block_re = re.compile(
        re.escape(MARKER_OPEN) + r".*?" + re.escape(MARKER_CLOSE),
        re.DOTALL,
    )
    if block_re.search(existing):
        new_text = block_re.sub(lambda _: pointer, existing)
        action = "unchanged" if new_text == existing else "updated"
    else:
        sep = (
            ""
            if existing == "" or existing.endswith("\n\n")
            else ("\n" if existing.endswith("\n") else "\n\n")
        )
        new_text = existing + sep + pointer + "\n"
        action = "inserted"

    if action != "unchanged" and not dry_run:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(new_text)
        except OSError as exc:
            return f"skipped (unwritable: {exc.strerror or 'permission denied'})"
    return action


# ---------------------------------------------------------------------------
# Store .gitignore upsert (#27)
# ---------------------------------------------------------------------------
def ensure_store_gitignore(path, dry_run):
    """Insert or refresh the managed `.gitignore` block at `path` (the
    store's `.gitignore`). Absent -> create with the block appended after any
    existing content. Present with the block -> replace it in place (a no-op
    when it already matches, so re-running is idempotent). Present without
    the block -> append it, leaving the user's hand-authored rules untouched.

    This writes INSIDE the store (the user's own data repo) -- rung-1
    additive bookkeeping, same tier as the registry write, so it runs
    unconditionally (not gated behind `apply_config`; it never touches
    `~/.claude`). Returns "created" | "appended" | "updated" | "unchanged"."""
    existing = ""
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            existing = f.read()

    block_re = re.compile(
        re.escape(GITIGNORE_MARKER_OPEN) + r".*?" + re.escape(GITIGNORE_MARKER_CLOSE),
        re.DOTALL,
    )
    if block_re.search(existing):
        new_text = block_re.sub(GITIGNORE_BLOCK, existing)
        action = "unchanged" if new_text == existing else "updated"
    else:
        sep = (
            ""
            if existing == "" or existing.endswith("\n\n")
            else ("\n" if existing.endswith("\n") else "\n\n")
        )
        new_text = existing + sep + GITIGNORE_BLOCK + "\n"
        action = "created" if existing == "" else "appended"

    if action != "unchanged" and not dry_run:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(new_text)
    return action


# ---------------------------------------------------------------------------
# Stale-reference scan (detection only unless --apply-cleanup)
# ---------------------------------------------------------------------------
CLEANUP_FILES = ("CLAUDE.md", "AGENTS.md", "CLAUDE.local.md")
CLEANUP_SKIP_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    ".next",
}


def _scan_one(real, findings, seen, fpath):
    if real in seen:
        return
    seen.add(real)
    try:
        with open(real, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return
    hits = [
        (i + 1, ln.rstrip("\n"), classify_line(ln))
        for i, ln in enumerate(lines)
        if STALE_RE.search(ln)
    ]
    if hits:
        findings.append((fpath, hits))


def scan_stale(reg, self_claude_md, harness_globals=()):
    """Report retired-system references across registered project roots plus the
    harness global files. Each hit is (lineno, text, category) where category is
    'path' (safe claude-memory->okfmem-store swap), 'notice' (retirement note,
    left as-is), or 'review' (needs a human).

    Dedupes by real path (many repos have AGENTS.md -> CLAUDE.md symlinks). The
    retirement-notice sentence in ~/.claude/CLAUDE.md is the one legitimate
    mention and is excluded entirely.
    """
    seen = set()
    if self_claude_md:
        seen.add(os.path.realpath(self_claude_md))  # leave the retirement notice
    findings = []
    roots = sorted(set(reg["map"].keys()))
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in CLEANUP_SKIP_DIRS]
            for name in filenames:
                if name not in CLEANUP_FILES:
                    continue
                fpath = os.path.join(dirpath, name)
                _scan_one(os.path.realpath(fpath), findings, seen, fpath)
    for g in harness_globals:
        if g and os.path.isfile(g):
            _scan_one(os.path.realpath(g), findings, seen, g)
    return findings


def apply_path_rewrites(findings, dry_run):
    """Swap claude-memory->okfmem-store on 'path' lines only. Returns
    (files_changed, lines_changed). Never edits 'notice'/'review' lines."""
    files_changed = lines_changed = 0
    for fpath, hits in findings:
        path_linenos = {ln for ln, _, cat in hits if cat == "path"}
        if not path_linenos:
            continue
        real = os.path.realpath(fpath)
        with open(real, "r", encoding="utf-8", newline="") as f:
            lines = f.readlines()
        changed = False
        for ln in path_linenos:
            if 1 <= ln <= len(lines) and "claude-memory" in lines[ln - 1]:
                lines[ln - 1] = lines[ln - 1].replace("claude-memory", "okfmem-store")
                lines_changed += 1
                changed = True
        if changed:
            files_changed += 1
            if not dry_run:
                with open(real, "w", encoding="utf-8", newline="") as f:
                    f.writelines(lines)
    return files_changed, lines_changed


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
def skill_dirs():
    """Harness skill directories that exist on this machine, keyed by name.

    The engine self-installs its skills here so a fresh `git clone ~/okfmem &&
    okfmem init` surfaces /okfmem, /okfmem-save, /okfmem-curate, /okfmem-inbox
    in every harness present — no dependency on ~/tools/sync-skills.sh (which
    still fans the back-compat alias names primer/memory-curate from
    ~/tools/skills)."""
    home = os.path.expanduser("~")
    out = {}
    # Claude Code: ~/.claude is its home dir (settings.json, CLAUDE.md live
    # there), a strong "installed" signal on its own.
    if os.path.isdir(os.path.join(home, ".claude")):
        out["claude_code"] = os.path.join(home, ".claude", "skills")
    # Codex: require the `codex` binary on PATH. A bare ~/.codex can linger after
    # an uninstall (or be created by another tool) holding nothing but a skills/
    # dir -- the dir alone is too weak a signal, and gating on it links skills
    # for an app that isn't actually present. Copilot reads ~/.agents/skills
    # too, but only while COPILOT_HOME is unset; otherwise $COPILOT_HOME/skills.
    copilot = shutil.which("copilot")
    if shutil.which("codex") or copilot or cursor_installed():
        out["codex"] = os.path.join(home, ".agents", "skills")
    if shutil.which("codex"):
        out["codex_legacy"] = os.path.join(codex_home(), "skills")
    if copilot and os.environ.get("COPILOT_HOME"):
        out["copilot"] = os.path.join(copilot_home(), "skills")
    # Antigravity: its ~/.gemini home dir OR the `agy` binary on PATH.
    if os.path.isdir(os.path.join(home, ".gemini")) or shutil.which("agy"):
        out["antigravity"] = os.path.join(home, ".gemini", "config", "skills")
    return out


def _is_junction(path):
    """True if `path` is a Windows directory junction / mount-point reparse
    point. Junctions aren't `os.path.islink`-true on every Python version, so
    callers that need to tell "a link we made" from "a real directory" must
    check this too.

    Use `os.lstat` (NOT `os.stat`): a junction is a reparse point, and
    `os.stat` follows it to the real directory — whose attributes never carry
    the reparse flag, so it would always report False. `os.lstat` inspects the
    link itself. Prefer the specific `st_reparse_tag == IO_REPARSE_TAG_MOUNT_
    POINT` when the running Python exposes it, else fall back to the generic
    FILE_ATTRIBUTE_REPARSE_POINT bit. All of these attributes are Windows-only
    and appear only on recent Python, so everything is getattr-guarded and any
    failure (or POSIX) returns False."""
    if os.name != "nt":
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    tag = getattr(st, "st_reparse_tag", None)
    mount_point = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)
    if tag is not None and mount_point is not None:
        return tag == mount_point
    attrs = getattr(st, "st_file_attributes", 0)
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attrs & reparse)


# Marker file dropped inside a tier-3 copytree fallback so a later run can
# recognize the directory as one WE created (and re-copy it when the engine
# updates) rather than mistaking it for a user's own real directory. Its body
# records the engine target the copy was made from.
MANAGED_COPY_MARKER = ".okfmem-managed-copy"


def _make_link(target, link):
    """Point `link` at `target` using the best mechanism this platform/
    privilege level allows, three tiers deep:

      1. `os.symlink` — works everywhere Claude Code already assumed (POSIX
         always; Windows when Developer Mode or admin grants the privilege).
      2. Directory junction via `mklink /J` — Windows-only, needs no
         elevation, stays live (repoints transparently like a symlink), but
         only works for directories (fine here — skill dirs are directories).
      3. One-time `shutil.copytree` — last resort when neither of the above
         is available; the copy goes stale on engine updates, so it is stamped
         with a MANAGED_COPY_MARKER and callers warn the user to re-run
         `okfmem init` after upgrading.

    Returns the tier that succeeded: "symlink", "junction", or "copy".
    Raises OSError if all three fail (should only happen on a broken/
    read-only destination).
    """
    try:
        # Skill targets are directories; target_is_directory=True makes the
        # Windows symlink a DIRECTORY symlink (ignored on POSIX). Without it a
        # bare os.symlink creates a file symlink to a directory on Windows.
        os.symlink(target, link, target_is_directory=True)
        return "symlink"
    except OSError:
        if os.name != "nt":
            raise
    # Tier 2: junction (Windows only, reached only after symlink failed).
    # NOTE: passing link/target as separate argv items keeps Python from
    # word-splitting spaced paths, but `cmd /c mklink` itself does not quote
    # them internally — a target containing spaces can still trip cmd's own
    # tokenizer. Skill dirs under ~/.claude live in space-free paths today.
    try:
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", link, target],
            capture_output=True,
            text=True,
            check=True,
        )
        return "junction"
    except (OSError, subprocess.CalledProcessError):
        pass
    # Tier 3: last-resort copy — always succeeds or raises loudly. Stamp a
    # marker so a later run treats this as a managed copy (re-copied on engine
    # update) instead of a user's real directory.
    shutil.copytree(target, link)
    try:
        with open(os.path.join(link, MANAGED_COPY_MARKER), "w", encoding="utf-8") as f:
            f.write(target + "\n")
    except OSError:
        pass  # marker is best-effort; a copy without it just degrades to
        # "skip (real file)" on the next run — no crash
    return "copy"


def _managed_copy_target(link):
    """If `link` is a plain directory this engine created via the tier-3
    copytree fallback, return the engine target path recorded in its marker
    file (possibly ""); otherwise None. Presence of the marker — not content
    equality — is what identifies a managed copy, so a copy that has since
    diverged from an updated engine is still recognized as ours (and re-copied)
    instead of being mistaken for a user's real directory."""
    if os.path.islink(link) or not os.path.isdir(link):
        return None
    try:
        with open(os.path.join(link, MANAGED_COPY_MARKER), "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


def _link_matches_target(link, target):
    """True if `link` already points at (or, for a copy, was made from)
    `target`. Handles all three `_make_link` tiers so `link_skills` stays
    idempotent: a real symlink is compared via `readlink`; a junction or a
    plain directory (possibly a stale one-time copy) is compared via
    `realpath`, which resolves through junctions and matches copies whose
    SKILL.md content is identical to the source."""
    if os.path.islink(link):
        # Compare RESOLVED targets, not the raw readlink string. On Windows
        # os.readlink returns an extended-length "\\?\C:\..." path that never
        # string-equals the plain target, which would repoint every single run.
        # realpath + normcase is correct on both platforms (and case-insensitive
        # on Windows).
        return os.path.normcase(os.path.realpath(link)) == os.path.normcase(
            os.path.realpath(target)
        )
    if os.path.isdir(link):
        if _is_junction(link):
            return os.path.normcase(os.path.realpath(link)) == os.path.normcase(
                os.path.realpath(target)
            )
        # Managed tier-3 copy: compare every top-level file (SKILL.md, BRIEF.md)
        # so an engine update to any shipped file triggers a re-copy.
        try:
            for fn in os.listdir(target):
                src_file = os.path.join(target, fn)
                if not os.path.isfile(src_file):
                    continue
                with open(src_file, "rb") as a, open(os.path.join(link, fn), "rb") as b:
                    if a.read() != b.read():
                        return False
            return os.path.isfile(os.path.join(target, "SKILL.md"))
        except OSError:
            return False
    return False


RETIRED_SKILLS = ("okfmem-reindex",)


def _strip_extended_prefix(target):
    """Drop the Windows `\\\\?\\` readlink prefix; a UNC target maps to `\\\\`."""
    if target.startswith("\\\\?\\UNC\\"):
        return "\\\\" + target[8:]
    if target.startswith("\\\\?\\"):
        return target[4:]
    return target


def _linked_parent(link):
    """Resolved, normcased directory a symlink or junction points into.

    A retired skill's target no longer exists, and Windows `realpath` of a
    dangling link stops at the link's raw target: it does not resolve a
    junction or symlink in that target's parents. So resolve the target's
    parent directory, which still exists, instead of the dangling target."""
    try:
        target = os.readlink(link)
    except OSError:
        return os.path.normcase(os.path.dirname(os.path.realpath(link)))
    target = _strip_extended_prefix(target)
    target = os.path.join(os.path.dirname(link), target)
    return os.path.normcase(os.path.realpath(os.path.dirname(target)))


def _retire_skill_entry(link, engine, dry_run):
    """Remove an installed entry for a retired skill, only if okfmem made it
    (engine-pointing symlink/junction, or a marked copy). Returns an action
    string, or None when nothing is there or it isn't ours."""
    if not os.path.lexists(link):
        return None
    engine_real = os.path.normcase(os.path.realpath(engine))
    linked = os.path.islink(link) or _is_junction(link)
    if linked and _linked_parent(link) != engine_real:
        return None
    if not linked and _managed_copy_target(link) is None:
        return None
    if not dry_run:
        try:
            if _is_junction(link):
                os.rmdir(link)
            elif os.path.isdir(link) and not os.path.islink(link):
                shutil.rmtree(link)
            else:
                os.remove(link)
        except OSError:
            return "skip (unwritable)"
    return "retire"


def link_skills(dry_run):
    """Link every engine skill (~/okfmem/skills/<name>/SKILL.md) into each
    detected harness skill dir, via `_make_link`'s three-tier fallback
    (symlink -> junction -> copy) so this works on Windows without admin
    privileges. Idempotent; never deletes a real (non-symlink, non-junction,
    non-managed-copy) entry. Returns a list of (harness, name, action) tuples
    for reporting — action is "ok"/"link"/"repoint" plus a tier suffix for
    non-symlink mechanisms (e.g. "link (junction)", "link (copy — will go
    stale; re-run okfmem init after engine updates)")."""
    engine = os.path.join(os.path.dirname(os.path.abspath(__file__)), "skills")
    actions = []
    if not os.path.isdir(engine):
        return actions
    names = sorted(
        n
        for n in os.listdir(engine)
        if os.path.isfile(os.path.join(engine, n, "SKILL.md"))
    )
    for harness, dest in skill_dirs().items():
        if not dry_run:
            try:
                os.makedirs(dest, exist_ok=True)
            except OSError:
                actions.append((harness, "*", "skip (unwritable directory)"))
                continue
        for name in RETIRED_SKILLS:
            retired = _retire_skill_entry(os.path.join(dest, name), engine, dry_run)
            if retired:
                actions.append((harness, name, retired))
        for name in names:
            target = os.path.join(engine, name)
            link = os.path.join(dest, name)
            # "Managed" = something we created and may repoint: a symlink, a
            # junction, or a tier-3 copy identified by its marker (regardless
            # of whether its contents still match — that's how a stale copy
            # gets re-copied instead of misfiled as a user's real file).
            is_managed = (
                os.path.islink(link)
                or _is_junction(link)
                or _managed_copy_target(link) is not None
            )
            if is_managed:
                if _link_matches_target(link, target):
                    actions.append((harness, name, "ok"))
                    continue
                action = "repoint"
                if not dry_run:
                    try:
                        if _is_junction(link):
                            # A junction is a directory reparse point: unlink it
                            # with rmdir (removes the link, not the target). rmtree
                            # on a junction can traverse INTO the target on older
                            # Python — never do that here.
                            os.rmdir(link)
                        elif os.path.isdir(link) and not os.path.islink(link):
                            shutil.rmtree(link)  # tier-3 real copy dir
                        else:
                            os.remove(link)
                        tier = _make_link(target, link)
                    except OSError:
                        actions.append((harness, name, "skip (unwritable)"))
                        continue
                    if tier == "copy":
                        action = (
                            "repoint (copy — will go stale; re-run "
                            "okfmem init after engine updates)"
                        )
                    elif tier != "symlink":
                        action = f"repoint ({tier})"
            elif os.path.exists(link):
                actions.append((harness, name, "skip (real file)"))
                continue
            else:
                action = "link"
                if not dry_run:
                    try:
                        tier = _make_link(target, link)
                    except OSError:
                        actions.append((harness, name, "skip (unwritable)"))
                        continue
                    if tier == "junction":
                        action = "link (junction)"
                    elif tier == "copy":
                        action = (
                            "link (copy — will go stale; re-run "
                            "okfmem init after engine updates)"
                        )
            actions.append((harness, name, action))
    return actions


def _current_git_root():
    """Absolute git root of the current working directory, or None if cwd
    isn't inside a git repo (or `git` isn't on PATH). Normalized so it is
    directly comparable to registry.json keys and safe to feed to
    `encode_root`."""
    try:
        # Force C locale so the "not a git repository" match below is reliable
        # regardless of the user's git locale -- otherwise the ordinary
        # not-in-a-repo case prints a spurious diagnostic on a non-English box.
        out = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            env={**os.environ, "LC_ALL": "C"},
        )
    except OSError as e:
        # git missing from PATH / not executable -- a real failure, not the
        # ordinary "cwd isn't a repo" case. Surface it so it isn't silently
        # misreported downstream as "not inside a git repo".
        print(f"okfmem: could not run git to find the repo root: {e}", file=sys.stderr)
        return None
    if out.returncode != 0:
        stderr = (out.stderr or "").strip()
        # rc 128 + "not a git repository" is the expected not-in-a-repo case
        # (e.g. installer launched from ~) -- stay quiet, callers report a
        # clean skip. Anything else is unexpected: surface rc + stderr.
        if not (out.returncode == 128 and "not a git repository" in stderr.lower()):
            print(
                f"okfmem: git rev-parse failed (rc={out.returncode}): "
                f"{stderr or 'no stderr'}",
                file=sys.stderr,
            )
        return None
    return os.path.normpath(out.stdout.strip())


def _shared_repo_root(root):
    """The main checkout that `root` (a git toplevel) belongs to (#62).

    Inside a git worktree `--show-toplevel` is the WORKTREE, so its basename is
    the worktree slug and no store project matches -- and `okfmem init` there
    would register the slug as a project of its own, splitting one repo's
    memory per branch. `--git-common-dir` names the main checkout's `.git`
    from both a worktree and the main checkout, so its parent is the project.

    Falls back to `root` unchanged whenever that parent can't be trusted:
    git fails, the common dir isn't named `.git` (bare repo, submodule,
    `--separate-git-dir`), or the main checkout is gone. Never raises, never
    prints -- the caller already reported any git failure."""
    try:
        out = subprocess.run(
            ["git", "-C", root, "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            env={**os.environ, "LC_ALL": "C"},
        )
    except OSError:
        return root
    common = out.stdout.strip() if out.returncode == 0 else ""
    if not common:
        return root
    # A relative answer is relative to `-C root`.
    common = os.path.normpath(os.path.join(root, common))
    if os.path.basename(common) != ".git":
        return root
    main = os.path.dirname(common)
    if not os.path.isdir(main):
        return root
    if os.path.normcase(os.path.realpath(main)) == os.path.normcase(
        os.path.realpath(root)
    ):
        return root  # the main checkout itself: keep git's own spelling
    return main


def _current_project_root():
    """Project identity root for the cwd: the git root, mapped from a worktree
    to its main checkout (#62). None when cwd isn't inside a git repo. Use this
    -- not `_current_git_root` -- wherever the root names the store project or
    the memory link; keep `_current_git_root` for files inside the checkout."""
    root = _current_git_root()
    return _shared_repo_root(root) if root else None


# ---------------------------------------------------------------------------
# Orphan-page adoption (#35)
# ---------------------------------------------------------------------------
# A non-empty PLAIN directory at the memory link path is real user content --
# pages authored before the store link ever existed (the Windows box left two
# such pages that never reached the store). The old code dead-ended there with
# "resolve by hand", silently stranding them. When the store already has a
# project dir for this repo, adopt the pages into it instead. Rung-2 (moves
# user content into a tracked, pushable store AND swaps a dir under ~/.claude
# for a link): gated behind [y/N]; --yes/CI consents; a non-interactive decline
# keeps the safe skip and prints the exact manual command.
ORPHAN_SUFFIX = ".orphan"


def _scan_orphan_dir(orphan_dir, store_project_dir):
    """Read-only. Walk `orphan_dir` and classify every file against the store
    project dir. Returns (adopt, collide, orphan_memory):

      adopt         = [relpath] pages with NO counterpart in the store
                      (copied to their natural store path)
      collide       = [relpath] pages whose store counterpart already exists
                      (preserved under a `.orphan` suffix; NEVER overwritten)
      orphan_memory = relpath of the orphan's top-level `MEMORY.md`, or None

    The top-level `MEMORY.md` is handled by index-merge / wholesale-adopt (see
    `_adopt_and_link_orphan`), never as an ordinary page, so it is excluded
    from both lists. Every other file -- including `STATE.md`, archived pages
    under `archive/`, and anything else -- is adopted or collision-preserved so
    nothing in the orphan dir is stranded when it is later removed."""
    adopt, collide = [], []
    orphan_memory = None
    for dirpath, _dirnames, filenames in os.walk(orphan_dir):
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, orphan_dir)
            if rel == "MEMORY.md":
                orphan_memory = rel
                continue
            if os.path.exists(os.path.join(store_project_dir, rel)):
                collide.append(rel)
            else:
                adopt.append(rel)
    return sorted(adopt), sorted(collide), orphan_memory


def _preserved_orphan_path(store_project_dir, rel):
    """Non-clobbering destination for a colliding orphan file: the store path
    plus a `.orphan` suffix, with a numeric bump if a prior `.orphan` already
    sits there (a repeat adoption). Never returns a path that would overwrite
    store truth."""
    base = os.path.join(store_project_dir, rel) + ORPHAN_SUFFIX
    cand = base
    n = 2
    while os.path.exists(cand):
        cand = f"{base}.{n}"
        n += 1
    return cand


def _memory_line_references(line, slug):
    """True if a MEMORY.md index `line` points at `<slug>.md` -- same matching
    the consolidation pass uses to DROP a line, reused here to detect an
    already-present pointer so the merge never duplicates one."""
    return bool(
        re.search(r"[(/]" + re.escape(slug) + r"\.md\)", line)
        or re.search(r"^\s*[-*]\s+" + re.escape(slug) + r"\.md\b", line)
    )


def _merge_memory_index(orphan_dir, store_project_dir, adopted_rels):
    """Union the orphan `MEMORY.md`'s pointer lines for the ADOPTED top-level
    pages into the store's existing `MEMORY.md`. Additive only -- never removes
    or reorders the store's own lines; appends a pointer only for a slug the
    store index doesn't already carry. Prefers the orphan's own curated hook
    line for that slug; synthesizes a minimal `- [slug](slug.md)` bullet if the
    orphan index has none. Called only when BOTH indexes exist (a store with no
    `MEMORY.md` gets the orphan's adopted wholesale instead). Returns the number
    of pointer lines appended."""
    store_md = os.path.join(store_project_dir, "MEMORY.md")
    orphan_md = os.path.join(orphan_dir, "MEMORY.md")

    slugs = [
        rel[:-3]
        for rel in adopted_rels
        if rel.endswith(".md")
        and os.sep not in rel
        and (os.altsep or os.sep) not in rel
    ]
    if not slugs:
        return 0

    store_text = ""
    if os.path.isfile(store_md):
        with open(store_md, "r", encoding="utf-8", newline="") as f:
            store_text = f.read()
    eol = "\r\n" if "\r\n" in store_text else "\n"

    orphan_lines = []
    if os.path.isfile(orphan_md):
        with open(orphan_md, "r", encoding="utf-8", newline="") as f:
            otext = f.read()
        oeol = "\r\n" if "\r\n" in otext else "\n"
        orphan_lines = otext.split(oeol)

    store_lines = store_text.split(eol) if store_text else []
    to_append = []
    for slug in slugs:
        if any(_memory_line_references(ln, slug) for ln in store_lines):
            continue  # already indexed by the store -- leave it be
        line = next(
            (ln for ln in orphan_lines if _memory_line_references(ln, slug)),
            f"- [{slug}]({slug}.md)",
        )
        to_append.append(line)

    if not to_append:
        return 0
    prefix = store_text
    if prefix and not prefix.endswith(eol):
        prefix += eol
    with open(store_md, "w", encoding="utf-8", newline="") as f:
        f.write(prefix + eol.join(to_append) + eol)
    return len(to_append)


def _install_memory_link(proj_dir, link, target_real):
    """Create the tiered memory link (`_make_link`: symlink -> junction ->
    copy) at `link` -> `target_real`, assuming the caller has already cleared
    whatever sat at `link`. Returns the human-facing tier note (""/junction/
    copy-will-go-stale) so callers report the mechanism that succeeded."""
    os.makedirs(proj_dir, exist_ok=True)
    tier = _make_link(target_real, link)
    if tier == "symlink":
        return ""
    if tier == "junction":
        return " (junction)"
    return " (copy — will go stale; re-run okfmem init after engine updates)"


def _copy_pages_non_clobbering(src_dir, dest_dir, adopt, collide, src_memory):
    """Copy `adopt` pages to their natural path in `dest_dir` and `collide`
    pages under a `.orphan` suffix, adopting `src_memory` wholesale when the
    destination has no `MEMORY.md`; then verify every copy by size. Nothing in
    `src_dir` is removed. Returns (wholesale_memory, failure) where failure is
    None, ("copy", OSError) or ("verify", None)."""
    copied = []
    wholesale_memory = False
    try:
        for rel in adopt:
            src = os.path.join(src_dir, rel)
            dest = os.path.join(dest_dir, rel)
            os.makedirs(os.path.dirname(dest) or dest_dir, exist_ok=True)
            shutil.copy2(src, dest)
            copied.append((src, dest))
        for rel in collide:
            src = os.path.join(src_dir, rel)
            dest = _preserved_orphan_path(dest_dir, rel)
            os.makedirs(os.path.dirname(dest) or dest_dir, exist_ok=True)
            shutil.copy2(src, dest)
            copied.append((src, dest))
        dest_md = os.path.join(dest_dir, "MEMORY.md")
        wholesale_memory = src_memory is not None and not os.path.isfile(dest_md)
        if wholesale_memory:
            src = os.path.join(src_dir, "MEMORY.md")
            shutil.copy2(src, dest_md)
            copied.append((src, dest_md))
    except OSError as e:
        return wholesale_memory, ("copy", e)
    for src, dest in copied:
        try:
            if not os.path.isfile(dest) or os.path.getsize(dest) != os.path.getsize(
                src
            ):
                raise OSError("size mismatch")
        except OSError:
            return wholesale_memory, ("verify", None)
    return wholesale_memory, None


def _already_merged(src_dir, dest_dir, rel):
    """True when `dest_dir` already holds `rel`'s exact bytes, at its own path
    or under a `.orphan` suffix. A merge retried after a failed rmtree finds
    its own earlier copies and must not add them again as `.orphan` twins."""
    src = os.path.join(src_dir, rel)
    base = os.path.join(dest_dir, rel)
    cands = [base, base + ORPHAN_SUFFIX]
    n = 2
    while os.path.exists(f"{base}{ORPHAN_SUFFIX}.{n}"):
        cands.append(f"{base}{ORPHAN_SUFFIX}.{n}")
        n += 1
    for c in cands:
        try:
            if os.path.isfile(c) and filecmp.cmp(src, c, shallow=False):
                return True
        except OSError:
            continue
    return False


def _association_rename_candidate(store, claude_projects, root, reg):
    """(old, new) when `root`'s store project still sits under a pre-remote
    name while origin now names a different repo; None otherwise."""
    ov = _lookup_reg(reg.get("overrides", {}), root)
    if isinstance(ov, str) or (isinstance(ov, dict) and ov.get("repo")):
        return None
    new = _remote_repo_name(root)
    if not new:
        return None
    projects = os.path.join(store, "projects")
    projects_real = os.path.normcase(os.path.realpath(projects))
    link = os.path.join(claude_projects, encode_root(root), "memory")
    candidates = []
    pointed = None
    if os.path.islink(link) or _is_junction(link):
        pointed = os.path.realpath(link)
    else:
        pointed = _managed_copy_target(link)
        pointed = os.path.realpath(pointed) if pointed else None
    if pointed and os.path.normcase(os.path.dirname(pointed)) == projects_real:
        candidates.append(os.path.basename(pointed))
    mapped = _lookup_reg(reg.get("map", {}), root)
    if mapped:
        candidates.append(mapped)
    candidates.append(os.path.basename(root))
    new_dir = os.path.join(projects, new)
    for old in candidates:
        old_dir = os.path.join(projects, old)
        if old == new or not os.path.isdir(old_dir):
            continue
        if os.path.isdir(new_dir) and os.path.samefile(old_dir, new_dir):
            continue
        return old, new
    return None


def migrate_project_association(
    store, claude_projects, reg, dry_run, assume_yes=False, non_interactive=None
):
    """Rename (or merge) the store project dir of a repo that gained a git
    remote after `okfmem init`: `projects/<old>` -> `projects/<repo-name>`.

    Rung-2 (moves user content in the store): `[y/N]` on a tty, `--yes`
    consents, a non-interactive decline skips and prints the manual command.
    When `projects/<repo-name>` already exists the old pages are merged in
    without clobbering (`.orphan` suffix on collisions, pages already there
    byte-for-byte skipped) before the old dir is removed. The memory link is repointed by `link_project_memory` afterwards;
    `okfmem sync` records the rename in the store.
    Returns (status, message) with status in {"ok", "changed", "skip"}."""
    if non_interactive is None:
        non_interactive = not sys.stdin.isatty()
    root = _current_project_root()
    if not root:
        return ("ok", "not inside a git repo")
    cand = _association_rename_candidate(store, claude_projects, root, reg)
    if cand is None:
        return ("ok", "no association rename pending")
    old, new = cand
    old_dir = os.path.join(store, "projects", old)
    new_dir = os.path.join(store, "projects", new)
    merging = os.path.isdir(new_dir)
    verb = "merge" if merging else "rename"
    if dry_run:
        return ("changed", f"would {verb} store project '{old}' -> '{new}'")
    if not _prompt_yes_no(
        f"Repo now has remote origin '{new}'; {verb} store project '{old}' "
        f"to '{new}'?",
        assume_yes=assume_yes,
        non_interactive=non_interactive,
        manual_hint="Apply later with: okfmem init --yes",
    ):
        return ("skip", f"store project '{old}' not moved to '{new}'")
    if not merging:
        try:
            os.replace(old_dir, new_dir)
        except OSError as e:
            return ("skip", f"rename failed ({e}); '{old}' left intact")
        return ("changed", f"renamed store project '{old}' -> '{new}'")
    adopt, collide, old_memory = _scan_orphan_dir(old_dir, new_dir)
    collide = [rel for rel in collide if not _already_merged(old_dir, new_dir, rel)]
    wholesale, failure = _copy_pages_non_clobbering(
        old_dir, new_dir, adopt, collide, old_memory
    )
    if failure is not None:
        return ("skip", f"merge failed ({failure[0]}); '{old}' left intact")
    if old_memory is not None and not wholesale:
        _merge_memory_index(old_dir, new_dir, adopt)
    try:
        shutil.rmtree(old_dir)
    except OSError as e:
        return (
            "skip",
            f"merged into '{new}' but could not remove '{old}' ({e}); "
            "re-run okfmem init to finish",
        )
    return (
        "changed",
        f"merged store project '{old}' into '{new}' "
        f"({len(adopt)} adopted, {len(collide)} kept as .orphan)",
    )


def _adopt_and_link_orphan(
    link, proj_dir, target_real, name, dry_run, assume_yes, non_interactive
):
    """Offer to adopt the real orphaned pages sitting in the plain directory at
    `link` into the store project at `target_real`, then replace the dir with
    the tiered link. The store project dir is guaranteed to exist (the caller
    checked). Returns (status, message) like `link_project_memory`.

    Copy-then-link ordering guarantees no page is EVER nowhere:
      1. copy non-colliding pages to their store path; copy colliding ones
         under a `.orphan` suffix (store truth is never overwritten); union the
         orphan's MEMORY.md pointer lines into the store index (or adopt the
         orphan's index wholesale if the store has none).
      2. verify every copied file exists in the store with a matching size.
      3. ONLY THEN remove the orphan dir and install the link.
    At step 2 the content lives in BOTH the orphan dir and the store, so a
    verification failure returns early WITHOUT removing anything -- the orphan
    is left fully intact. After step 3 it lives in the store, which the link
    now points at; even if link creation raised, the pages are safe in the
    store and a later `init` re-links the (now empty) path."""
    store_project_dir = target_real
    adopt, collide, orphan_memory = _scan_orphan_dir(link, store_project_dir)
    hint = "adopt with: okfmem init --yes"
    n_total = len(adopt) + len(collide)

    if dry_run:
        bits = []
        if adopt:
            bits.append(f"would adopt {len(adopt)} page(s)")
        if collide:
            bits.append(f"{len(collide)} collision(s) to keep as .orphan")
        if not bits:
            bits.append("no new pages")
        return ("changed", ", ".join(bits) + f" into {name}, then link")

    # --- rung-2 consent (moves user content + swaps a ~/.claude dir) --------
    if assume_yes:
        pass
    elif non_interactive:
        return (
            "skip",
            f"{n_total} orphaned page(s) at the memory link path — {hint}",
        )
    else:
        try:
            ans = (
                input(
                    f"Adopt {n_total} orphaned memory page(s) into store project "
                    f"'{name}'? [y/N] "
                )
                .strip()
                .lower()
            )
        except EOFError:
            ans = ""
        if ans not in ("y", "yes"):
            return (
                "skip",
                f"{n_total} orphaned page(s) at the memory link path — {hint}",
            )

    # --- 1+2. copy into the store, then verify every copy landed ------------
    wholesale_memory, failure = _copy_pages_non_clobbering(
        link, store_project_dir, adopt, collide, orphan_memory
    )
    if failure is not None:
        kind, err = failure
        if kind == "copy":
            return (
                "skip",
                f"adoption copy failed ({err}); orphan dir left intact — {hint}",
            )
        return (
            "skip",
            "adoption verification failed; orphan dir left intact — " + hint,
        )

    # Store already had its own index -> union the orphan's pointer lines in
    # (the wholesale case above already carried the orphan's index over).
    if orphan_memory is not None and not wholesale_memory:
        _merge_memory_index(link, store_project_dir, adopt)

    # --- 3. content is safe in the store; NOW swap the dir for the link -----
    shutil.rmtree(link)
    tier_note = _install_memory_link(proj_dir, link, target_real)

    bits = []
    if adopt:
        bits.append(f"adopted {len(adopt)} page(s)")
    if collide:
        bits.append(f"{len(collide)} collision(s) kept as .orphan")
    if not bits:
        bits.append("no new pages")
    return ("changed", ", ".join(bits) + f" -> {name}, then linked{tier_note}")


def _seed_store_project(target, name):
    """Create an empty store project dir with the two files every harness
    auto-loads (`MEMORY.md` index + `STATE.md` snapshot), so a repo that has
    never been saved still links to something real. Idempotent: an existing
    file is never overwritten."""
    os.makedirs(target, exist_ok=True)
    memory_md = os.path.join(target, "MEMORY.md")
    if not os.path.exists(memory_md):
        with open(memory_md, "w", encoding="utf-8") as f:
            f.write(
                f"# MEMORY — {name}\n\n"
                "<!-- One line per durable page: - [Title](slug.md) — hook -->\n"
            )
    state_md = os.path.join(target, "STATE.md")
    if not os.path.exists(state_md):
        with open(state_md, "w", encoding="utf-8") as f:
            f.write(
                "---\n"
                f"name: {name}-state\n"
                f"description: Active-state snapshot for {name}\n"
                "type: state\n"
                "---\n\n"
                f"# STATE — {name}\n\n"
                "No session saved yet. Run `/okfmem-save` at the end of a "
                "session to populate this.\n"
            )


def project_link_state(store, claude_projects=None):
    """Read-only probe: is the CURRENT repo (cwd's git root, or a worktree's
    main checkout) wired to the store? Mutates nothing and never raises --
    every reminder surface (the SessionStart pull hook, the skills, `okfmem
    status`) shares this one
    implementation instead of re-deriving the encoded path by hand (a
    `sed 's|/|-|g'` re-derivation is wrong on Windows, where `encode_root`
    also encodes the drive colon).

    Returns (state, name) where state is one word:
      'linked'      — memory link resolves to this repo's store project
      'unlinked'    — in a git repo with Claude Code present, but not linked;
                      `okfmem init` (run from the repo) is the fix
      'not-a-repo'  — cwd isn't inside a git repo; nothing to link
      'no-claude'   — no Claude Code harness detected
    `name` is the resolved project name, or None when it can't be resolved.
    """
    try:
        if claude_projects is None:
            claude_projects = os.path.join(
                os.path.expanduser("~"), ".claude", "projects"
            )
        if not detect_harnesses().get("claude_code"):
            return ("no-claude", None)
        root = _current_project_root()
        if not root:
            return ("not-a-repo", None)
        reg = _load_registry(os.path.join(store, "registry.json"))
        name = canonical_project_name(root, reg, store)
        link = os.path.join(claude_projects, encode_root(root), "memory")
        target_real = os.path.realpath(_memory_target(store, name))
        if os.path.islink(link) or _is_junction(link):
            if os.path.normcase(os.path.realpath(link)) == os.path.normcase(
                target_real
            ):
                return ("linked", name)
            return ("unlinked", name)
        managed_copy = _managed_copy_target(link)
        if managed_copy is not None and os.path.normcase(
            os.path.realpath(managed_copy)
        ) == os.path.normcase(target_real):
            return ("linked", name)
        return ("unlinked", name)
    except OSError:
        # Fail open: a probe that can't read the filesystem must never break
        # the caller (a SessionStart hook, a skill's status line).
        return ("no-claude", None)


def cmd_project_link_state(store):
    """`okfmem init --project-link-state`: print '<state> <name>' and exit.
    Read-only (rung-1) -- never prompts, never writes."""
    state, name = project_link_state(store)
    print(state if name is None else f"{state} {name}")


def link_project_memory(
    store,
    claude_projects,
    harnesses,
    reg,
    dry_run,
    assume_yes=False,
    non_interactive=None,
):
    """Create/repair the per-project memory symlink for the CURRENT repo
    (cwd's git root) -- `<claude_projects>/<encoded-root>/memory` ->
    `<store>/projects/<name>`.

    This is the missing half of `build_registry` (which only READS these
    links, never creates them) and of a harness's `STATE.md`/`MEMORY.md`
    auto-load: without it, a fresh machine leaves the memory dir as an empty
    real directory forever. Reuses `_make_link`'s tiered fallback (symlink ->
    junction -> copy), so this needs no elevation on Windows, exactly like
    `link_skills`.

    `reg` is a loaded registry dict (at least an `overrides` key) used ONLY
    to resolve root -> project name (the same `basename(root) unless
    overridden` rule the registry itself documents) -- pass the registry as
    it exists on disk BEFORE this run's `build_registry` re-derives it, so
    name resolution doesn't depend on a link this function is about to create.

    Returns (status, message):
      status in {"ok", "changed", "skip"}. "ok" = already correctly linked
      (idempotent no-op, matching the rest of `init`); "changed" = created or
      repaired (or, under `dry_run`, would be); "skip" = nothing to do this
      run, with the reason in `message` -- not in a git repo, no Claude Code
      harness detected, or the store has no project dir for this repo yet
      (nothing to link to before a first page is ever authored).

    A non-empty PLAIN directory at the link path -- real orphaned pages -- is
    no longer a "resolve by hand" dead end: with the store project dir present
    (always true by the time that branch is reached), `okfmem init` OFFERS TO
    ADOPT the pages into the store, gated by `assume_yes`/`non_interactive`
    (rung-2; see `_adopt_and_link_orphan`). `non_interactive` defaults to
    "stdin is not a TTY" when left None.

    Once the correct dir is linked, okfmem's own link in the dir an older
    okfmem used (`_legacy_encode_root`) is removed (`_retire_legacy_link`, #81).
    """
    if non_interactive is None:
        non_interactive = not sys.stdin.isatty()
    if not harnesses.get("claude_code"):
        return ("skip", "no Claude Code harness detected")
    root = _current_project_root()
    if not root:
        return ("skip", "not inside a git repo")
    name = canonical_project_name(root, reg, store)
    seeded = False
    variant = None
    if has_layout_marker(store):
        # #112: on the flat pool the memory dir is the compiled view, never
        # projects/<name>. Compile it here -- views/ is per-machine, so a
        # machine that pulled a migrated store has none yet; compile_view
        # writes a placeholder STATE.md in the view when state/<name>.md is absent.
        target = os.path.join(store, "views", name)
        variant = _view_case_variant(store, name)
        if variant:
            if dry_run:
                return ("changed", f"would rename view '{variant}' to '{name}' and relink")
            try:
                _respell_dir(os.path.join(store, "views"), variant, name)
            except OSError as e:
                return ("skip", f"could not rename view '{variant}' to '{name}': {e}")
        if not os.path.isfile(os.path.join(target, "MEMORY.md")):
            if dry_run:
                return ("changed", f"would compile view '{name}' and link it")
            seeded = True
        if not dry_run:
            org, stack = _resolve_overrides(
                reg, root, name, _remote_repo_owner(root), _detect_stack(root))
            compile_view(store, name, org=org, stack=stack,
                         aliases=_resolve_aliases(reg, name), reg=reg)
    else:
        target = os.path.join(store, "projects", name)
        if not os.path.isdir(target):
            # A repo you've never saved memory for has no store project dir yet.
            # Returning "skip" here made the documented per-repo step (`cd <repo>
            # && okfmem init`) a silent no-op -- exactly the case the step exists
            # for. Seed the dir instead, then link it. Rung-1: additive, inside
            # the user's OWN store, and only for the repo they explicitly ran
            # `init` in.
            if dry_run:
                return ("changed", f"would seed store project '{name}' and link it")
            _seed_store_project(target, name)
            seeded = True
    target_real = os.path.realpath(target)
    proj_dir = os.path.join(claude_projects, encode_root(root))
    status, msg = _link_memory_dir(
        proj_dir, target_real, name, seeded, dry_run, assume_yes, non_interactive
    )
    if variant:
        others = _repoint_variant_links(
            claude_projects, os.path.join(store, "views"), variant, target_real,
            os.path.join(proj_dir, "memory"))
        if others:
            status, msg = "changed", f"{msg}; repointed {others} other link(s) to {name}"
    if status != "skip":
        retired = _retire_legacy_link(claude_projects, root, proj_dir, target_real, dry_run)
        if retired:
            status, msg = "changed", msg + retired
    return status, msg


def _view_case_variant(store, name):
    """The one `views/` folder spelled like `name` but for case and not a store
    project itself. Listed, never probed, as in `_store_project_names`."""
    views = os.path.join(store, "views")
    try:
        entries = os.listdir(views)
    except OSError:
        return None
    if name in entries:
        return None
    known = _store_project_names(store)
    matches = [e for e in entries
               if e.casefold() == name.casefold() and e not in known
               and os.path.isdir(os.path.join(views, e))]
    return matches[0] if len(matches) == 1 else None


def _respell_dir(parent, old, new):
    """Rename `parent/old` to `parent/new` where the two differ only in case.
    Goes through a temporary name: a case-insensitive filesystem may refuse
    or ignore a direct case-only rename."""
    src, dst = os.path.join(parent, old), os.path.join(parent, new)
    tmp = os.path.join(parent, f".{new}.okfmem-respell-{os.getpid()}")
    os.rename(src, tmp)
    try:
        os.rename(tmp, dst)
    except OSError:
        os.rename(tmp, src)
        raise


def _repoint_variant_links(claude_projects, views, variant, target_real, own_link):
    """Repoint every other checkout's memory link still stored as
    `views/<variant>` once `_respell_dir` renamed it: on a case-sensitive store
    that path is gone, so the link would dangle. Returns how many moved."""
    try:
        entries = sorted(os.listdir(claude_projects))
    except OSError:
        return 0
    views_key = os.path.normcase(os.path.realpath(views))
    moved = 0
    for entry in entries:
        proj_dir = os.path.join(claude_projects, entry)
        link = os.path.join(proj_dir, "memory")
        if link == own_link or not (os.path.islink(link) or _is_junction(link)):
            continue
        try:
            stored = os.readlink(link)
        except (OSError, ValueError):
            continue
        # Windows junctions read back with the extended-length prefix.
        stored = os.path.normpath(stored.removeprefix("\\\\?\\"))
        if os.path.basename(stored) != variant or os.path.normcase(
            os.path.realpath(os.path.dirname(stored))
        ) != views_key:
            continue
        try:
            if os.path.islink(link):
                os.remove(link)
            else:
                os.rmdir(link)  # unlink the junction, not its target
            _install_memory_link(proj_dir, link, target_real)
        except OSError:
            continue
        moved += 1
    return moved


def _link_spelling_differs(link, target_real):
    """True when `link`'s stored target ends in a case variant of
    `target_real`'s last component. realpath + normcase hide this on Windows,
    so a stale `views\\OfflineCV` link would otherwise never be repointed (#138)."""
    try:
        stored = os.path.basename(os.path.normpath(os.readlink(link)))
    except (OSError, ValueError):
        return False
    wanted = os.path.basename(target_real)
    return stored != wanted and stored.casefold() == wanted.casefold()


def _retire_legacy_link(claude_projects, root, proj_dir, target_real, dry_run):
    """Remove okfmem's own link at the pre-#81 encoded dir once the correct dir
    is linked, so a re-run moves the link. Only a symlink or junction to
    `target_real` is removed; a copy or anything else holds data and is left
    alone. Returns a message suffix, or "" if nothing to do."""
    legacy_dir = os.path.join(claude_projects, _legacy_encode_root(root))
    if os.path.normcase(legacy_dir) == os.path.normcase(proj_dir):
        return ""
    link = os.path.join(legacy_dir, "memory")
    is_symlink = os.path.islink(link)
    if not (is_symlink or _is_junction(link)):
        return ""
    if os.path.normcase(os.path.realpath(link)) != os.path.normcase(target_real):
        return ""
    entry = os.path.basename(legacy_dir)
    if dry_run:
        return f"; would remove old link in {entry}"
    if is_symlink:
        os.remove(link)
    else:
        os.rmdir(link)  # unlink the reparse point, not the target
    try:
        os.rmdir(legacy_dir)  # only if okfmem's link was all it held
    except OSError:
        pass
    return f"; removed old link in {entry}"


def _link_memory_dir(
    proj_dir, target_real, name, seeded, dry_run, assume_yes, non_interactive
):
    """Create/repair `<proj_dir>/memory` -> `target_real`; the body of
    `link_project_memory` once the root, name and store project are resolved."""
    link = os.path.join(proj_dir, "memory")

    # A tier-3 managed copy is a plain directory carrying our marker (the box
    # had neither symlink nor junction available). `_managed_copy_target`
    # returns the recorded source path, or None if this isn't our copy.
    managed_copy = _managed_copy_target(link)

    if os.path.islink(link) or _is_junction(link):
        if os.path.normcase(os.path.realpath(link)) == os.path.normcase(
            target_real
        ) and not _link_spelling_differs(link, target_real):
            tier = "symlink" if os.path.islink(link) else "junction"
            return ("ok", f"{name} ({tier})")
        verb = "repoint"
    elif managed_copy is not None:
        # Our own tier-3 copy: recognize and refresh it the way `link_skills`
        # does, instead of misfiling it as a user's real dir ("resolve by
        # hand"). Idempotency is decided on TARGET identity (recorded marker
        # path vs the resolved store project) -- the same basis the live-link
        # branches above use. Deliberately NOT a byte-for-byte content compare
        # (which `link_skills` does for its single engine-versioned SKILL.md):
        # memory pages change every session, so content-comparing would re-copy
        # on nearly every run. Repoint only when the copy points at a different
        # project (rename/move); the "will go stale; re-run init" note carries
        # the content-refresh expectation for this rare last-resort tier.
        if os.path.normcase(os.path.realpath(managed_copy)) == os.path.normcase(
            target_real
        ):
            # A copy is a frozen snapshot, not a live link: pages added to the
            # store since it was made are NOT reflected, and (unlike a target
            # rename) init won't re-copy while the target matches. Flag it so
            # "up to date" doesn't read as "current". To refresh, delete the
            # copy and re-init (or enable a live link via Developer Mode).
            return ("ok", f"{name} (copy — frozen snapshot)")
        verb = "repoint"
    elif os.path.isdir(link):
        if os.listdir(link):
            # Non-empty plain dir = real orphaned pages authored before the
            # store link existed. The store project dir exists (verified above
            # -- we'd have returned "no store project dir" otherwise), so OFFER
            # TO ADOPT them instead of dead-ending at "resolve by hand". The
            # delegate copies-then-links under its own rung-2 consent, so
            # content is never stranded nor store truth clobbered.
            return _adopt_and_link_orphan(
                link,
                proj_dir,
                target_real,
                name,
                dry_run,
                assume_yes,
                non_interactive,
            )
        verb = "link"  # empty placeholder dir left by the harness -- nothing
        # was pointed before, so "linked to X" reads correctly (not "repointed").
        # The "empty real directory" case this issue exists for; safe to replace.
    elif os.path.exists(link):
        return ("skip", "unexpected file at the memory link path")
    else:
        verb = "link"

    if dry_run:
        return ("changed", f"would {verb} to {name}")

    if os.path.islink(link):
        os.remove(link)
    elif _is_junction(link):
        os.rmdir(link)  # unlink the reparse point, not the target
    elif managed_copy is not None:
        shutil.rmtree(link)  # our tier-3 copy: a non-empty real dir we own
    elif os.path.isdir(link):
        os.rmdir(link)  # confirmed empty above
    tier_note = _install_memory_link(proj_dir, link, target_real)
    seed_note = " (store project seeded)" if seeded else ""
    return ("changed", f"{verb}ed to {name}{tier_note}{seed_note}")


def _write_settings_json(claude_dir, settings, data):
    """Write `data` to Claude Code's `settings.json`, backing up the
    immediately-prior state to `.okfmem.bak` on each write (the backup is
    overwritten every time, not kept once)."""
    os.makedirs(claude_dir, exist_ok=True)
    if os.path.exists(settings):
        try:
            shutil.copy2(settings, settings + ".okfmem.bak")
        except OSError:
            pass  # backup is best-effort; the write below is the real work
    with open(settings, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def wire_claude_hook(event, command, managed, dry_run, matcher=None, timeout=None):
    """Add or heal one managed Claude Code hook and preserve all other settings."""
    home = os.path.expanduser("~")
    claude_dir = os.path.join(home, ".claude")
    if not os.path.isdir(claude_dir):
        return ("no-claude", None)
    settings = os.path.join(claude_dir, "settings.json")
    data = {}
    if os.path.exists(settings):
        try:
            with open(settings, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return ("skip (settings.json unreadable — wire manually)", settings)
    if not isinstance(data, dict):
        return ("skip (settings.json not an object — wire manually)", settings)
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        return ("skip (hooks not an object — wire manually)", settings)
    groups = hooks.setdefault(event, [])
    if not isinstance(groups, list):
        return (f"skip ({event} hook not a list — wire manually)", settings)
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("hooks", []), list):
            continue
        for hook in group.get("hooks", []):
            if not isinstance(hook, dict):
                continue
            current = hook.get("command", "")
            if not managed(current):
                continue
            same_command = current == command or (matcher and matcher(current, command))
            if same_command and (timeout is None or hook.get("timeout") == timeout):
                return ("present", settings)
            hook["command"] = command
            if timeout is not None:
                hook["timeout"] = timeout
            if not dry_run:
                _write_settings_json(claude_dir, settings, data)
            return ("healed", settings)
    hook = {"type": "command", "command": command}
    if timeout is not None:
        hook["timeout"] = timeout
    groups.append({"hooks": [hook]})
    if not dry_run:
        _write_settings_json(claude_dir, settings, data)
    return ("added", settings)


def wire_stop_hook(dry_run):
    """Idempotently wire okfmem's consolidation Stop hook into Claude Code's
    ~/.claude/settings.json so a fresh install needs no manual JSON paste.

    Returns (action, path):
      'added'      — appended our Stop hook (.okfmem.bak backs up the
                     immediately-prior state; overwritten on each write)
      'present'    — a Stop hook already runs memory_consolidate.py; left as-is
      'no-claude'  — ~/.claude missing; nothing to wire (other harnesses differ)
      'skip (...)' — settings.json unreadable/wrong shape; print the snippet

    Only Claude Code is auto-wired (its settings.json schema is known). Every
    existing setting and other hook is preserved — we append to hooks.Stop only
    when no entry there already invokes memory_consolidate.py.
    """
    engine = os.path.dirname(os.path.realpath(__file__))
    consolidate = os.path.join(engine, "memory_consolidate.py")
    # Absolute interpreter + script: robust at hook time regardless of PATH.
    command = f'"{sys.executable}" "{consolidate}" --stdin-hook'
    return wire_claude_hook("Stop", command,
                            lambda cur: "memory_consolidate.py" in cur, dry_run)


# ---------------------------------------------------------------------------
# Statusline save-state badge (opt-in, offered by the installer)
# ---------------------------------------------------------------------------
def statusline_script_path():
    """Absolute path to the platform's badge reader shipped beside the engine."""
    engine = os.path.dirname(os.path.realpath(__file__))
    name = "okfmem-statusline.ps1" if os.name == "nt" else "okfmem-statusline.sh"
    return os.path.join(engine, name)


def statusline_command():
    """The statusLine command string that renders ONLY the okfmem badge."""
    script = statusline_script_path()
    if os.name == "nt":
        return f'powershell -NoProfile -ExecutionPolicy Bypass -File "{script}"'
    return f'bash "{script}"'


def statusline_delegate_snippet():
    """A copy-paste block that COMPOSES the badge into an EXISTING statusline
    (bash), guarded so a missing script never breaks the line — mirrors how the
    caveman badge is delegated."""
    script = statusline_script_path()
    return (
        "# --- okfmem save-state badge ---\n"
        'okfmem_badge=""\n'
        f'okfmem_script="{script}"\n'
        '[ -f "$okfmem_script" ] && okfmem_badge=$(bash "$okfmem_script" 2>/dev/null)\n'
        "# then add to your rendered line, e.g.:  "
        '[ -n "$okfmem_badge" ] && parts+=("$okfmem_badge")'
    )


def wire_statusline(dry_run):
    """Set Claude Code's `statusLine` to the okfmem save-state badge — but ONLY
    when the user has none, so an existing (custom) statusline is NEVER
    clobbered. Rung-2 (writes ~/.claude/settings.json); the caller gates it
    behind an explicit opt-in.

    Returns (action, path):
      'added'      — no statusLine existed; set it to the badge (`.okfmem.bak`
                     backs up the prior settings.json)
      'present'    — statusLine already runs the okfmem badge; left as-is
      'custom'     — a DIFFERENT statusLine exists; left untouched (the caller
                     prints the compose snippet instead)
      'no-claude'  — ~/.claude missing; nothing to wire
      'skip (...)' — settings.json unreadable/wrong shape; wire manually
    """
    home = os.path.expanduser("~")
    claude_dir = os.path.join(home, ".claude")
    if not os.path.isdir(claude_dir):
        return ("no-claude", None)
    settings = os.path.join(claude_dir, "settings.json")

    data = {}
    if os.path.exists(settings):
        try:
            with open(settings, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return ("skip (settings.json unreadable — wire manually)", settings)
    if not isinstance(data, dict):
        return ("skip (settings.json not an object — wire manually)", settings)

    existing = data.get("statusLine")
    if isinstance(existing, dict):
        if "okfmem-statusline" in str(existing.get("command", "")):
            return ("present", settings)
        return ("custom", settings)
    if existing:  # a non-dict truthy value we don't understand — don't clobber
        return ("custom", settings)

    data["statusLine"] = {"type": "command", "command": statusline_command()}
    if not dry_run:
        _write_settings_json(claude_dir, settings, data)
    return ("added", settings)


def statusline_state():
    """Read-only probe of the CURRENT statusline, for a caller that wants to
    ask the right question BEFORE wiring anything (the installers). Returns one
    machine-readable token — never writes:
      'none'      — no statusLine set; `--wire-statusline` WOULD add the badge
      'okfmem'    — statusLine already runs the okfmem badge
      'custom'    — a different statusLine exists; wiring hands over a snippet
      'no-claude' — ~/.claude missing
      'skip'      — settings.json unreadable/wrong shape
    Reuses wire_statusline(dry_run=True) so the classification can't drift from
    what an actual wire would do."""
    action, _ = wire_statusline(dry_run=True)
    if action == "added":
        return "none"
    if action == "present":
        return "okfmem"
    if action in ("custom", "no-claude"):
        return action
    return "skip"


def cmd_statusline_state():
    """`okfmem init --statusline-state`: print the one-word probe (above) on
    stdout so install.sh/install.ps1 can branch their prompt copy on it. Prints
    ONLY the token — no glyphs, no color — so a shell `$(...)` capture is clean."""
    print(statusline_state())


def cmd_wire_statusline(dry_run):
    """`okfmem init --wire-statusline`: the installer's opt-in entry point.
    Sets the badge when there's no statusline, otherwise hands over the compose
    snippet — never clobbers a custom statusline."""
    action, path = wire_statusline(dry_run)
    if action == "added":
        verb = "would set" if dry_run else "set"
        print(f"{glyph('chg')} statusline  {verb} to the okfmem save badge "
              f"({_short(path)}) — a minimal one-badge line; edit statusLine in "
              f"settings.json to customize")
    elif action == "present":
        print(f"{glyph('ok')} statusline  already shows the okfmem badge "
              f"({_short(path)})")
    elif action == "custom":
        print(f"{glyph('ok')} statusline  you already have a statusline "
              f"({_short(path)}) — left untouched. Compose the badge in with:")
        print(_c(_indent(statusline_delegate_snippet(), "    "), "dim"))
    elif action == "no-claude":
        print(f"{glyph('ok')} statusline  no Claude Code dir — skipped")
    else:
        print(f"{glyph('warn')} statusline  {action}")


_FAILED_SAVES_RE = re.compile(r"okfmem\"?\s+statusline\b")


def failed_saves_command(existing=None):
    """The statusLine command that shows failed saves, wrapping `existing` when given."""
    engine = os.path.dirname(os.path.realpath(__file__))
    cmd = f'"{sys.executable}" "{os.path.join(engine, "okfmem")}" statusline'
    if not existing:
        return cmd
    quoted = subprocess.list2cmdline([existing]) if os.name == "nt" else shlex.quote(existing)
    return f"{cmd} --wrap {quoted}"


def wire_failed_saves_statusline(dry_run):
    """Show `okfmem ⚠ N failed saves` in Claude Code's statusLine, composing with an existing
    command (run first, piece appended) and never replacing it. Rung-2: the caller confirms.

    Returns (action, path): 'added' (no statusLine), 'composed' (wrapped the existing one),
    'present', 'no-claude', or 'skip (...)'."""
    claude_dir = os.path.join(os.path.expanduser("~"), ".claude")
    if not os.path.isdir(claude_dir):
        return ("no-claude", None)
    settings = os.path.join(claude_dir, "settings.json")
    data = {}
    if os.path.exists(settings):
        try:
            with open(settings, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return ("skip (settings.json unreadable — wire manually)", settings)
    if not isinstance(data, dict):
        return ("skip (settings.json not an object — wire manually)", settings)
    existing = data.get("statusLine")
    if existing and not (isinstance(existing, dict) and isinstance(existing.get("command"), str)):
        return ("skip (statusLine is not a command — wire manually)", settings)
    if existing and _FAILED_SAVES_RE.search(existing["command"]):
        return ("present", settings)
    if existing:
        data["statusLine"] = {**existing, "command": failed_saves_command(existing["command"])}
        action = "composed"
    else:
        data["statusLine"] = {"type": "command", "command": failed_saves_command()}
        action = "added"
    if not dry_run:
        _write_settings_json(claude_dir, settings, data)
    return (action, settings)


def cmd_wire_save_failures(dry_run, assume_yes):
    """`okfmem init --wire-save-failures`: ask [y/N], then wire; non-interactive prints the command."""
    manual = "Add it later with:  okfmem init --wire-save-failures --yes"
    action, path = wire_failed_saves_statusline(dry_run=True)
    if action in ("present", "no-claude") or action.startswith("skip"):
        print(f"{glyph('warn' if action.startswith('skip') else 'ok')} statusline  "
              f"{'failed-save piece already wired' if action == 'present' else action}")
        return
    if dry_run:
        print(f"{glyph('chg')} statusline  would wire the failed-save piece, {action} "
              f"({_short(path)})")
        return
    question = ("Show failed saves in your Claude Code statusline"
                + (" (composed with your existing one)?" if action == "composed" else "?"))
    if not _prompt_yes_no(question, assume_yes=assume_yes, non_interactive=not sys.stdin.isatty(),
                          manual_hint=manual):
        return
    action, path = wire_failed_saves_statusline(dry_run=False)
    print(f"{glyph('chg')} statusline  failed-save piece {action} ({_short(path)})")


def _indent(text, prefix):
    return "\n".join(prefix + ln if ln else ln for ln in text.split("\n"))


# ---------------------------------------------------------------------------
# Antigravity (agy) store-path access pre-grant (#42)
# ---------------------------------------------------------------------------
# The store (~/okfmem-store) lives OUTSIDE any project workspace, so when an
# Antigravity agent reads STATE.md / MEMORY.md it hits the per-file "outside
# workspace" access prompt on every read cycle. Antigravity/gemini records which
# non-workspace folders are pre-trusted in ~/.gemini/trustedFolders.json -- a
# flat {absolute_path: TRUST_LEVEL} map (TRUST_LEVEL is TRUST_FOLDER /
# TRUST_PARENT / DO_NOT_TRUST). A path marked TRUST_FOLDER is read/write
# accessible without the prompt. So pre-seeding the store path there is the
# SCOPED (least-privilege) fix -- it grants exactly the store dir, rather than
# flipping the global `allowNonWorkspaceAccess` switch (which would allow ALL
# non-workspace reads, far beyond the consent the user gave).
AGY_TRUST_VALUE = "TRUST_FOLDER"


def agy_present():
    """True when Antigravity is installed: its ~/.gemini home dir exists OR the
    `agy` binary is on PATH. Same two-part signal detect_harnesses() and
    detect_skill_dirs() already use, so detection stays consistent."""
    home = os.path.expanduser("~")
    return os.path.isdir(os.path.join(home, ".gemini")) or bool(shutil.which("agy"))


def _agy_trusted_folders_path():
    return os.path.join(os.path.expanduser("~"), ".gemini", "trustedFolders.json")


def _load_trusted_folders(path):
    """Read the trustedFolders map. Returns {} on missing/empty/corrupt/wrong-
    shape file -- never raises, so a malformed hand-edit can't abort an install
    or uninstall."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_trusted_folders(path, folders):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        try:
            shutil.copy2(path, path + ".okfmem.bak")
        except OSError:
            pass  # backup is best-effort; the write below is the real work
    with open(path, "w", encoding="utf-8") as f:
        json.dump(folders, f, indent=2)
        f.write("\n")


def agy_grant_state(store):
    """One-word probe for the installers: 'not-installed' (no agy/~/.gemini),
    'granted' (store path already TRUST_FOLDER), or 'ungranted'. Read-only, so
    it never mutates -- the installer branches its prompt copy on the token, the
    same shape as `--statusline-state`."""
    if not agy_present():
        return "not-installed"
    store = os.path.abspath(os.path.expanduser(store))
    folders = _load_trusted_folders(_agy_trusted_folders_path())
    return "granted" if folders.get(store) == AGY_TRUST_VALUE else "ungranted"


def grant_agy_store_access(store, dry_run=False):
    """Pre-grant Antigravity read/write access to the store dir by marking it
    TRUST_FOLDER in ~/.gemini/trustedFolders.json, so agents stop hitting the
    per-read 'outside workspace' prompt on memory pages. Idempotent and scoped to
    exactly the store path (does NOT flip the global allowNonWorkspaceAccess).
    No-op with a note when Antigravity isn't installed. This is a rung-2 outward
    config mutation -- the CALLER owns the [y/N]/--yes consent gate (the
    installers' offer_agy_grant, mirroring offer_statusline_badge)."""
    store = os.path.abspath(os.path.expanduser(store))
    if not agy_present():
        print("   agy / Antigravity not detected -- nothing to grant.")
        return
    path = _agy_trusted_folders_path()
    folders = _load_trusted_folders(path)
    if folders.get(store) == AGY_TRUST_VALUE:
        print(f"=> agy / Antigravity already has access to {store}.")
        return
    if dry_run:
        print(f"[dry-run] would grant agy access to {store} via {path}")
        return
    folders[store] = AGY_TRUST_VALUE
    _write_trusted_folders(path, folders)
    print(f"=> Granted agy / Antigravity access to {store}.")


def revoke_agy_store_access(store, dry_run=False):
    """Uninstall cleanup: remove the store's TRUST_FOLDER entry we added to
    ~/.gemini/trustedFolders.json. Removes ONLY our own entry (value
    TRUST_FOLDER) for exactly this store path -- a user's manual TRUST_PARENT /
    DO_NOT_TRUST on that path, and every other folder's trust, are left
    untouched. No-op when the file or entry is absent."""
    store = os.path.abspath(os.path.expanduser(store))
    path = _agy_trusted_folders_path()
    if not os.path.exists(path):
        return
    folders = _load_trusted_folders(path)
    if folders.get(store) != AGY_TRUST_VALUE:
        return
    if dry_run:
        print(f"[dry-run] would revoke agy access to {store} in {path}")
        return
    del folders[store]
    _write_trusted_folders(path, folders)
    print(f"=> Revoked agy / Antigravity access to {store}.")


def cmd_grant_agy(store, dry_run=False):
    """`okfmem init --grant-agy`: the installers' opt-in entry point (and the
    manual command printed for non-interactive/CI installs)."""
    grant_agy_store_access(store, dry_run=dry_run)


def cmd_revoke_agy(store, dry_run=False):
    """`okfmem init --revoke-agy`: the uninstallers' cleanup entry point (and the
    manual command a user can run to undo the grant by hand)."""
    revoke_agy_store_access(store, dry_run=dry_run)


def cmd_agy_grant_state(store):
    """`okfmem init --agy-grant-state`: print the one-word probe on stdout so
    install.sh/install.ps1 branch their prompt on it. Prints ONLY the token."""
    print(agy_grant_state(store))


# ---------------------------------------------------------------------------
# SessionStart store-pull hook (cross-machine sync)
# ---------------------------------------------------------------------------
# Pre-#16, the ONLY way this hook existed was a hand-added `git -C <path> pull
# --rebase` command per the manual setup instructions (see the `okfmem` skill's
# old "Usage" section) -- never through the okfmem CLI. SessionStart has no
# other conventional use for a raw `git ... pull` command, so ANY such entry
# that isn't already ours is that legacy shape and is unconditionally stale:
# it freezes the store path at the moment someone typed it, so a store rename
# (the `claude-memory` -> `okfmem-store` migration this issue's evidence
# describes) leaves it silently pulling a dead clone forever. Treat it the
# same way MEMORY-POINTER/Stop-hook markers are treated -- heal in place, no
# human required.
# Only the pre-#16 MANAGED shape heals: a raw `git -C <path> pull` whose
# <path> references the memory store (the `claude-memory` -> `okfmem-store`
# clone this heal exists for). A user's unrelated `git -C ~/notes pull`
# SessionStart hook must be LEFT ALONE — the old unanchored `\bgit\b.*\bpull\b`
# clobbered it. Match `git ... -C <path-with-a-store-name> ... pull`.
_LEGACY_STORE_NAMES = r"(?:claude-memory|okfmem-store|okfmem[\\/]store)"
# NB: NOT DOTALL and matched per shell-segment (see `_split_command_segments`).
# `.*` must never span a `;`/`&&` into a second, unrelated `git ... pull`
# clause — a compound line like
#   git -C "~/okfmem-store" fetch; git -C "~/my-notes" pull --rebase
# has the store-named part and the unrelated pull in DIFFERENT segments, so
# neither segment alone is legacy and the whole line is left untouched.
_LEGACY_PULL_RE = re.compile(
    r"\bgit\b.*-C\s+[\"']?[^\"'\s]*" + _LEGACY_STORE_NAMES + r"[^\"'\s]*"
    r"[\"']?.*\bpull\b",
    re.IGNORECASE,
)
# Any `git ... pull` in a single segment, store-named or not — used to detect
# an unrelated pull we must NOT clobber.
_ANY_GIT_PULL_RE = re.compile(r"\bgit\b.*\bpull\b", re.IGNORECASE)
# Shell command separators that start a fresh command clause.
_CMD_SEPARATORS = re.compile(r"(?:&&|\|\||[;&\n])")


def _split_command_segments(cmd):
    """Split a hook command line into independent shell-command segments on
    `;`, `&&`, `||`, `&`, and newlines, so a per-invocation regex can't leak
    `.*` across an unrelated clause. Cheap textual split (not a real shell
    parse) — good enough to keep each `git ... pull` isolated."""
    return [seg.strip() for seg in _CMD_SEPARATORS.split(cmd) if seg.strip()]


def _is_managed_pull_command(cmd):
    """True if `cmd` already invokes okfmem's own `pull` subcommand (any prior
    okfmem release / engine path), so re-running init recognizes an
    up-to-date entry and leaves it alone rather than rewriting every run."""
    return bool(re.search(r"\bokfmem[\"']?\s+pull\b", cmd))


_CURRENT_PULL_RE = re.compile(r'^\s*"([^"]+)"\s+"([^"]+)"\s+pull\s+--quiet\s*$')


def _is_current_pull_command(cmd, okfmem_cli):
    """True if `cmd` runs this engine's dispatcher with `pull --quiet` under an
    interpreter that still exists, whatever its path. Windows callers see
    python.exe vs python3.exe of one install, and must not rewrite each other."""
    m = _CURRENT_PULL_RE.match(cmd)
    if not m:
        return False
    interpreter, script = m.groups()
    if os.path.normcase(os.path.normpath(script)) != os.path.normcase(
        os.path.normpath(okfmem_cli)
    ):
        return False
    return os.path.isfile(interpreter)


def _is_legacy_pull_command(cmd):
    """True if `cmd` is the pre-#16 hand-added managed store-pull shape that
    should heal in place. Guards two ways: a command that already invokes
    okfmem's own `pull` subcommand (our managed line) is NEVER legacy, and
    only a `git -C <store-path> pull` whose path names the memory store
    matches — an unrelated `git -C ~/notes pull` is left alone. Note the store
    dir may itself be named `okfmem-store`, so the guard keys on the okfmem
    *CLI invocation*, not the bare substring `okfmem`.

    Compound lines are split into shell segments first: a command is legacy
    ONLY if at least one segment is the store-named legacy pull AND no segment
    is an unrelated `git ... pull` we'd otherwise clobber. So
    `git -C "~/okfmem-store" fetch; git -C "~/my-notes" pull` is left alone —
    its pull segment isn't store-named."""
    if _is_managed_pull_command(cmd):
        return False
    segments = _split_command_segments(cmd)
    has_legacy = any(_LEGACY_PULL_RE.search(seg) for seg in segments)
    if not has_legacy:
        return False
    # Any git-pull segment that is NOT the store-named legacy shape is an
    # unrelated pull — refuse to heal (would destroy the user's own hook).
    for seg in segments:
        if _ANY_GIT_PULL_RE.search(seg) and not _LEGACY_PULL_RE.search(seg):
            return False
    return True


def detect_legacy_clone():
    """Detect a leftover `~/claude-memory` git clone from the claude-memory ->
    okfmem-store rename (the dead-clone bug #16 exists to prevent recurring).
    Returns the path if found, else None. NEVER deleted automatically --
    migration cleanup is left to the user; this is report-only."""
    legacy = os.path.join(os.path.expanduser("~"), "claude-memory")
    if os.path.isdir(os.path.join(legacy, ".git")):
        return legacy
    return None


def wire_pull_hook(dry_run):
    """Idempotently wire a SessionStart hook that runs `okfmem pull --quiet`
    (memory_pull.py) so a session on ANY machine starts from the store's
    latest pushed state -- before the harness auto-loads STATE.md/MEMORY.md.

    Mirrors `wire_stop_hook`'s contract (same settings.json shape, same
    backup-then-write discipline via `_write_settings_json`) but additionally
    HEALS a legacy hand-added hook: a raw `git -C <path> pull --rebase`
    command from the pre-#16 manual setup instructions, most visibly the case
    where `<path>` still points at the pre-rename `claude-memory` clone. Any
    such entry -- or a stale command from an older okfmem release -- is
    replaced in place with the current `okfmem pull --quiet` invocation, which
    always resolves the CURRENT store (`--store` -> `$OKFMEM_STORE` ->
    `~/okfmem-store`) rather than a path frozen at hook-write time.

    Fail-open is enforced by `okfmem pull` itself (memory_pull.py), not here:
    this only ever writes `... pull --quiet`, which exits 0 on
    offline/no-op/already-up-to-date and 1 ONLY on a manual rebase conflict a
    human must resolve by hand -- Claude Code does not treat a hook's exit
    code as fatal to SessionStart, so this never blocks a session.

    The command embeds the absolute interpreter (`sys.executable`) and engine
    script path via `os.path.join`/f-string (not a hardcoded shell path), so
    it is portable across macOS/Linux/Windows without hand-editing -- same
    approach `wire_stop_hook` already uses for the consolidation hook.

    Returns (action, path):
      'added'      — no prior SessionStart pull hook; appended ours
      'healed'     — replaced a legacy/stale entry (raw git pull, or an
                     outdated okfmem command) with the current one
      'present'    — already wired correctly; left as-is
      'no-claude'  — ~/.claude missing; nothing to wire
      'skip (...)' — settings.json unreadable/wrong shape; print the snippet
    """
    engine = os.path.dirname(os.path.realpath(__file__))
    okfmem_cli = os.path.join(engine, "okfmem")
    # Absolute interpreter + script: robust at hook time regardless of PATH,
    # cross-platform (os.path.join uses the right separator per-OS).
    command = f'"{sys.executable}" "{okfmem_cli}" pull --quiet'
    managed = lambda cur: (_is_managed_pull_command(cur) or _is_legacy_pull_command(cur))
    equivalent = lambda cur, _new: _is_current_pull_command(cur, okfmem_cli)
    return wire_claude_hook("SessionStart", command, managed, dry_run, equivalent)


# Characters a double-quoted Windows hook argument cannot hold literally in
# bash, cmd or PowerShell alike.
_WINDOWS_HOOK_UNSAFE = set('"$`%!\r\n')


def hook_store_arg(store, windows=None):
    """`store` as one literal shell argument for a hook command, or None when
    no quoting keeps it literal (a Windows path holding shell syntax)."""
    if windows is None:
        windows = os.name == "nt"
    if not windows:
        return shlex.quote(store)
    if _WINDOWS_HOOK_UNSAFE.intersection(store):
        return None
    return f'"{store}"'


def capture_hook_command(store, trigger, catch_up=False):
    store_arg = hook_store_arg(store)
    if store_arg is None:
        return None
    engine = os.path.dirname(os.path.realpath(__file__))
    cli = os.path.join(engine, "okfmem")
    args = f"--stdin-hook --trigger {trigger} --store {store_arg}"
    if catch_up:
        args += " --catch-up"
    return f'"{sys.executable}" "{cli}" capture {args}'


def _is_capture_command(cmd):
    """True if `cmd` runs okfmem's `capture --stdin-hook` subcommand. Keyed on the
    subcommand, not substrings, so an engine path holding `capture` never matches."""
    return bool(re.search(r"\bokfmem[\"']?\s+capture\s+--stdin-hook\b", cmd))


def wire_capture_hooks(store, dry_run):
    import memory_transcript as mt

    if hook_store_arg(store) is None:
        reason = "skip (store path holds shell syntax — wire manually)"
        return {event: (reason, None) for event in ("SessionEnd", "PreCompact", "SessionStart")}
    ledger_path = mt._ledger_path(store)
    if not dry_run and not ledger_path.exists():
        mt._write_ledger(store, mt._load_ledger(store))
    enabled_at = mt._utc()
    commands = {
        "SessionEnd": (capture_hook_command(store, "SessionEnd"), 5),
        "PreCompact": (capture_hook_command(store, "PreCompact"), None),
        "SessionStart": (capture_hook_command(store, "SessionStart", catch_up=True), None),
    }
    results = {}
    for event, (command, timeout) in commands.items():
        results[event] = wire_claude_hook(
            event, command, _is_capture_command, dry_run, timeout=timeout
        )
    if not dry_run and any(action == "added" for action, _ in results.values()):
        ledger = mt._load_ledger(store)
        ledger["catchup_floor"] = enabled_at
        mt._write_ledger(store, ledger)
    return results


def capture_hooks_wired(store):
    """Whether any managed capture hook is present or would be repaired."""
    return any(
        action in ("present", "healed")
        for action, _ in wire_capture_hooks(store, dry_run=True).values()
    )


def _prompt_yes_no(question, *, assume_yes, non_interactive, manual_hint, default_yes=False):
    """Rung-2 confirmation gate (see CLAUDE.md 'Confirmation discipline').

    Returns True to proceed with a config-mutating op. `assume_yes` (the
    installer / `--yes` / CI path) short-circuits to True. A non-interactive
    run WITHOUT assume_yes takes the safe default -- skip -- and prints the
    exact manual command so an automated install never hangs on a prompt and
    the user can still apply it later. Otherwise ask, defaulting to No unless
    `default_yes` is set.

    Prints its own outcome line (so the caller doesn't double-report), and
    returns the decision so the caller can skip the actual mutation."""
    if assume_yes:
        return True
    if non_interactive:
        print(f"{glyph('ok')} {question}\n    skipped (non-interactive). {manual_hint}")
        return False
    try:
        ans = input(f"{question} [{'Y/n' if default_yes else 'y/N'}] ").strip().lower()
    except EOFError:
        # stdin closed mid-prompt -- treat as the safe default, not a crash.
        print(f"    skipped. {manual_hint}")
        return False
    if ans in ("y", "yes") or (default_yes and ans == ""):
        return True
    print(f"    skipped. {manual_hint}")
    return False


def _capture_decision(capture, apply_config, harnesses, store, assume_yes, non_interactive):
    """Choose the capture-hook action without making capture implicit."""
    if capture is True:
        return "wire"
    if not apply_config:
        if non_interactive and harnesses.get("claude_code"):
            hint = (
                "Remove them later with: okfmem init --no-capture --yes"
                if capture is False else "Turn on capture later with: okfmem init --capture"
            )
            print(f"{glyph('ok')} capture hooks skipped (non-interactive). {hint}")
        return "skip"

    wired = capture_hooks_wired(store)
    if capture is False:
        if not wired:
            return "skip"
        return "remove" if _prompt_yes_no(
            "Remove the capture hooks?",
            assume_yes=assume_yes,
            non_interactive=non_interactive,
            manual_hint="Remove them later with: okfmem init --no-capture --yes",
        ) else "keep"
    if wired:
        return "keep"
    if harnesses.get("claude_code"):
        return "wire" if _prompt_yes_no(
            "Capture memory in the background at session end (uses your Claude plan)?",
            assume_yes=False,
            non_interactive=non_interactive,
            manual_hint="Turn on capture later with: okfmem init --capture",
        ) else "skip"
    return "skip"


def cmd_run(
    store, dry_run, apply_cleanup, verbose=False, wire_hook=True, assume_yes=False,
    capture=None,
):
    """Wire the store into every harness and report the result.

    Output is quiet-by-default: each of the five steps prints ONE status line
    (glyph + summary); a step only expands to per-item detail when it has
    something that would change, or under --verbose. A final verdict line says
    whether anything needs doing. `changes` counts would-change/changed items
    across all steps and drives that verdict.
    """
    home = os.path.expanduser("~")
    claude_projects = os.path.join(home, ".claude", "projects")
    harnesses = detect_harnesses()
    mode = "dry-run" if dry_run else "apply"
    changes = 0
    non_interactive = not sys.stdin.isatty()

    print(_c("okfmem init", "bold") + _c(f"  ·  {mode}", "dim") + "\n")

    # --- 1. harnesses ------------------------------------------------------
    missing = [n for n, p in harnesses.items() if not p]
    ndet = len(harnesses) - len(missing)
    summary = f"{ndet} detected" + (f", {len(missing)} not found" if missing else "")
    print(f"{glyph('warn' if missing else 'ok')} harnesses   {summary}")
    if verbose or missing:
        for name, path in harnesses.items():
            k = "ok" if path else "warn"
            print(f"    {glyph(k)} {name:12} {_short(path) if path else 'not found'}")

    # --- config-mutation gate (rung-2; CLAUDE.md 'Confirmation discipline') -
    # init mutates user config: writes ~/.claude/settings.json (hooks), injects
    # okfmem's pointer block into the harness globals (~/.claude/CLAUDE.md,
    # ~/.gemini/config/AGENTS.md), and creates skill/memory links under
    # ~/.claude. All of that sits behind ONE consent gate. --dry-run only
    # previews (never prompts). Otherwise ask once; --yes (installers/CI) or a
    # non-TTY caller resolve without blocking -- skipping and printing the
    # manual command rather than hanging. The registry write to the STORE (the
    # user's own data repo) is additive bookkeeping (rung-1) and runs either way.
    config_hint = "Apply later with: okfmem init --yes"
    if dry_run:
        apply_config = True  # preview only -- ops run in dry_run, mutate nothing
    else:
        question = "Wire okfmem into detected harnesses (hooks, pointers, and skill/" \
                  "memory links)?"
        apply_config = _prompt_yes_no(
            question,
            assume_yes=assume_yes or capture is True,
            non_interactive=non_interactive,
            manual_hint=config_hint,
        )
    if dry_run:
        # Preview without prompting: a wired machine shows what the real run would do.
        wired = capture is not True and capture_hooks_wired(store)
        if capture is True:
            capture_decision = "wire"
        elif wired:
            capture_decision = "remove" if capture is False else "keep"
        else:
            capture_decision = "skip"
    else:
        capture_decision = _capture_decision(
            capture, apply_config, harnesses, store, assume_yes, non_interactive
        )

    association_pending = False
    if apply_config and harnesses.get("claude_code"):
        raction, rmsg = migrate_project_association(
            store,
            claude_projects,
            _load_registry(os.path.join(store, "registry.json")),
            dry_run,
            assume_yes=assume_yes,
            non_interactive=non_interactive,
        )
        if raction == "changed":
            changes += 1
            print(f"{glyph('chg')} project name {rmsg}")
        elif raction == "skip":
            print(f"{glyph('warn')} project name {rmsg}")
            # A declined move must not repoint the link at an empty remote-named
            # project, which would hide the pages still under the old name.
            root = _current_project_root()
            association_pending = bool(root) and (
                _association_rename_candidate(
                    store,
                    claude_projects,
                    root,
                    _load_registry(os.path.join(store, "registry.json")),
                )
                is not None
            )

    resolved = resolve_project(store)
    if association_pending:
        print(f"{glyph('warn')} project memory unchanged until the move is approved")
    elif has_layout_marker(store) and resolved.get("root"):
        import memory_relabel

        old_name = memory_relabel.relabel_hint(
            store,
            claude_projects,
            resolved["root"],
            _load_registry(os.path.join(store, "registry.json")),
            resolved["project"],
        )
        if old_name:
            print(f"{glyph('warn')} {memory_relabel.format_hint(old_name, resolved['project'])}")
    elif (resolved["project"] and resolved["state"] != "ready"
          and not has_layout_marker(store)):
        # Flat pool: the link step below compiles views/<repo> with a
        # placeholder STATE.md when state/<repo>.md does not exist yet (#321).
        if not dry_run:
            _seed_store_project(resolved["memory_dir"], resolved["project"])
        print(f"{glyph('chg')} project memory {'would seed' if dry_run else 'seeded'} {resolved['project']}")

    # --- 1b. memory link (current repo) ------------------------------------
    # Runs BEFORE the registry step, on the registry as it exists on disk,
    # so name resolution doesn't depend on the link we're about to create --
    # and so that once created, THIS run's registry build (below) already
    # sees it and reports the project as linked, with no second `init` needed.
    if association_pending:
        print(f"{glyph('ok')} memory link skipped (store project move pending)")
    elif apply_config:
        existing_reg = _load_registry(os.path.join(store, "registry.json"))
        maction, mmsg = link_project_memory(
            store,
            claude_projects,
            harnesses,
            existing_reg,
            dry_run,
            assume_yes=assume_yes,
            non_interactive=non_interactive,
        )
        if maction == "changed":
            changes += 1
            print(f"{glyph('chg')} memory link {mmsg}")
        elif maction == "ok":
            print(f"{glyph('ok')} memory link up to date ({mmsg})")
        else:
            print(f"{glyph('ok')} memory link skipped ({mmsg})")
    else:
        print(f"{glyph('ok')} memory link skipped (config changes declined)")

    # --- 2. registry -------------------------------------------------------
    reg, drift = build_registry(store, claude_projects)
    # Non-native harnesses own mappings without a Claude memory link.
    if harnesses.get("codex") or harnesses.get("antigravity") or harnesses.get("copilot") or cursor_installed():
        existing = _load_registry(os.path.join(store, "registry.json"))
        # Keep only local on-disk roots in reg["map"]; foreign roots stay in registry.json.
        kept_map = {
            r: p for r, p in existing.get("map", {}).items()
            if not _is_foreign_root(r) and os.path.isdir(r)
        }
        reg["map"] = {**kept_map, **reg["map"]}
        kept_overrides = {
            r: p for r, p in existing.get("overrides", {}).items()
            if _is_foreign_root(r) or os.path.isdir(r)
        }
        reg["overrides"] = {**kept_overrides, **reg["overrides"]}
    if resolved.get("root"):
        reg["map"][resolved["root"]] = resolved["project"]
    reg_path, reg_changed, merged = write_registry(store, reg, dry_run)
    changes += 1 if reg_changed else 0
    # Report the MERGED registry (what's actually on disk), not just this
    # machine's locally-derived slice -- otherwise a machine with no local
    # symlinks would misleadingly report "0 projects" for a full store.
    detail = f"{len(merged['map'])} projects" + (
        f", {len(merged['overrides'])} renamed" if merged["overrides"] else ""
    )
    if reg_changed:
        print(
            f"{glyph('chg')} registry    "
            f"{'would update' if dry_run else 'updated'} ({detail})"
        )
    else:
        print(f"{glyph('ok')} registry    up to date ({detail})")
    if verbose and merged["overrides"]:
        for root, proj in merged["overrides"].items():
            print(f"    {_short(root)} → {proj}")
    for d in drift:
        print(f"    {glyph('warn')} {d}")

    # --- 2b. store .gitignore (#27) -----------------------------------------
    # Rung-1: writes INSIDE the store (the user's own data repo), same tier
    # as the registry write above -- runs unconditionally, never gated behind
    # the config-mutation prompt (it never touches ~/.claude).
    gi_path = os.path.join(store, ".gitignore")
    gi_action = ensure_store_gitignore(gi_path, dry_run)
    if gi_action != "unchanged":
        changes += 1
        verb = {
            "created": "would create" if dry_run else "created",
            "appended": "would append to" if dry_run else "appended to",
            "updated": "would update" if dry_run else "updated",
        }[gi_action]
        print(f"{glyph('chg')} .gitignore  {verb} ({_short(gi_path)})")
    else:
        print(f"{glyph('ok')} .gitignore  up to date ({_short(gi_path)})")

    # --- 3. pointers -------------------------------------------------------
    # Also rung-2: upsert_pointer injects okfmem's managed block into the
    # user's hand-edited harness globals (~/.claude/CLAUDE.md,
    # ~/.gemini/config/AGENTS.md). That's user-config mutation, so it lives
    # under the same consent gate as the hooks/links above -- declining must
    # leave those files untouched.
    if not apply_config:
        print(f"{glyph('ok')} pointers    skipped (config changes declined)")
    else:
        pacts = [(n, upsert_pointer(p, dry_run, store), p) for n, p in harnesses.items() if p]
        pchg = [a for a in pacts if a[1] != "unchanged"]
        changes += len(pchg)
        if pchg:
            print(
                f"{glyph('chg')} pointers    "
                f"{len(pchg)} to write ({len(pacts)} harness globals)"
            )
        else:
            print(
                f"{glyph('ok')} pointers    up to date ({len(pacts)} harness globals)"
            )
        if verbose or pchg:
            for name, action, path in pacts:
                k = "ok" if action == "unchanged" else "chg"
                print(f"    {glyph(k)} {name:12} {action:10} {_short(path)}")

    # --- 4. stale references ----------------------------------------------
    findings = scan_stale(
        reg, harnesses["claude_code"] or "", harness_globals=[harnesses["antigravity"]]
    )
    total = sum(len(h) for _, h in findings)
    cats = {"path": 0, "notice": 0, "review": 0}
    for _, hits in findings:
        for _, _, cat in hits:
            cats[cat] += 1
    actionable = cats["path"] + cats["review"]  # notices are expected, not work
    if total == 0:
        print(f"{glyph('ok')} stale refs  none")
    else:
        parts = []
        if cats["path"]:
            parts.append(f"{cats['path']} to rewrite")
        if cats["review"]:
            parts.append(f"{cats['review']} need review")
        if cats["notice"]:
            parts.append(
                f"{cats['notice']} notice{'s' if cats['notice'] != 1 else ''} (kept)"
            )
        kind = "ok" if not actionable else ("warn" if cats["review"] else "chg")
        print(
            f"{glyph(kind)} stale refs  {total} across "
            f"{len(findings)} file(s): {', '.join(parts)}"
        )
        # detail: everything under --verbose, else only actionable hits
        for fpath, hits in findings:
            show = hits if verbose else [h for h in hits if h[2] != "notice"]
            if not show:
                continue
            print(f"    {_short(fpath)}")
            for lineno, text, cat in show[:6]:
                gk = {"path": "chg", "review": "warn", "notice": "ok"}[cat]
                print(f"      {glyph(gk)} L{lineno} {cat}: {text.strip()[:78]}")
            if len(show) > 6:
                print(f"      … +{len(show) - 6} more")
        if apply_cleanup:
            fc, lc = apply_path_rewrites(findings, dry_run)
            changes += lc
            verb = "would rewrite" if dry_run else "rewrote"
            print(
                f"    → {verb} {lc} path line(s) in {fc} file(s); "
                f"notice/review lines untouched"
            )
            if cats["review"]:
                print(
                    f"    {glyph('warn')} {cats['review']} review line(s) "
                    f"need a human — not edited"
                )
        elif cats["path"]:
            print(
                _c(
                    f"    → run with --apply-cleanup to rewrite "
                    f"{cats['path']} path line(s)",
                    "dim",
                )
            )

    # --- 5. skills ---------------------------------------------------------
    if not apply_config:
        print(f"{glyph('ok')} skills      skipped (config changes declined)")
        sk = []
    else:
        sk = link_skills(dry_run)
    if apply_config and not sk:
        print(f"{glyph('warn')} skills      none to link (no harness skill dirs)")
    elif apply_config:
        chg = [a for a in sk if a[2] != "ok"]
        changes += len(chg)
        n_ok = len(sk) - len(chg)
        # The label column already says "skills", so the value doesn't repeat it.
        # A bare count ("9") is opaque and the skills-x-harnesses math means
        # nothing to the user -- lead with the outcome and NAME the harnesses.
        hnames = ", ".join(sorted({a[0] for a in sk}))
        if chg:
            print(
                f"{glyph('chg')} skills      "
                f"{len(chg)} to link into {hnames} ({n_ok} already linked)"
            )
        else:
            print(f"{glyph('ok')} skills      all linked into {hnames}")
        if verbose or chg:
            for harness, name, action in chg:
                print(f"    {glyph('chg')} {harness:12} {action:16} {name}")

    # --- 6. Stop hook (Claude Code, auto-wired) ---------------------------
    if not apply_config:
        print(f"{glyph('ok')} stop hook   skipped (config changes declined)")
    elif wire_hook:
        haction, hpath = wire_stop_hook(dry_run)
        if haction == "added":
            changes += 1
            verb = "would wire" if dry_run else "wired"
            print(
                f"{glyph('chg')} stop hook   {verb} consolidation hook "
                f"({_short(hpath)})"
            )
        elif haction == "present":
            print(f"{glyph('ok')} stop hook   already wired ({_short(hpath)})")
        elif haction == "no-claude":
            print(f"{glyph('ok')} stop hook   no Claude Code dir — skipped")
        else:
            print(f"{glyph('warn')} stop hook   {haction}")
    else:
        print(f"{glyph('ok')} stop hook   skipped (--no-hook)")

    # --- 7. SessionStart pull hook (cross-machine sync, auto-wired) --------
    if not apply_config:
        print(f"{glyph('ok')} pull hook   skipped (config changes declined)")
    elif wire_hook:
        paction, ppath = wire_pull_hook(dry_run)
        if paction in ("added", "healed"):
            changes += 1
            verb = (
                ("would wire" if dry_run else "wired")
                if paction == "added"
                else ("would heal" if dry_run else "healed")
            )
            print(
                f"{glyph('chg')} pull hook   {verb} store-pull hook ({_short(ppath)})"
            )
        elif paction == "present":
            print(f"{glyph('ok')} pull hook   already wired ({_short(ppath)})")
        elif paction == "no-claude":
            print(f"{glyph('ok')} pull hook   no Claude Code dir — skipped")
        else:
            print(f"{glyph('warn')} pull hook   {paction}")
    else:
        print(f"{glyph('ok')} pull hook   skipped (--no-hook)")

    if capture_decision == "remove":
        from memory_uninstall import unwire_capture_hooks
        results = unwire_capture_hooks(dry_run)
        for event, (action, path) in results.items():
            removed = action == "removed"
            if removed:
                changes += 1
            label = "would remove" if removed and dry_run else action
            detail = _short(path) if path else "unavailable"
            print(f"{glyph('chg' if removed else 'ok')} "
                  f"capture {event:11} {label} ({detail})")
    elif not apply_config:
        print(f"{glyph('ok')} capture hooks skipped (config changes declined)")
    elif capture_decision == "keep":
        print(f"{glyph('ok')} capture hooks kept (existing choice)")
    elif capture_decision != "wire":
        print(f"{glyph('ok')} capture hooks skipped (capture not enabled)")
    elif not wire_hook:
        print(f"{glyph('ok')} capture hooks skipped (--no-hook)")
    elif not harnesses.get("claude_code"):
        print(f"{glyph('ok')} capture hooks no Claude Code detected — skipped")
    else:
        results = wire_capture_hooks(store, dry_run)
        for event, (action, path) in results.items():
            if action in ("added", "healed"):
                changes += 1
            print(f"{glyph('chg' if action in ('added', 'healed') else 'ok')} "
                  f"capture {event:11} {action} ({_short(path) if path else 'unavailable'})")

    if apply_config and wire_hook and harnesses.get("codex"):
        from memory_codex import wire_hooks
        action = wire_hooks(store, dry_run)
        print(f"{glyph('ok')} Codex hooks {action}; review/trust with /hooks; policy may disable execution")

    if apply_config and wire_hook and cursor_installed():
        import memory_cursor
        action = memory_cursor.wire_hooks(store, dry_run)
        print(f"{glyph('ok')} Cursor hooks {action}")

    if apply_config and wire_hook and harnesses.get("copilot"):
        import memory_copilot
        action = memory_copilot.wire_hooks(store, dry_run)
        print(f"{glyph('ok')} Copilot hooks {action}")

    # --- 8. leftover claude-memory clone (migration cleanup, warn only) ----
    legacy = detect_legacy_clone()
    if legacy:
        print(
            f"{glyph('warn')} legacy clone  found {_short(legacy)} — a "
            f"leftover pre-rename clone; not the live store, not deleted "
            f"automatically. Remove it by hand once you've confirmed "
            f"nothing still points at it."
        )

    # --- statusline badge hint (guidance only; never auto-edits a statusline) -
    # okfmem can't safely inject a segment into an arbitrary statusline script,
    # so it ships the hardened reader and points the way -- a rung-1 print, no
    # mutation. The Stop hook already writes the flag the badge renders.
    print(f"{glyph('ok')} statusline  optional save-state badge available — "
          f"run `okfmem init --wire-statusline` to add it (the installer "
          f"offers this; opt out with OKFMEM_NO_STATUS=1)")

    # --- verdict -----------------------------------------------------------
    print()
    tail = _c(f"({_short(store)} · {mode})", "dim")
    if changes == 0:
        print(f"{glyph('ok')} {_c('fully wired', 'bold')} — nothing to do  {tail}")
    else:
        verb = "would change" if dry_run else "changed"
        print(f"{glyph('chg')} {_c(f'{changes} item(s) {verb}', 'bold')}  {tail}")
        if dry_run:
            print(_c("    re-run without --dry-run to apply", "dim"))


# ---------------------------------------------------------------------------
# Update nudge — passive "engine update available" hint on interactive status
# ---------------------------------------------------------------------------
def _update_cache_path():
    """A cache file OUTSIDE both git repos. Writing into the engine or store
    clone would dirty its tree and break `okfmem update --ff-only`."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    else:
        base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "okfmem", "update-check")


def _git_engine(*args, timeout=None):
    engine = os.path.dirname(os.path.realpath(__file__))
    return subprocess.run(
        ["git", "-C", engine, *args], capture_output=True, text=True, timeout=timeout
    )


def update_nudge():
    """Return a one-line 'update available' hint, or None.

    Interactive (TTY) only, so pipes and the consolidation Stop hook never touch
    the network. Fetches at most once per day (a date stamp cached outside both
    git repos), and the stamp is written BEFORE the fetch so an offline machine
    tries once and then reads local refs for the rest of the day rather than
    hanging on every status. Silent on any failure — not a clone, no upstream,
    offline, git missing.
    """
    if not sys.stdout.isatty():
        return None
    try:
        r = _git_engine("rev-parse", "--is-inside-work-tree")
        if r.returncode != 0 or r.stdout.strip() != "true":
            return None
        up = _git_engine("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
        if up.returncode != 0:
            return None
        upstream = up.stdout.strip()

        today = time.strftime("%Y-%m-%d", time.localtime())
        cache = _update_cache_path()
        last = ""
        if os.path.exists(cache):
            with open(cache, "r", encoding="utf-8") as f:
                last = f.read().strip()
        if last != today:
            os.makedirs(os.path.dirname(cache), exist_ok=True)
            with open(cache, "w", encoding="utf-8") as f:
                f.write(today)  # stamp first: one attempt/day even when offline
            try:
                _git_engine("fetch", "--quiet", "--tags", "origin", timeout=5)
            except Exception:
                pass  # offline / slow remote — fall back to local refs

        import memory_update as mu

        tag = mu._latest_release()
        if not tag:
            return None
        behind = _git_engine("rev-list", "--count", f"HEAD..{tag}").stdout.strip()
        if behind and behind != "0":
            return (
                f"{behind} engine update(s) available ({tag}) — "
                f"run `okfmem update`"
            )
    except Exception:
        return None
    return None


# ---------------------------------------------------------------------------
# Per-project inventory (content half of `okfmem status`)
# ---------------------------------------------------------------------------
# Historical line-count trigger (issue #40). Superseded by the byte-based
# trigger below (issue #53): a store can sit well under this line count while
# well over the byte ceiling once pointers run long, so `cmd_status` no longer
# compares against it. Left defined -- not reused for a second threshold --
# in case another caller still wants a line-count read.
MEMORY_AUTOLOAD_LINES = 200


def project_inventory(store):
    """Per-project content inventory of the store.

    Returns a list of
    ``(name, pages, archived, memory_bytes, has_state, has_archive_dir)``
    tuples, one per directory under ``<store>/projects/`` (legacy) or per
    distinct project on a flat-layout store (pages/ + layout: labels), sorted by name.

    Counting rules (must match the skill's intent):
      * Pages come from ``memory_reindex.page_files``: every index file
        (``MEMORY.md`` and each ``MEMORY-<lane>.md``), ``STATE.md``,
        ``CONTEXT.md`` and the retired ``ck_*.md`` snapshots are excluded.
        Lane indexes are index files, not pages -- counting them inflates the
        page total on exactly the stores #53's lane routing produces.
      * ``archived`` counts ``archive/**/*.md`` (year subdirectories included,
        #101); a MISSING ``archive/`` reports 0
        but stays distinguishable via ``has_archive_dir`` (the shell version
        conflated the two and errored on the unquoted glob).
      * ``memory_bytes`` is the ``MEMORY.md`` size on disk (0 when absent) --
        the auto-load cost, and the byte-based restructure trigger (#53)
        reads it against ``memory_reindex.MEMORY_BUDGET_BYTES``. A line count
        undercounts a store where pointers run long, since bytes and lines
        diverge whenever pointer length isn't uniform (#53).

    Pure stdlib, read-only. A missing ``projects/`` dir returns ``[]``.
    """
    if has_layout_marker(store):
        from memory_frontmatter import find_frontmatter, parse_labels

        canonical_map = {}
        for sub, suffix in (("state", ".md"),):
            try:
                entries = os.listdir(os.path.join(store, sub))
            except OSError:
                continue
            for entry in entries:
                if entry.endswith(suffix):
                    name = entry[: -len(suffix)]
                    canonical_map.setdefault(name.casefold(), name)

        views_dir = os.path.join(store, "views")
        if os.path.isdir(views_dir):
            try:
                for d in os.listdir(views_dir):
                    if not d.startswith(".") and os.path.isdir(os.path.join(views_dir, d)):
                        canonical_map.setdefault(d.casefold(), d)
            except OSError:
                pass

        reg_path = os.path.join(store, "registry.json")
        if os.path.isfile(reg_path):
            try:
                with open(reg_path, "r", encoding="utf-8") as f:
                    reg_data = json.load(f)
                if isinstance(reg_data, dict):
                    for r in reg_data.get("map", {}).values():
                        if isinstance(r, str):
                            canonical_map.setdefault(r.casefold(), r)
                    for k, v in reg_data.get("overrides", {}).items():
                        if isinstance(v, str):
                            canonical_map.setdefault(v.casefold(), v)
                        elif isinstance(v, dict) and isinstance(v.get("repo"), str):
                            canonical_map.setdefault(v["repo"].casefold(), v["repo"])
            except (OSError, ValueError):
                pass

        pages_dir = os.path.join(store, "pages")
        page_counts = {}
        if os.path.isdir(pages_dir):
            for fname in page_files(pages_dir):
                fpath = os.path.join(pages_dir, fname)
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        text = f.read()
                except (OSError, UnicodeDecodeError):
                    continue
                fm = find_frontmatter(text)
                labels = parse_labels(text, fm, warn=None) if fm else []
                matched = set()
                for l in labels:
                    if l.startswith("repo:"):
                        r = l[5:]
                        matched.add(canonical_map.setdefault(r.casefold(), r))
                for proj in matched:
                    page_counts[proj] = page_counts.get(proj, 0) + 1

        archive_dir = os.path.join(store, "pages", "archive")
        has_archive_dir = os.path.isdir(archive_dir)
        archived_counts = {}
        if has_archive_dir:
            archived_files = glob.glob(
                os.path.join(glob.escape(archive_dir), "**", "*.md"), recursive=True
            )
            for fpath in archived_files:
                if not os.path.isfile(fpath):
                    continue
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        text = f.read()
                except (OSError, UnicodeDecodeError):
                    continue
                fm = find_frontmatter(text)
                labels = parse_labels(text, fm, warn=None) if fm else []
                matched = set()
                for l in labels:
                    if l.startswith("repo:"):
                        r = l[5:]
                        matched.add(canonical_map.setdefault(r.casefold(), r))
                for proj in matched:
                    archived_counts[proj] = archived_counts.get(proj, 0) + 1

        out = []
        for name in sorted(canonical_map.values()):
            pages = page_counts.get(name, 0)
            archived = archived_counts.get(name, 0)
            mem = os.path.join(store, "views", name, "MEMORY.md")
            mem_bytes = os.path.getsize(mem) if os.path.exists(mem) else 0
            has_state = os.path.exists(
                os.path.join(store, "state", f"{name}.md")
            ) or os.path.exists(os.path.join(store, "views", name, "STATE.md"))
            out.append((name, pages, archived, mem_bytes, has_state, has_archive_dir))
        return out

    root = os.path.join(store, "projects")
    out = []
    if not os.path.isdir(root):
        return out
    for name in sorted(os.listdir(root)):
        d = os.path.join(root, name)
        if not os.path.isdir(d):
            continue
        # Page enumeration is the engine's, not a second local rule: with #53's
        # lane routing a store holds MEMORY-<lane>.md index files, and a
        # root-only "not MEMORY.md/STATE.md" filter counts every one of them as
        # a durable page. page_files() applies the whole rule (indexes, state,
        # ck_ snapshots) that every sibling pass already uses.
        pages = page_files(d)
        adir = os.path.join(d, "archive")
        archived = glob.glob(os.path.join(glob.escape(adir), "**", "*.md"),
                             recursive=True)
        mem = os.path.join(d, "MEMORY.md")
        mem_bytes = os.path.getsize(mem) if os.path.exists(mem) else 0
        out.append(
            (
                name,
                len(pages),
                len(archived),
                mem_bytes,
                os.path.exists(os.path.join(d, "STATE.md")),
                os.path.isdir(adir),
            )
        )
    return out


def project_for_cwd(reg):
    """Project name for the git root containing the cwd, or ``None``.

    Reuses the ``{git-root: project}`` map ``cmd_status`` already builds via
    ``build_registry`` -- resolving cwd -> project is one normalized lookup.
    A worktree resolves to its main checkout (#62).
    Not in a git repo, or an unregistered root -> ``None`` (print nothing extra
    rather than guessing). Read-only: ``git rev-parse`` is a local query, no
    network, no writes."""
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    root = _shared_repo_root(os.path.normpath(r.stdout.strip()))
    return reg.get("map", {}).get(root)


def attached_store_last_fetch(path):
    """UTC datetime of the last `git fetch` in `path` (FETCH_HEAD's mtime), or
    None when it was never fetched or is not a git repo."""
    if not os.path.exists(os.path.join(path, ".git")):
        return None
    try:
        r = subprocess.run(["git", "-C", path, "rev-parse", "--git-path", "FETCH_HEAD"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0 or not r.stdout.strip():
        return None
    fetch_head = os.path.join(path, r.stdout.strip())
    try:
        return datetime.fromtimestamp(os.path.getmtime(fetch_head), timezone.utc)
    except OSError:
        return None


def attached_store_fetch_note(a):
    """One status phrase for an attached store: its last fetch, or how to fix it."""
    if not os.path.isdir(a["path"]):
        url = store_remote_url(a["remote"])
        hint = f" — git clone {url} {_short(a['path'])}" if url else ""
        return f"{glyph('warn')} not cloned{hint}"
    if not os.path.isdir(os.path.join(a["path"], "pages")):
        return f"{glyph('warn')} no pages/ — not an okfmem store"
    if not os.path.exists(os.path.join(a["path"], ".git")):
        return f"{glyph('warn')} not a git repo — okfmem pull cannot update it"
    when = attached_store_last_fetch(a["path"])
    if when is None:
        return "last fetch: never (okfmem pull)"
    return f"last fetch: {when.strftime('%Y-%m-%d %H:%M UTC')}"


def cmd_status(store, show_all=False, project_filter=None):
    import memory_copilot
    import memory_cursor
    from memory_codex import status
    print("Codex: " + status(store))
    print("Copilot: " + memory_copilot.status(store))
    print("Cursor: " + memory_cursor.status(store))
    home = os.path.expanduser("~")
    harnesses = detect_harnesses()
    reg_path = os.path.join(store, "registry.json")

    print("== okfmem status ==")
    for name, path in harnesses.items():
        wired = "—"
        if path and os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                wired = (
                    "pointer PRESENT" if MARKER_OPEN in f.read() else "pointer MISSING"
                )
        print(f"  {name:12} {path or 'not found'}   {wired}")

    if os.path.exists(reg_path) or os.path.exists(_local_registry_path(store)):
        reg = _load_registry(reg_path)
        print(
            f"\n  registry: {len(reg.get('map', {}))} roots, "
            f"{len(reg.get('overrides', {}))} overrides  ({reg_path})"
        )
    else:
        print(f"\n  registry: MISSING ({reg_path})")

    reg = build_registry(store, os.path.join(home, ".claude", "projects"))[0]
    findings = scan_stale(
        reg, harnesses["claude_code"] or "", harness_globals=[harnesses["antigravity"]]
    )
    total = sum(len(h) for _, h in findings)
    cats = {"path": 0, "notice": 0, "review": 0}
    for _, hits in findings:
        for _, _, cat in hits:
            cats[cat] += 1
    print(
        f"  stale refs: {total} line(s) across {len(findings)} file(s) "
        f"({cats['path']} path-swap, {cats['notice']} notice, "
        f"{cats['review']} review)"
    )

    # --- Per-project inventory (content half; read-only). Placed AFTER the
    # wiring lines above and BEFORE `skills:` -- content first, then wiring.
    inv = project_inventory(store)
    cwd_project = project_for_cwd(reg)
    print(f"\n  projects ({len(inv)}):")
    if project_filter is not None:
        shown = [row for row in inv if row[0] == project_filter]
        if not shown:
            print(f"    (no project named {project_filter})")
    elif show_all:
        shown = inv
    else:
        # Default view: the cwd's project plus any project over the auto-load
        # byte ceiling (the only rows that need acting on); collapse the rest.
        # Bytes, not lines (#53) -- a store can sit well under the old
        # 200-line mark while over budget once pointers run long, since a
        # long pointer costs many bytes but still just one line.
        shown = [
            row
            for row in inv
            if row[0] == cwd_project or row[3] > MEMORY_BUDGET_BYTES
        ]
    for name, pages, archived, mem_bytes, has_state, _has_arch in shown:
        marker = "*" if name == cwd_project else " "
        state = "yes" if has_state else "no"
        flag = ""
        if mem_bytes > MEMORY_BUDGET_BYTES:
            flag = (
                f"   {glyph('warn')} over {MEMORY_BUDGET_BYTES}-byte "
                "auto-load ceiling -- tighten descriptions / relabel (/okfmem-curate)"
            )
        print(
            f"  {marker} {name:20} pages:{pages:<4} "
            f"MEMORY.md:{mem_bytes:<6}B archived:{archived:<4} "
            f"STATE:{state}{flag}"
        )
    if project_filter is None and not show_all:
        hidden = len(inv) - len(shown)
        if hidden > 0:
            print(f"    + {hidden} more (okfmem status --all)")

    from memory_frontmatter import format_summary, page_paths, summarize_pages

    print("  " + format_summary(summarize_pages(page_paths(store))))

    # Decay epoch -- the cold-start guard consolidation writes on first apply.
    decay_path = os.path.join(store, "decay_state.json")
    epoch = None
    if os.path.exists(decay_path):
        try:
            with open(decay_path, "r", encoding="utf-8") as f:
                epoch = json.load(f).get("epoch")
        except (OSError, ValueError):
            epoch = None
    if epoch:
        print(f"  decay: epoch {epoch}")
    else:
        print("  decay: not yet run on this machine")

    sk = link_skills(dry_run=True)
    if sk:
        pending = [a for a in sk if a[2] != "ok"]
        by_h = {}
        for harness, _, _ in sk:
            by_h[harness] = by_h.get(harness, 0) + 1
        wired = ", ".join(f"{h}:{c}" for h, c in sorted(by_h.items()))
        note = f"  skills: {wired}"
        if pending:
            note += f"  ({len(pending)} not linked — run `okfmem init`)"
        print(note)

    # Stop hook (Claude Code)
    settings = os.path.join(home, ".claude", "settings.json")
    hook = "not wired — run `okfmem init`"
    if os.path.exists(settings):
        try:
            with open(settings, "r", encoding="utf-8") as f:
                sdata = json.load(f)
            stop = (sdata.get("hooks", {}) or {}).get("Stop", []) or []
            if any(
                isinstance(h, dict) and "memory_consolidate.py" in h.get("command", "")
                for g in stop
                if isinstance(g, dict)
                for h in g.get("hooks", [])
            ):
                hook = "wired"
        except (OSError, ValueError):
            hook = "settings.json unreadable"
    print(f"  stop hook: {hook}")

    # SessionStart store-pull hook (Claude Code)
    pull_hook = "not wired — run `okfmem init`"
    if os.path.exists(settings):
        try:
            with open(settings, "r", encoding="utf-8") as f:
                sdata = json.load(f)
            starts = (sdata.get("hooks", {}) or {}).get("SessionStart", []) or []
            cmds = [
                h.get("command", "")
                for g in starts
                if isinstance(g, dict)
                for h in g.get("hooks", [])
                if isinstance(h, dict)
            ]
            if any(_is_managed_pull_command(c) for c in cmds):
                pull_hook = "wired"
            elif any(_is_legacy_pull_command(c) for c in cmds):
                pull_hook = "STALE (legacy raw git pull — run `okfmem init` to heal)"
        except (OSError, ValueError):
            pull_hook = "settings.json unreadable"
    print(f"  pull hook: {pull_hook}")

    try:
        from memory_capture import hook_status_lines, status_lines

        for line in hook_status_lines(store):
            print(f"  {line}")
        for line in status_lines(store):
            print(f"  {line}")
    except Exception as e:  # status is read-only: a capture read error never hides the rest
        print(f"  capture   unreadable ({type(e).__name__})")

    # Store sync state — the "is my memory actually backed up?" half of
    # status. Wiring can be perfectly green while the store itself sits
    # dirty, unpushed, or delinked from its remote (exactly what an
    # uninstall/reinstall cycle leaves behind); without this line, status
    # says "all ok" while memory exists on one disk only.
    def _sgit(*args):
        return subprocess.run(
            ["git", "-C", store, *args], capture_output=True, text=True, timeout=30
        )

    if _sgit("rev-parse", "--git-dir").returncode != 0:
        print("  ! store sync: NOT A GIT REPO — re-run install to initialize")
    else:
        problems = []
        st = _sgit("status", "--porcelain")
        if st.returncode == 0:
            n_dirty = len([ln for ln in st.stdout.splitlines() if ln.strip()])
            if n_dirty:
                problems.append(f"{n_dirty} uncommitted change(s)")

        upstream_name = None
        remote = _sgit("remote", "get-url", "origin")
        if remote.returncode != 0:
            problems.append(
                "NO REMOTE — memory is not backed up (re-run install to relink)"
            )
        else:
            up = _sgit("rev-parse", "--abbrev-ref", "@{u}")
            if up.returncode != 0:
                problems.append(
                    "no upstream tracking branch "
                    "(git branch --set-upstream-to=origin/main)"
                )
            else:
                upstream_name = up.stdout.strip()
                # `--left-right --count @{u}...HEAD` prints "<behind>\t<ahead>":
                # left = commits only on upstream, right = commits only on HEAD.
                counts = _sgit("rev-list", "--left-right", "--count", "@{u}...HEAD")
                if counts.returncode == 0:
                    parts = counts.stdout.split()
                    behind, ahead = (parts + ["0", "0"])[:2]
                    if ahead != "0":
                        problems.append(f"{ahead} unpushed commit(s)")
                    if behind != "0":
                        problems.append(f"{behind} commit(s) behind {upstream_name}")

        if problems:
            print(f"  ! store sync: {'; '.join(problems)} — run `okfmem sync`")
        else:
            suffix = f" with {upstream_name}" if upstream_name else ""
            print(f"  store sync: clean, in sync{suffix}")

    attached = attached_stores(store)
    if attached:
        print(f"  attached stores ({len(attached)}):")
        for a in attached:
            print(f"    {a['name']:12} {_short(a['path'])}   {attached_store_fetch_note(a)}")

    legacy_clone = detect_legacy_clone()
    if legacy_clone:
        print(
            f"  {glyph('warn')} legacy clone: {_short(legacy_clone)} "
            f"(leftover pre-rename clone — not deleted automatically)"
        )

    try:
        from memory_inbox import count_pending, nudge_line, DEFAULT_THRESHOLD
        pending_cnt = count_pending(store)
        if pending_cnt > DEFAULT_THRESHOLD:
            print(f"\n  {nudge_line(pending_cnt)}")
    except Exception:
        pass

    nudge = update_nudge()
    if nudge:
        print(f"\n  {glyph('chg')} {nudge}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--status", action="store_true", help="print wiring + drift, change nothing"
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="print the plan, write nothing"
    )
    ap.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="expand every step to per-item detail (default: quiet — "
        "idle steps collapse to one line)",
    )
    ap.add_argument(
        "--apply-cleanup",
        action="store_true",
        help="rewrite claude-memory->okfmem-store on path lines "
        "(retirement-notice + review lines left untouched)",
    )
    ap.add_argument(
        "--no-hook",
        action="store_true",
        help="do not auto-wire the Claude Code consolidation Stop "
        "hook or the SessionStart store-pull hook into "
        "~/.claude/settings.json",
    )
    capture_group = ap.add_mutually_exclusive_group()
    capture_group.add_argument("--capture", dest="capture", action="store_true",
                               help="turn on background capture: wire okfmem's Claude "
                               "Code session capture hooks (uses your Claude plan)")
    capture_group.add_argument("--no-capture", dest="capture", action="store_false",
                               help="turn background capture off: remove okfmem's "
                               "capture hooks (asks [y/N]; --yes answers)")
    ap.set_defaults(capture=None)
    ap.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="apply config changes (settings.json hooks + skill/"
        "memory links under ~/.claude) without prompting -- "
        "for installers/CI. A non-interactive run WITHOUT this "
        "skips them and prints the manual command instead. "
        "Does not turn on background capture; use --capture.",
    )
    ap.add_argument(
        "--wire-statusline",
        action="store_true",
        help="opt-in: set Claude Code's statusLine to the okfmem save-state "
        "badge (only when none exists; a custom statusline is left "
        "untouched with a compose snippet). The installer offers this "
        "interactively.",
    )
    ap.add_argument(
        "--wire-save-failures",
        action="store_true",
        help="opt-in: show `okfmem ⚠ N failed saves` in Claude Code's statusLine, "
        "composed with any existing command (asks [y/N]; --yes answers).",
    )
    ap.add_argument(
        "--statusline-state",
        action="store_true",
        help="print a one-word probe of the current statusline "
        "(none|okfmem|custom|no-claude|skip) and exit -- read-only, used by "
        "the installers to ask the right question before wiring.",
    )
    ap.add_argument(
        "--grant-agy",
        action="store_true",
        help="opt-in: pre-grant Antigravity (agy) read/write access to the "
        "store dir by marking it TRUST_FOLDER in ~/.gemini/trustedFolders.json, "
        "so agents stop hitting the per-read 'outside workspace' prompt on "
        "memory pages. The installer offers this interactively; run it by hand "
        "for a non-interactive/CI install.",
    )
    ap.add_argument(
        "--revoke-agy",
        action="store_true",
        help="remove the store's Antigravity TRUST_FOLDER grant from "
        "~/.gemini/trustedFolders.json (undoes --grant-agy). Used by the "
        "uninstallers; safe to run by hand.",
    )
    ap.add_argument(
        "--agy-grant-state",
        action="store_true",
        help="print a one-word probe of the Antigravity grant "
        "(not-installed|granted|ungranted) for the store and exit -- read-only, "
        "used by the installers to ask the right question before granting.",
    )
    ap.add_argument(
        "--project-link-state",
        action="store_true",
        help="print a one-word probe of whether the CURRENT repo is wired to "
        "the store (linked|unlinked|not-a-repo|no-claude) plus the resolved "
        "project name, and exit -- read-only, used by the hook and skills to "
        "remind you to run `okfmem init` in a new repo.",
    )
    ap.add_argument(
        "--all",
        action="store_true",
        help="with `status`: list EVERY project in the inventory (default "
        "collapses to the current project + any over the auto-load limit).",
    )
    ap.add_argument(
        "--project",
        metavar="NAME",
        help="with `status`: show the inventory for only this one project.",
    )
    ap.add_argument(
        "--store",
        default=os.environ.get("OKFMEM_STORE", os.path.expanduser("~/okfmem-store")),
    )
    ap.add_argument("--resolve-project", action="store_true", help="read-only JSON project and memory_dir for every harness")
    ap.add_argument("--compile", action="store_true", help="compile dynamic MEMORY.md projection in views/<repo>/ on resolve-project")
    args = ap.parse_args()
    if args.resolve_project or args.compile:
        store = os.path.abspath(os.path.expanduser(args.store))
        try:
            check_store_layout(store)
            print(json.dumps(resolve_project(store, compile=args.compile)))
            return
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            sys.exit(2)

    if args.project_link_state:
        # Pure read; deliberately BEFORE the store-shape check so an
        # unconfigured box still answers instead of exiting 2.
        cmd_project_link_state(
            os.path.abspath(os.path.expanduser(args.store))
        )
        return

    if args.statusline_state:
        # Pure read; independent of a store (needs only ~/.claude).
        cmd_statusline_state()
        return

    if args.wire_statusline:
        # Targeted opt-in step; independent of a store (needs only ~/.claude).
        cmd_wire_statusline(args.dry_run)
        return

    if args.wire_save_failures:
        cmd_wire_save_failures(args.dry_run, args.yes)
        return

    if args.agy_grant_state:
        # Pure read; needs the store PATH but not its shape, so it runs BEFORE
        # the projects/ check -- an unconfigured box still answers.
        cmd_agy_grant_state(args.store)
        return

    if args.grant_agy:
        # Targeted opt-in step; mutates ~/.gemini only, independent of store shape.
        cmd_grant_agy(args.store, dry_run=args.dry_run)
        return

    if args.revoke_agy:
        # Uninstall cleanup; mutates ~/.gemini only, independent of store shape.
        cmd_revoke_agy(args.store, dry_run=args.dry_run)
        return

    store = os.path.abspath(os.path.expanduser(args.store))
    try:
        check_store_layout(store)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(2)
    if not os.path.isdir(os.path.join(store, "projects")) and not os.path.isdir(os.path.join(store, "pages")):
        print(f"error: no projects/ under {store}", file=sys.stderr)
        sys.exit(2)

    if args.status:
        cmd_status(store, show_all=args.all, project_filter=args.project)
    else:
        cmd_run(
            store,
            args.dry_run,
            args.apply_cleanup,
            args.verbose,
            wire_hook=not args.no_hook,
            assume_yes=args.yes,
            capture=args.capture,
        )


if __name__ == "__main__":
    main()
