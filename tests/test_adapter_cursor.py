import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import memory_init as mi
from plugins import memory_distill, memory_search
from plugins.adapters import cursor

FIXTURE_INTERACTIVE = Path(__file__).parent / "fixtures" / "cursor" / "transcript-interactive.jsonl"
SESSION_ID = "6adb0540-cc5b-45a7-b634-29b9d55d2d9b"


def _slug_for(path: Path) -> str:
    return mi.encode_root(str(path)).lstrip("-")


def _write_cursor_session(
    projects_root: Path,
    slug: str,
    session_id: str,
    text: str,
    *,
    tool_result_secret: str | None = None,
) -> Path:
    transcript = (
        projects_root / slug / "agent-transcripts" / session_id / f"{session_id}.jsonl"
    )
    transcript.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {
            "role": "user",
            "message": {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "<timestamp>Monday, Dec 7, 2026, 9:35 PM (UTC-8)</timestamp>\n"
                            f"<user_query>\n{text}\n</user_query>"
                        ),
                    }
                ]
            },
        },
        {
            "role": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": "Checked the workspace."},
                    {
                        "type": "tool_use",
                        "name": "Shell",
                        "input": {"command": "ls", "working_directory": "/tmp/demo"},
                    },
                ]
            },
        },
    ]
    if tool_result_secret:
        records.append(
            {
                "role": "user",
                "message": {
                    "content": [
                        {"type": "tool_result", "content": tool_result_secret},
                    ]
                },
            }
        )
    transcript.write_text(
        "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
    )
    return transcript


def test_index_and_search_cursor_fixture(tmp_path, monkeypatch, capsys):
    db = tmp_path / "sessions.db"
    store = tmp_path / "store"
    store.mkdir()

    projects_root = tmp_path / "projects"
    transcript = (
        projects_root
        / "Users-you-demo-repo"
        / "agent-transcripts"
        / SESSION_ID
        / f"{SESSION_ID}.jsonl"
    )
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_bytes(FIXTURE_INTERACTIVE.read_bytes())

    _write_cursor_session(
        projects_root,
        "Users-you-secret-repo",
        "sess-secret",
        "checking tool result redaction",
        tool_result_secret="CURSOR_TOOL_RESULT_SECRET_BODY",
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "okfmem search",
            "index",
            "--cursor-root",
            str(projects_root),
            "--claude-root",
            str(tmp_path / "none"),
            "--agy-path",
            str(tmp_path / "none"),
            "--codex-root",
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
    out = capsys.readouterr().out
    assert "indexed 11 turns" in out

    con = sqlite3.connect(db)
    rows = con.execute("SELECT harness, role FROM turns").fetchall()
    con.close()
    assert rows
    assert all(h == "cursor" for h, _ in rows)
    assert {r for _, r in rows} == {"user", "assistant", "tool"}

    monkeypatch.setattr(
        sys,
        "argv",
        ["okfmem search", "search", "alpha", "--harness", "cursor", "--db", str(db)],
    )
    memory_search.main()
    cursor_out = capsys.readouterr().out
    assert "cursor:" in cursor_out
    assert "alpha" in cursor_out

    monkeypatch.setattr(
        sys,
        "argv",
        ["okfmem search", "search", "alpha", "--harness", "codex", "--db", str(db)],
    )
    memory_search.main()
    codex_out = capsys.readouterr().out
    assert "no hits." in codex_out

    monkeypatch.setattr(
        sys,
        "argv",
        ["okfmem search", "search", "CURSOR_TOOL_RESULT_SECRET_BODY", "--db", str(db)],
    )
    memory_search.main()
    assert "no hits." in capsys.readouterr().out


def test_cursor_cwd_maps_to_registry_project(tmp_path):
    repo = tmp_path / "sample-cursor-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    store = tmp_path / "store"
    (store / "projects").mkdir(parents=True)
    (store / "registry.json").write_text(
        json.dumps({"map": {}, "overrides": {str(repo): "mapped-cursor-proj"}}),
        encoding="utf-8",
    )

    projects_root = tmp_path / "projects"
    _write_cursor_session(
        projects_root, _slug_for(repo), "sess-1", "hello mapped cursor project"
    )
    turns = list(cursor.iter_turns(root=projects_root, store=str(store)))
    assert len(turns) == 3
    assert all(t["harness"] == "cursor" for t in turns)
    assert all(t["project"] == "mapped-cursor-proj" for t in turns)


def test_missing_cursor_root_indexes_nothing_without_error(tmp_path, monkeypatch, capsys):
    db = tmp_path / "sessions.db"
    store = tmp_path / "store"
    store.mkdir()

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "okfmem search",
            "index",
            "--cursor-root",
            str(tmp_path / "missing-cursor"),
            "--claude-root",
            str(tmp_path / "none"),
            "--agy-path",
            str(tmp_path / "none"),
            "--codex-root",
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
    assert "indexed 0 turns" in captured.out
    assert captured.err == ""


def test_unreadable_cursor_session_is_skipped_and_readable_one_indexed(
    tmp_path, monkeypatch, capsys
):
    db = tmp_path / "sessions.db"
    store = tmp_path / "store"
    store.mkdir()
    projects_root = tmp_path / "projects"
    _write_cursor_session(projects_root, "proj-a", "sess-locked", "lockedzebra text")
    _write_cursor_session(projects_root, "proj-a", "sess-open", "readablegiraffe text")

    real_extract = memory_search.cursor._extract_file

    def fake_extract(harness, path):
        if Path(path).stem == "sess-locked":
            raise PermissionError(13, "Permission denied", str(path))
        return real_extract(harness, path)

    monkeypatch.setattr(memory_search.cursor, "_extract_file", fake_extract)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "okfmem search",
            "index",
            "--cursor-root",
            str(projects_root),
            "--claude-root",
            str(tmp_path / "none"),
            "--agy-path",
            str(tmp_path / "none"),
            "--codex-root",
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
    assert "indexed 3 turns" in captured.out
    assert captured.err == ""

    con = sqlite3.connect(db)
    texts = [t for (t,) in con.execute("SELECT text FROM turns").fetchall()]
    con.close()
    assert any("readablegiraffe" in t for t in texts)
    assert not any("lockedzebra" in t for t in texts)


def test_distill_includes_cursor_turns(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "cursor-distill-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    store = tmp_path / "store"
    (store / "projects" / repo.name).mkdir(parents=True)
    (store / "registry.json").write_text(
        json.dumps({"map": {str(repo): repo.name}, "overrides": {}}),
        encoding="utf-8",
    )

    projects_root = tmp_path / "cursor" / "projects"
    slug = _slug_for(repo)
    for i in range(3):
        _write_cursor_session(
            projects_root,
            slug,
            f"sess-{i}",
            "we keep hitting the cursor widget pipeline problem",
        )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "okfmem distill",
            "--store",
            str(store),
            "--claude-root",
            str(tmp_path / "none"),
            "--codex-root",
            str(tmp_path / "none"),
            "--copilot-root",
            str(tmp_path / "none"),
            "--cursor-root",
            str(projects_root),
            "--agy-path",
            str(tmp_path / "none"),
            "--min-sessions",
            "3",
        ],
    )
    memory_distill.main()
    out = capsys.readouterr().out
    assert "widget-pipeline" in out
