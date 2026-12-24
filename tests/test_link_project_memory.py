import os
import shutil
import subprocess

import pytest

import memory_init as mi

pytestmark = pytest.mark.os_real


# ---------------------------------------------------------------------------
# encode_root — the inverse of decode_root
# ---------------------------------------------------------------------------

def test_encode_root_matches_decode_root_round_trip(tmp_path):
    project = tmp_path / "my-cool-project"
    project.mkdir()
    encoded = mi.encode_root(str(project))
    assert all(c.isalnum() and c.isascii() or c == "-" for c in encoded)
    assert mi.decode_root(encoded) == os.path.normpath(str(project))


@pytest.mark.parametrize("root, expected", [
    ("/Users/you/okfmem", "-Users-you-okfmem"),
    ("/Users/you/Library/Application Support/gaal/checkouts/116-Ideas/gaal",
     "-Users-you-Library-Application-Support-gaal-checkouts-116-Ideas-gaal"),
    ("/home/you/.local/share/gaal", "-home-you--local-share-gaal"),
    ("/home/you/my_proj", "-home-you-my-proj"),
    ("/home/you/a:b", "-home-you-a-b"),
])
def test_encode_root_matches_claude_code_dir_name(root, expected):
    assert mi.encode_root(root) == expected


def test_encode_root_windows_double_dashes_the_drive_colon(monkeypatch):
    monkeypatch.setattr(mi.os, "name", "nt")
    # normpath under a non-Windows Python won't rewrite '/' to '\\', so build
    # the path with the separator explicitly rather than relying on normpath.
    encoded = mi.encode_root("C:\\Users\\you\\okfmem")
    assert encoded == "C--Users-you-okfmem"
    # And it must round-trip through decode_root's drive-letter probe.
    tokens = encoded.lstrip("-").split("-")
    real_isdir = mi.os.path.isdir
    monkeypatch.setattr(mi.os.path, "isdir",
                         lambda p: True if p == "C:\\" else real_isdir(p))
    assert mi._windows_drive_root(tokens) == ("C:\\", 1)


def test_encode_root_windows_dot_and_space(monkeypatch):
    monkeypatch.setattr(mi.os, "name", "nt")
    assert mi.encode_root("C:\\Users\\you\\My Repos\\v1.2_x") == (
        "C--Users-you-My-Repos-v1-2-x")


# ---------------------------------------------------------------------------
# link_project_memory
# ---------------------------------------------------------------------------

HARNESS = object()  # sentinel path value; only truthiness is checked


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A fake store + fake ~/.claude/projects layout, with _current_git_root
    stubbed to a fixed root so tests don't need a real git repo."""
    store = tmp_path / "store"
    (store / "projects" / "myproj").mkdir(parents=True)
    claude_projects = tmp_path / "claude_projects"
    claude_projects.mkdir()
    root = tmp_path / "repos" / "myproj"
    root.mkdir(parents=True)
    monkeypatch.setattr(mi, "_current_git_root", lambda: str(root))
    harnesses = {"claude_code": "/fake/.claude/CLAUDE.md"}
    reg = {"overrides": {}}
    return {
        "store": str(store),
        "claude_projects": str(claude_projects),
        "harnesses": harnesses,
        "reg": reg,
        "root": root,
    }


def _link_path(env):
    encoded = mi.encode_root(str(env["root"]))
    return os.path.join(env["claude_projects"], encoded, "memory")


def test_creates_symlink_when_missing(env):
    status, msg = mi.link_project_memory(
        env["store"], env["claude_projects"], env["harnesses"], env["reg"],
        dry_run=False)
    assert status == "changed"
    assert "linked to myproj" in msg
    link = _link_path(env)
    assert os.path.islink(link)
    assert os.path.realpath(link) == os.path.realpath(
        os.path.join(env["store"], "projects", "myproj"))


def test_idempotent_second_run_is_ok(env):
    mi.link_project_memory(env["store"], env["claude_projects"],
                            env["harnesses"], env["reg"], dry_run=False)
    status, msg = mi.link_project_memory(
        env["store"], env["claude_projects"], env["harnesses"], env["reg"],
        dry_run=False)
    assert status == "ok"
    assert "myproj" in msg


