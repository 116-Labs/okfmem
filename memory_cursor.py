"""Cursor CLI integration, validated with CLI 2026.12.04-3564be9.

Cursor reads personal skills from `~/.agents/skills` (and `~/.cursor/skills`)
and has no global instruction file; memory pointers arrive via `sessionStart`.
"""

import os

import memory_init as mi

SKILLS = ("okfmem", "okfmem-save", "okfmem-curate", "okfmem-inbox")


def status(store):
    if not mi.cursor_installed():
        return "not installed"
    skills_dir = os.path.join(os.path.expanduser("~"), ".agents", "skills")
    skills = all(
        os.path.isfile(os.path.join(skills_dir, name, "SKILL.md")) for name in SKILLS
    )
    ready = mi.resolve_project(store)["state"]
    return (
        f"skills {'available' if skills else 'missing'}; "
        f"instructions via sessionStart hook; "
        f"project {ready}; hooks not configured"
    )
