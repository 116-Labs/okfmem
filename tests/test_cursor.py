import json
import shutil
import subprocess
from pathlib import Path

import pytest

import memory_codex as mc
import memory_init as mi
import memory_uninstall as mu

pytestmark = pytest.mark.os_real

SKILLS = ("okfmem", "okfmem-save", "okfmem-curate", "okfmem-inbox")


def isolated(tmp_path, monkeypatch, binaries=("cursor-agent",), cursor_config_dir=None):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.delenv("COPILOT_HOME", raising=False)
    if cursor_config_dir is None:
        monkeypatch.delenv("CURSOR_CONFIG_DIR", raising=False)
    else:
        monkeypatch.setenv("CURSOR_CONFIG_DIR", str(cursor_config_dir))
    monkeypatch.setattr(
        mi.shutil, "which", lambda name: f"/bin/{name}" if name in binaries else None
    )
    monkeypatch.setattr(mc, "supported", lambda: True)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.chdir(repo)
    store = tmp_path / "store"
    (store / "projects").mkdir(parents=True)
    return home, repo, store


def _snapshot(root):
    return {
        p.relative_to(root).as_posix(): (
            p.read_bytes() if p.is_file() and not p.is_symlink() else None
        )
        for p in sorted(root.rglob("*"))
        if ".git" not in p.relative_to(root).parts
    }


def test_cursor_config_dir_defaults_to_dot_cursor(tmp_path, monkeypatch):
    home, repo, _ = isolated(tmp_path, monkeypatch)
    assert Path(mi.cursor_config_dir()) == home / ".cursor"
    monkeypatch.setenv("CURSOR_CONFIG_DIR", "")
    assert Path(mi.cursor_config_dir()) == home / ".cursor"
    assert Path(repo) not in Path(mi.cursor_config_dir()).parents


def test_cursor_config_dir_respects_env(tmp_path, monkeypatch):
    custom = tmp_path / "custom cursor"
    isolated(tmp_path, monkeypatch, cursor_config_dir=custom)
    assert Path(mi.cursor_config_dir()) == custom


def test_cursor_installed_checks_cursor_agent_on_path(tmp_path, monkeypatch):
    isolated(tmp_path, monkeypatch, binaries=("cursor-agent",))
    assert mi.cursor_installed() is True
    monkeypatch.setattr(mi.shutil, "which", lambda _name: None)
    assert mi.cursor_installed() is False


def test_cursor_only_init_links_skills_idempotently(tmp_path, monkeypatch, capsys):
    home, _, store = isolated(tmp_path, monkeypatch)
    assert mi.skill_dirs() == {"codex": str(home / ".agents" / "skills")}
    assert "cursor" not in mi.detect_harnesses()
    mi.cmd_run(str(store), False, False, assume_yes=True)
    for name in SKILLS:
        assert (home / ".agents" / "skills" / name / "SKILL.md").is_file()
    capsys.readouterr()
    mi.cmd_run(str(store), False, False, assume_yes=True, verbose=True)
    out = capsys.readouterr().out
    assert any("skills" in line and "all linked" in line for line in out.splitlines())


def test_cursor_only_init_writes_nothing_to_cursor_dir_or_repo(tmp_path, monkeypatch):
    custom = tmp_path / "custom cursor"
    home, repo, store = isolated(tmp_path, monkeypatch, cursor_config_dir=custom)
    mi.cmd_run(str(store), False, False, assume_yes=True)
    assert not (home / ".cursor").exists()
    assert not custom.exists()
    assert not (home / ".claude").exists()
    assert not (home / ".codex").exists()
    assert _snapshot(repo) == {}


def test_init_without_cursor_is_unchanged(tmp_path, monkeypatch, capsys):
    runs = []
    base = tmp_path / "run"
    for cursor_dir in (None, tmp_path / "stray cursor"):
        if base.exists():
            monkeypatch.chdir(tmp_path)
            shutil.rmtree(base)
        base.mkdir()
        home, _, store = isolated(
            base, monkeypatch, binaries=("codex",), cursor_config_dir=cursor_dir
        )
        (home / ".claude").mkdir()
        (home / ".claude" / "CLAUDE.md").write_text("mine\n", encoding="utf-8")
        assert set(mi.skill_dirs()) == {"claude_code", "codex", "codex_legacy"}
        capsys.readouterr()
        mi.cmd_run(str(store), False, False, assume_yes=True, verbose=True)
        out = capsys.readouterr().out.replace(str(base), "<base>")
        assert "cursor" not in out.lower()
        assert not (home / ".cursor").exists()
        assert cursor_dir is None or not cursor_dir.exists()
        runs.append((out, _snapshot(home), _snapshot(store)))
    assert runs[0] == runs[1]


