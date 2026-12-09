"""Cursor CLI integration, validated with CLI 2026.12.04-3564be9.

Cursor reads personal skills from `~/.agents/skills` (and `~/.cursor/skills`)
and has no global instruction file; memory pointers arrive via `sessionStart`.
"""

import argparse
import json
import os
import shlex
import subprocess
import sys

import memory_init as mi

SKILLS = ("okfmem", "okfmem-save", "okfmem-curate", "okfmem-inbox")
HOOK_EVENTS = ("sessionStart", "sessionEnd")


def hooks_path():
    return os.path.join(mi.cursor_config_dir(), "hooks.json")


def managed(entry):
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("command"), str)
        and "memory_cursor.py" in entry.get("command", "")
        and "--event" in entry.get("command", "")
    )


def _drop_backup(path, dry_run):
    # Uninstall must leave no okfmem file in ~/.cursor (#293); the backup holds okfmem's commands.
    if not dry_run:
        try:
            os.remove(path + ".okfmem-backup")
        except OSError:
            pass


def wire_hooks(store, dry_run=False, remove=False):
    path = hooks_path()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        if remove:
            _drop_backup(path, dry_run)
            return "absent"
        data = {}
    except (OSError, ValueError):
        return "invalid/unreadable hooks.json; left untouched"
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
        return "invalid hooks.json; left untouched"
    if remove and "hooks" not in data:
        _drop_backup(path, dry_run)
        return "unchanged"
    before = json.dumps(data, sort_keys=True)
    if not remove:
        data.setdefault("version", 1)
    events = data.setdefault("hooks", {})
    for event in HOOK_EVENTS:
        entries = events.get(event, [])
        if not isinstance(entries, list) or any(not isinstance(e, dict) for e in entries):
            return "invalid hook entries; left untouched"
        kept = [e for e in entries if not managed(e)]
        if not remove:
            argv = [
                sys.executable,
                os.path.abspath(__file__),
                "--event",
                event,
                "--store",
                store,
            ]
            command = (
                subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
            )
            kept.append({"type": "command", "command": command, "timeout": 120})
        if kept:
            events[event] = kept
        else:
            events.pop(event, None)
    if json.dumps(data, sort_keys=True) == before:
        if remove:
            _drop_backup(path, dry_run)
        return "unchanged"
    if not dry_run:
        tmp_path = path + ".okfmem-tmp"
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if not remove and os.path.isfile(path):
                mi.shutil.copy2(path, path + ".okfmem-backup")
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.write("\n")
            os.replace(tmp_path, path)
        except OSError as exc:
            return f"skipped (unwritable: {exc.strerror or 'permission denied'})"
        if remove:
            _drop_backup(path, dry_run)
    return (
        "would remove"
        if remove and dry_run
        else "removed"
        if remove
        else "would configure"
        if dry_run
        else "configured (execution unverified)"
    )


def status(store):
    if not mi.cursor_installed():
        return "not installed"
    skills_dir = os.path.join(os.path.expanduser("~"), ".agents", "skills")
    skills = all(
        os.path.isfile(os.path.join(skills_dir, name, "SKILL.md")) for name in SKILLS
    )
    try:
        with open(hooks_path(), encoding="utf-8") as f:
            data = json.load(f)
        events = data.get("hooks", {})
        hooks = all(
            any(managed(e) for e in events.get(event, []))
            for event in HOOK_EVENTS
        )
    except (OSError, ValueError, AttributeError, TypeError):
        hooks = False
    ready = mi.resolve_project(store)["state"]
    return (
        f"skills {'available' if skills else 'missing'}; "
        f"instructions via sessionStart hook; "
        f"project {ready}; hooks {'configured' if hooks else 'not configured'}"
    )


def main():
    # A capture worker's model child must never re-enter okfmem hooks (#184).
    if os.environ.get("OKFMEM_INTERNAL") == "1":
        return
    parser = argparse.ArgumentParser()
    parser.add_argument("--event", choices=HOOK_EVENTS, required=True)
    parser.add_argument("--store", required=True)
    args = parser.parse_args()
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return
        roots = payload.get("workspace_roots")
        if isinstance(roots, list) and roots and isinstance(roots[0], str) and os.path.isdir(roots[0]):
            os.chdir(roots[0])
        engine = os.path.dirname(os.path.abspath(__file__))
        env = {**os.environ, "OKFMEM_NO_STATUS": "1"}
        if args.event == "sessionStart":
            argv = [
                sys.executable,
                os.path.join(engine, "memory_pull.py"),
                "--store",
                args.store,
                "--quiet",
            ]
            res = subprocess.run(
                argv,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=110,
                check=False,
            )
            parts = [mi.pointer_text(args.store)]
            conv_id = payload.get("conversation_id")
            if isinstance(conv_id, str) and conv_id.strip():
                parts.append(
                    f"okfmem: this Cursor CLI session id is {conv_id.strip()}"
                )
            notice = (res.stdout or "").strip()
            if notice:
                parts.append(notice)
            print(json.dumps({"additional_context": "\n".join(parts)}))
        else:
            argv = [
                sys.executable,
                os.path.join(engine, "memory_consolidate.py"),
                "--store",
                args.store,
            ]
            subprocess.run(
                argv,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=110,
                check=False,
            )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass  # fail open; hook output never contains private session data


if __name__ == "__main__":
    main()
