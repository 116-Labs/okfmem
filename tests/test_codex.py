import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import memory_codex as mc
import memory_init as mi
from plugins import memory_distill, memory_search
from plugins.adapters import codex

pytestmark = pytest.mark.os_real


def isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(home / "custom codex"))
    monkeypatch.setattr(
        mi.shutil, "which", lambda name: "/bin/codex" if name == "codex" else None
    )
    monkeypatch.setattr(mc, "supported", lambda: True)
    repo = tmp_path / "repo with spaces"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.chdir(repo)
    store = tmp_path / "private store"
    (store / "projects").mkdir(parents=True)
    return home, repo, store


def test_codex_only_init_idempotent(tmp_path, monkeypatch):
    home, repo, store = isolated(tmp_path, monkeypatch)
    override = Path(mi.codex_home()) / "AGENTS.override.md"
    override.parent.mkdir()
    override.write_text("My preferences\n")
    (store / "registry.json").write_text(
        json.dumps({"map": {}, "overrides": {str(repo): "renamed"}})
    )
    mi.cmd_run(str(store), False, False, assume_yes=True)
    resolved = mi.resolve_project(str(store))
    assert resolved["state"] == "ready" and resolved["project"] == "renamed"
    assert not (home / ".claude").exists()
    assert override.read_text().startswith("My preferences\n")
    assert str(store) in override.read_text()
    before = override.read_text()
    mi.cmd_run(str(store), False, False, assume_yes=True)
    assert override.read_text() == before
    assert mi.project_link_state(str(store))[0] == "no-claude"
    assert (home / ".agents/skills/okfmem-save").is_symlink()


def test_codex_init_keeps_registered_local_root_that_is_gone(tmp_path, monkeypatch):
    home, _, store = isolated(tmp_path, monkeypatch)
    Path(mi.codex_home()).mkdir(parents=True, exist_ok=True)
    kept = home / "kept"
    kept.mkdir()
    gone = str(home / "gone")
    (store / "registry.json").write_text(
        json.dumps({"map": {gone: "gone", str(kept): "kept"}, "overrides": {}})
    )
    mi.cmd_run(str(store), False, False, assume_yes=True)
    reg = json.loads((store / "registry.json").read_text())
    assert reg["map"][gone] == "gone"
    assert reg["map"][str(kept)] == "kept"


def test_dry_run_and_decline(tmp_path, monkeypatch, capsys):
    _home, _repo, store = isolated(tmp_path, monkeypatch)
    mi.cmd_run(str(store), True, False)
    assert not Path(mi.codex_home()).exists()
    assert list((store / "projects").iterdir()) == []
    mi.cmd_run(str(store), False, False)
    assert not Path(mi.codex_home()).exists()
    assert mi.resolve_project(str(store))["state"] == "ready"
    assert "okfmem init --yes" in capsys.readouterr().out


def test_hook_preservation_and_teardown(tmp_path, monkeypatch):
    isolated(tmp_path, monkeypatch)
    path = Path(mi.codex_home()) / "hooks.json"
    path.parent.mkdir()
    other = {"hooks": [{"type": "command", "command": "echo unrelated"}]}
    path.write_text(json.dumps({"extra": True, "hooks": {"Stop": [other]}}))
    mc.wire_hooks("/tmp/store with spaces")
    data = json.loads(path.read_text())
    assert data["extra"] and data["hooks"]["Stop"][0] == other
    assert mc.wire_hooks("/tmp/store with spaces") == "unchanged"
    mc.wire_hooks("/tmp/store with spaces", remove=True)
    assert json.loads(path.read_text())["hooks"] == {"Stop": [other]}


