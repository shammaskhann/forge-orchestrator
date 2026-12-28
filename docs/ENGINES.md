# Engines

What each CLI did when tested on this PC (Windows 10, 25 December 2026). Retest after a major upgrade.

| | Claude Code 2.1.358 | Antigravity 1.6.4 | OpenCode 1.19.6 |
|---|---|---|---|
| Sign-in | `claude auth login` | `agy login` | none for the free models |
| Prompt | stdin | `-p`, or a file in `.forge-context/` if long | stdin |
| Output | `--output-format stream-json --verbose` | `--output-format stream-json` | `--format json`, one event per line |
| Structured answer | `--json-schema` | `--json-schema` | none; FORGE finds JSON in the text |
| Shell blocked | yes | yes | yes |
| Write outside the workspace | blocked | **allowed** in edit mode | blocked |
| FORGE uses it for | everything | read-only work | everything |
| Read outside the workspace | blocked | **allowed** | blocked |
| Peak memory seen | about 210 MB | about 410 MB | about 460 MB, 1 to 1.3 GB when it hangs |

## Antigravity
- In `--mode accept-edits` it created a file in the parent folder without asking. FORGE therefore denies
  `write_file(*)`, and that deny rule held in testing.
- It can still **read** outside the workspace. FORGE denies known credential folders, but this is a list of
  known places, not a boundary.
- A denied tool can end the turn with exit code 0 and an empty answer. FORGE treats that as a failure.
- Plain stdin is not read as a prompt.

## OpenCode
- It sometimes goes silent, before or after its answer, and never exits. FORGE stops it after a finished answer,
  or after 4 silent minutes, and retries.
- Two copies started at the same moment can fail with "database is locked". FORGE retries.
- Free models have different data policies. Only models in `opencode_model_allowlist` are used; the two defaults
  were listed as zero-retention at <https://opencode.ai/docs/zen/>.

## Claude Code
- FORGE uses your own sign-in; `claude -p` counts against your plan's limits.
- A repository's own `.claude/settings.json` was ignored in testing, including a hook and broad permissions.
- `--allowedTools Read` must not be passed: it also approves reads outside the workspace.
- `--bare` is not used because it needs an API key.
- Its OS sandbox does not support native Windows.

## Sign-in and permissions

FORGE passes no API keys or tokens to any engine: the child process gets a short list of ordinary environment
variables. An engine therefore uses only the sign-in it stored itself. A health check asks each engine once
for its version and sign-in state; an expired sign-in is reported as `auth`, never retried in a loop.

| Engine | Authentication | What it may do |
|---|---|---|
| Claude Code | Your `claude auth login`; checked with `claude auth status` | Reads and searches. Edits only for agents that write. No shell, no permission prompts, your own hooks, plugins and MCP servers ignored. `.env`, `.ssh` and `.aws` denied. |
| Antigravity | Your `agy login`; checked with `agy login --status` | Read-only; a write request is refused before it starts. Shell, writes, web and MCP denied, and reads of known credential folders. |
| OpenCode | None for the free models | Only models in the allowlist. Reads and searches, not `.env`. Edits only for agents that write. No shell, web, sub-agents or folders outside the workspace. |

A refused action or model is reported as `permission`.

## Capabilities

What each adapter reports to FORGE. No engine gets a shell or continues an earlier session, and all of them can
be cancelled, which ends the engine and every process it started.

| | Claude Code | Antigravity | OpenCode |
|---|---|---|---|
| Enforces a JSON schema itself | yes | yes | no |
| Streams events | yes | yes | yes |
| Controls what tools may do | yes | yes | yes |
| Edits files | yes | no | yes |
| Reports token use | yes, and share of plan windows used | yes | yes, once a step finishes |

Token figures are the engine's own (`cli_report`). Input tokens leave out what was read from a cache, which is
counted separately. A figure an engine did not report stays unknown; it is never shown as 0.

## Limits on output

The full output of a run stays in its log folder under `~/.forge/runs`. FORGE stops an engine that writes more
than 200 MB, and reads back only the last 8 MB of output and 64 KB of errors.
