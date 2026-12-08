"""GitHub Copilot CLI integration, validated with CLI 1.0.122.

Copilot loads `$COPILOT_HOME/copilot-instructions.md` every session and personal
skills from `$COPILOT_HOME/skills`, plus `~/.agents/skills` while COPILOT_HOME is unset.
"""

import os

import memory_init as mi

SKILLS = ("okfmem", "okfmem-save", "okfmem-curate", "okfmem-inbox")


def skills_dir():
    if os.environ.get("COPILOT_HOME"):
        return os.path.join(mi.copilot_home(), "skills")
    return os.path.join(os.path.expanduser("~"), ".agents", "skills")


def status(store):
    if not mi.shutil.which("copilot"):
        return "not installed"
    instructions = os.path.join(mi.copilot_home(), "copilot-instructions.md")
    try:
        with open(instructions, encoding="utf-8") as f:
            wired = mi.MARKER_OPEN in f.read()
    except OSError:
        wired = False
    skills = all(
        os.path.isfile(os.path.join(skills_dir(), name, "SKILL.md")) for name in SKILLS
    )
    ready = mi.resolve_project(store)["state"]
    return (
        f"skills {'available' if skills else 'missing'}; "
        f"instructions {'wired' if wired else 'missing'} ({instructions}); "
        f"project {ready}; hooks not configured"
    )