def test_dry_run_reports_without_creating(env):
    status, msg = mi.link_project_memory(
        env["store"], env["claude_projects"], env["harnesses"], env["reg"],
        dry_run=True)
    assert status == "changed"
    assert "would link" in msg
    assert not os.path.exists(_link_path(env))


def test_skip_when_no_claude_code_harness(env):
    env["harnesses"] = {"claude_code": None}
    status, msg = mi.link_project_memory(
        env["store"], env["claude_projects"], env["harnesses"], env["reg"],
        dry_run=False)
    assert status == "skip"
    assert "harness" in msg


def test_skip_when_not_a_git_repo(env, monkeypatch):
    monkeypatch.setattr(mi, "_current_git_root", lambda: None)
    status, msg = mi.link_project_memory(
        env["store"], env["claude_projects"], env["harnesses"], env["reg"],
        dry_run=False)
    assert status == "skip"
    assert "git repo" in msg


def test_seeds_store_project_when_none_exists_yet(env, monkeypatch):
    # A repo whose derived name ("unlinked") has no store/projects dir yet --
    # e.g. the very first `init` in a repo before any page has been authored.
    # This used to be a silent "skip", which made the documented per-repo step
    # (`cd <repo> && okfmem init`) a no-op exactly where it was needed.
    other_root = env["root"].parent / "unlinked"
    other_root.mkdir()
    monkeypatch.setattr(mi, "_current_git_root", lambda: str(other_root))

    status, msg = mi.link_project_memory(
        env["store"], env["claude_projects"], env["harnesses"],
        {"overrides": {}}, dry_run=False)
    assert status == "changed"
    assert "seeded" in msg

    target = os.path.join(env["store"], "projects", "unlinked")
    assert os.path.isdir(target)
    # Both files the harness auto-loads exist, so the link resolves to
    # something real rather than an empty directory.
    assert os.path.isfile(os.path.join(target, "MEMORY.md"))
    assert os.path.isfile(os.path.join(target, "STATE.md"))

    link = os.path.join(
        env["claude_projects"], mi.encode_root(str(other_root)), "memory")
    assert os.path.realpath(link) == os.path.realpath(target)


def test_seed_writes_nothing_under_dry_run(env, monkeypatch):
    other_root = env["root"].parent / "unlinked-dry"
    other_root.mkdir()
    monkeypatch.setattr(mi, "_current_git_root", lambda: str(other_root))

    status, msg = mi.link_project_memory(
        env["store"], env["claude_projects"], env["harnesses"],
        {"overrides": {}}, dry_run=True)
    assert status == "changed"
    assert "would seed" in msg
    assert not os.path.exists(
        os.path.join(env["store"], "projects", "unlinked-dry"))


def test_seed_is_idempotent(env, monkeypatch):
    # Re-running init in a seeded repo reports "ok" and never rewrites the
    # seed files (a populated MEMORY.md must survive a second init).
    other_root = env["root"].parent / "reinit"
    other_root.mkdir()
    monkeypatch.setattr(mi, "_current_git_root", lambda: str(other_root))
    kw = dict(dry_run=False)
    mi.link_project_memory(
        env["store"], env["claude_projects"], env["harnesses"],
        {"overrides": {}}, **kw)

    memory_md = os.path.join(env["store"], "projects", "reinit", "MEMORY.md")
    with open(memory_md, "w", encoding="utf-8") as f:
        f.write("# MEMORY — reinit\n\n- [Real page](real.md) — hook\n")

    status, _ = mi.link_project_memory(
        env["store"], env["claude_projects"], env["harnesses"],
        {"overrides": {}}, **kw)
    assert status == "ok"
    with open(memory_md, encoding="utf-8") as f:
        assert "Real page" in f.read()


def test_repoints_a_broken_symlink(env):
    link = _link_path(env)
    os.makedirs(os.path.dirname(link))
    wrong_target = env["root"].parent  # anything other than the real target
    os.symlink(str(wrong_target), link, target_is_directory=True)

    status, msg = mi.link_project_memory(
        env["store"], env["claude_projects"], env["harnesses"], env["reg"],
        dry_run=False)
    assert status == "changed"
    assert "repointed" in msg
    assert os.path.realpath(link) == os.path.realpath(
        os.path.join(env["store"], "projects", "myproj"))