def test_codex_rollouts(tmp_path, monkeypatch):
    _, repo, store = isolated(tmp_path, monkeypatch)
    (store / "registry.json").write_text(
        json.dumps({"overrides": {str(repo): "mapped"}})
    )
    records = [
        {
            "type": "session_meta",
            "payload": {"id": "synthetic-session", "cwd": str(repo)},
        },
        {
            "timestamp": "2026-01-01",
            "type": "response_item",
            "payload": {
                "type": "message",
                "id": "u1",
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "hello sk-abcdefghijklmnopqrstuv"}
                ],
            },
        },
        {
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "hello duplicate"},
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "call_id": "tool1",
                "name": "exec_command",
                "arguments": '{"command":"git status"}',
            },
        },
        {
            "type": "response_item",
            "payload": {"type": "function_call_output", "output": "PRIVATE TOOL BODY"},
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "answer"}],
            },
        },
    ]
    path = tmp_path / "sessions" / "rollout.jsonl"
    path.parent.mkdir()
    path.write_text(
        "\n".join(json.dumps(r) for r in records + [records[1], [], {"payload": []}])
        + "\nmalformed"
    )
    turns = list(codex.iter_turns(path.parent, store=str(store)))
    assert len(turns) == 3
    assert all(
        t["project"] == "mapped" and t["session_id"] == "synthetic-session"
        for t in turns
    )
    assert "REDACTED" in turns[0]["text"]
    assert "PRIVATE" not in str(turns)
    assert list(codex.iter_turns(tmp_path / "missing")) == []
    assert list(codex.iter_turns(path.parent, project="other")) == []


def test_hook_boundary_ignores_transcript(tmp_path, monkeypatch):
    import io

    calls = []
    monkeypatch.setattr(
        mc.sys, "argv", ["memory_codex.py", "--event", "Stop", "--store", str(tmp_path)]
    )
    monkeypatch.setattr(
        mc.sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {"cwd": str(tmp_path), "transcript_path": "/never/read/private.jsonl"}
            )
        ),
    )
    monkeypatch.setattr(
        mc.subprocess, "run", lambda argv, **kw: calls.append((argv, kw))
    )
    mc.main()
    assert len(calls) == 1
    assert "memory_consolidate.py" in calls[0][0][1]
    assert "--stdin-hook" not in calls[0][0] and "--transcript" not in calls[0][0]


def test_unsupported_and_absent_uninstall(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "not created"))
    monkeypatch.setattr(mc, "supported", lambda: False)
    assert "unsupported" in mc.wire_hooks(str(tmp_path))
    assert mc.wire_hooks(str(tmp_path), remove=True) == "absent"
    assert not Path(mi.codex_home()).exists()


def test_resolve_worktree_identity(tmp_path, monkeypatch):
    _, repo, store = isolated(tmp_path, monkeypatch)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "seed",
        ],
        check=True,
    )
    wt = tmp_path / "worktree"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-qb", "branch", str(wt)],
        check=True,
    )
    assert mi.resolve_project(str(store), str(wt))["root"] == str(repo)


def test_search_and_distill_corpus_include_codex(tmp_path, monkeypatch):
    _, repo, store = isolated(tmp_path, monkeypatch)
    from plugins import memory_distill, memory_search

    root = tmp_path / "history"
    root.mkdir()
    (root / "rollout.jsonl").write_text(
        "\n".join(
            json.dumps(record)
            for record in [
                {"type": "session_meta", "payload": {"id": "test", "cwd": str(repo)}},
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "synthetic knowledge phrase",
                            }
                        ],
                    },
                },
            ]
        )
    )
    assert (
        next(
            iter(
                memory_search._all_turns(
                    str(tmp_path / "none"),
                    str(tmp_path / "none"),
                    str(root),
                    str(store),
                )
            )
        )["harness"]
        == "codex"
    )
    assert (
        next(
            iter(
                memory_distill.iter_corpus(
                    str(tmp_path / "none"),
                    str(tmp_path / "none"),
                    codex_root=str(root),
                    store=str(store),
                )
            )
        )["project"]
        == repo.name
    )


def test_uninstall_preserves_unrelated_codex_link(tmp_path, monkeypatch):
    home, _, _ = isolated(tmp_path, monkeypatch)
    import memory_uninstall as mu

    dest = home / ".agents" / "skills"
    dest.mkdir(parents=True)
    other = tmp_path / "user skill"
    other.mkdir()
    (dest / "okfmem").symlink_to(other)
    mu.unlink_skills(False, include_codex=True)
    assert (dest / "okfmem").is_symlink()