def test_cursor_dry_run_writes_nothing(tmp_path, monkeypatch):
    home, _, store = isolated(tmp_path, monkeypatch)
    mi.cmd_run(str(store), True, False)
    assert not (home / ".cursor").exists()
    assert not (home / ".agents").exists()
    assert list((store / "projects").iterdir()) == []


def test_cursor_non_tty_skips_skills_with_manual_command(tmp_path, monkeypatch, capsys):
    home, _, store = isolated(tmp_path, monkeypatch)
    mi.cmd_run(str(store), False, False)
    assert not (home / ".cursor").exists()
    assert not (home / ".agents").exists()
    assert "okfmem init --yes" in capsys.readouterr().out


def test_cursor_declined_prompt_skips_skills(tmp_path, monkeypatch, capsys):
    home, _, store = isolated(tmp_path, monkeypatch)

    class Tty:
        def isatty(self):
            return True

    monkeypatch.setattr(mi.sys, "stdin", Tty())
    monkeypatch.setattr("builtins.input", lambda _prompt="": "n")
    mi.cmd_run(str(store), False, False)
    assert not (home / ".cursor").exists()
    assert not (home / ".agents").exists()
    assert "okfmem init --yes" in capsys.readouterr().out


def test_cursor_only_registry_keeps_existing_mapping(tmp_path, monkeypatch):
    home, _, store = isolated(tmp_path, monkeypatch)
    other = home / "other repo"
    other.mkdir()
    (store / "registry.json").write_text(
        json.dumps({"map": {str(other): "other"}, "overrides": {}}), encoding="utf-8"
    )
    mi.cmd_run(str(store), False, False, assume_yes=True)
    reg = json.loads((store / "registry.json").read_text(encoding="utf-8"))
    assert reg["map"][str(other)] == "other"


def test_cursor_status_not_installed(tmp_path, monkeypatch, capsys):
    import memory_cursor

    _, _, store = isolated(tmp_path, monkeypatch, binaries=())
    assert memory_cursor.status(str(store)) == "not installed"
    mi.cmd_status(str(store))
    assert "Cursor: not installed" in capsys.readouterr().out


def test_cursor_status_reports_skills_instructions_project_and_hooks(
    tmp_path, monkeypatch, capsys
):
    import memory_cursor

    _, _, store = isolated(tmp_path, monkeypatch)
    before = memory_cursor.status(str(store))
    assert before.startswith("skills missing; instructions via sessionStart hook; ")
    assert "hooks not configured" in before
    mi.cmd_run(str(store), False, False, assume_yes=True)
    after = memory_cursor.status(str(store))
    assert after == (
        "skills available; instructions via sessionStart hook; "
        "project ready; hooks not configured"
    )
    capsys.readouterr()
    mi.cmd_status(str(store))
    lines = capsys.readouterr().out.splitlines()
    codex_at = next(i for i, line in enumerate(lines) if line.startswith("Codex: "))
    assert lines[codex_at + 2] == "Cursor: " + after


def test_uninstall_removes_only_okfmem_cursor_skills(tmp_path, monkeypatch):
    home, _, store = isolated(tmp_path, monkeypatch)
    user_skill = home / ".agents" / "skills" / "my-skill"
    user_skill.mkdir(parents=True)
    (user_skill / "SKILL.md").write_text("mine", encoding="utf-8")
    mi.cmd_run(str(store), False, False, assume_yes=True)
    assert (home / ".agents" / "skills" / "okfmem-save" / "SKILL.md").is_file()

    monkeypatch.setattr(mi.shutil, "which", lambda _name: None)
    monkeypatch.setattr("sys.argv", ["memory_uninstall.py", "--store", str(store)])
    mu.main()
    assert (user_skill / "SKILL.md").read_text(encoding="utf-8") == "mine"
    for name in SKILLS:
        assert not (home / ".agents" / "skills" / name).exists()
    assert (store / "projects").is_dir()


def test_uninstall_keeps_unrelated_link_in_agents_skills(tmp_path, monkeypatch):
    home, _, _ = isolated(tmp_path, monkeypatch)
    dest = home / ".agents" / "skills"
    dest.mkdir(parents=True)
    other = tmp_path / "user skill"
    other.mkdir()
    (dest / "okfmem").symlink_to(other, target_is_directory=True)
    mu.unlink_skills(False, include_codex=True)
    assert (dest / "okfmem").is_symlink()