def test_replaces_empty_placeholder_directory(env):
    # The exact bug this issue fixes: a fresh machine leaves an empty real
    # directory instead of a symlink.
    link = _link_path(env)
    os.makedirs(link)

    status, msg = mi.link_project_memory(
        env["store"], env["claude_projects"], env["harnesses"], env["reg"],
        dry_run=False)
    assert status == "changed"
    assert os.path.islink(link)


def test_nonempty_dir_non_interactive_keeps_orphan_and_hints(env):
    # #35: a non-empty plain dir = real orphaned pages. Declined (no TTY, no
    # --yes) it must keep the safe skip AND upgrade the message from the old
    # "resolve by hand" dead end to the exact manual adopt command. Nothing
    # mutated: the orphan survives and the store is not written into.
    link = _link_path(env)
    os.makedirs(link)
    with open(os.path.join(link, "some-real-page.md"), "w") as f:
        f.write("do not eat me")

    status, msg = mi.link_project_memory(
        env["store"], env["claude_projects"], env["harnesses"], env["reg"],
        dry_run=False, non_interactive=True)
    assert status == "skip"
    assert "adopt" in msg.lower()
    assert "okfmem init --yes" in msg
    # Untouched -- the real content survives, no link created.
    assert os.path.isfile(os.path.join(link, "some-real-page.md"))
    assert not os.path.islink(link)
    assert not os.path.exists(
        os.path.join(env["store"], "projects", "myproj", "some-real-page.md"))


def test_adopts_orphan_pages_with_yes(env):
    # --yes consents (the install path). Non-colliding pages copied into the
    # store; the store had no MEMORY.md, so the orphan's index is adopted
    # wholesale; the dir is then replaced by the tiered link.
    link = _link_path(env)
    os.makedirs(link)
    with open(os.path.join(link, "confirm-destructive-ops.md"), "w") as f:
        f.write("page A body")
    with open(os.path.join(link, "windows-shell.md"), "w") as f:
        f.write("page B body")
    with open(os.path.join(link, "MEMORY.md"), "w") as f:
        f.write("# Memory Index\n- [Confirm](confirm-destructive-ops.md) - A\n")

    status, msg = mi.link_project_memory(
        env["store"], env["claude_projects"], env["harnesses"], env["reg"],
        dry_run=False, assume_yes=True)
    assert status == "changed"
    assert "adopted 2 page(s)" in msg
    store_proj = os.path.join(env["store"], "projects", "myproj")
    assert os.path.isfile(os.path.join(store_proj, "confirm-destructive-ops.md"))
    assert os.path.isfile(os.path.join(store_proj, "windows-shell.md"))
    # Store lacked MEMORY.md -> orphan's index adopted wholesale, indexing them.
    with open(os.path.join(store_proj, "MEMORY.md")) as f:
        idx = f.read()
    assert "confirm-destructive-ops.md" in idx
    # Orphan dir replaced by a link to the store (symlink/junction where the
    # box allows it).
    if os.path.islink(link) or mi._is_junction(link):
        assert os.path.realpath(link) == os.path.realpath(store_proj)


def test_adoption_merges_into_existing_store_memory_md(env):
    # Store already has a curated MEMORY.md -> union the orphan's pointer line
    # for the adopted page WITHOUT disturbing the store's own lines.
    store_proj = os.path.join(env["store"], "projects", "myproj")
    with open(os.path.join(store_proj, "MEMORY.md"), "w") as f:
        f.write("# Memory Index\n- [Existing](existing.md) - keep me\n")
    with open(os.path.join(store_proj, "existing.md"), "w") as f:
        f.write("existing store page")
    link = _link_path(env)
    os.makedirs(link)
    with open(os.path.join(link, "new-page.md"), "w") as f:
        f.write("brand new orphan")
    with open(os.path.join(link, "MEMORY.md"), "w") as f:
        f.write("# Memory Index\n- [New](new-page.md) - fresh hook\n")

    status, msg = mi.link_project_memory(
        env["store"], env["claude_projects"], env["harnesses"], env["reg"],
        dry_run=False, assume_yes=True)
    assert status == "changed"
    with open(os.path.join(store_proj, "MEMORY.md")) as f:
        idx = f.read()
    assert "existing.md" in idx          # store's own line preserved
    assert "new-page.md" in idx          # adopted page now indexed
    assert "fresh hook" in idx           # carried the orphan's curated hook
    assert os.path.isfile(os.path.join(store_proj, "new-page.md"))


