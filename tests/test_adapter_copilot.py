import json
import sqlite3
import subprocess
import sys
from pathlib import Path

from plugins import memory_distill, memory_search
from plugins.adapters import copilot

FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "copilot" / "session-state"


def _write_copilot_session(root: Path, session_id: str, cwd: str, text: str) -> None:
    session_dir = root / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    records = [
        {
            "id": "evt-1",
            "timestamp": "2026-12-08T10:00:00.000Z",
            "type": "session.start",
            "data": {"copilotVersion": "1.0.122", "context": {"cwd": cwd}},
        },
        {
            "id": "evt-2",
            "timestamp": "2026-12-08T10:00:05.000Z",
            "type": "user.message",
            "data": {"content": text},
        },
    ]
    (session_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
    )


def test_index_and_search_copilot_fixture(tmp_path, monkeypatch, capsys):
    db = tmp_path / "sessions.db"
    store = tmp_path / "store"
    store.mkdir()

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "okfmem search",
            "index",
            "--copilot-root",
            str(FIXTURE_ROOT),
            "--claude-root",
            str(tmp_path / "none"),
            "--agy-path",
            str(tmp_path / "none"),
            "--codex-root",
            str(tmp_path / "none"),
            "--store",
            str(store),
            "--db",
            str(db),
        ],
    )
    memory_search.main()
    out = capsys.readouterr().out
    assert "indexed 5 turns" in out

    con = sqlite3.connect(db)
    rows = con.execute("SELECT harness, role FROM turns").fetchall()
    con.close()
    assert rows
    assert all(h == "copilot" for h, _ in rows)
    assert {r for _, r in rows} == {"user", "assistant", "tool"}

    monkeypatch.setattr(
        sys,
        "argv",
        ["okfmem search", "search", "Summary", "--harness", "copilot", "--db", str(db)],
    )
    memory_search.main()
    copilot_out = capsys.readouterr().out
    assert "copilot:" in copilot_out
    assert "Summary" in copilot_out

    monkeypatch.setattr(
        sys,
        "argv",
        ["okfmem search", "search", "Summary", "--harness", "codex", "--db", str(db)],
    )
    memory_search.main()
    codex_out = capsys.readouterr().out
    assert "no hits." in codex_out

    for secret in ("SHELL_OUTPUT_SECRET_BODY", "COMPLETE_TOOL_OUTPUT_BODY"):
        monkeypatch.setattr(
            sys,
            "argv",
            ["okfmem search", "search", secret, "--db", str(db)],
        )
        memory_search.main()
        assert "no hits." in capsys.readouterr().out


def test_copilot_cwd_maps_to_registry_project(tmp_path):
    repo = tmp_path / "sample-copilot-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    store = tmp_path / "store"
    (store / "projects").mkdir(parents=True)
    (store / "registry.json").write_text(
        json.dumps({"map": {}, "overrides": {str(repo): "mapped-copilot-proj"}}),
        encoding="utf-8",
    )

    root = tmp_path / "session-state"
    _write_copilot_session(root, "sess-1", str(repo), "hello mapped project")
    turns = list(copilot.iter_turns(root=root, store=str(store)))
    assert len(turns) == 1
    assert turns[0]["harness"] == "copilot"
    assert turns[0]["project"] == "mapped-copilot-proj"


def test_missing_copilot_root_indexes_nothing_without_error(tmp_path, monkeypatch, capsys):
    db = tmp_path / "sessions.db"
    store = tmp_path / "store"
    store.mkdir()

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "okfmem search",
            "index",
            "--copilot-root",
            str(tmp_path / "missing-copilot"),
            "--claude-root",
            str(tmp_path / "none"),
            "--agy-path",
            str(tmp_path / "none"),
            "--codex-root",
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


def test_unreadable_copilot_session_is_skipped_and_readable_one_indexed(
    tmp_path, monkeypatch, capsys
):
    db = tmp_path / "sessions.db"
    store = tmp_path / "store"
    store.mkdir()
    root = tmp_path / "session-state"
    _write_copilot_session(root, "sess-locked", str(tmp_path), "lockedzebra text")
    _write_copilot_session(root, "sess-open", str(tmp_path), "readablegiraffe text")

    real_extract = memory_search.copilot._extract_file

    def fake_extract(harness, path):
        if Path(path).parent.name == "sess-locked":
            raise PermissionError(13, "Permission denied", str(path))
        return real_extract(harness, path)

    monkeypatch.setattr(memory_search.copilot, "_extract_file", fake_extract)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "okfmem search",
            "index",
            "--copilot-root",
            str(root),
            "--claude-root",
            str(tmp_path / "none"),
            "--agy-path",
            str(tmp_path / "none"),
            "--codex-root",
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
    assert captured.err == ""

    con = sqlite3.connect(db)
    texts = [t for (t,) in con.execute("SELECT text FROM turns").fetchall()]
    con.close()
    assert any("readablegiraffe" in t for t in texts)
    assert not any("lockedzebra" in t for t in texts)


def test_distill_includes_copilot_turns(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "copilot-distill-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    store = tmp_path / "store"
    (store / "projects" / repo.name).mkdir(parents=True)
    (store / "registry.json").write_text(
        json.dumps({"map": {str(repo): repo.name}, "overrides": {}}),
        encoding="utf-8",
    )

    copilot_root = tmp_path / "copilot-sessions"
    for i in range(3):
        _write_copilot_session(
            copilot_root,
            f"sess-{i}",
            str(repo),
            "we keep hitting the copilot widget pipeline problem",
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
            str(copilot_root),
            "--agy-path",
            str(tmp_path / "none"),
            "--min-sessions",
            "3",
        ],
    )
    memory_distill.main()
    out = capsys.readouterr().out
    assert "widget-pipeline" in out
