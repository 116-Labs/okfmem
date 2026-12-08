"""GitHub Copilot CLI integration, validated with CLI 1.0.122.

Copilot loads `$COPILOT_HOME/copilot-instructions.md` every session and personal
skills from `$COPILOT_HOME/skills`, plus `~/.agents/skills` while COPILOT_HOME is unset.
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


def skills_dir():
    if os.environ.get("COPILOT_HOME"):
        return os.path.join(mi.copilot_home(), "skills")
    return os.path.join(os.path.expanduser("~"), ".agents", "skills")


def hooks_path():
    return os.path.join(mi.copilot_home(), "hooks", "okfmem.json")


def managed(handler):
    return isinstance(handler, dict) and any(
        isinstance(handler.get(key), str)
        and "memory_copilot.py" in handler.get(key, "")
        and "--event" in handler.get(key, "")
        for key in ("bash", "powershell")
    )


def wire_hooks(store, dry_run=False, remove=False):
    path = hooks_path()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        if remove:
            return "absent"
        data = {}
    except (OSError, ValueError):
        return "invalid/unreadable okfmem.json; left untouched"
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
        return "invalid okfmem.json; left untouched"
    events = data.get("hooks", {})
    if any(not isinstance(handlers, list) for handlers in events.values()):
        return "invalid hook entries; left untouched"
    if remove:
        if not all(managed(h) for handlers in events.values() for h in handlers):
            return "left untouched (contains non-okfmem handlers)"
        if dry_run:
            return "would remove"
        try:
            os.remove(path)
        except OSError as exc:
            return f"skipped (unwritable: {exc.strerror or 'permission denied'})"
        return "removed"

    before = json.dumps(data, sort_keys=True)
    data["version"] = 1
    events = data.setdefault("hooks", {})
    for event in HOOK_EVENTS:
        kept = [h for h in events.get(event, []) if not managed(h)]
        argv = [
            sys.executable,
            os.path.abspath(__file__),
            "--event",
            event,
            "--store",
            store,
        ]
        kept.append(
            {
                "type": "command",
                "bash": shlex.join(argv),
                "powershell": subprocess.list2cmdline(argv),
                "timeoutSec": 120,
            }
        )
        events[event] = kept
    if json.dumps(data, sort_keys=True) == before:
        return "unchanged"
    if not dry_run:
        tmp_path = path + ".okfmem-tmp"
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.write("\n")
            os.replace(tmp_path, path)
        except OSError as exc:
            return f"skipped (unwritable: {exc.strerror or 'permission denied'})"
    return "would configure" if dry_run else "configured (execution unverified)"


def status(store):
    if not mi.shutil.which("copilot"):
        return "not installed"
    instructions = os.path.join(mi.copilot_home(), "copilot-instructions.md")
    try:
        with open(instructions, encoding="utf-8") as f:
            wired = mi.MARKER_OPEN in f.read()
    except OSError:
        wired = False
    try:
        with open(hooks_path(), encoding="utf-8") as f:
            data = json.load(f)
        events = data.get("hooks", {})
        hooks = all(
            any(managed(h) for h in events.get(event, []))
            for event in HOOK_EVENTS
        )
    except (OSError, ValueError, AttributeError, TypeError):
        hooks = False
    skills = all(
        os.path.isfile(os.path.join(skills_dir(), name, "SKILL.md")) for name in SKILLS
    )
    ready = mi.resolve_project(store)["state"]
    return (
        f"skills {'available' if skills else 'missing'}; "
        f"instructions {'wired' if wired else 'missing'} ({instructions}); "
        f"project {ready}; hooks {'configured' if hooks else 'not configured'}"
    )


def main():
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
        cwd = payload.get("cwd")
        if not isinstance(cwd, str) or not os.path.isdir(cwd):
            return
        os.chdir(cwd)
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
            lines = []
            session_id = payload.get("sessionId")
            if isinstance(session_id, str) and session_id.strip():
                lines.append(
                    f"okfmem: this GitHub Copilot CLI session id is {session_id.strip()}"
                )
            notice = (res.stdout or "").strip()
            if notice:
                lines.append(notice)
            if lines:
                print(json.dumps({"additionalContext": "\n".join(lines)}))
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
        pass


if __name__ == "__main__":
    main()