def test_slug_collision_preserved_as_orphan_not_overwritten(env):
    # An orphan page sharing a slug with an existing store page must NOT clobber
    # store truth -- it is preserved under a .orphan suffix and reported.
    store_proj = os.path.join(env["store"], "projects", "myproj")
    with open(os.path.join(store_proj, "dup.md"), "w") as f:
        f.write("STORE TRUTH")
    link = _link_path(env)
    os.makedirs(link)
    with open(os.path.join(link, "dup.md"), "w") as f:
        f.write("ORPHAN VERSION")

    status, msg = mi.link_project_memory(
        env["store"], env["claude_projects"], env["harnesses"], env["reg"],
        dry_run=False, assume_yes=True)
    assert status == "changed"
    with open(os.path.join(store_proj, "dup.md")) as f:
        assert f.read() == "STORE TRUTH"          # untouched
    with open(os.path.join(store_proj, "dup.md.orphan")) as f:
        assert f.read() == "ORPHAN VERSION"       # preserved, not lost
    assert ".orphan" in msg or "collision" in msg.lower()


def test_dry_run_describes_adoption_without_doing(env):
    link = _link_path(env)
    os.makedirs(link)
    with open(os.path.join(link, "p.md"), "w") as f:
        f.write("body")

    status, msg = mi.link_project_memory(
        env["store"], env["claude_projects"], env["harnesses"], env["reg"],
        dry_run=True)
    assert status == "changed"
    assert "would adopt" in msg
    # Nothing mutated.
    assert os.path.isfile(os.path.join(link, "p.md"))
    assert not os.path.exists(
        os.path.join(env["store"], "projects", "myproj", "p.md"))
    assert not os.path.islink(link)


def _make_managed_copy(link, marker_target, page="page.md"):
    """Fabricate a tier-3 managed copy at `link`: a real dir with our marker
    (recording `marker_target`) plus a content file."""
    os.makedirs(link)
    with open(os.path.join(link, mi.MANAGED_COPY_MARKER), "w",
              encoding="utf-8") as f:
        f.write(marker_target + "\n")
    with open(os.path.join(link, page), "w", encoding="utf-8") as f:
        f.write("copied page")


def test_managed_copy_recognized_as_ok_when_target_matches(env):
    # The #20 bug: a tier-3 copy is a non-empty real dir, so the old code hit
    # "non-empty directory ... resolve by hand" instead of recognizing our own
    # copy. It must now report a clean idempotent "ok".
    link = _link_path(env)
    target = os.path.realpath(os.path.join(env["store"], "projects", "myproj"))
    _make_managed_copy(link, target)

    status, msg = mi.link_project_memory(
        env["store"], env["claude_projects"], env["harnesses"], env["reg"],
        dry_run=False)
    assert status == "ok"
    assert "copy" in msg
    # Left untouched -- no churn on the idempotent path.
    assert os.path.isfile(os.path.join(link, "page.md"))


def test_managed_copy_repointed_when_target_differs(env):
    # Copy whose recorded target is a DIFFERENT (renamed/old) project -> repoint.
    link = _link_path(env)
    _make_managed_copy(link, str(env["root"].parent), page="stale.md")

    status, msg = mi.link_project_memory(
        env["store"], env["claude_projects"], env["harnesses"], env["reg"],
        dry_run=False)
    assert status == "changed"
    assert "repointed" in msg
    # The stale copy was torn down and re-linked (proof the rmtree+relink ran,
    # regardless of which tier _make_link landed on).
    assert not os.path.exists(os.path.join(link, "stale.md"))
    if os.path.islink(link) or mi._is_junction(link):
        assert os.path.realpath(link) == os.path.realpath(
            os.path.join(env["store"], "projects", "myproj"))


def test_managed_copy_dry_run_reports_without_touching(env):
    link = _link_path(env)
    _make_managed_copy(link, str(env["root"].parent), page="stale.md")

    status, msg = mi.link_project_memory(
        env["store"], env["claude_projects"], env["harnesses"], env["reg"],
        dry_run=True)
    assert status == "changed"
    assert "would repoint" in msg
    # Nothing mutated under dry-run.
    assert os.path.isfile(os.path.join(link, "stale.md"))


