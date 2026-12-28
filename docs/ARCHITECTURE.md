# Architecture

FORGE code owns the workflow. Models only fill in steps, and every answer is checked before it counts.

```
plan -> [approve] -> design -> build -> check -> review -> report -> [approve]
                                 ^        |        |
                                 +-- fix -+--------+   at most 2 rounds
```

| Module | Job |
|---|---|
| `engine.py` | The state machine, retries, approvals, crash recovery |
| `db.py` | SQLite, the only record of state |
| `scheduler.py` | Task order, agent limit, memory gate |
| `router.py` | Engine choice, fallback, quota cooldown |
| `adapters/` | One file per engine: build the command, read the answer |
| `process.py` | Run a child process with timeout, cancel, watchdog, full-tree kill and a trimmed environment |
| `workspace.py` | Worktrees, path rules, commits, merges |
| `checks.py` | Run the project's setup and check commands |
| `registry.py`, `prompts.py` | Agents, skills and what each agent is told |

## Rules the code keeps

- A **task** is a piece of work. An **agent run** is one attempt at it, and is never overwritten.
- Each task has its own worktree and branch in `~/.forge/wt`. FORGE commits and merges; agents cannot.
- After every attempt FORGE lists the changed files. Anything outside the agent's role rejects the attempt.
- Developers cannot edit tests, and the test engineer cannot edit code. A failing check goes to a triage step that
  decides which side is wrong.
- Lint, test and CI configuration is off limits to agents, so they cannot change how they are judged.
- The checks also run once before any work, so failures that were already there are named as such.
- Dependency files can change only if the approved plan lists a new dependency.
- The reviewer comes from a different engine than the author when one is available. The report says if not.
- When you reject a delivery, your reason overrides the plan for every later agent, the reviewer included.
- A run is "delivered" only after checks pass, no serious finding is open and you approve.

## After a crash

`forge resume` stops any agent left running, merges work that was already committed, saves the interrupted
attempt as a patch, and retries that task only.

If the run stopped because a fix for failed checks could not be made, resuming drops that fix and runs the checks
again with the commands registered now. The cause may be gone, and repeating the same instructions would not help.

## Differences from the original specification

| Specification | Here | Why |
|---|---|---|
| Gemini CLI | Antigravity CLI | Gemini CLI stopped serving Google AI Pro accounts in June 2026 |
| LangGraph, SQLAlchemy, Alembic | Plain Python, `sqlite3`, numbered SQL files | State lives in one place; one local process needs no more |
| WSL2 | Native Windows | A WSL2 VM would take much of 8 GB |
| 12 agents | 8 agents | QA management and test execution are code, not models |

## Adding an engine

Subclass `Adapter` in `adapters/`, add it to `all_adapters`, and list it in the agents that may use it. Test first
that the engine can be kept away from the shell and inside the workspace. If it can't, leave `can_write = False`.

## The app window

`forge ui` starts a standard-library HTTP server (`server.py`) and opens `ui/` in a browser app window. It has no
build step and no dependencies.

- **State** still lives only in SQLite. `view.py` turns it into JSON and the page asks for it every 1 to 4 seconds.
- **Work** runs in a separate `forge.cli work <run>` process, so closing the window or its server does not stop a run.
  If a worker dies, the run shows as interrupted and can be resumed.
- **Activity** comes from each engine's own event stream, saved in the attempt's `agent.out` and read by `activity.py`.
- **Attachments** are kept with the run and copied into each worktree's `.forge-context/`, which git ignores.
- **Security:** the server can start agents, so it binds to 127.0.0.1, checks the `Host` header, and requires a random
  token that only its own page has. The page adds agent output as text nodes only, under a strict content policy.
