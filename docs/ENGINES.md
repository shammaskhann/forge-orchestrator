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