def test_honors_registry_override_for_project_name(tmp_path, monkeypatch):
    store = tmp_path / "store"
    (store / "projects" / "renamed").mkdir(parents=True)
    claude_projects = tmp_path / "claude_projects"
    claude_projects.mkdir()
    root = tmp_path / "repos" / "original-name"
    root.mkdir(parents=True)
    monkeypatch.setattr(mi, "_current_git_root", lambda: str(root))
    reg = {"overrides": {str(root): "renamed"}}

    status, msg = mi.link_project_memory(
        str(store), str(claude_projects), {"claude_code": "/fake"}, reg,
        dry_run=False)
    assert status == "changed"
    assert "renamed" in msg
    encoded = mi.encode_root(str(root))
    link = os.path.join(str(claude_projects), encoded, "memory")
    assert os.path.realpath(link) == os.path.realpath(
        os.path.join(str(store), "projects", "renamed"))


@pytest.fixture
def spaced_env(env, monkeypatch):
    root = env["root"].parent / "Application Support" / ".local" / "myproj"
    root.mkdir(parents=True)
    monkeypatch.setattr(mi, "_current_git_root", lambda: str(root))
    env["root"] = root
    env["legacy"] = os.path.join(
        env["claude_projects"], mi._legacy_encode_root(str(root)), "memory")
    env["target"] = os.path.realpath(
        os.path.join(env["store"], "projects", "myproj"))
    return env


def _run(env, dry_run=False):
    return mi.link_project_memory(
        env["store"], env["claude_projects"], env["harnesses"], env["reg"],
        dry_run=dry_run)


def test_links_claude_code_dir_for_root_with_space_and_dot(spaced_env):
    status, _ = _run(spaced_env)
    assert status == "changed"
    link = _link_path(spaced_env)
    assert " " not in os.path.basename(os.path.dirname(link))
    assert os.path.realpath(link) == spaced_env["target"]
    assert not os.path.lexists(spaced_env["legacy"])


def test_rerun_moves_link_from_legacy_dir(spaced_env):
    os.makedirs(os.path.dirname(spaced_env["legacy"]))
    os.symlink(spaced_env["target"], spaced_env["legacy"],
               target_is_directory=True)

    status, msg = _run(spaced_env)
    assert status == "changed"
    assert "removed old link" in msg
    assert os.path.realpath(_link_path(spaced_env)) == spaced_env["target"]
    assert not os.path.lexists(os.path.dirname(spaced_env["legacy"]))
    assert _run(spaced_env)[0] == "ok"


def test_rerun_adopts_pages_claude_wrote_and_retires_legacy_link(spaced_env):
    os.makedirs(os.path.dirname(spaced_env["legacy"]))
    os.symlink(spaced_env["target"], spaced_env["legacy"],
               target_is_directory=True)
    orphan = _link_path(spaced_env)
    os.makedirs(orphan)
    with open(os.path.join(orphan, "note.md"), "w", encoding="utf-8") as f:
        f.write("claude wrote this\n")

    status, msg = mi.link_project_memory(
        spaced_env["store"], spaced_env["claude_projects"],
        spaced_env["harnesses"], spaced_env["reg"], dry_run=False,
        assume_yes=True)
    assert status == "changed" and "adopted 1 page(s)" in msg
    assert os.path.isfile(os.path.join(spaced_env["target"], "note.md"))
    assert not os.path.lexists(spaced_env["legacy"])


def test_dry_run_reports_legacy_link_without_removing_it(spaced_env):
    os.makedirs(os.path.dirname(spaced_env["legacy"]))
    os.symlink(spaced_env["target"], spaced_env["legacy"],
               target_is_directory=True)
    status, msg = _run(spaced_env, dry_run=True)
    assert status == "changed" and "would remove old link" in msg
    assert os.path.islink(spaced_env["legacy"])
    assert not os.path.lexists(os.path.dirname(_link_path(spaced_env)))


