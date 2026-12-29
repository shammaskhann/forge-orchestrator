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
| `contract.py` | The versioned request, result and event types between FORGE and every engine |
| `execution.py` | One piece of agent work from request to accepted result; joins everything below |
| `context.py`, `envelope.py` | Choose what an agent is sent, keep secrets out, write the task and the handoff |
| `router.py` | Engine choice per kind of work, and why an engine is skipped |
| `policy.py` | What to do after a failure: repair, retry, switch engine or stop |
| `validate.py` | Gates G1 to G6: process, format, scope, evidence, tests, acceptance |
| `telemetry.py` | Every attempt's events, usage, gates and decisions in SQLite |
| `bench.py`, `benchmark/` | Fixed tasks for comparing engines; see [BENCHMARK.md](BENCHMARK.md) |
| `adapters/` | One file per engine: build the command, read the answer |
| `process.py` | Run a child process with timeout, cancel, watchdog, full-tree kill and a trimmed environment |
| `workspace.py` | Worktrees, path rules, commits, merges |
| `checks.py` | Run the project's setup and check commands |
| `definitions.py`, `registry.py` | What agents, skills and capabilities are; load them from files |
| `lint.py` | Refuse definitions and project profiles that are wrong, unsafe or contradict each other |
| `select.py` | Match an agent to the work and choose its skills, with a reason for each |
| `compose.py`, `prompts.py` | Put role, rules, skills, project profile and task into one prompt |
| `registry_store.py` | Index the definitions in SQLite; record what every prompt was made of |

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

## One attempt

```
request -> route -> wait for a slot and memory -> run engine -> collect real diff -> gates -> accept
              ^                                                                        |
              +------ repair, retry or switch engine; reset the worktree first <-------+
```

- The engine's exit code and claims are never enough. FORGE reads the diff itself and runs the gates.
- A wrong format gets one repair that sends back only the problem and the previous answer. Work outside the role, or
  no work, gets one more try with the reason. Missing programs and sign-in problems are never retried.
- Changes from a failed attempt are saved as a patch and undone before anything runs again.
- Unknown token counts stay unknown. FORGE never fills them with a guess or a zero.
- Settings for limits, retries, routing and context size are in `config.py`; put changes in `~/.forge/config.yaml`.

## Agent context

Each prompt holds the task, the acceptance criteria, the agreed design, a list of the project's files, and the small
files that clearly matter. Larger files are pointed to. `.env` files, keys and credential files are never included,
and obvious credentials inside other files are masked. This is a safety net, not a guarantee. The manifest of what was
sent (without contents) is saved with the run as `context-*.json`.

## Agents and skills

Files in git are the definitions; SQLite holds an index that is rebuilt from them.

| File | Holds |
|---|---|
| `agents/<id>.yaml` | Role, capabilities, what it may write, its skills, limits, routing profile |
| `skills/<scope>/<name>/SKILL.md` | Metadata and short instructions. The scope is `global` or a department |
| `<project>/.forge/skills/<name>/SKILL.md` | The project's own skills, with ids such as `project.<name>` |
| `config/capabilities.yaml` | The ids that work can need and agents can offer |

**Choosing an agent.** The stage or the plan's task says which capabilities it needs. FORGE takes the agents that are on,
offer all of them (directly or through a declared compatible one), write the right kind of file, fit the project and have
an engine ready. If the planner names an agent that does not offer what the task needs, FORGE picks one that does.

**Choosing skills.** Only metadata is looked at, and no model is asked. In this order:

1. *Required:* what the agent always needs, policy skills for everyone who writes code, skills the project lists, and
   skills named in the task. They are never dropped; if they do not fit the budget, the work stops with an explanation.
2. *Default:* the agent's other skills, if they cover this work and the project's stack.
3. *Optional:* other skills that declare a capability the work needs.

Dependencies come along. Everything left out is recorded with the reason, such as "for python projects; this one is java".

**Overriding.** A project or department skill says `overrides: <id>`. `mode: refine` adds to it and `mode: replace` stands
in for it. A skill with `policy: true` can only be added to. Skills can name their decisions under `rules:`; when two
chosen skills give a rule different values, the work stops until `resolutions:` in `forge.yaml` says which one to follow.

**Permissions** are checked in code: before an engine starts (`authorize` in `execution.py`) and on the real diff
afterwards (gate G3). An agent file can only narrow what FORGE allows. A skill is text, so it can grant nothing.
Scripts in a skill are never run. To use one, register it as a check in `forge.yaml`.

**The record.** `run_context_items` keeps, for each prompt, the agent, every skill sent or left out, references and files,
with version, hash, reason and size. Each attempt points to its record. Later edits do not change it. `registry_events`
keeps what was added, changed, removed or turned off. Definitions are read again before each piece of work, so an edit
counts from the next prompt.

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
| WSL2 with 6 GB, on a 16 GB PC | Native Windows, sized for 8 GB | This PC has 8 GB; a WSL2 VM would take most of it |
| OpenCode SDK or server | `opencode run` with its JSON event stream | It gives start, output, end and cancel without a server that stays in memory |
| Engine names `claude-code`, `gemini-cli` | `claude`, `antigravity` | Same roles; existing settings and history keep working |
| 12 agents | 8 agents | QA management and test execution are code, not models |
| `config/agents/`, `skills/qa/`, `forge.project.yaml` (milestone 3) | `agents/`, `skills/quality/`, `forge.yaml` | They existed already; a second set would have to be kept in step |
| `policies/default.yaml` | Limits in code, narrowed by agent files | A file that could loosen them would be a way around them |
| `shell: [approved_build_commands]` | `shell: true` is an error | No agent has a shell; FORGE runs the checks |
| `max_parallel_runs` per agent | One setting, `max_coding_agents` | Memory is the limit on this PC, whichever agent runs |
| Task first in the prompt, then role and skills | Role, rules and skills first | Prompts of one agent then start the same, which engines cache |
| Send repeated instructions by id or hash | Sent as text; ids and hashes are recorded | Each engine call is a new session, so it cannot look up an earlier one |
| Skill summaries sent before full text | Skills left out are not mentioned to the agent | It could not open them, so a summary would only cost tokens |

## Adding an engine

Subclass `Adapter` in `adapters/`, add it to `all_adapters` and to `Engine` in `config.py`, then use it in a routing profile. Test first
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
