# Cursor CLI fixtures

Recorded from a real, signed-in `cursor-agent` run, then sanitized. These are reference
samples for the Cursor transcript reader and session search adapter.

- **Version:** `cursor-agent --version` printed `2026.12.04-3564be9` (macOS, Homebrew cask
  `cursor-cli`). Every hook payload carries the same value in `cursor_version`.
- **Workspace:** a throwaway git repo whose path contains a space (`/Users/you/demo repo`).
- **Sanitized:** home path is `/Users/you`, the repo path is `/Users/you/demo repo`, the project
  slug is `Users-you-demo-repo`, and the email is `you@example.com`. Keys, order, ids and
  structure are unchanged. No tokens appeared in any file.

## Files

| File | What |
|---|---|
| `transcript-interactive.jsonl` | Interactive session: two prompts, one shell call (`ls`), one file read, one file edit, then `/quit`. |
| `transcript-headless.jsonl` | `cursor-agent -p "say hi" --output-format json --trust` |
| `headless-output.json` | The JSON that headless command printed to stdout. |
| `hooks-interactive.jsonl` | Hook stdin payloads from the interactive session, one per line, in order. |
| `hooks-headless.jsonl` | Hook stdin payloads from the headless session. |

Hooks were registered in a temporary `~/.cursor/hooks.json`
(`{"version": 1, "hooks": {"<event>": [{"command": "..."}]}}`) for `sessionStart`, `stop`,
`sessionEnd`, `afterAgentResponse`, `afterShellExecution` and `afterFileEdit`.

## Transcript location

`~/.cursor/projects/<slug>/agent-transcripts/<conversation_id>/<conversation_id>.jsonl`.
The slug is the workspace path without its leading `/`, with each `/` and space replaced by
`-` (a real run under `/private/tmp/.../demo repo` gave `private-tmp-...-demo-repo`). The
transcript file name equals `session_id` and `conversation_id` in the hook payloads.

## Transcript line types

Lines carry no timestamp, id or parent id. There are three shapes:

| Line | Shape |
|---|---|
| User turn | `{"role": "user", "message": {"content": [{"type": "text", "text": ...}]}}` |
| Assistant turn | `{"role": "assistant", "message": {"content": [<text and tool_use blocks>]}}` |
| End of turn | `{"type": "turn_ended", "status": "success"}` (one per run, written last) |

Key paths:

- **User text:** `message.content[].text` where `role == "user"` and `type == "text"`. The text is
  wrapped: `<timestamp>Monday, Dec 7, 2026, 9:35 PM (UTC-8)</timestamp>\n<user_query>\n...\n</user_query>`.
  The prompt is inside `<user_query>`; the `<timestamp>` element is the only time in the file.
- **Assistant text:** `message.content[].text` where `role == "assistant"` and `type == "text"`.
  One reply can span several assistant lines.
- **Tool name:** `message.content[].name` where `type == "tool_use"` (seen: `Shell`, `Read`,
  `StrReplace`).
- **Tool arguments:** `message.content[].input` of the same block (`Shell`: `command`,
  `working_directory`, `description`; `Read`: `path`, `limit`; `StrReplace`: `path`,
  `old_string`, `new_string`).
- **Tool result:** not in the transcript. There is no `tool_result` block and `tool_use` blocks
  carry no id. The only tool output recorded is the `output` key of the `afterShellExecution`
  hook payload.

## Hook payloads

Every payload has `conversation_id`, `generation_id`, `model`, `session_id`,
`hook_event_name`, `cursor_version`, `workspace_roots`, `user_email` and `transcript_path`.

| Event | `transcript_path` | `workspace_roots` | Other keys |
|---|---|---|---|
| `sessionStart` | present, **`null`** (both sessions) | present | `is_background_agent` |
| `stop` | present, set | present | `status`, `loop_count`, token counts |
| `sessionEnd` | present, set | present | `reason`, `final_status`, `duration_ms`, `is_background_agent` |
| `afterAgentResponse` | present, set | present | `text`, token counts |
| `afterShellExecution` | present, set | present | `command`, `output`, `duration`, `sandbox`, `tool_use_id` |
| `afterFileEdit` | present, set | present | `file_path`, `edits[]` (`old_string`, `new_string`) |

- `session_id` equals `conversation_id`. `generation_id` changes per turn; at session start and
  end it equals `session_id`.
- The headless run fired only `sessionStart` and `sessionEnd`: no `stop` and no
  `afterAgentResponse`.
- `sessionStart` cannot locate the transcript from `transcript_path`; a reader must build the
  path from `session_id` and the workspace slug, or wait for a later event.

## Other observations

- `~/.claude/settings.json` hooks did not run in these sessions: no okfmem capture job referenced
  either session id. The CLI bundle loads Claude hooks only when third-party extensibility is
  enabled.
- Every run printed to stderr: `Could not undo an interrupted switch to the Grok CLI. The Cursor
  CLI build was not found.` It did not affect the run.
- Headless runs in an untrusted folder exit 1 asking for workspace trust; pass `--trust`.