def test_cleanup_without_codex_binary(tmp_path, monkeypatch):
    home, _, store = isolated(tmp_path, monkeypatch)
    mi.cmd_run(str(store), False, False, assume_yes=True)
    import memory_uninstall as mu

    monkeypatch.setattr(mi.shutil, "which", lambda _: None)
    instructions = Path(mi.codex_home()) / "AGENTS.md"
    assert mu.remove_pointer(str(instructions), False) == "removed"
    mu.unlink_skills(False, include_codex=True)
    assert not (home / ".agents/skills/okfmem-save").exists()
    assert not (Path(mi.codex_home()) / "skills/okfmem-save").exists()
    assert mc.wire_hooks(str(store), remove=True) == "removed"
    assert (store / "projects").is_dir()


def test_codex_maintenance_preserves_claude_status(tmp_path, monkeypatch):
    import io
    from datetime import date
    from types import SimpleNamespace

    import memory_consolidate as consolidate

    _home, _, store = isolated(tmp_path, monkeypatch)
    badge = Path(consolidate.status_file_path())
    badge.parent.mkdir()
    badge.write_text("saved")
    trail = store / ".session-trail.md"
    trail.write_text("existing Claude session trail")
    monkeypatch.setattr(
        mc.sys, "argv", ["memory_codex.py", "--event", "Stop", "--store", str(store)]
    )
    monkeypatch.setattr(
        mc.sys,
        "stdin",
        io.StringIO(
            json.dumps({"cwd": str(tmp_path), "transcript_path": "/never/read"})
        ),
    )

    def child(argv, **kw):
        assert kw["env"]["OKFMEM_NO_STATUS"] == "1"
        with monkeypatch.context() as child_env:
            child_env.setenv("OKFMEM_NO_STATUS", kw["env"]["OKFMEM_NO_STATUS"])
            consolidate.update_statusline(
                SimpleNamespace(transcript=None, stdin_hook=False, dry_run=False),
                str(store),
                date(2026, 1, 1),
            )

    monkeypatch.setattr(mc.subprocess, "run", child)
    mc.main()
    assert badge.read_text() == "saved"
    assert trail.read_text() == "existing Claude session trail"


def test_codex_exec_cmd_signature(tmp_path):
    path = tmp_path / "rollout.jsonl"
    path.write_text(
        json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "exec_command",
                    "arguments": json.dumps({"cmd": "git status"}),
                },
            }
        )
    )
    assert next(iter(codex.extract_file(path)))["text"] == "git status"


def test_codex_status_skills_available_matches_shipped_skills(tmp_path, monkeypatch):
    home, _, store = isolated(tmp_path, monkeypatch)
    engine = Path(mc.__file__).parent / "skills"
    shipped = sorted(p.parent.name for p in engine.glob("*/SKILL.md"))
    dest = home / ".agents" / "skills"
    for name in shipped:
        (dest / name).mkdir(parents=True)
        (dest / name / "SKILL.md").write_text("x")
    assert "skills available" in mc.status(str(store))
    (dest / shipped[0] / "SKILL.md").unlink()
    assert "skills missing" in mc.status(str(store))


def test_retire_skill_entry_through_linked_engine_path(tmp_path):
    # The engine is reached through a directory link (a junction on Windows
    # without symlink rights), as in a pool checkout under a junctioned
    # cache dir. The retired skill's target is gone, so the installed link
    # dangles, and it must still be recognized as okfmem's and removed.
    real = tmp_path / "real"
    (real / "skills").mkdir(parents=True)
    alias = tmp_path / "alias"
    mi._make_link(str(real), str(alias))
    engine = alias / "skills"
    dest = tmp_path / "dest"
    dest.mkdir()
    link = dest / "okfmem-reindex"
    link.symlink_to(engine / "okfmem-reindex", target_is_directory=True)
    assert mi._retire_skill_entry(str(link), str(engine), False) == "retire"
    assert not link.is_symlink()


def test_strip_extended_prefix_maps_unc_and_drive_targets():
    assert mi._strip_extended_prefix("\\\\?\\UNC\\srv\\share\\x") == "\\\\srv\\share\\x"
    assert mi._strip_extended_prefix("\\\\?\\C:\\x") == "C:\\x"
    assert mi._strip_extended_prefix("rel\\x") == "rel\\x"


