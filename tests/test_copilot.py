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


def isolated(tmp_path, monkeypatch, binaries=("copilot",), copilot_home=None):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    if copilot_home is None:
        monkeypatch.delenv("COPILOT_HOME", raising=False)
    else:
        monkeypatch.setenv("COPILOT_HOME", str(copilot_home))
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


def instructions_path():
    return Path(mi.copilot_home()) / "copilot-instructions.md"


def test_copilot_home_defaults_to_dot_copilot(tmp_path, monkeypatch):
    home, _, _ = isolated(tmp_path, monkeypatch)
    assert Path(mi.copilot_home()) == home / ".copilot"
    assert mi.detect_harnesses()["copilot"] == str(home / ".copilot" / "copilot-instructions.md")


def test_empty_copilot_home_falls_back_to_dot_copilot_not_cwd(tmp_path, monkeypatch):
    home, repo, _ = isolated(tmp_path, monkeypatch)
    monkeypatch.setenv("COPILOT_HOME", "")
    assert Path(mi.copilot_home()) == home / ".copilot"
    assert mi.detect_harnesses()["copilot"] == str(home / ".copilot" / "copilot-instructions.md")
    assert mi.skill_dirs() == {"codex": str(home / ".agents" / "skills")}
    assert Path(repo) not in Path(mi.copilot_home()).parents


def test_copilot_only_init_writes_one_pointer_block_idempotently(tmp_path, monkeypatch, capsys):
    home, _, store = isolated(tmp_path, monkeypatch)
    path = instructions_path()
    path.parent.mkdir()
    path.write_text("Prefer short answers.\n", encoding="utf-8")
    mi.cmd_run(str(store), False, False, assume_yes=True)
    text = path.read_text(encoding="utf-8")
    assert text.startswith("Prefer short answers.\n")
    assert text.count(mi.MARKER_OPEN) == 1 and text.count(mi.MARKER_CLOSE) == 1
    assert str(store) in text
    assert not (home / ".claude").exists()
    capsys.readouterr()
    mi.cmd_run(str(store), False, False, assume_yes=True, verbose=True)
    assert path.read_text(encoding="utf-8") == text
    out = capsys.readouterr().out
    assert any("copilot" in line and "unchanged" in line for line in out.splitlines())


def test_copilot_home_unset_links_skills_only_into_agents_dir(tmp_path, monkeypatch):
    home, _, store = isolated(tmp_path, monkeypatch)
    assert mi.skill_dirs() == {"codex": str(home / ".agents" / "skills")}
    mi.cmd_run(str(store), False, False, assume_yes=True)
    for name in SKILLS:
        assert (home / ".agents" / "skills" / name / "SKILL.md").is_file()
    assert not (home / ".copilot" / "skills").exists()
    assert not (home / ".codex").exists()


def test_copilot_home_set_moves_pointer_and_adds_skill_links(tmp_path, monkeypatch):
    custom = tmp_path / "custom copilot"
    home, _, store = isolated(tmp_path, monkeypatch, copilot_home=custom)
    assert mi.detect_harnesses()["copilot"] == str(custom / "copilot-instructions.md")
    mi.cmd_run(str(store), False, False, assume_yes=True)
    assert mi.MARKER_OPEN in (custom / "copilot-instructions.md").read_text(encoding="utf-8")
    assert not (home / ".copilot").exists()
    for name in SKILLS:
        assert (custom / "skills" / name / "SKILL.md").is_file()
        assert (home / ".agents" / "skills" / name / "SKILL.md").is_file()


def _snapshot(root):
    return {
        p.relative_to(root).as_posix(): (
            p.read_bytes() if p.is_file() and not p.is_symlink() else None
        )
        for p in sorted(root.rglob("*"))
        if ".git" not in p.relative_to(root).parts
    }


def test_init_without_copilot_is_unchanged_by_copilot_support(tmp_path, monkeypatch, capsys):
    runs = []
    base = tmp_path / "run"
    for copilot_dir in (None, tmp_path / "stray copilot"):
        if base.exists():
            monkeypatch.chdir(tmp_path)
            shutil.rmtree(base)
        base.mkdir()
        home, _, store = isolated(
            base, monkeypatch, binaries=("codex",), copilot_home=copilot_dir
        )
        (home / ".claude").mkdir()
        (home / ".claude" / "CLAUDE.md").write_text("mine\n", encoding="utf-8")
        assert "copilot" not in mi.detect_harnesses()
        assert set(mi.skill_dirs()) == {"claude_code", "codex", "codex_legacy"}
        capsys.readouterr()
        mi.cmd_run(str(store), False, False, assume_yes=True, verbose=True)
        out = capsys.readouterr().out.replace(str(base), "<base>")
        assert "copilot" not in out.lower()
        assert not (home / ".copilot").exists()
        assert copilot_dir is None or not copilot_dir.exists()
        runs.append((out, _snapshot(home), _snapshot(store)))
    assert runs[0] == runs[1]


