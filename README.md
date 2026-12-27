# okfmem — self-maintaining OKF markdown memory engine

<p align="center">
  <img src="docs/demo.gif" width="820"
       alt="okfmem demo — the always-loaded MEMORY.md index, both agent harnesses wired, and okfmem consolidate --dry-run archiving stale pages while keeping the hot and pinned ones">
</p>

## Quickstart

Requirements: Python 3 (stdlib only — no dependencies) and `git`. Runs natively on macOS, Linux, and Windows.

```bash
# 1. Clone the engine (this repo)
git clone https://github.com/116-Labs/okfmem.git ~/okfmem
cd ~/okfmem

# 2. Run the automated installer
./install.sh
```

**On Windows**, run the native PowerShell installer instead:

```powershell
git clone https://github.com/116-Labs/okfmem.git $env:USERPROFILE\okfmem
cd $env:USERPROFILE\okfmem
powershell -ExecutionPolicy Bypass -File install.ps1
```

(WSL or Git Bash also work fine with `./install.sh` if you prefer a POSIX shell — `install.sh` detects a native `cmd`/PowerShell context and points you at `install.ps1` instead of limping through with missing primitives.)

The installer will:
1. Symlink the `okfmem` CLI to `~/.local/bin/okfmem`.
2. Create a local git-backed store at `~/okfmem-store` (if it doesn't exist).
3. Wire the memory system into your AI coding agents (Claude Code, Antigravity, etc.).
4. Optionally link a private GitHub remote for the store. If you already have an
   `okfmem-store` repo (a returning user, or a second machine), it offers to link
   and **pull it down**; otherwise it offers to create one. Skip it to stay
   local-only — you can add a remote later with `git -C ~/okfmem-store remote add origin <url>`.

Make sure `~/.local/bin` is in your `$PATH`. (e.g., `export PATH="$HOME/.local/bin:$PATH"`).

### Per-repo setup (`okfmem init`)

`install.sh` is a **once-per-machine** step. The per-project memory link, though, is
resolved from the **current repo** (the cwd's git root), so the installer only wires
the repo you ran it in — the engine clone. In **every other repo** you want memory
for, run `init` once from inside it:

```bash
cd ~/my-project
okfmem init
```

That creates the `<harness-projects>/<encoded-repo-root>/memory -> ~/okfmem-store/projects/<name>`
link, so your agent's `STATE.md` / `MEMORY.md` auto-load resolves to the store instead of an
empty directory. A repo you've never saved memory for has no store project dir yet — `init`
seeds one (with a starter `MEMORY.md` + `STATE.md`) and links it, so a brand-new repo is fully
wired in that single command. It's idempotent — safe to re-run, and worth re-running after an
engine update to repair skill links and pointers.

Forgetting this step fails *silently* (the agent simply never remembers anything), so three
surfaces nag you about it:

*   **The installers** end with an unmissable "ONE MORE STEP — required in every repo" block.
*   **The SessionStart hook** prints a one-line reminder when the session's repo is unlinked —
    even under `--quiet`, since that's the exact case worth interrupting for.
*   **`/okfmem` and `/okfmem-save`** probe the repo first and lead with the fix if it's unwired.

All three share one read-only probe, which you can also run yourself:

```bash
okfmem init --project-link-state   # -> linked <name> | unlinked <name> | not-a-repo | no-claude
```

### After a repo rename or move

`init` names the project after the repo's `origin` remote, so renaming or transferring the
repo gives it a new project name, and the pages labelled `repo:<old>` stop loading. After you
point the remote at the new URL, run `okfmem init` in the repo: when the new project is empty
and the old one still has pages, it prints one line naming both and the command to run:

```bash
okfmem relabel <old> <new> [--dry-run]
```

That adds `repo:<new>` beside `repo:<old>` on every page with the old label, copies
`state/<old>.md` to `state/<new>.md` when the new one is missing, and recompiles the view.
It is additive and safe to re-run; the second run changes nothing. Then run `okfmem init --yes`
again to re-point the harness memory link at the new view.

### Uninstalling

```bash
./uninstall.sh
```

**On Windows:**

```powershell
powershell -ExecutionPolicy Bypass -File uninstall.ps1
```

This removes the `okfmem` CLI wrapper(s) and every okfmem-managed harness wiring
step install/init created — pointer blocks, skill links, per-project memory
links, and the Stop/SessionStart hooks — leaving anything it didn't create
untouched. **All memory data is kept by default.** It also offers two opt-in
steps, both off unless you say yes: delinking the store's GitHub remote
(`git remote remove origin` — the store and its history stay on disk), and
fully deleting the store's data, which requires a `[y/N]` confirmation
*followed by* typing the exact store path (or `DELETE`) — a bare `-Force`/`-y`
can never trigger it. Both destructive prompts are skipped automatically (with
the equivalent manual command printed) on a non-interactive/piped run.

Preview everything first with `--dry-run` (`-DryRun` on Windows): it removes no
wrapper, runs the unwire step in dry-run, and describes the two opt-in prompts
instead of showing them — no state is changed.

```bash
./uninstall.sh --dry-run
```

### Updating

The engine is a git clone, so updating it is one command — same on every OS:

```bash
okfmem update          # fast-forward to the latest release tag, then re-run init
okfmem update --check  # report whether a newer release exists; change nothing
okfmem update --main   # fast-forward to origin/main instead of a release tag
```

`okfmem status` also prints a passive nudge when a newer release tag is
available (checked at most once a day, and never over a pipe or from the Stop
hook). Updates are fast-forward only: if you've made local engine commits that
diverge from the target, the merge refuses rather than clobbering them. Save
them on a branch and move the default branch back to the target (`reset --keep`
refuses to drop uncommitted edits), then update again:

```bash
git -C "<engine>" branch local-engine-work-<short-sha>
git -C "<engine>" reset --keep <tag>
okfmem update
```

## Why okfmem

I didn't set out to build this. I wanted to use an existing memory system, and for
months I did — I ran one such third-party system as the store, keeping my own tooling
deliberately thin: a set of wrapper skills to save memory as I worked and read it back
at the start of a new session. The goal was to lean on a third-party engine and not
maintain my own.

It worked well, but it was slow, and nothing ever decayed — the automatic
forgetting layer was a phase I never got working on top of it, so I hand-cleaned
constantly. It was also complex: a background daemon pushed my memory to git on a
timer, and during a migration a leftover copy on a *second* machine fired at the
wrong moment — a blind `git add -A && commit && push` that propagated an
18,435-line deletion across every project onto the branch all my machines share.
Claude recovered it with `git merge -s ours` (keep the known-good local tree, no
force-push). But the complexity had shown itself: the architecture I'd adopted to
avoid building wasn't buying safety, it *was* the risk.

Even then I tried not to build. I re-surveyed the space — it has genuinely filled in,
and the serious options now do decay and consolidation well — but every one I found is
DB/engine-backed, with markdown as an *export* rather than the source of truth. I wanted
the inverse, so I built the smallest thing that does it.

**The Problem:** Native agent memory (e.g. Claude Code auto-loading a `MEMORY.md` index) has no lifecycle management. Pages only accumulate, so the index grows into an endless scratchpad and the signal gets buried mid-context ("Lost in the Middle"). DB-backed frameworks fix this with tiered memory, but they lean on their own local databases and stay coupled to their ecosystem — your markdown is only ever an export.

**The Solution:** `okfmem` brings a self-maintaining memory architecture to your existing CLI agents without a database. By sitting on top of native features (like Claude Code's file reading), it adds mathematical decay, Open Knowledge Format (OKF) metadata, and automatic archival to keep your agent's context window lean. It also provides an opt-in SQLite full-text search index over your past sessions—but safely isolated as a rebuildable, git-ignored local cache.

Storage uses [Google's Open Knowledge Format (OKF) v0.1][okf] — one markdown page per topic, YAML frontmatter, plain-markdown links. No database, no server.

> A page read 3× survives ~3× longer; the always-loaded index stays under an 8KB byte budget. Decay does the forgetting so the signal never gets buried mid-context.

## Architecture: Engine ⇄ Store Split

Just like `chezmoi` separates the tool from your dotfiles, `okfmem` separates the engine from your private data.

| Repo | Role | Contents |
|---|---|---|
| **`okfmem`** (this repo) | The **Engine** (Public) | The scripts and CLI (`memory_*.py`, `okfmem`) |
| **`<user>/okfmem-store`** | The **Store** (Private) | Your data: `projects/*/`, `archive/`, `MEMORY.md`, `STATE.md` |

By keeping them separate, your data never leaves your machine unless you push it to a private repo.

## How It Compares

The usual objection is "how is this different from just writing markdown files?" — the answer is lifecycle. okfmem keeps plain markdown as the *source of truth* while adding the decay and archival that raw files lack, and it does so with no database and no daemon.

| | Source of truth | Daemon? | Database? | Cross-harness? | Decay / archival? |
|---|---|---|---|---|---|
| **okfmem** | plain OKF markdown in git | no (session-end hook) | no | yes (Claude Code, Codex, Copilot CLI, Cursor CLI, Antigravity) | yes (Ebbinghaus, never deletes) |
| Claude Code native memory | markdown | no | no | no (Claude Code only) | no (grows unbounded) |
| DB-backed memory frameworks | SQLite / vector (markdown = export) | typically | yes | varies | yes |

Every DB-backed alternative treats markdown as an export, not the store. okfmem's premise is the inverse: the markdown *is* the store, readable by any agent with `grep`.

## How the AI Uses It (Daily Flow)

Once installed, the memory system works transparently with your AI agent.

### 1. Auto-Loading Context (Start of Session)
When the AI starts, it automatically reads two files per project:
*   **`STATE.md` (Active State):** A bounded snapshot of current work, priorities, and context. Overwritten every session.
*   **`MEMORY.md` (Durable Knowledge):** An index of one-line pointers to deeper knowledge, kept under an ~8KB auto-load budget — a page's pointer routes to a topic-specific lane index by default, with `MEMORY.md` itself reserved for cross-cutting facts and a routing map to the lanes.

### 2. On-Demand Retrieval (During Session)
If the AI needs more context, it `grep`s the durable `<slug>.md` pages referenced in `MEMORY.md`.

### 3. Capture & Sync (End of Session)
The AI is instructed to capture insights into new `<slug>.md` pages and update `STATE.md` before the session ends. 

#### Background capture budget

Optional settings in `<store>/.okfmem/capture/config.json`. An automatic capture job (one with no user-requested focus) starts with `budget_usd` and never gets more than `max_budget_usd` in total, counting every call, failed call, retry and chunk. `okfmem capture --retry` starts a new allowance. User-requested saves use `focus_budget_usd`. `run_budget_usd` still caps one worker run.

| Key | Default | Meaning |
|---|---|---|
| `budget_usd` | `0.50` | Base allowance of an automatic job |
| `max_budget_usd` | `1.50` | Ceiling of an automatic job; never below `budget_usd` |
| `model_rates` | `{}` | USD per million tokens, per model name |
| `bytes_per_token` | `3.0` | Byte-to-token conversion for the estimate (lower is more cautious) |
| `output_reserve_tokens` | `8000` | Output tokens added to the estimate |

```json
{ "model_rates": { "sonnet": { "input_usd_per_mtok": 3.0, "output_usd_per_mtok": 15.0 } } }
```

The rates above are an example; use your provider's current prices, keyed by the exact `capture_model` name. With a rate, the job's allowance is raised to the estimated cost of the capture call, and candidate pages (then the transcript slice) are cut when it cannot fit under the ceiling. Without one, the log says so and candidate pages are bounded to 30,000 bytes. A call that still runs out of budget is retried once with fewer candidate bytes. When that cannot fit either, the job fails with a `budget limitation` error. `okfmem status` shows one spend line per project (total `cost_usd`, job count and the latest finished job's cost); `okfmem capture --job ID` shows one job's `cost_usd`.

## How the Engine Maintains It

The `okfmem` CLI handles maintenance so your AI doesn't have to. 

### 1. Decay & Graceful Archival (`okfmem consolidate`)
To prevent context bloat, the system automatically tracks page accesses. If a page isn't read, it decays.
*   **Never Delete:** Stale pages are moved to `archive/`. They are never permanently deleted, ensuring zero data loss.
*   **Math:** Retention `R = exp(-t_days / S)` where `S = access_count + 1`. Pages with `R < 0.40` and age `> 14d` are safely archived.

**Wiring the Stop hook (Automated Archival):**
To run consolidation automatically when your agent finishes a session, add this to your agent's configuration (e.g., `~/.claude/settings.json`):
```json
{ "hooks": { "Stop": [ { "hooks": [ {
  "type": "command",
  "command": "python3 ~/okfmem/memory_consolidate.py --stdin-hook"
} ] } ] } }
```
**On Windows**, use `python` (or `py`) and an absolute path — `~` isn't
expanded the way it is in a POSIX shell — e.g.:
```json
{ "hooks": { "Stop": [ { "hooks": [ {
  "type": "command",
  "command": "python C:\\Users\\<you>\\okfmem\\memory_consolidate.py --stdin-hook"
} ] } ] } }
```
`install.ps1` prints this snippet with your actual resolved path at the end of installation.

**Statusline save-state badge (optional):**
The same Stop hook writes a one-token save-state to `${CLAUDE_CONFIG_DIR:-~/.claude}/.okfmem-status` each turn, so your statusline can show an ambient reminder instead of relying on you to remember `/okfmem-save`:

*   `okfmem*` (amber, trailing `*`) — you did work this session (an edit, a commit) that isn't captured yet. Glance at it before you `/clear`. The `*` mirrors git's dirty marker.
*   `okfmem` (green, no `*`) — captured this session.
*   *(nothing)* — no work to capture, or opted out.

**The installer offers to wire it** (`[y/N]`), or run it anytime:
```bash
okfmem init --wire-statusline
```
It sets your Claude Code `statusLine` to the badge **only when you have none** — an existing/custom statusline is never clobbered; instead it prints a guarded compose snippet to paste in (mirrors how a caveman-style badge is delegated). The badge scripts (`okfmem-statusline.sh`, and `okfmem-statusline.ps1` for PowerShell) are keystroke-cheap (one small file read, no `git`/`python`) and refuse a symlinked flag. The hook also drops a git-ignored `.session-trail.md` in the store (cwd + files touched) so a *forgotten* save still leaves a same-machine trail. Opt the whole thing out with `OKFMEM_NO_STATUS=1`.

**Failed-save piece (optional):** `okfmem statusline` prints `okfmem ⚠ N failed saves` while N failed saves wait for a retry, and nothing otherwise, so add it to your own status line command. `okfmem init --wire-save-failures` does it for Claude Code: it asks `[y/N]`, keeps your existing `statusLine` command and runs it first (`okfmem statusline --wrap '<your command>'`), and prints the manual command when non-interactive.

### 2. Initialization & Wiring (`okfmem init`)
Scans your system for supported harnesses (Claude Code, Codex, GitHub Copilot CLI, Cursor CLI, Antigravity) and writes a managed `<!-- MEMORY-POINTER v1 -->` block into their global prompts so the AI knows where to find the memory (Cursor CLI has no global prompt: it gets the skills, and its pointer arrives through the okfmem `sessionStart` hook; see [Cursor CLI integration](#cursor-cli-integration)). (The `install.sh` script runs this automatically — but only for the repo it runs in, so **run `okfmem init` once inside each new repo** you want project memory for; see [Per-repo setup](#per-repo-setup-okfmem-init).)

### 3. Backfill Metadata (`okfmem backfill`)
An idempotent tool that stamps required YAML frontmatter (like `importance`, `pinned`, `created`) onto all durable pages. (The `install.sh` script runs this automatically).

### 4. Status Check (`okfmem status`)
Run this anytime to view the wiring status, detected harnesses, and whether your store has any uncommitted changes. It also prints a per-project inventory — page and archive counts, `MEMORY.md` size in bytes, and `STATE.md` presence — marking the project your current directory maps to (`*`) and flagging any project whose `MEMORY.md` has grown past the 8KB auto-load byte ceiling (a `/okfmem-curate` candidate: tighten descriptions or relabel, then recompile), plus the decay epoch. The default view collapses to the current project and any over-ceiling project; add `--all` to list every project, or `--project <name>` for one.

### 4a. Page Search (`okfmem find`)
Ranks durable pages for a query without going through `MEMORY.md`, so a page the auto-loaded index leaves out is still one command away. Every term must match; a hit in the slug or `name` outranks `description`, then `labels`, then the body. `--repo NAME` keeps pages labelled `repo:NAME`, `--archive` also searches `pages/archive/`, `--json` prints machine-readable results. Pages already link to each other, so `find` uses those links too: among otherwise tied matches, the one other matches link to ranks first, and `--related N` (default 3, `0` is off) lists pages one link away from the top matches under `related:`, even when they share none of your words (`match: link` and `via` in `--json`). `--limit` caps direct matches only. The MCP `find` tool takes the same `related` argument. Read-only and core (no index to build): it scans `pages/` directly and does not count as an access for decay.

```bash
okfmem find keychain --repo gaal
okfmem find linkedin gateway --archive
```

### 4b. Health Check and Safe Repair (`okfmem doctor`)
Checks a machine's memory store, views, links, and engine in one read-only pass, printing one line per check and exiting `0` when nothing fails, `1` when any check fails, or `2` when the command cannot run.

```bash
okfmem doctor                 # read-only check; changes nothing in the store, views or .git
okfmem doctor --fix           # apply safe repairs and re-run all checks
okfmem doctor --json          # JSON list of {id, status, detail, fix} for tools
```

| Check | Fails or warns when | `--fix` |
|---|---|---|
| `store` | the store is not a git repo, or has no pages | none |
| `remote` | no remote (warn), or no upstream tracking branch | sets upstream when the remote has the same branch and shared history |
| `git-state` | stale git locks (>1h) or an abandoned rebase | clears them as `okfmem pull` does |
| `fresh` | the last successful pull is over 24 hours old | pulls |
| `unpushed` | commits have remained unpushed for over 24 hours (warn) | none |
| `objects` | `git fsck --connectivity-only` reports missing or broken objects | none |
| `views` | a view is out of date or its links are broken | rebuilds the views |
| `labels` | a durable page has no usable label (warn) | none |
| `attached` | an attached store is not cloned, or its pull failed | pulls cloned attached stores |
| `link` | the current repo is not linked | none; names `okfmem init` |
| `engine` | the engine clone is behind the latest release tag or has not fetched for over 24 hours (warn) | none; names `okfmem update` or `okfmem update --check` |

`--fix` never deletes a page, pushes, or replaces a store — a store with missing git objects is left untouched so a human can inspect it first.

### 5. Session Search (`okfmem search`)
An opt-in plugin that builds a local SQLite FTS5 index over your agent's past conversation transcripts (e.g., Claude Code or Antigravity logs). This allows your agent to perform deep full-text searches across historical sessions to recover details not currently in `MEMORY.md`. The `.db` is purely a derived local cache—gitignored and rebuildable anytime via `okfmem index`.

### 6. Distillation Feed (`okfmem distill`)
An opt-in plugin — the "consolidation v1.1" reflection pass. It reads the same normalized session-turn corpus as `okfmem search` (already secret-scrubbed and tool-result-free), finds topics that **recur across multiple sessions yet have no durable page**, dedupes them against your existing pages, and prints a *proposed pages* report:

```bash
okfmem distill --project okfmem     # report only — writes nothing to the store
```

Two invariants hold by construction. **Zero API calls, zero mandatory deps:** candidate detection is pure-Python heuristics (session-recurrence + a document-frequency ceiling that prunes boilerplate + dedup-against-pages), so it never calls a model — and it is *not* wired into the headless Stop-hook consolidation job, which keeps running with no cost. **Nothing is ever written:** `distill` is a pure reporter. The report is the *feed* to a gate — a model at session end (`/okfmem-save` Step 2 runs `okfmem distill` and routes each qualifying candidate to Step 3; a missing plugin is skipped) or a human — which is the only thing that authors or updates pages. A dry-run reporter by design, not a writer with a `--dry-run` flag.

### 7. Graduation (`okfmem graduate`)
The forward complement to decay: promoting a durable page that has matured into a house rule — something every session should see, not recall on demand — into the project's `CLAUDE.md`.

```bash
okfmem graduate my-slug --dry-run   # prints the CLAUDE.md diff + archive move, writes nothing
okfmem graduate my-slug             # [y/N] confirm, then apply
```

It distills the source page's body into the target `CLAUDE.md` (default: the project-root file; `--to <dir>/CLAUDE.md` targets a lane-scoped file, seeded on first write), mirrors the same insertion into a sibling `AGENTS.md` **only when it's a real file** — a symlinked `AGENTS.md` (e.g. `AGENTS.md -> CLAUDE.md`) already resolves through, so it's left alone — and then **archives, never deletes**, the source page: moved to `projects/<proj>/archive/`, its `MEMORY.md` line dropped, and its frontmatter stamped with `graduated_to:` (target file + heading anchor + date/PR) so provenance survives and a later curate pass never re-flags or hard-deletes it. Writing outside the store is a rung-2 op, so it sits behind a `[y/N]` confirmation — skippable non-interactively, printing the exact manual command to run later.

### 8. Reindex measurement (`okfmem reindex`)
Once an index grows past one file, a few questions decide every restructuring — and none is answerable by looking at file sizes. The report, verification, and budget checks are read-only. `--rebuild` writes the git-ignored `views/` and `.okfmem/views.json` and exits nonzero if the refresh fails.

```bash
okfmem reindex --report          # where the auto-loaded bytes actually sit
okfmem reindex --verify          # did that move break anything?  exit 1 if so
okfmem reindex --verify --json   # same, machine-readable
okfmem reindex --budget-check    # pointer lines over the per-line char budget
okfmem reindex --rebuild         # rebuild views/* from pages/ (no archive/commit/network)
```

**`--report`** leads with the only two files a harness auto-loads — `MEMORY.md` and `STATE.md` — measured against their byte ceiling, then breaks `MEMORY.md` down **per section**. That last number is the one that matters: a 18 KB index where a single flat block holds 83% of the bytes needs that *lane split out*, while the same 18 KB spread evenly needs its hooks tightened. Total file size can't tell those apart. Pages on disk are reported too and explicitly labelled non-context: several hundred pages and a few MB contribute exactly zero at session start, so page count is never by itself a reason to prune.

**`--verify`** walks **every** `MEMORY*.md` and accepts **both** pointer syntaxes — `[title](slug.md)` and the bare `- slug.md — hook` a lane index uses — reporting each dangling pointer *named with the index file it came from*, any page in no index at all, and any page in `pages/` with no usable labels. It exits non-zero on any of them, so it can gate a reindex.

**`--budget-check`** counts index lines over the per-line pointer budget (150 characters), across every index and in both syntaxes. **Characters, not bytes** — the pointer convention's em-dash is one character and three bytes, and a byte count over-reports every line that carries one. It is advisory and always exits 0; the byte ceiling `--report` measures is the number that gates anything.

The parsing is anchored on the link **target**, at both ends of the line: a pointer whose *title* starts with a filename (`- [CLAUDE.md subdir lanes](real-slug.md)`) resolves to `real-slug.md`, and a filename named in the *hook* stays prose. Retired `ck_*.md` snapshots are skipped as orphan candidates, the same way `consolidate` and `backfill` skip them — they were never indexed by design, and counting them would make `--verify` fail on most real stores for a known-benign reason. This lives in Python rather than shell on purpose — the obvious `grep | sed` version of the same check uses a GNU-only BRE that BSD `sed` ignores, so on macOS it silently reported nothing, and the `awk` version of the budget count was blind to bare pointers *and* counting bytes. A checker that fails open is worse than no checker.

### 9. Inbox (`okfmem inbox`)
Headless agent runs on other machines learn things worth keeping, but they never write to the store: their input is untrusted, and the store is auto-loaded into your sessions. The inbox carries their candidate pages to you for review, inside the store's own git repository but never among the pages a session loads.

```bash
okfmem inbox push ./pages --source gaal --repo owner/repo --ref '#12'   # on the worker
okfmem inbox pull                                                       # list what is pending
okfmem inbox review                                                     # accept, merge or drop each page
okfmem inbox review --web [--dir DIR]                                   # same, in a local browser page (127.0.0.1, one-time token); a decisions.json in DIR pre-fills it, against the pending.jsonl beside it
```

**`push`** puts the directory's valid OKF pages (frontmatter with `name`, `description`, `type`; anything else is skipped with a line) plus a `meta.json` (source, repo, ref, machine, time) into one parentless commit at `refs/okfmem/inbox/<machine>/<id>` on the store remote. The id comes from the pages' content and the repo, so pushing the same pages again adds nothing, while a re-push that adds or changes `--repo` gets a new ref; a pending push of the same pages with no repo is named as superseded and left for `review` to drop. A ref per push means machines never race on a branch. It never touches the store's working tree, branches, `MEMORY.md` or `STATE.md`. **`pull`** fetches those refs and lists the pending pages by project, then slug, with their source, repo, ref and machine. The repo maps to the project of a registered checkout whose `origin` is that repo, else the project named like it.

**`review`** (interactive only) shows each page with its origin and the first lines of its body, control characters replaced so no escape sequence can hide text, and flags it when its slug matches an existing page, or its name or description closely matches an existing or another pending page (deterministic text similarity, no model). You then **accept** it (written as a normal page with a `MEMORY.md` pointer; an unresolved repo asks for the project), **merge** it into a page you name (its body is appended under a dated heading naming its source), **drop** it, or **skip** it for later. A push whose pages are all handled has its ref deleted on the remote, and a partly handled one keeps only the rest, even when you stop the review with Ctrl-C; the review ends with `okfmem sync`. With `--web`, every page starts as **leave pending**, records come in pages of 25 with previous and next buttons and a decided / pending / total count, and Done applies only the decided pages through `okfmem inbox apply` (each undecided one is sent as `skip`).

**For callers (scripts, other tools).** `okfmem --version` (also `okfmem version`) prints one line, `okfmem <version> (<commit>)`, where the commit is the install's short git sha or `unknown` outside a git checkout; the version lives in the `VERSION` file. `okfmem inbox push <dir> --source NAME --json` prints exactly one JSON object on stdout, `{"ref": "refs/okfmem/inbox/…" | null, "pages": <n>, "created": true | false}`, with `created` false when the same pages were already pushed and `ref` null when the directory held no valid page; its human text and warnings go to stderr. A failed push exits non-zero and prints `{"error": "<one line>"}`, including through the Windows `.ps1` and `.cmd` wrappers. Before relying on either, a caller should run `okfmem --version`: if it is unsupported (a non-zero exit, or an unknown-command error), the install predates the inbox and `--json`, so treat the push as unavailable.

In the label layout, accepting a page adds the project's repo label and writes it to the shared `pages/` directory. An existing filename in that directory prevents acceptance. Merge and duplicate checks use the project's live pages, including repo aliases, and review rebuilds the views for projects with changes.

To import into an attached team store, or without a terminal, use `okfmem inbox import --into team --non-interactive --policy policy.yml [--json]`. The policy is a strict YAML file with three required keys: `allowed_types` (list), `allowed_repos` (list) and `max_page_bytes` (integer). A missing or unknown key refuses the import. A candidate that fails any check (type, repo, size, the always-on leak scan, or a slug already in the target store) stays in the inbox, and the output gives one reason per failed check. Imported pages gain `source`, `machine`, `ref`, `imported_at` and `imported_by` in their frontmatter. `--into` also works on `inbox review`, and an unattached name fails closed. A candidate's project is resolved in the target store first, then in the home store. The leak scan also runs on interactive review and import: a page it hits can only be dropped or skipped.

**Triage many pages at once.** The `/okfmem-inbox` skill (linked into each harness by `okfmem init`, with its judging brief at `skills/okfmem-inbox/BRIEF.md`) runs this flow in your project on your model: it dumps the inbox, judges every page against your existing pages and repo code, asks only about the remaining low-confidence items, and applies the result through `okfmem inbox apply` (or offers `okfmem inbox review --web`). Under the hood, `okfmem inbox dump --out DIR [--json]` is read-only: it writes every pending page to `DIR/pending.jsonl` (DIR must lie outside the store), one record per page with a dump-local `id` (`p1`, `p2`, …), its `ref`, `sha`, `meta`, resolved `project`, `slug`, `text`, the leak-scan hits, and `near`: the existing pages in the destination store that review would flag, each with its slug, description and why (slug, name or description). A judge (a model or a person) then writes `DIR/decisions.json`, a JSON array with one record per page:

```json
[{"id": "p12", "action": "merge", "target": "existing-slug",
  "add": "markdown appended to the target", "replace": [{"old": "stale line", "new": "fixed line"}],
  "covers": ["p13", "p18"], "confidence": "high", "reason": "same lesson"},
 {"id": "p14", "action": "new",
  "page": {"slug": "new-slug", "name": "…", "description": "…", "type": "feedback", "labels": ["topic:ci"]}},
 {"id": "p15", "action": "drop", "reason": "noise"},
 {"id": "p16", "action": "skip"}]
```

`covers` folds duplicates into the same record. `skip` leaves a page pending: nothing is written for it, and a push holding any skipped page keeps its ref, shrunk to its skipped pages, so the push is cleared only once every page in it is decided. Its other pages' decisions are still applied, and the next dump offers only the pages still pending. A `new` page takes its frontmatter from `page`, falling back to the candidate's, and its body from `add`, falling back to the candidate's body. `okfmem inbox apply DIR/decisions.json [--yes]` reads the dump beside the file and refuses the whole file, listing every problem and writing nothing, when an id is uncovered or covered twice, a slug is invalid, a merge target neither exists nor is created by a `new` record, a new slug already exists, a `replace` text is not found exactly once, or the leak scan hits text it would write. Otherwise it prints `N drop / N merge into K page(s) / N new; N decided, M left pending` and asks `[y/N]` (`--yes` skips the prompt; with no terminal and no `--yes` it writes nothing and prints the command to run). It then writes the pages (new pages land in `pages/` with the project's `repo:` label in the label layout), appends each `add` under `## From inbox (<date>)` unless the page already holds that text, applies each `replace`, deletes the handled refs in one push leased on each ref's dumped sha (a ref re-pushed since the dump stays and is named as still pending), rebuilds the touched views and runs `okfmem sync`. Running it again on the same file does nothing: a `replace` whose old text is gone and whose new text is present counts as done, and a `new` page already in the store with the same name and body counts as written.

**Inbox text is untrusted until you review it.** Nothing in the inbox reaches a loaded page without `okfmem inbox review`: `okfmem pull`, `consolidate` and the Stop hook fetch only the store's branches, never the inbox refs. Read a page before you accept or merge it the way you would read any text from the internet.

#### Share a repo's memory (`okfmem export`)
To hand one repo's traps, decisions and runbooks to a teammate who works on the same repo, export them as a bundle; the teammate imports it through the inbox above, with review.

```bash
okfmem export --repo demo --out ./demo-bundle [--label topic:ci]... [--archive] [--dry-run] [--json]
okfmem inbox push ./demo-bundle --source export --repo owner/demo && okfmem inbox review   # the receiver
```

The bundle holds the live pages labelled `repo:demo` or a registry alias of it (`--label` keeps pages with any given label; with `--repo` too, a page must match both; `--archive` adds archived pages), plus a `manifest.json` with each page's sha256, the held pages and every link to a page outside the bundle. `MEMORY*.md`, `STATE.md`, `CONTEXT.md`, `state/`, `views/` and `type: user` pages are never exported. A page a secret pattern or the inbox leak scan hits is held, not redacted: it is listed with its reason (for a secret pattern, the key word or token shape and its line, never the value) so you can fix it and export again. Exported pages lose `last_accessed`, `access_count` and `pinned`, so the receiver's decay starts fresh, and gain the `repo:demo` label; their bodies are unchanged. `--out` must be a new or empty directory, `--dry-run` writes nothing, and `--json` prints the manifest on stdout. The command prints the exact import line for the receiver.

**Read the bundle before you send it.** Export detects secret patterns only, not names, hostnames or private context. The receiver still accepts each page through `okfmem inbox review`.

### 10. Remote access over MCP (`okfmem mcp`)
An assistant with no local file system can read selected pages and propose new ones through an MCP server. Its tools are `find`, `read_page`, `read_index`, `read_state` and `propose_page`. The only write is `propose_page`, which pushes to the inbox above, so nothing reaches `pages/`, `state/` or `views/` until `okfmem inbox review` accepts it. It is opt-in and standard library only.

```bash
okfmem mcp serve --stdio                       # local harnesses: no port, trusted like your files
okfmem mcp serve --http 127.0.0.1:8787 --access-team myteam --access-aud <AUD tag> \
    --allow-email me@example.com --read-label repo:demo   # remote clients, behind Cloudflare Access
```

The server speaks MCP `2026-07-28`, where a client may probe with `server/discover` and every request names its revision in `_meta`, and the revisions from `2024-11-05` to `2025-11-25` through `initialize`. Over HTTP a `2026-07-28` request must also carry `MCP-Protocol-Version`, `Mcp-Method` and, for `tools/call`, `Mcp-Name` headers that match its body, or it gets 400.

**stdio** has no read allowlist. **HTTP** exists only for a Cloudflare tunnel and has no unauthenticated mode (`cloudflared` connects from localhost, so the source address cannot tell local from remote). Every `POST /mcp` must carry a `Cf-Access-Jwt-Assertion` token. The server rejects a missing, invalid or expired token (or a `get-identity` response without an email) with 401, a valid token whose email is outside `--allow-email` with 403, and an unreachable Cloudflare (or 5xx) with 503 — never a pass. An accepted token is cached until it expires. The server refuses to start without at least one `--read-label` (`*` allows every label), and binds only to loopback (`127.0.0.1`, `localhost` or `[::1]`) unless `--bind-any` is given. A page is readable remotely when one of its labels is allowed, so a page with no labels stays hidden even under `*`; `type: user` pages stay hidden unless `--read-type-user` is passed, and a hidden page answers exactly like a missing one. A tool's `repo` is the project name in a `repo:<name>` label: `read_index` and `read_state` answer only for a repo whose label is allowed, remotely `read_index` drops every pointer to a hidden page (and any section left empty), and remotely `propose_page` needs such a repo and records the caller's Access email as the inbox `ref` (`local` over stdio).

`propose_page` checks the page before it pushes and reports every problem at once, so an agent can fix them in one go. A refusal is an error whose text is JSON `{"error": "page refused", "problems": [...]}`, each problem `{"field", "rule", "message"}` with `field` one of `name`, `text`, `repo` or `frontmatter.<key>`. It covers the page name, the 200,000-character cap, each missing frontmatter field, a `type` outside `user`, `feedback`, `project` or `reference`, a missing `repo` or one that matches no project in the store, and leak-pattern hits, named by pattern and never quoted. A `repo` outside the read scope still gets the plain `repo is not allowed` answer. The slug-exists check and a policy's size cap stay at review and `inbox import`.

**Cloudflare side (yours to set up).** A tunnel route to `127.0.0.1:PORT`, an Access application whose AUD tag goes in `--access-aud`, a policy for the allowed emails, and an MCP client that connects through Access OAuth. Run the server as a login service (a launchd agent, systemd user unit or Windows scheduled task running the command above). Once a client uses this, revoke its direct repository access: writes straight to the store repository bypass the sync lock, frontmatter stamping and review.

#### Managed OAuth (Cloudflare Access)

Remote MCP clients sign in over OAuth without any OAuth endpoints in `okfmem`: Cloudflare Access acts as the authorization server, answers unauthenticated clients with 401 pointing at its discovery metadata, runs the login flow, and forwards a signed `Cf-Access-Jwt-Assertion` to `POST /mcp` on every request. Managed OAuth is currently in **beta** on Cloudflare Access.

1. In your Access application's **Advanced** settings, turn on **Managed OAuth**.
2. Add each client's callback URL to **Allowed redirect URIs**.
3. Set a short access-token lifetime (15 min) with a longer grant session (1–2 weeks).

Connect a client to `https://<host>/mcp`:

- **Claude Code:** pin the OAuth callback port so it matches a redirect URI Access allows, and add `http://localhost:PORT/callback` (here `http://localhost:8080/callback`) to **Allowed redirect URIs**. Without `--callback-port`, Claude Code picks a random port that the allowlist does not hold.
  ```bash
  claude mcp add --transport http --callback-port 8080 <name> https://<host>/mcp
  ```
- **Claude.ai:** add a custom connector with URL `https://<host>/mcp`, and add `https://claude.ai/api/mcp/auth_callback` to **Allowed redirect URIs**.
- **Muse:** in a chat, ask Muse to create a custom connector for `https://<host>/mcp` with dynamic client registration, and add `https://agent.meta.ai/api/hatch/oauth/callback` to **Allowed redirect URIs**.

**Troubleshooting a `403`.** A `403` whose body names error 1010 comes from Cloudflare, not `okfmem`: Cloudflare refused the client before the request arrived, for example one that sent Python's default `User-Agent`. Have the client send its own `User-Agent`. `okfmem`'s own `403`, for an email that is not allowed, has the body `{"error": "forbidden"}`.

See [#307](https://github.com/116-Labs/okfmem/issues/307) for which clients have been verified end to end.

```mermaid
flowchart TD
    subgraph Harness [AI Coding Agent]
        A[Agent starts] --> B{Reads \nSTATE.md & MEMORY.md}
        B --> C[Works on task]
        C -->|Greps on demand| D[(okfmem-store)]
        C -->|Writes new learnings| D
    end

    subgraph okfmem [okfmem Engine]
        E[Stop Hook] -->|Triggers| F(okfmem consolidate)
        F -->|Archives stale docs| D
    end
```

### 11. Merging and splitting stores (`okfmem store`)
Two stores started on different machines can be combined, and a store that mixes personal and work projects can be split.

```bash
okfmem store merge ~/old-laptop-store --dry-run                     # what would change
okfmem store merge ~/old-laptop-store                               # import it into this store
okfmem store split --projects "repo-a,repo-b" --dest ~/work-okfmem-store
okfmem store split --projects repo-a --dest ~/work-okfmem-store --delete-source
```

A project is its `repo:<name>` label on `pages/` (archive included, registry aliases honoured) plus `state/<name>.md`. Both commands need the label layout; run `okfmem migrate-to-labels` on an older store first.

**Merge** copies every file of the source store that the target lacks. A page or other file that exists in both with different content is never overwritten: the source copy lands beside it as `<path>.orphan` (then `.orphan.2`, …) for you to reconcile, and merging the same source again preserves nothing twice. A `state/<repo>.md` in both goes to the side with the newer `modified:` stamp, falling back to its last commit time; if neither side is newer, the source copy is kept as `.orphan`. `registry.json` is unioned, the `overrides.org` and `overrides.stack` maps key by key, so every machine's mappings survive; where both stores map the same key, the target's entry is kept and reported. `.git` (a directory, or the file a worktree or submodule has), `views/` and per-machine runtime files are never copied; the target's views are rebuilt afterwards. The target must be a clean git repository, and the merge lands as one commit. `--preserve-history` also records the source's git history as a parent of that commit.

**Split** copies the named projects into `--dest`. When `--dest` does not exist, it is created as a new store: `git init`, the managed `.gitignore`, `layout.yml` and the projects' `registry.json` entries. Machine-local roots are copied to the destination's `.okfmem/registry.local.json`, and shared overrides keyed by those roots are copied to its `registry.json`. An existing destination store takes them under the merge rules above. The split commits in the destination and leaves the source untouched. With `--delete-source` the projects are then removed from the source in one commit. That needs a clean source and typing `SPLIT` at a terminal. A page that also carries another project's `repo:` label stays in the source, and the source's `registry.json` is left as it is.

Both print the planned actions first. `--dry-run` stops there and writes nothing. Otherwise the copy asks `[y/N]`; `--yes` answers it, and a run without a terminal and without `--yes` writes nothing and prints the command to run. `--yes` never answers the `--delete-source` confirmation: without a terminal the split copies and keeps the source.

## Store Location Override

By default, the store is created at `~/okfmem-store`. To put it elsewhere, set `$OKFMEM_STORE` in your shell profile or pass `--store PATH` to any command.

### Attached team stores

A team can share memory without sharing anyone's personal store. Clone the team's store next to your own, then list it under `stores` in your home store's git-ignored `.okfmem/registry.local.json` (which holds this machine's `map` of local git roots and `stores`; shared settings `overrides`, `version`, `default_rule`, and `layout` stay in `registry.json`, and `map`/`stores` already in `registry.json` remain readable with local entries winning):

```json
{ "stores": [ { "name": "team", "path": "~/okfmem-team", "remote": "<org>/team-memory" } ] }
```

Attaching a store is the trust decision: its pages enter your compiled views with no review step, so attach only stores whose writers you trust. Each name is letters, digits, `.`, `_` or `-`. A `path` may be absolute, start with `~`, or be relative; a relative path is resolved against your home store (so `"../okfmem-team"` sits beside it), never against the directory a command runs in.

*   **Views.** `okfmem init --resolve-project --compile` builds each repo's view from your store and every attached one, in the usual tiers: repo, then org, then stack. An attached page is linked as `stores/<name>/<slug>.md` and its entry ends with `(store: <name>)`. When both stores have a page with the same slug for this view, it appears once, from your store. The 8 KB, 200-line budget covers the merged view.
*   **Ownership.** `STATE.md` always comes from your store. `okfmem consolidate` decays and archives only your store's pages; an attached store's owners maintain it.
*   **Sync.** `okfmem pull` pulls your store, then each attached store; one that fails is reported and the rest are still pulled. A store that is not cloned yet is reported with its `git clone` command. `okfmem status` lists every attached store with its last fetch.

### Pulling and syncing as an automation

A caller with its own short-lived token, such as a GitHub App installation token, can pull and sync a store without the machine user's git credentials:

```bash
OKFMEM_GIT_TOKEN=<token> okfmem pull --store ~/okfmem-team
OKFMEM_GIT_TOKEN=<token> okfmem sync --store ~/okfmem-team -m "<msg>" --author "bot <bot@users.noreply.github.com>"
```

*   **Token.** `OKFMEM_GIT_TOKEN` authenticates the HTTPS fetch and push of the store named by `--store`. An attached store pulled beside it takes only `OKFMEM_GIT_TOKEN_<NAME>`, its name upper-cased with every character other than a letter or digit turned into `_` (`team-a` reads `OKFMEM_GIT_TOKEN_TEAM_A`), so a token never goes to a remote it was not meant for. When two attached names map to the same variable (`team-a` and `team.a`), neither store gets it: both are pulled without the token, and `okfmem pull` reports the clash (even with `--quiet`) and exits 1 until one is renamed. The token reaches git through a one-shot credential helper for that call only. It is never written to `.git/config` or a credential store, and while it is in use your other credential helpers are not asked.
*   **Author.** `--author "name <email>"`, else `OKFMEM_GIT_AUTHOR`, sets the author and committer of that one sync commit. Your git identity is left unchanged.
*   **Failures.** When a token is set and the fetch or push fails, the command exits 1 with one line naming the store and the failing step. The token is never printed. Without a token, an unreachable remote still exits 0, as before.

---
Design & research: the full design, decay math, prior-art survey, and phased plan
live in the tracked issues — [#1](https://github.com/116-Labs/okfmem/issues/1)
(self-maintaining memory) and [#2](https://github.com/116-Labs/okfmem/issues/2)
(session search). See [`CONTRIBUTING.md`](CONTRIBUTING.md) to get involved.

[okf]: https://github.com/GoogleCloudPlatform/knowledge-catalog/blob/main/okf/SPEC.md
[memgpt]: https://arxiv.org/abs/2310.08560
[lost-in-the-middle]: https://arxiv.org/abs/2307.03172
[generative-agents]: https://arxiv.org/abs/2304.03442

### Codex integration

Codex CLI **0.160.0** is the minimum validated lifecycle release. Claude uses
native memory links; Codex and Antigravity read the same private store through
managed global instructions. No Claude installation is required for project
initialization, save, curate, reindex, or Codex session indexing.

Run `okfmem init --store PATH` from each project. The additive project seed and
registry write need no configuration consent. Global instructions, skills and
hooks require `[y/N]`; non-interactive runs skip them and print
`okfmem init --yes`. Background capture has its own `[y/N]` confirmation
because it uses your Claude plan: `--yes` does not enable it. Use
`okfmem init --capture` to turn it on, or `okfmem init --no-capture` to turn it
off. `--dry-run` writes nothing. Repeat init safely after upgrades.
Store selection is `--store`, then `$OKFMEM_STORE`, then `~/okfmem-store`.
`okfmem init --resolve-project --store PATH` reports read-only JSON with the
project, main checkout root (including worktrees), readiness, and memory directory.
Existing registry overrides are honored.

Global instructions are installed under `$CODEX_HOME` (default `~/.codex`).
A nonempty `AGENTS.override.md` takes precedence over `AGENTS.md`; init updates
the effective file's managed block, preserving surrounding instructions.
Skills are linked into `~/.agents/skills` and the legacy `$CODEX_HOME/skills`.
Use `/skills` to confirm discovery, and `$okfmem-save` for end-of-session capture.
The instructions pull fail-open and eagerly read only `STATE.md` and `MEMORY.md`.

Supported Codex runtimes receive SessionStart pull and Stop maintenance entries
in `$CODEX_HOME/hooks.json`, preserving unrelated hooks. **Open `/hooks` and
review/trust the exact definitions** before they can run. Changed definitions
need renewed trust. Managed policy can disable hooks; `okfmem status` reports
configuration separately from execution, which must be verified in Codex.
The Codex SessionStart pull discards its output, so it leaves a failed-save
notice unconsumed for the next Claude Code or by-hand `okfmem pull`.
Older runtimes retain instruction/skill recall and manual `okfmem pull --quiet`
and `okfmem consolidate`. Legacy `notify` is not a lifecycle substitute.
Codex hook payloads enter a dedicated boundary: transcript_path is discarded,
so Claude's save-state parser never receives a Codex transcript. Durable capture
is agent-authored with the save skill; maintenance handles decay/archive/sync.

For an external private store, recall needs read access and saving needs narrowly
scoped write access. In a local workspace-write session, launch with
`codex --add-dir /path/to/private-store` (quote paths with spaces using your shell).
An explicit custom store must also be passed to okfmem commands or exported as
`OKFMEM_STORE`. This does not disable the sandbox or trust unrelated directories.
Read-only sessions cannot save. Organization-managed filesystem/approval policy
may forbid access even with `--add-dir`; verify an actual read/write in your
runtime, and ask the administrator for the specific store permission when denied.
okfmem neither changes sandbox policy nor claims that wiring grants access.

`okfmem index --codex-root PATH --store PATH` includes Codex rollout JSONL;
`okfmem search QUERY --harness codex` filters it, and `okfmem distill` accepts the
same root/store overrides. Default history is `$CODEX_HOME/sessions`.
The adapter targets 0.160 rollout `session_meta` and `response_item` records;
this local format is not stable. Event-message chat mirrors and tool outputs
are omitted; emitted chat and short tool signatures are secret-scrubbed.
Missing or malformed history is skipped; transcripts and rebuildable caches stay local.

To verify a fresh Codex-only installation: initialize a synthetic Git repository
and private store, launch Codex with that store in `--add-dir`, confirm it reads
the seeded STATE/MEMORY files, invoke `$okfmem-save` with a harmless marker, then
start a fresh session and confirm the marker is recalled. Inspect `/hooks` for
trust/disabled state separately. Uninstall removes only managed instruction
blocks, skill links and lifecycle handlers; memory and other configuration remain.
Destructive store deletion retains the native uninstaller's typed confirmation.

References: [instructions](https://learn.chatgpt.com/docs/agent-configuration/agents-md),
[skills](https://learn.chatgpt.com/docs/build-skills),
[hooks](https://learn.chatgpt.com/docs/hooks),
[permissions](https://learn.chatgpt.com/docs/permissions/sandboxing).

### Copilot CLI integration

GitHub Copilot CLI (`copilot`) **1.0.122** is the minimum validated release.
`okfmem init` wires it when `copilot` is on PATH, behind the same `[y/N]`
config prompt as the other harnesses; `--dry-run` writes nothing.

- Instructions: a managed pointer block in `$COPILOT_HOME/copilot-instructions.md`
  (`COPILOT_HOME` defaults to `~/.copilot`). Your own text in that file is kept.
- Skills: linked into `~/.agents/skills`. Copilot reads that directory only while
  `COPILOT_HOME` is unset, so with `COPILOT_HOME` set init also links them into
  `$COPILOT_HOME/skills`.
- Hooks: `$COPILOT_HOME/hooks/okfmem.json` (`sessionStart` runs `okfmem pull` and
  injects the session id and any failed-save notice via `additionalContext`;
  `sessionEnd` runs `okfmem consolidate`). Both `copilot` and `copilot -p` load
  user hooks.
- Status: `okfmem status` prints a `Copilot:` line (skills, instructions, project
  state, hooks).
- Search & distill: `okfmem index --copilot-root PATH --store PATH` includes
  Copilot session-state JSONL (default `$COPILOT_HOME/session-state`);
  `okfmem search QUERY --harness copilot` filters it, and `okfmem distill`
  accepts `--copilot-root`.

Setting `disableAllHooks` or starting Copilot with `--no-custom-instructions`
turns recall off. `./uninstall.sh` (or `uninstall.ps1`; see
[Uninstalling](#uninstalling)) removes the managed block, okfmem's skill
links, and `okfmem.json` (only when all its handlers belong to okfmem); other
instructions, skills, and hook files stay.

### Cursor CLI integration

Cursor CLI (`cursor-agent`) **2026.12.04-3564be9** is the validated release.
`okfmem init` detects it on PATH behind the same `[y/N]` config prompt as the
other harnesses; `--dry-run` writes nothing.

- Skills: linked into `~/.agents/skills`.
- Instructions: Cursor has no global instruction file (`CURSOR_CONFIG_DIR`,
  default `~/.cursor`, holds no user rules file), so automatic recall depends
  on the okfmem `sessionStart` hook.
- Hooks: `$CURSOR_CONFIG_DIR/hooks.json` (default `~/.cursor/hooks.json`;
  `sessionStart` runs `okfmem pull` and injects the memory pointer, session id,
  and any failed-save notice via `additional_context`; `sessionEnd` runs
  `okfmem consolidate`). User hooks and other events in `hooks.json` are kept.
- Status: `okfmem status` prints a `Cursor:` line (skills, instructions,
  project state, hooks).
- Search & distill: `okfmem index --cursor-root PATH --store PATH` includes
  Cursor agent transcripts (default `$CURSOR_DATA_DIR/projects`, else
  `~/.cursor/projects`); `okfmem search QUERY --harness cursor` filters it, and
  `okfmem distill` accepts `--cursor-root`.

`./uninstall.sh` (or `uninstall.ps1`; see [Uninstalling](#uninstalling))
removes only okfmem's skill links and hook entries; other skills and hooks stay.

Gaal renders its skills (`.claude/skills/gaal-*`, `.agents/skills/gaal-*`) from its templates when it dispatches a run, so they are not committed here; `gaal skills render` writes them locally, to read or to run one by hand.
