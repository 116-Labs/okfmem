"""Coverage for the opt-in statusline badge wiring (memory_init.wire_statusline):
set the badge only when no statusline exists, never clobber a custom one, and be
idempotent on re-run.
"""
import json
import os

import pytest

import memory_init as mi

pytestmark = pytest.mark.os_real


def _settings(tmp_path, data):
    claude = tmp_path / ".claude"
    claude.mkdir(exist_ok=True)
    p = claude / "settings.json"
    p.write_text(json.dumps(data))
    return p


def test_added_when_no_statusline(tmp_path, monkeypatch):
    monkeypatch.setattr(os.path, "expanduser", lambda p: p.replace("~", str(tmp_path)))
    p = _settings(tmp_path, {"hooks": {}})

    action, path = mi.wire_statusline(dry_run=False)

    assert action == "added"
    data = json.loads(p.read_text())
    assert "okfmem-statusline" in data["statusLine"]["command"]


def test_present_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(os.path, "expanduser", lambda p: p.replace("~", str(tmp_path)))
    _settings(tmp_path, {"hooks": {}})

    first, _ = mi.wire_statusline(dry_run=False)
    assert first == "added"
    second, _ = mi.wire_statusline(dry_run=False)
    assert second == "present"


def test_custom_statusline_never_clobbered(tmp_path, monkeypatch):
    monkeypatch.setattr(os.path, "expanduser", lambda p: p.replace("~", str(tmp_path)))
    custom = {"type": "command", "command": "bash ~/.claude/mystatus.sh"}
    p = _settings(tmp_path, {"statusLine": custom})

    action, _ = mi.wire_statusline(dry_run=False)

    assert action == "custom"
    assert json.loads(p.read_text())["statusLine"] == custom


def test_dry_run_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(os.path, "expanduser", lambda p: p.replace("~", str(tmp_path)))
    p = _settings(tmp_path, {"hooks": {}})

    action, _ = mi.wire_statusline(dry_run=True)

    assert action == "added"
    assert "statusLine" not in json.loads(p.read_text())


def test_no_claude_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(os.path, "expanduser", lambda p: p.replace("~", str(tmp_path)))
    # no .claude created
    action, path = mi.wire_statusline(dry_run=False)
    assert action == "no-claude"
    assert path is None


def test_unreadable_settings_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(os.path, "expanduser", lambda p: p.replace("~", str(tmp_path)))
    claude = tmp_path / ".claude"
    claude.mkdir()
    (claude / "settings.json").write_text("{ not json")

    action, _ = mi.wire_statusline(dry_run=False)

    assert action.startswith("skip")


def test_statusline_state_probe_is_readonly(tmp_path, monkeypatch):
    """The installers branch their prompt copy on statusline_state(); it must
    map wire actions to the one-word token AND write nothing."""
    monkeypatch.setattr(os.path, "expanduser", lambda p: p.replace("~", str(tmp_path)))

    # no ~/.claude
    assert mi.statusline_state() == "no-claude"

    # ~/.claude, no statusLine -> 'none' (a real wire WOULD add it)
    p = _settings(tmp_path, {"hooks": {}})
    assert mi.statusline_state() == "none"
    assert "statusLine" not in json.loads(p.read_text())  # probe wrote nothing

    # custom statusLine -> 'custom', untouched
    custom = {"type": "command", "command": "bash ~/.claude/mystatus.sh"}
    p.write_text(json.dumps({"statusLine": custom}))
    assert mi.statusline_state() == "custom"
    assert json.loads(p.read_text())["statusLine"] == custom

    # okfmem badge already wired -> 'okfmem'
    mi.wire_statusline(dry_run=False)  # from the no-statusLine state? overwrite:
    p.write_text(json.dumps({"hooks": {}}))
    mi.wire_statusline(dry_run=False)
    assert mi.statusline_state() == "okfmem"

    # unreadable -> 'skip'
    p.write_text("{ not json")
    assert mi.statusline_state() == "skip"


def _home(tmp_path, monkeypatch):
    monkeypatch.setattr(os.path, "expanduser", lambda p: p.replace("~", str(tmp_path)))


def _tty(monkeypatch, value):
    monkeypatch.setattr("sys.stdin", type("S", (), {"isatty": lambda self: value})())


def test_failed_saves_piece_added_when_no_statusline(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    p = _settings(tmp_path, {"hooks": {}})

    action, _ = mi.wire_failed_saves_statusline(dry_run=False)

    assert action == "added"
    assert json.loads(p.read_text())["statusLine"]["command"].endswith(" statusline")


def test_failed_saves_piece_composes_with_and_keeps_an_existing_statusline(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    existing = {"type": "command", "command": "bash my status.sh", "padding": 2}
    p = _settings(tmp_path, {"statusLine": existing})

    action, _ = mi.wire_failed_saves_statusline(dry_run=False)

    line = json.loads(p.read_text())["statusLine"]
    assert action == "composed" and line["padding"] == 2
    assert "statusline --wrap" in line["command"] and "my status.sh" in line["command"]
    assert mi.wire_failed_saves_statusline(dry_run=False)[0] == "present"


def test_failed_saves_piece_never_overwrites_a_statusline_it_cannot_read(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    p = _settings(tmp_path, {"statusLine": "weird"})

    action, _ = mi.wire_failed_saves_statusline(dry_run=False)

    assert action.startswith("skip") and json.loads(p.read_text())["statusLine"] == "weird"


def test_wiring_failed_saves_non_interactive_skips_and_prints_the_manual_command(
        tmp_path, monkeypatch, capsys):
    _home(tmp_path, monkeypatch)
    p = _settings(tmp_path, {"hooks": {}})
    _tty(monkeypatch, False)

    mi.cmd_wire_save_failures(dry_run=False, assume_yes=False)

    assert "okfmem init --wire-save-failures --yes" in capsys.readouterr().out
    assert "statusLine" not in json.loads(p.read_text())


def test_wiring_failed_saves_asks_and_a_no_writes_nothing(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    p = _settings(tmp_path, {"hooks": {}})
    _tty(monkeypatch, True)
    asked = []
    monkeypatch.setattr("builtins.input", lambda q: asked.append(q) or "n")

    mi.cmd_wire_save_failures(dry_run=False, assume_yes=False)

    assert asked and asked[0].endswith("[y/N] ")
    assert "statusLine" not in json.loads(p.read_text())


def test_wiring_failed_saves_after_a_yes_writes_the_statusline(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    p = _settings(tmp_path, {"hooks": {}})
    _tty(monkeypatch, True)
    monkeypatch.setattr("builtins.input", lambda q: "y")

    mi.cmd_wire_save_failures(dry_run=False, assume_yes=False)

    assert "statusline" in json.loads(p.read_text())["statusLine"]["command"]


def test_init_main_wires_save_failures_without_a_store(tmp_path, monkeypatch, capsys):
    _home(tmp_path, monkeypatch)
    p = _settings(tmp_path, {"hooks": {}})
    before = p.read_text()
    _tty(monkeypatch, False)
    monkeypatch.setattr("sys.argv", ["memory_init.py", "--wire-save-failures",
                                     "--store", str(tmp_path / "missing")])

    mi.main()

    assert "okfmem init --wire-save-failures --yes" in capsys.readouterr().out
    assert p.read_text() == before