def test_copilot_dry_run_writes_nothing(tmp_path, monkeypatch):
    home, _, store = isolated(tmp_path, monkeypatch)
    mi.cmd_run(str(store), True, False)
    assert not (home / ".copilot").exists()
    assert not (home / ".agents").exists()
    assert list((store / "projects").iterdir()) == []


def test_copilot_non_tty_skips_pointer_and_skills_with_manual_command(tmp_path, monkeypatch, capsys):
    home, _, store = isolated(tmp_path, monkeypatch)
    mi.cmd_run(str(store), False, False)
    assert not (home / ".copilot").exists()
    assert not (home / ".agents").exists()
    assert "okfmem init --yes" in capsys.readouterr().out


def test_copilot_declined_prompt_skips_pointer_and_skills(tmp_path, monkeypatch, capsys):
    home, _, store = isolated(tmp_path, monkeypatch)

    class Tty:
        def isatty(self):
            return True

    monkeypatch.setattr(mi.sys, "stdin", Tty())
    monkeypatch.setattr("builtins.input", lambda _prompt="": "n")
    mi.cmd_run(str(store), False, False)
    assert not (home / ".copilot").exists()
    assert not (home / ".agents").exists()
    assert "okfmem init --yes" in capsys.readouterr().out


def test_copilot_only_registry_keeps_existing_mapping(tmp_path, monkeypatch):
    home, _, store = isolated(tmp_path, monkeypatch)
    other = home / "other repo"
    other.mkdir()
    (store / "registry.json").write_text(
        json.dumps({"map": {str(other): "other"}, "overrides": {}}), encoding="utf-8"
    )
    mi.cmd_run(str(store), False, False, assume_yes=True)
    reg = json.loads((store / "registry.json").read_text(encoding="utf-8"))
    assert reg["map"][str(other)] == "other"


def test_copilot_status_not_installed(tmp_path, monkeypatch, capsys):
    import memory_copilot

    _, _, store = isolated(tmp_path, monkeypatch, binaries=())
    assert memory_copilot.status(str(store)) == "not installed"
    mi.cmd_status(str(store))
    assert "Copilot: not installed" in capsys.readouterr().out


def test_copilot_status_reports_skills_instructions_and_project(tmp_path, monkeypatch, capsys):
    import memory_copilot

    _, _, store = isolated(tmp_path, monkeypatch)
    before = memory_copilot.status(str(store))
    assert before.startswith("skills missing; instructions missing (")
    assert "hooks not configured" in before
    mi.cmd_run(str(store), False, False, assume_yes=True)
    after = memory_copilot.status(str(store))
    assert after.startswith("skills available; instructions wired (")
    assert str(instructions_path()) in after
    assert "project ready" in after
    capsys.readouterr()
    mi.cmd_status(str(store))
    lines = capsys.readouterr().out.splitlines()
    codex_at = next(i for i, line in enumerate(lines) if line.startswith("Codex: "))
    assert lines[codex_at + 1] == "Copilot: " + after


def test_copilot_status_with_copilot_home_reads_skills_from_copilot_home(tmp_path, monkeypatch):
    import memory_copilot

    custom = tmp_path / "custom copilot"
    home, _, store = isolated(tmp_path, monkeypatch, copilot_home=custom)
    for name in SKILLS:
        skill = home / ".agents" / "skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(name, encoding="utf-8")
    assert memory_copilot.status(str(store)).startswith("skills missing;")
    for name in SKILLS:
        skill = custom / "skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(name, encoding="utf-8")
    assert memory_copilot.status(str(store)).startswith("skills available;")


def test_uninstall_removes_only_okfmem_copilot_wiring(tmp_path, monkeypatch):
    custom = tmp_path / "custom copilot"
    home, _, store = isolated(tmp_path, monkeypatch, copilot_home=custom)
    path = custom / "copilot-instructions.md"
    custom.mkdir()
    path.write_text("Prefer short answers.\n", encoding="utf-8")
    user_skill = custom / "skills" / "my-skill"
    user_skill.mkdir(parents=True)
    (user_skill / "SKILL.md").write_text("mine", encoding="utf-8")
    mi.cmd_run(str(store), False, False, assume_yes=True)
    assert mi.MARKER_OPEN in path.read_text(encoding="utf-8")
    assert (custom / "skills" / "okfmem-save" / "SKILL.md").is_file()

    monkeypatch.setattr(mi.shutil, "which", lambda _name: None)
    monkeypatch.setattr("sys.argv", ["memory_uninstall.py", "--store", str(store)])
    mu.main()
    text = path.read_text(encoding="utf-8")
    assert text.startswith("Prefer short answers.") and mi.MARKER_OPEN not in text
    assert (user_skill / "SKILL.md").read_text(encoding="utf-8") == "mine"
    for name in SKILLS:
        assert not (custom / "skills" / name).exists()
        assert not (home / ".agents" / "skills" / name).exists()
    assert (store / "projects").is_dir()


