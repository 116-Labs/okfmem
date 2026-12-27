# Contributing to okfmem

Thanks for your interest. okfmem is a small, dependency-free memory engine for
CLI coding agents — contributions that keep it that way are especially welcome.

## Ground rules

- **Stdlib only.** The core engine (`memory_*.py`, `okfmem`) must run on Python 3
  with no third-party dependencies. Optional plugins may pull extras, but never
  the core.
- **Markdown is the source of truth.** No database or server in the core path.
  Any index (FTS5, vectors) is a derived, gitignored, rebuildable local cache —
  never committed.
- **Never delete durable data.** Decay archives pages (`pages/archive/<year>/`);
  it must never hard-delete. Keep the supersede-don't-delete invariant.
- **Harness-neutral.** Don't couple the core to any one agent. Harness specifics
  live behind adapters (`plugins/adapters/`).

## Development

```bash
git clone https://github.com/116-Labs/okfmem.git ~/okfmem
cd ~/okfmem
./install.sh        # symlinks the CLI, creates a local store, wires harnesses
okfmem status       # verify wiring
```

Try changes against a throwaway store: `OKFMEM_STORE=/tmp/okfmem-test okfmem <cmd>`.

## Pull requests

1. Open (or comment on) an issue first for anything non-trivial — the roadmap
   lives in the issue tracker.
2. Keep PRs focused; one concern per PR.
3. Note how you verified the change (commands run, dry-run output).
4. Never include real transcripts, secrets, or personal paths — see the
   sanitization constraints in issue #2.

**Outside pull requests.** CI on a first pull request from a fork waits for
approval. `scripts/vet_pr.py` checks the account and the diff: when both pass
(an established account with merged work elsewhere, a small diff that stays off
the `.github/CODEOWNERS` paths and the sync modules), CI is approved
automatically and the PR gets a comment saying why. Otherwise the PR is labelled `needs-human` and a maintainer
approves CI by hand. Spam pull requests are closed and labelled `invalid`.

## Cutting a release (maintainers)

`okfmem update` installs the latest `vX.Y.Z` release tag (use `--main` for
unreleased commits on `main`). A release is `VERSION`, an annotated `vX.Y.Z` tag
and a GitHub release. `scripts/release.sh`
does every step and checks each one first (on `main`, clean, even with origin,
CI green, the macOS gate passed for `HEAD` or `--skip-mac-gate "<reason>"`,
the version is newer, the tag is free):

```bash
scripts/release.sh status                        # commits since the last tag + suggested bump
scripts/release.sh gate                          # on a Mac, before prepare: full test suite on origin/main
scripts/release.sh prepare minor --notes notes.md --title "short headline"   # release PR
# merge the PR, then:
scripts/release.sh publish X.Y.Z --notes notes.md   # tag the VERSION commit + GitHub release
```

Every subcommand takes `--dry-run`. In Claude Code, `/okfmem-release` proposes the
bump, drafts the notes and runs the script.

## Roadmap

Open issues track the direction:
- **#3** — public release readiness + launch (manual maintainer steps in
  [`docs/LAUNCH.md`](docs/LAUNCH.md)).
- **#4 / #5** — session-search replication and full Antigravity extraction.
- **#6** — conditional retrieval upgrades (gated on real need; not built
  preemptively).