def test_legacy_link_to_another_project_is_left_alone(spaced_env, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.makedirs(os.path.dirname(spaced_env["legacy"]))
    os.symlink(str(elsewhere), spaced_env["legacy"], target_is_directory=True)
    status, msg = _run(spaced_env)
    assert status == "changed" and "old link" not in msg
    assert os.path.islink(spaced_env["legacy"])


# ---------------------------------------------------------------------------
# build_registry
# ---------------------------------------------------------------------------

def test_build_registry_records_root_with_space_and_dot(spaced_env):
    _run(spaced_env)
    reg, drift = mi.build_registry(spaced_env["store"],
                                   spaced_env["claude_projects"])
    assert reg["map"] == {os.path.normpath(str(spaced_env["root"])): "myproj"}
    assert drift == []


def test_build_registry_skips_root_missing_on_disk(env):
    ghost = env["root"].parent / "116-Labs" / "gone"
    proj_dir = os.path.join(env["claude_projects"], mi.encode_root(str(ghost)))
    os.makedirs(proj_dir)
    os.symlink(os.path.join(env["store"], "projects", "myproj"),
               os.path.join(proj_dir, "memory"), target_is_directory=True)
    reg, drift = mi.build_registry(env["store"], env["claude_projects"])
    assert reg["map"] == {}
    assert len(drift) == 1
    assert "does not exist" in drift[0]
    assert "merge a retired repo" in drift[0]


def test_build_registry_ignores_symlinked_alias_when_root_exists(env):
    valid_entry = mi.encode_root(str(env["root"]))
    valid_dir = os.path.join(env["claude_projects"], valid_entry)
    os.makedirs(valid_dir)
    os.symlink(os.path.join(env["store"], "projects", "myproj"),
               os.path.join(valid_dir, "memory"), target_is_directory=True)

    old_root = env["root"].parent / "old-name"
    alias_dir = os.path.join(env["claude_projects"], mi.encode_root(str(old_root)))
    os.symlink(valid_dir, alias_dir, target_is_directory=True)

    reg, drift = mi.build_registry(env["store"], env["claude_projects"])

    assert reg["map"] == {os.path.normpath(str(env["root"])): "myproj"}
    assert drift == []


# ---------------------------------------------------------------------------
# project_link_state — the read-only probe every reminder surface shares
# ---------------------------------------------------------------------------

def test_probe_reports_unlinked_before_init(env, monkeypatch):
    monkeypatch.setattr(mi, "detect_harnesses", lambda: env["harnesses"])
    state, name = mi.project_link_state(env["store"], env["claude_projects"])
    assert (state, name) == ("unlinked", "myproj")


def test_probe_reports_linked_after_init(env, monkeypatch):
    monkeypatch.setattr(mi, "detect_harnesses", lambda: env["harnesses"])
    mi.link_project_memory(env["store"], env["claude_projects"],
                           env["harnesses"], env["reg"], dry_run=False)
    state, name = mi.project_link_state(env["store"], env["claude_projects"])
    assert (state, name) == ("linked", "myproj")


def test_probe_reports_unlinked_when_link_points_elsewhere(env, monkeypatch):
    # A link that resolves to a DIFFERENT project is as broken as no link at
    # all -- the reminder must fire rather than read it as wired.
    monkeypatch.setattr(mi, "detect_harnesses", lambda: env["harnesses"])
    link = _link_path(env)
    os.makedirs(os.path.dirname(link))
    os.symlink(str(env["root"].parent), link, target_is_directory=True)
    state, _ = mi.project_link_state(env["store"], env["claude_projects"])
    assert state == "unlinked"


def test_probe_reports_not_a_repo_outside_git(env, monkeypatch):
    monkeypatch.setattr(mi, "detect_harnesses", lambda: env["harnesses"])
    monkeypatch.setattr(mi, "_current_git_root", lambda: None)
    assert mi.project_link_state(env["store"], env["claude_projects"]) == (
        "not-a-repo", None)


def test_probe_reports_no_claude_without_harness(env, monkeypatch):
    monkeypatch.setattr(mi, "detect_harnesses", lambda: {"claude_code": None})
    assert mi.project_link_state(env["store"], env["claude_projects"]) == (
        "no-claude", None)


def test_probe_never_raises(env, monkeypatch):
    # Fail-open contract: the SessionStart hook calls this, so an OSError from
    # anywhere inside must collapse to a no-op answer, not a traceback.
    monkeypatch.setattr(mi, "detect_harnesses",
                        lambda: (_ for _ in ()).throw(OSError("boom")))
    assert mi.project_link_state(env["store"], env["claude_projects"]) == (
        "no-claude", None)


# ---------------------------------------------------------------------------
# Worktrees (#62) -- identity is the MAIN checkout, not the worktree slug
# ---------------------------------------------------------------------------

@pytest.fixture
def worktree_env(tmp_path, monkeypatch):
    """A real repo `myproj` with a worktree `gh-953` under
    `.claude/worktrees/`, a fake store + ~/.claude/projects, and cwd set
    inside the worktree. `_current_git_root` is NOT stubbed: the point is
    what real git reports from a worktree."""
    if not shutil.which("git"):
        pytest.skip("git not on PATH")
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        monkeypatch.delenv(var, raising=False)

    def git(*args, cwd):
        subprocess.run(["git", *args], cwd=cwd, check=True,
                       capture_output=True, text=True)

    main = tmp_path / "repos" / "myproj"
    main.mkdir(parents=True)
    git("init", "-q", cwd=main)
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
        "commit", "-q", "--allow-empty", "-m", "init", cwd=main)
    wt = main / ".claude" / "worktrees" / "gh-953"
    git("worktree", "add", "-q", "-b", "gh-953", str(wt), cwd=main)

    store = tmp_path / "store"
    (store / "projects").mkdir(parents=True)
    claude_projects = tmp_path / "claude_projects"
    claude_projects.mkdir()
    harnesses = {"claude_code": "/fake/.claude/CLAUDE.md"}
    monkeypatch.setattr(mi, "detect_harnesses", lambda: harnesses)
    monkeypatch.chdir(wt)
    return {
        "store": str(store),
        "claude_projects": str(claude_projects),
        "harnesses": harnesses,
        "main": main,
        "wt": wt,
    }


