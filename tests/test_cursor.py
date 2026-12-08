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


def test_cursor_only_init_writes_only_hooks_to_cursor_dir_and_nothing_to_repo(
    tmp_path, monkeypatch
):
    custom = tmp_path / "custom cursor"
    home, repo, store = isolated(tmp_path, monkeypatch, cursor_config_dir=custom)
    mi.cmd_run(str(store), False, False, assume_yes=True)
    assert not (home / ".cursor").exists()
    assert (custom / "hooks.json").is_file()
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
        "project ready; hooks configured"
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


def test_cursor_init_wires_hooks_idempotently_and_preserves_user_entries(
    tmp_path, monkeypatch
):
    import memory_cursor

    home, _, store = isolated(tmp_path, monkeypatch)
    hooks_file = home / ".cursor" / "hooks.json"
    hooks_file.parent.mkdir(parents=True)
    user_start = {"type": "command", "command": "echo user-start"}
    user_stop = {"type": "command", "command": "echo user-stop"}
    stale_okfmem = {
        "type": "command",
        "command": "python3 /old/memory_cursor.py --event sessionStart --store /old",
    }
    hooks_file.write_text(
        json.dumps(
            {
                "version": 1,
                "hooks": {
                    "sessionStart": [user_start, stale_okfmem],
                    "stop": [user_stop],
                },
            }
        ),
        encoding="utf-8",
    )

    mi.cmd_run(str(store), False, False, assume_yes=True)
    data = json.loads(hooks_file.read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert data["hooks"]["stop"] == [user_stop]
    assert len(data["hooks"]["sessionStart"]) == 2
    assert data["hooks"]["sessionStart"][0] == user_start
    assert memory_cursor.managed(data["hooks"]["sessionStart"][1])
    assert len(data["hooks"]["sessionEnd"]) == 1
    assert memory_cursor.managed(data["hooks"]["sessionEnd"][0])
    assert (home / ".cursor" / "hooks.json.okfmem-backup").is_file()
    assert memory_cursor.wire_hooks(str(store)) == "unchanged"


@pytest.mark.parametrize(
    "raw",
    [
        "{not json",
        "[]",
        json.dumps({"hooks": []}),
        json.dumps({"hooks": {"sessionStart": "bad"}}),
    ],
)
def test_cursor_invalid_hooks_json_left_untouched(tmp_path, monkeypatch, raw):
    import memory_cursor

    home, _, store = isolated(tmp_path, monkeypatch)
    hooks_file = home / ".cursor" / "hooks.json"
    hooks_file.parent.mkdir(parents=True)
    hooks_file.write_text(raw, encoding="utf-8")
    res = memory_cursor.wire_hooks(str(store))
    assert "invalid" in res and "untouched" in res
    assert hooks_file.read_text(encoding="utf-8") == raw


def test_cursor_unreadable_hooks_json_left_untouched(tmp_path, monkeypatch):
    import builtins
    import memory_cursor

    home, _, store = isolated(tmp_path, monkeypatch)
    hooks_file = home / ".cursor" / "hooks.json"
    hooks_file.parent.mkdir(parents=True)
    hooks_file.write_text('{"version": 1, "hooks": {}}\n', encoding="utf-8")
    real_open = builtins.open

    def fail_open(path, *args, **kwargs):
        if str(path) == str(hooks_file):
            raise PermissionError("denied")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fail_open)
    res = memory_cursor.wire_hooks(str(store))
    assert "unreadable" in res and "untouched" in res


def test_cursor_wire_hooks_windows_quoting(tmp_path, monkeypatch):
    import memory_cursor

    spaced = tmp_path / "cursor dir"
    _, _, store = isolated(tmp_path, monkeypatch, cursor_config_dir=spaced)
    monkeypatch.setattr(memory_cursor.os, "name", "nt")
    res = memory_cursor.wire_hooks(str(store))
    assert res == "configured (execution unverified)"
    data = json.loads((spaced / "hooks.json").read_text(encoding="utf-8"))
    entry = data["hooks"]["sessionStart"][0]
    assert memory_cursor.managed(entry)
    assert entry["command"] == subprocess.list2cmdline(
        [
            memory_cursor.sys.executable,
            memory_cursor.os.path.abspath(memory_cursor.__file__),
            "--event",
            "sessionStart",
            "--store",
            str(store),
        ]
    )


