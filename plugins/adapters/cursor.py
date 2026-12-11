"""Cursor CLI agent-transcripts JSONL adapter (format is not a stable public API).

Reads */agent-transcripts/*/*.jsonl under $CURSOR_DATA_DIR/projects via memory_transcript.
Raw tool outputs never escape; missing/unreadable history is skipped.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from memory_init import resolve_project
from memory_transcript import extract_file as _extract_file

HARNESS = "cursor"
DEFAULT_ROOT = os.path.join(
    os.path.expanduser(os.environ.get("CURSOR_DATA_DIR") or "~/.cursor"), "projects"
)


def extract_file(path, store=None):
    for turn in _extract_file(HARNESS, path):
        try:
            project = resolve_project(store or os.path.expanduser("~/okfmem-store"), turn["project"])["project"]
        except OSError:
            project = None
        yield {**turn, "project": project or os.path.basename(turn["project"].rstrip("/\\")) or "unknown"}


def iter_turns(root=DEFAULT_ROOT, project=None, store=None):
    root = Path(root).expanduser()
    if not root.is_dir():
        return
    for path in sorted(root.glob("*/agent-transcripts/*/*.jsonl")):
        try:
            for turn in extract_file(path, store):
                if project is None or turn["project"] == project:
                    yield turn
        except OSError:
            continue