def test_link_skills_retires_managed_okfmem_reindex_entries(tmp_path, monkeypatch):
    home, _, _ = isolated(tmp_path, monkeypatch)
    import memory_uninstall as mu

    engine = Path(mi.__file__).parent / "skills"
    dest = home / ".agents" / "skills"
    dest.mkdir(parents=True)
    monkeypatch.setattr(mi, "skill_dirs", lambda: {"codex": str(dest)})
    (dest / "okfmem-reindex").symlink_to(engine / "okfmem-reindex")
    mi.link_skills(False)
    assert not (dest / "okfmem-reindex").is_symlink()

    copy = dest / "okfmem-reindex"
    copy.mkdir()
    (copy / mi.MANAGED_COPY_MARKER).write_text(str(engine / "okfmem-reindex"))
    mu.unlink_skills(False, include_codex=True)
    assert not copy.exists()

    real = dest / "okfmem-reindex"
    real.mkdir()
    (real / "SKILL.md").write_text("mine")
    mi.link_skills(False)
    assert (real / "SKILL.md").read_text() == "mine"


def _write_codex_rollout(path: Path, session_id: str, cwd: str, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {"type": "session_meta", "payload": {"id": session_id, "cwd": cwd}},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": text}],
            },
        },
    ]
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")


def _write_claude_transcript(path: Path, session_id: str, cwd: str, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "type": "user",
        "sessionId": session_id,
        "cwd": cwd,
        "message": {"role": "user", "content": text},
    }
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")


def test_unreadable_codex_rollout_is_skipped_on_index_and_distill(
    tmp_path, monkeypatch, capsys
):
    db = tmp_path / "sessions.db"
    store = tmp_path / "store"
    store.mkdir()
    root = tmp_path / "codex"
    locked = root / "2026" / "locked.jsonl"
    _write_codex_rollout(locked, "cx-locked", str(tmp_path), "lockedcodex text")
    _write_codex_rollout(
        root / "2026" / "open.jsonl", "cx-open", str(tmp_path), "readablecodex text"
    )

    real_extract = memory_search.codex._extract_file

    def fake_extract(harness, path):
        if Path(path).name == "locked.jsonl":
            raise PermissionError(13, "Permission denied", str(path))
        return real_extract(harness, path)

    monkeypatch.setattr(memory_search.codex, "_extract_file", fake_extract)
    assert list(memory_search.codex.extract_file(locked)) == []

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "okfmem search",
            "index",
            "--codex-root",
            str(root),
            "--claude-root",
            str(tmp_path / "none"),
            "--agy-path",
            str(tmp_path / "none"),
            "--copilot-root",
            str(tmp_path / "none"),
            "--store",
            str(store),
            "--db",
            str(db),
        ],
    )
    memory_search.main()
    captured = capsys.readouterr()
    assert "indexed 1 turns" in captured.out

    con = sqlite3.connect(db)
    texts = [t for (t,) in con.execute("SELECT text FROM turns").fetchall()]
    con.close()
    assert any("readablecodex" in t for t in texts)
    assert not any("lockedcodex" in t for t in texts)

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "okfmem distill",
            "--store",
            str(store),
            "--codex-root",
            str(root),
            "--claude-root",
            str(tmp_path / "none"),
            "--copilot-root",
            str(tmp_path / "none"),
            "--agy-path",
            str(tmp_path / "none"),
            "--min-sessions",
            "1",
            "--all-projects",
        ],
    )
    memory_distill.main()
    assert "okfmem distill" in capsys.readouterr().out