def test_uninstall_keeps_unrelated_link_in_copilot_skills(tmp_path, monkeypatch):
    custom = tmp_path / "custom copilot"
    isolated(tmp_path, monkeypatch, copilot_home=custom)
    dest = custom / "skills"
    dest.mkdir(parents=True)
    other = tmp_path / "user skill"
    other.mkdir()
    (dest / "okfmem").symlink_to(other, target_is_directory=True)
    mu.unlink_skills(False, include_codex=True)
    assert (dest / "okfmem").is_symlink()


def test_copilot_init_writes_hooks_json_and_preserves_other_hook_files(tmp_path, monkeypatch, capsys):
    import shlex

    custom = tmp_path / "custom copilot"
    _, _, store = isolated(tmp_path, monkeypatch, copilot_home=custom)
    hooks_dir = custom / "hooks"
    hooks_dir.mkdir(parents=True)
    other = hooks_dir / "other.json"
    other_body = '{"version": 1, "hooks": {}}\n'
    other.write_text(other_body, encoding="utf-8")

    mi.cmd_run(str(store), False, False, assume_yes=True)
    okfmem_hooks = hooks_dir / "okfmem.json"
    assert okfmem_hooks.is_file()
    assert sorted(p.name for p in hooks_dir.iterdir()) == ["okfmem.json", "other.json"]
    assert other.read_text(encoding="utf-8") == other_body

    data = json.loads(okfmem_hooks.read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert set(data["hooks"]) == {"sessionStart", "sessionEnd"}
    for event in ("sessionStart", "sessionEnd"):
        [entry] = data["hooks"][event]
        assert entry["type"] == "command"
        assert entry["timeoutSec"] == 120
        bash_argv = shlex.split(entry["bash"])
        assert "--event" in bash_argv and event in bash_argv
        assert "--store" in bash_argv and str(store) in bash_argv
        assert str(store) in entry["powershell"]

    capsys.readouterr()
    mi.cmd_run(str(store), False, False, assume_yes=True, verbose=True)
    out = capsys.readouterr().out
    assert any("Copilot hooks unchanged" in line for line in out.splitlines())
    assert sorted(p.name for p in hooks_dir.iterdir()) == ["okfmem.json", "other.json"]


def test_copilot_hooks_windows_quoting_handles_spaces(tmp_path, monkeypatch):
    import memory_copilot

    custom = tmp_path / "custom copilot"
    _, _, _ = isolated(tmp_path, monkeypatch, copilot_home=custom)
    spaced_store = tmp_path / "store with spaces"
    spaced_store.mkdir()
    action = memory_copilot.wire_hooks(str(spaced_store))
    assert action.startswith("configured")
    data = json.loads((custom / "hooks" / "okfmem.json").read_text(encoding="utf-8"))
    entry = data["hooks"]["sessionStart"][0]
    assert f'"{spaced_store}"' in entry["powershell"]


def test_copilot_session_start_injects_session_id_and_failed_save_notice(tmp_path, monkeypatch):
    import os

    _, repo, store = isolated(tmp_path, monkeypatch)
    queue_dir = store / ".okfmem" / "capture" / "jobs"
    queue_dir.mkdir(parents=True)
    (queue_dir / "req-1.json").write_text(
        json.dumps(
            {
                "request_id": "req-1",
                "project": repo.name,
                "created": "2026-12-08T00:00:00Z",
                "updated": "2026-12-08T00:00:00Z",
                "status": "failed",
                "focus": "save this",
                "error": "job budget exhausted",
            }
        ),
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if k != "OKFMEM_INTERNAL"}
    root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [
            mi.sys.executable,
            str(root / "memory_copilot.py"),
            "--event",
            "sessionStart",
            "--store",
            str(store),
        ],
        input=json.dumps({"sessionId": "abc", "cwd": str(repo), "source": "startup"}),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stderr == ""
    out = json.loads(proc.stdout)
    ctx = out["additionalContext"]
    assert "okfmem: this GitHub Copilot CLI session id is abc" in ctx
    assert "okfmem capture --retry req-1" in ctx


def test_copilot_session_end_runs_consolidate_and_handles_errors_silently(
    tmp_path, monkeypatch, capsys
):
    import io
    import memory_copilot

    _, repo, store = isolated(tmp_path, monkeypatch)
    monkeypatch.delenv("OKFMEM_INTERNAL", raising=False)
    calls = []

    def fake_run(argv, **kw):
        calls.append((argv, kw))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(memory_copilot.subprocess, "run", fake_run)
    monkeypatch.setattr(
        memory_copilot.sys,
        "argv",
        ["memory_copilot.py", "--event", "sessionEnd", "--store", str(store)],
    )
    monkeypatch.setattr(
        memory_copilot.sys,
        "stdin",
        io.StringIO(json.dumps({"sessionId": "abc", "cwd": str(repo), "reason": "exit"})),
    )
    memory_copilot.main()
    assert len(calls) == 1
    assert calls[0][0][1].endswith("memory_consolidate.py")
    assert calls[0][1]["env"]["OKFMEM_NO_STATUS"] == "1"

    for bad_input in ("not json", json.dumps({"cwd": str(tmp_path / "missing")}), "{}"):
        monkeypatch.setattr(memory_copilot.sys, "stdin", io.StringIO(bad_input))
        memory_copilot.main()

    def raise_timeout(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 110)

    monkeypatch.setattr(memory_copilot.subprocess, "run", raise_timeout)
    monkeypatch.setattr(
        memory_copilot.sys,
        "stdin",
        io.StringIO(json.dumps({"sessionId": "abc", "cwd": str(repo), "reason": "exit"})),
    )
    memory_copilot.main()
    captured = capsys.readouterr()
    assert captured.err == ""


def test_copilot_internal_env_makes_both_events_noop(tmp_path, monkeypatch, capsys):
    import io
    import memory_copilot

    _, repo, store = isolated(tmp_path, monkeypatch)
    monkeypatch.setenv("OKFMEM_INTERNAL", "1")
    called = []
    monkeypatch.setattr(memory_copilot.subprocess, "run", lambda *a, **kw: called.append(a))
    for event in ("sessionStart", "sessionEnd"):
        monkeypatch.setattr(
            memory_copilot.sys,
            "argv",
            ["memory_copilot.py", "--event", event, "--store", str(store)],
        )
        monkeypatch.setattr(
            memory_copilot.sys,
            "stdin",
            io.StringIO(json.dumps({"sessionId": "abc", "cwd": str(repo)})),
        )
        memory_copilot.main()
    assert called == []
    assert capsys.readouterr().out == ""


def test_copilot_uninstall_removes_only_pure_okfmem_hooks_json(tmp_path, monkeypatch, capsys):
    import memory_copilot

    custom = tmp_path / "custom copilot"
    _, _, store = isolated(tmp_path, monkeypatch, copilot_home=custom)
    mi.cmd_run(str(store), False, False, assume_yes=True)
    hooks_file = custom / "hooks" / "okfmem.json"
    other = custom / "hooks" / "other.json"
    other.write_text('{"version": 1, "hooks": {}}\n', encoding="utf-8")
    assert hooks_file.is_file()

    monkeypatch.setattr(mi.shutil, "which", lambda _name: None)
    monkeypatch.setattr("sys.argv", ["memory_uninstall.py", "--store", str(store)])
    mu.main()
    assert not hooks_file.exists()
    assert other.is_file()

    # Re-create with an extra user handler inside okfmem.json -> uninstall leaves it in place.
    monkeypatch.setattr(mi.shutil, "which", lambda name: "/bin/copilot" if name == "copilot" else None)
    mi.cmd_run(str(store), False, False, assume_yes=True)
    data = json.loads(hooks_file.read_text(encoding="utf-8"))
    data["hooks"]["sessionStart"].append({"type": "command", "bash": "echo user"})
    hooks_file.write_text(json.dumps(data), encoding="utf-8")

    capsys.readouterr()
    monkeypatch.setattr(mi.shutil, "which", lambda _name: None)
    monkeypatch.setattr("sys.argv", ["memory_uninstall.py", "--store", str(store)])
    mu.main()
    out = capsys.readouterr().out
    assert hooks_file.is_file()
    assert "Copilot hooks:" in out and "left untouched" in out


def test_copilot_status_reports_hooks_configured_or_not(tmp_path, monkeypatch):
    import memory_copilot

    _, _, store = isolated(tmp_path, monkeypatch)
    assert "hooks not configured" in memory_copilot.status(str(store))
    mi.cmd_run(str(store), False, False, assume_yes=True)
    after = memory_copilot.status(str(store))
    assert "hooks configured" in after
    assert "hooks not configured" not in after