def test_cursor_session_start_injects_pointer_session_id_and_notice(
    tmp_path, monkeypatch, capsys
):
    import io
    import memory_cursor

    _, repo, store = isolated(tmp_path, monkeypatch)
    other_dir = tmp_path / "elsewhere"
    other_dir.mkdir()
    monkeypatch.chdir(other_dir)

    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["cwd"] = memory_cursor.os.getcwd()
        return subprocess.CompletedProcess(
            argv, 0, stdout="okfmem: failed save notice\n", stderr=""
        )

    monkeypatch.setattr(memory_cursor.subprocess, "run", fake_run)
    monkeypatch.setattr(
        memory_cursor.sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "conversation_id": "c1",
                    "workspace_roots": [str(repo)],
                    "cursor_version": "x",
                }
            )
        ),
    )
    monkeypatch.setattr(
        "sys.argv",
        ["memory_cursor.py", "--event", "sessionStart", "--store", str(store)],
    )
    memory_cursor.main()
    out = capsys.readouterr().out
    parsed = json.loads(out)
    ctx = parsed["additional_context"]
    assert mi.pointer_text(str(store)) in ctx
    assert "c1" in ctx
    assert "okfmem: failed save notice" in ctx
    assert Path(seen["cwd"]) == repo
    assert "memory_pull.py" in seen["argv"][1]


def test_cursor_session_end_and_error_paths(tmp_path, monkeypatch, capsys):
    import io
    import memory_cursor

    _, _, store = isolated(tmp_path, monkeypatch)
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(memory_cursor.subprocess, "run", fake_run)
    monkeypatch.setattr(
        memory_cursor.sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "conversation_id": "c1",
                    "workspace_roots": [str(tmp_path / "missing-root")],
                    "cursor_version": "x",
                }
            )
        ),
    )
    monkeypatch.setattr(
        "sys.argv",
        ["memory_cursor.py", "--event", "sessionEnd", "--store", str(store)],
    )
    memory_cursor.main()
    assert len(calls) == 1
    assert "memory_consolidate.py" in calls[0][0][1]
    assert calls[0][1]["env"]["OKFMEM_NO_STATUS"] == "1"
    assert capsys.readouterr().out == ""

    # Bad JSON fails open with no output
    monkeypatch.setattr(memory_cursor.sys, "stdin", io.StringIO("{bad"))
    memory_cursor.main()
    assert capsys.readouterr().out == ""

    # Timeout fails open with no output
    def raise_timeout(*_a, **_kw):
        raise subprocess.TimeoutExpired("cmd", 110)

    monkeypatch.setattr(memory_cursor.subprocess, "run", raise_timeout)
    monkeypatch.setattr(memory_cursor.sys, "stdin", io.StringIO("{}"))
    memory_cursor.main()
    assert capsys.readouterr().out == ""

    # OKFMEM_INTERNAL=1 is a no-op
    monkeypatch.setenv("OKFMEM_INTERNAL", "1")
    called = []
    monkeypatch.setattr(
        memory_cursor.subprocess, "run", lambda *a, **kw: called.append(a)
    )
    memory_cursor.main()
    assert called == []


def test_upsert_pointer_matches_pointer_text_byte_for_byte(tmp_path):
    assert mi.pointer_text(None) == mi.POINTER_BLOCK
    target = tmp_path / "CLAUDE.md"
    store = tmp_path / "my store"
    mi.upsert_pointer(str(target), False, store=str(store))
    assert target.read_text(encoding="utf-8") == mi.pointer_text(str(store)) + "\n"