def test_unreadable_claude_transcript_is_skipped_on_index_and_distill(
    tmp_path, monkeypatch, capsys
):
    db = tmp_path / "sessions.db"
    store = tmp_path / "store"
    store.mkdir()
    root = tmp_path / "claude"
    locked = root / "-tmp-proj" / "locked.jsonl"
    _write_claude_transcript(locked, "cl-locked", str(tmp_path), "lockedclaude text")
    _write_claude_transcript(
        root / "-tmp-proj" / "open.jsonl", "cl-open", str(tmp_path), "readableclaude text"
    )

    real_extract = memory_search.claude_code._extract_file

    def fake_extract(harness, path):
        if Path(path).name == "locked.jsonl":
            raise PermissionError(13, "Permission denied", str(path))
        return real_extract(harness, path)

    monkeypatch.setattr(memory_search.claude_code, "_extract_file", fake_extract)
    assert list(memory_search.claude_code.extract_file(locked)) == []

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "okfmem search",
            "index",
            "--claude-root",
            str(root),
            "--codex-root",
            str(tmp_path / "none"),
            "--agy-path",
            str(tmp_path / "none"),
            "--copilot-root",
            str(tmp_path / "none"),
            "--store",
            str(store),
            "--db",
            str(db),
        ],
    )
    memory_search.main()
    captured = capsys.readouterr()
    assert "indexed 1 turns" in captured.out

    con = sqlite3.connect(db)
    texts = [t for (t,) in con.execute("SELECT text FROM turns").fetchall()]
    con.close()
    assert any("readableclaude" in t for t in texts)
    assert not any("lockedclaude" in t for t in texts)

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "okfmem distill",
            "--store",
            str(store),
            "--claude-root",
            str(root),
            "--codex-root",
            str(tmp_path / "none"),
            "--copilot-root",
            str(tmp_path / "none"),
            "--agy-path",
            str(tmp_path / "none"),
            "--min-sessions",
            "1",
            "--all-projects",
        ],
    )
    memory_distill.main()
    assert "okfmem distill" in capsys.readouterr().out


def test_unreadable_agy_history_is_skipped_on_index_and_distill(
    tmp_path, monkeypatch, capsys
):
    db = tmp_path / "sessions.db"
    store = tmp_path / "store"
    store.mkdir()
    root = tmp_path / "codex"
    _write_codex_rollout(
        root / "2026" / "open.jsonl", "cx-open", str(tmp_path), "readablecodex text"
    )
    history = tmp_path / "agy" / "history.jsonl"
    history.parent.mkdir()
    history.write_text(
        json.dumps(
            {
                "conversationId": "ag-locked",
                "display": "lockedagy text",
                "timestamp": 1,
                "workspace": str(tmp_path),
            }
        )
        + "\n",
        encoding="utf-8",
    )

    def fake_open(path, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(memory_search.agy, "open", fake_open, raising=False)
    assert list(memory_search.agy.iter_turns(str(history))) == []

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "okfmem search",
            "index",
            "--codex-root",
            str(root),
            "--claude-root",
            str(tmp_path / "none"),
            "--agy-path",
            str(history),
            "--copilot-root",
            str(tmp_path / "none"),
            "--store",
            str(store),
            "--db",
            str(db),
        ],
    )
    memory_search.main()
    assert "indexed 1 turns" in capsys.readouterr().out

    con = sqlite3.connect(db)
    texts = [t for (t,) in con.execute("SELECT text FROM turns").fetchall()]
    con.close()
    assert any("readablecodex" in t for t in texts)
    assert not any("lockedagy" in t for t in texts)

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "okfmem distill",
            "--store",
            str(store),
            "--codex-root",
            str(root),
            "--claude-root",
            str(tmp_path / "none"),
            "--copilot-root",
            str(tmp_path / "none"),
            "--agy-path",
            str(history),
            "--min-sessions",
            "1",
            "--all-projects",
        ],
    )
    memory_distill.main()
    assert "okfmem distill" in capsys.readouterr().out


def test_unreadable_claude_project_dir_or_root_is_skipped_by_iter_turns(
    tmp_path, monkeypatch
):
    adapter = memory_search.claude_code
    root = tmp_path / "claude"
    _write_claude_transcript(
        root / "-tmp-locked" / "s.jsonl", "cl-locked", str(tmp_path), "lockedproj text"
    )
    _write_claude_transcript(
        root / "-tmp-open" / "s.jsonl", "cl-open", str(tmp_path), "readableproj text"
    )
    real_listdir = adapter.os.listdir
    locked_paths = {str(root / "-tmp-locked")}

    def fake_listdir(path="."):
        if str(path) in locked_paths:
            raise PermissionError(13, "Permission denied", str(path))
        return real_listdir(path)

    monkeypatch.setattr(adapter.os, "listdir", fake_listdir)
    texts = [t["text"] for t in adapter.iter_turns(str(root))]
    assert any("readableproj" in t for t in texts)
    assert not any("lockedproj" in t for t in texts)

    locked_paths.add(str(root))
    assert list(adapter.iter_turns(str(root))) == []