def test_shared_repo_root_maps_worktree_to_main_checkout(worktree_env):
    assert os.path.basename(mi._current_git_root()) == "gh-953"  # the bug
    assert os.path.realpath(mi._current_project_root()) == os.path.realpath(
        str(worktree_env["main"]))


def test_shared_repo_root_keeps_main_checkout_spelling(worktree_env,
                                                       monkeypatch):
    monkeypatch.chdir(worktree_env["main"])
    root = mi._current_git_root()
    assert mi._shared_repo_root(root) == root


def test_shared_repo_root_falls_back_outside_git(tmp_path):
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    assert mi._shared_repo_root(str(plain)) == str(plain)


def test_probe_linked_from_worktree_of_linked_repo(worktree_env, monkeypatch):
    # Link from the main checkout, as a user would have.
    monkeypatch.chdir(worktree_env["main"])
    mi.link_project_memory(worktree_env["store"],
                           worktree_env["claude_projects"],
                           worktree_env["harnesses"], {"overrides": {}},
                           dry_run=False)
    monkeypatch.chdir(worktree_env["wt"])
    # The SessionStart hook and /okfmem-save both read this probe: `linked`
    # silences the hook's warning and hands /okfmem-save the parent's name.
    assert mi.project_link_state(
        worktree_env["store"], worktree_env["claude_projects"]) == (
        "linked", "myproj")


def test_probe_unlinked_from_worktree_of_unlinked_repo(worktree_env):
    assert mi.project_link_state(
        worktree_env["store"], worktree_env["claude_projects"]) == (
        "unlinked", "myproj")


def test_init_from_worktree_links_parent_project_not_slug(worktree_env):
    status, msg = mi.link_project_memory(
        worktree_env["store"], worktree_env["claude_projects"],
        worktree_env["harnesses"], {"overrides": {}}, dry_run=False)
    assert status == "changed" and "myproj" in msg
    # No per-branch 'gh-953' project split off from the real one.
    assert os.listdir(os.path.join(worktree_env["store"], "projects")) == [
        "myproj"]
    link = os.path.join(worktree_env["claude_projects"],
                        mi.encode_root(mi._current_project_root()), "memory")
    assert os.path.realpath(link) == os.path.realpath(
        os.path.join(worktree_env["store"], "projects", "myproj"))


def test_status_project_for_cwd_from_worktree(worktree_env):
    reg = {"map": {mi._current_project_root(): "myproj"}}
    assert mi.project_for_cwd(reg) == "myproj"


def test_graduate_resolve_project_from_worktree(worktree_env):
    import memory_graduate as mg
    assert mg.resolve_project(worktree_env["store"], None) == "myproj"


def test_reindex_resolve_target_from_worktree(worktree_env):
    import argparse
    import memory_reindex as mr
    proj = os.path.join(worktree_env["store"], "projects", "myproj")
    os.mkdir(proj)
    args = argparse.Namespace(target=None, store=worktree_env["store"],
                              project=None)
    assert mr.resolve_target(args) == proj