def test_cursor_payload_ignored_by_claude_stdin_hooks(tmp_path, monkeypatch):
    import io
    import memory_capture as mcap
    import memory_consolidate as mcon

    _, _, store = isolated(tmp_path, monkeypatch)
    transcript = tmp_path / "secret-transcript.jsonl"
    transcript.write_text('{"type":"user","message":{"content":"secret"}}\n')

    # memory_consolidate.py --stdin-hook
    monkeypatch.setattr(
        mcon.sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {"cursor_version": "1.0", "transcript_path": str(transcript)}
            )
        ),
    )

    class Args:
        transcript = None
        stdin_hook = True

    payload = mcon.read_hook_payload(Args())
    assert payload == {}
    assert mcon.load_transcript(Args(), payload) is None

    # memory_capture.py --stdin-hook
    monkeypatch.setattr(
        mcap.sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "cursor_version": "1.0",
                    "conversation_id": "c1",
                    "transcript_path": str(transcript),
                }
            )
        ),
    )

    class CapArgs:
        harness = None
        trigger = None
        catch_up = False

    rc = mcap.trigger_stdin_hook(CapArgs(), str(store))
    assert rc == 0
    cap_dir = Path(mcap.capture_dir(str(store)))
    assert not (cap_dir / "queue").exists()
    assert not (cap_dir / "ledger.json").exists()
    log_text = (cap_dir / "capture.log").read_text(encoding="utf-8")
    assert "stdin-hook: Cursor payload, nothing queued" in log_text


def test_cursor_uninstall_removes_only_okfmem_hooks(tmp_path, monkeypatch):
    home, _, store = isolated(tmp_path, monkeypatch)
    hooks_file = home / ".cursor" / "hooks.json"
    hooks_file.parent.mkdir(parents=True)
    user_entry = {"type": "command", "command": "echo keep-me"}
    hooks_file.write_text(
        json.dumps({"version": 1, "hooks": {"sessionStart": [user_entry]}}),
        encoding="utf-8",
    )
    mi.cmd_run(str(store), False, False, assume_yes=True)

    monkeypatch.setattr(mi.shutil, "which", lambda _name: None)
    monkeypatch.setattr("sys.argv", ["memory_uninstall.py", "--store", str(store)])
    mu.main()
    data = json.loads(hooks_file.read_text(encoding="utf-8"))
    assert data["hooks"]["sessionStart"] == [user_entry]
    assert "sessionEnd" not in data["hooks"]
    assert not (home / ".cursor" / "hooks.json.okfmem-backup").exists()


def test_cursor_uninstall_leaves_hooks_json_without_hooks_key_untouched(
    tmp_path, monkeypatch
):
    import memory_cursor

    home, _, store = isolated(tmp_path, monkeypatch)
    hooks_file = home / ".cursor" / "hooks.json"
    hooks_file.parent.mkdir(parents=True)
    hooks_file.write_text('{"version": 1}', encoding="utf-8")
    assert memory_cursor.wire_hooks(str(store), remove=True) == "unchanged"
    assert hooks_file.read_text(encoding="utf-8") == '{"version": 1}'
    assert not (home / ".cursor" / "hooks.json.okfmem-backup").exists()


def test_cursor_dry_run_uninstall_keeps_backup(tmp_path, monkeypatch):
    import memory_cursor

    home, _, store = isolated(tmp_path, monkeypatch)
    memory_cursor.wire_hooks(str(store))
    hooks_file = home / ".cursor" / "hooks.json"
    backup = home / ".cursor" / "hooks.json.okfmem-backup"
    backup.write_text("{}", encoding="utf-8")
    before = hooks_file.read_text(encoding="utf-8")
    assert memory_cursor.wire_hooks(str(store), dry_run=True, remove=True) == (
        "would remove"
    )
    assert backup.is_file()
    assert hooks_file.read_text(encoding="utf-8") == before