# ---------------------------------------------------------------------------
# #112: on a store carrying the `layout: labels` marker, init links the
# compiled view, never projects/<name>.
# ---------------------------------------------------------------------------

@pytest.fixture
def flat_env(env):
    """`env`, migrated: marker present, one page labelled for the repo, and
    no views/ yet -- a second machine right after pulling a migrated store."""
    store = env["store"]
    shutil.rmtree(os.path.join(store, "projects"))
    with open(os.path.join(store, "layout.yml"), "w", encoding="utf-8") as f:
        f.write("layout: labels\n")
    os.makedirs(os.path.join(store, "pages"))
    with open(os.path.join(store, "pages", "p1.md"), "w", encoding="utf-8") as f:
        f.write("---\nname: p1\ndescription: a page\ntype: project\n"
                "labels: [repo:myproj]\n---\n\nbody\n")
    return env


def test_flat_store_compiles_view_and_links_it(flat_env):
    status, msg = mi.link_project_memory(
        flat_env["store"], flat_env["claude_projects"], flat_env["harnesses"],
        flat_env["reg"], dry_run=False)
    assert status == "changed"
    view = os.path.join(flat_env["store"], "views", "myproj")
    assert os.path.realpath(_link_path(flat_env)) == os.path.realpath(view)
    assert os.path.isfile(os.path.join(view, "MEMORY.md"))
    assert os.path.isfile(os.path.join(view, "STATE.md"))
    assert not os.path.exists(os.path.join(flat_env["store"], "state", "myproj.md"))
    assert not os.path.exists(os.path.join(flat_env["store"], "projects"))


def test_flat_store_dry_run_compiles_nothing(flat_env):
    status, msg = mi.link_project_memory(
        flat_env["store"], flat_env["claude_projects"], flat_env["harnesses"],
        flat_env["reg"], dry_run=True)
    assert status == "changed"
    assert "would compile view 'myproj'" in msg
    assert not os.path.exists(os.path.join(flat_env["store"], "views"))
    assert not os.path.exists(_link_path(flat_env))


def test_flat_store_repoints_a_link_left_on_projects(flat_env):
    # The ak47 case: migrate-to-labels leaves projects/<name>/ behind with the
    # old MEMORY.md, and the machine's link still points there.
    store = flat_env["store"]
    legacy = os.path.join(store, "projects", "myproj")
    os.makedirs(legacy)
    for f in ("MEMORY.md", "STATE.md"):
        with open(os.path.join(legacy, f), "w", encoding="utf-8") as fh:
            fh.write("# old\n")
    link = _link_path(flat_env)
    os.makedirs(os.path.dirname(link))
    os.symlink(legacy, link)

    status, msg = mi.link_project_memory(
        store, flat_env["claude_projects"], flat_env["harnesses"],
        flat_env["reg"], dry_run=False, assume_yes=True)
    assert status == "changed"
    assert os.path.realpath(link) == os.path.realpath(
        os.path.join(store, "views", "myproj"))


def test_flat_store_link_state_reports_linked(flat_env, monkeypatch):
    # #118: project_link_state compared the link against projects/<name>, so
    # every repo on a flat-pool store read as "unlinked" (SessionStart nag;
    # gaal's watch read it as "runs here skip memory").
    mi.link_project_memory(flat_env["store"], flat_env["claude_projects"],
                           flat_env["harnesses"], flat_env["reg"], dry_run=False)
    monkeypatch.setattr(mi, "detect_harnesses",
                        lambda: {"claude_code": "/fake/.claude/CLAUDE.md"})
    state, name = mi.project_link_state(flat_env["store"], flat_env["claude_projects"])
    assert (state, name) == ("linked", "myproj")


def test_flat_store_registry_records_view_links(flat_env):
    # #118: build_registry skipped any link outside projects/, so a flat-pool
    # store's registry lost every link-derived mapping.
    mi.link_project_memory(flat_env["store"], flat_env["claude_projects"],
                           flat_env["harnesses"], flat_env["reg"], dry_run=False)
    reg, _ = mi.build_registry(flat_env["store"], flat_env["claude_projects"])
    assert reg["map"].get(os.path.normpath(str(flat_env["root"]))) == "myproj"
