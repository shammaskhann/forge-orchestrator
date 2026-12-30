# Architecture

FORGE code owns the workflow. Models only fill in steps, and every answer is checked before it counts.

```
request -> plan -> [approve] -> design -+-> task --+-> check -> review -> report -> [approve]
                                        +-> task --+     |         |
                                        +-> task --+     +- fail --+--> new version of the graph:
                                                                        triage, fixes, check, review, report
```

Everything after the approval is one stored graph of tasks. The planner proposes only the work itself; FORGE adds the
design, the checks, the review and the report, so no plan can leave them out.

| Module | Job |
|---|---|
| `engine.py` | Runs workflows: decisions of the user, the main loop, recovery, calling an agent |
| `state.py` | The only place that changes a state: legal moves, leases, approvals, gates, the audit trail |
| `models.py` | States and their legal moves; the answers agents must give |
| `graph.py` | The task graph as plain data: is it valid, which tasks can start, could two change the same file |
| `graph_store.py` | The graph as it is stored: its versions, its tasks, what is still unanswered |
| `plans.py` | Turn a plan into a graph and grow it when work must be redone; the plan as a file to edit |
| `steps.py` | What each kind of task does |
| `summary.py` | Progress, blockers, attempts, approvals and tokens of one run |
| `db.py` | SQLite, the only record of state |
| `scheduler.py` | Which of the ready tasks start now; limits on slots, engines, memory, CPU and disk |
| `contract.py` | The versioned request, result and event types between FORGE and every engine |
| `execution.py` | One piece of agent work from request to accepted result; joins everything below |
| `context.py`, `envelope.py` | Choose what an agent is sent, keep secrets out, write the task and the handoff |
| `router.py` | Engine choice per kind of work, and why an engine is skipped |
| `policy.py` | What to do after a failure: repair, retry, switch engine or stop |
| `validate.py` | Gates G1 to G6: process, format, scope, evidence, tests, acceptance |
| `telemetry.py` | Every attempt's events, usage, gates and decisions in SQLite |
| `bench.py`, `benchmark/` | Fixed tasks for comparing engines; see [BENCHMARK.md](BENCHMARK.md) |
| `bench_workflow.py` | Fixed workflows on a scripted engine, to measure the orchestration itself |
| `adapters/` | One file per engine: build the command, read the answer |
| `process.py` | Run a child process with timeout, cancel, watchdog, full-tree kill and a trimmed environment |
| `workspace.py` | Worktrees, path rules, commits, merges |
| `checks.py` | Run the project's setup and check commands |
| `definitions.py`, `registry.py` | What agents, skills and capabilities are; load them from files |
| `lint.py` | Refuse definitions and project profiles that are wrong, unsafe or contradict each other |
| `select.py` | Match an agent to the work and choose its skills, with a reason for each |
| `compose.py`, `prompts.py` | Put role, rules, skills, project profile and task into one prompt |
| `registry_store.py` | Index the definitions in SQLite; record what every prompt was made of |
| `templates.py` | Kinds of work: extra guidance for the planner, and what agents may not do |
| `integrations/` | Everything outside FORGE; see [Integrations](#integrations) |
| `server.py`, `desk.py`, `live.py`, `api.py` | The app's local server: requests, changes, what each screen shows, and its shapes |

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

## The workflow

**States.** A run is `draft`, `running`, `waiting` (for you), `ready` (approved, not started), `paused`, `blocked`,
`delivered`, `failed` or `cancelled`. A task goes `pending`, `ready`, `queued`, `running`, `validating`, `succeeded`; or
to `waiting_approval`, `retry_wait`, `blocked`, `failed`, `skipped` or `cancelled`. `models.py` lists every legal move
and `state.py` refuses all others. Final states stay final; only an explicit recovery by you takes a failed run or task
out of one, and it is recorded.

**One transaction per step.** A change of state, the lease, the results of the step and the event are written together. A
crash leaves all of it or none. A step that expected another state than the stored one is refused, so two processes
cannot both start a task.

**Leases.** A running task has a lease that names its attempt and process, and is renewed while FORGE lives. A result
counts only from the attempt that holds the lease.

**Versions.** An approved graph is never edited. Your edit of the plan, a fix round and a rejected delivery each make a
new version in `workflow_revisions`: tasks that had not started become `skipped`, new ones are added. FORGE adds versions
by itself only within `max_fix_rounds`.

**Dependencies.** A task starts when the tasks it needs have `succeeded`. The other condition, `finished`, also accepts a
failure: triage uses it on failed checks, and so does everything behind a task the plan calls optional.

**Which task first.** The longest chain of waiting work, then priority, then age. A task passed over three times goes
first. Two tasks that write in the same role and could touch the same file never run together; a code task that names no
files counts as touching all of them. FORGE's own steps run alone. A second launch also waits while the PC is busy.

**Approvals.** Besides the plan and the delivery, a task can need one: when the plan calls its risk high or you add
`approval:` to it. The request says what will happen, why, to which files and at what risk. A refused task never runs
unless you ask to be asked again (`forge task retry`).

**Gates on the whole change.** The check step records build, test, diff and security gates. Protected files fail it.
A very large change, files the plan did not name, and text that looks like a credential do not: FORGE cannot tell whether
they are wrong, so it tells the reviewer.

**Limits.** `max_coding_agents` (1), `max_light_workers` (1), `max_heavy_checks` (1), `max_parallel_tasks` (same as
`max_coding_agents`), `max_cpu_percent`, `min_free_mb`, `min_free_disk_mb`, `max_processes`, `engines.<name>.max_processes`,
and `max_parallel_runs` in an agent file. With 16 GB, start with `max_parallel_tasks: 2`: one agent that writes code and
one that writes tests or docs.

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

`forge resume` stops any agent or check left running, merges work that was already committed, saves the interrupted
attempt as a patch, marks it `interrupted` and retries that task only.

Runs from before milestone 4 have no graph. When you continue one, FORGE builds it with the finished steps marked as done.

If the run stopped because a fix for failed checks could not be made, resuming drops that fix and runs the checks
again with the commands registered now. The cause may be gone, and repeating the same instructions would not help.

## Integrations

```
agent (Claude Code, OpenCode)            you (window, commands)
        | MCP over stdio                        |
   bridge.py: who is asking?                    |
        +---------------> gateway.py <----------+
                permissions -> approval -> audit row -> call -> redact -> frame as untrusted
                       |              |               |
                 MCP servers     connectors     FORGE's own tools
```

There are five kinds, each with its own contract: `model_provider`, `agent_runtime`, `mcp_server`, `connector` and `native`.
Each is a YAML file in `config/integrations/`, `~/.forge/integrations/` or a project's `.forge/integrations/`. A project's file
can only narrow.

| Module | Job |
|---|---|
| `contract.py` | Definitions, operations, risk classes, calls, results and errors |
| `registry.py` | Load, check and merge definitions; on or off; reviewed tools; health |
| `permissions.py` | Allowed, denied or ask. What nothing names is denied |
| `gateway.py` | The only way to a tool: decide, record, call, retry only when safe, redact |
| `bridge.py` | The MCP server each engine attempt gets, limited to that attempt's rights |
| `hub.py` | Joins all of it for the engine, the commands and the window |
| `mcp_client.py` | MCP over stdio or HTTP, checked addresses, limits on size and time |
| `connectors/`, `providers/`, `runtimes.py` | GitHub; Messages and Chat Completions APIs; the three engines |
| `secrets.py`, `oauth.py` | Keys encrypted with Windows DPAPI; sign-in with PKCE |
| `routing.py`, `usage.py` | Which model or engine fits a piece of work, and why; usage with its source |
| `toolchain.py`, `repository.py` | FORGE's own tools; inspecting repositories, worktrees and paths |

- **The caller is not asked who it is.** The bridge gets only an attempt's id and reads the agent, project, run and rights
  from the database. A finished attempt gets nothing.
- **Risk** is `read_only`, `write_local`, `external_write`, `destructive` or `production`. A server's own claim about its
  tools is never believed; you classify them. The review is bound to a hash of the tool, so a changed tool is off.
  The hash is compared again right before each call. A revoked or expired key also ends a connection that is already open.
- **Programs** are taken only from the absolute folders on PATH, never from the current folder, which may be a project.
- **An approval** covers one call with stored arguments, for a limited time. The agent is told that the owner has been
  asked and goes on without the answer. It is not a standing permission.
- **The audit row is written first.** If it cannot be written, the call is not made. After a crash in the middle of a call the
  row still says `running`.
- **Retries:** reads are repeated after a temporary failure. Writes are not, and carry a key, so the next attempt at the same
  task gets the first outcome instead of a second call.
- **Tool output is data.** It is redacted, cut to size and framed as untrusted before an agent sees it.
- **Agents are given** FORGE's `git_status`, `git_diff`, `git_log`, `dependencies` and `static_analysis`, plus the reviewed tools
  of the integrations that are on. If nothing beyond FORGE's own is available, no tool server is started, to save memory.
- **Antigravity gets no tools:** its configuration has no way to limit a tool server to one session.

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
| Task first in the prompt, then role and skills | Role, rules and skills first | Prompts of one agent then start the same, which engines cache |
| Send repeated instructions by id or hash | Sent as text; ids and hashes are recorded | Each engine call is a new session, so it cannot look up an earlier one |
| Tables `workflows`, `task_runs`, `workflow_events`, `task_artifacts` (milestone 4) | `workflow_runs`, `agent_runs`, `events`, `artifacts`, extended | They existed; a second set would be a second truth |
| `quality_gate_results` as a table | A view over `gate_results` and the gates stored with each attempt | One place for each fact |
| States WAITING_APPROVAL, COMPLETED | `waiting`, `delivered` | Same meaning; old runs and the app window use these names |
| A VALIDATING state for workflows | The event `plan_validated` | Validation takes milliseconds, inside the transaction that saves the plan |
| An `agent_run` for every running task | FORGE's own steps (checks, report) have a lease and gate results only | No agent ran, and a made-up attempt would distort the engine figures |
| Cooperative cancellation, then force | FORGE stops scheduling at once, saves the partial work, then ends the engine's processes | Engines are separate programs that offer no polite stop on Windows |
| One coding agent plus one light task from the start | One agent at a time; two is a setting | 8 GB instead of 16 GB |
| Ask for approval when a gate keeps failing | The run stops as `blocked`; `--more-fixes` is the approval | The same decision with fewer steps |
| Files outside a task's declared scope fail the diff gate | They are reported to the reviewer | Planners guess file names; roles and protected files stay strict |
| Skill summaries sent before full text | Skills left out are not mentioned to the agent | It could not open them, so a summary would only cost tokens |
| How engines reach the tools (milestone 5) | An MCP server for each attempt | Engines already speak MCP; one gateway serves all |
| A remote agent runtime | Not built | It needs a paid API account. The runtime contract has room for it |
| Tables for each integration kind | `integrations` and its companions, one row per definition | Files are the definitions; the database keeps state |
| Agent asks, waits, and gets an approved call's result | The agent goes on; you see the result, a later attempt gets its outcome | An engine session cannot wait hours for you |
| Prepare a pull request when approved | `pr_create` exists in the GitHub connector and always asks; delivery does not use it | FORGE never pushes, so there is no branch to open it from |
| Agents get file, edit and check tools from the gateway | Engines use their own file tools; gates check the result; FORGE runs the checks | Two ways to edit would mean two sets of rules |
| Each runtime can be limited to some agents | It can be switched off, or limited to projects; agents choose engines by profile | Profiles already do this |
| Edit the workflow graph in the window | Read-only; change a plan in words or with `forge workflow plan --from` | A dragged edge would skip the plan checks |
| Forms to edit agents and skills | Agents: the YAML with checks and a comparison. Skills: read-only | Files in git are the only definitions |
| React or similar with a component library | Plain ES modules, no build step | Nothing to install or update; served only from this PC |
| Push updates to the page | The page asks every 1 to 8 seconds, only for the open screen | One user, one PC |
| Human correction rate | Not shown | FORGE does not see what you change after a merge |
| Enter a key in the window | A command that asks for it in a terminal | The page then never holds a secret |

**Tested only against stand-ins on this PC, not against the real service:** both model APIs (they need a key; a local fake
model sorted the live request), GitHub with a token, GitHub writes, OAuth sign-in and renewal, MCP over HTTP with real
certificates, rate limits. **Tested for real** (2026-12-31): FORGE built a small Node app and then edited it. Claude Code and
OpenCode called the official MCP time server, FORGE's own repository tools and public GitHub through the gateway, and
Antigravity reviewed. Two tasks at the same time were tested with stand-in engines only.

**Known limits:**

- If an earlier task already did a later task's work, the later one changes no files. FORGE then refuses it and tries again,
  which costs a few attempts.
- A tool server that is killed during a call leaves that call as `running` in the log: its outcome is unknown.

## Adding an engine

Subclass `Adapter` in `adapters/`, add it to `all_adapters` and to `Engine` in `config.py`, then use it in a routing profile. Test first
that the engine can be kept away from the shell and inside the workspace. If it can't, leave `can_write = False`.

## The app window

`forge ui` starts a standard-library HTTP server (`server.py`) and opens `console/` in a browser app window. It has no
build step and no dependencies.

- **State** still lives only in SQLite. `live.py` turns it into the shapes in `api.py`, and the page asks for the open screen
  every 1 to 8 seconds. What FORGE does not know is shown as not known, never as zero.
- **The floor** (`floor.js`) draws the stored graph. A card is hot only while an attempt runs, and a line to a tool appears only
  for a recorded call. `replay.js` rebuilds any earlier moment from the same records.
- **Sample data** (`demo.py`) is served at one address and used only by `/?demo`, where every action is off.
- **Changes** go through `desk.py` or the engine, under the same rules as the commands. A decision is refused if it was already
  made or something else is asked first.
- **Work** runs in a separate `forge.cli work <run>` process, so closing the window or its server does not stop a run.
  If a worker dies, the run shows as interrupted and can be resumed.
- **Activity** comes from each engine's own event stream, saved in the attempt's `agent.out` and read by `activity.py`.
- **Attachments** are kept with the run and copied into each worktree's `.forge-context/`, which git ignores.
- **Security:** the server can start agents, so it binds to 127.0.0.1, checks the `Host` header, and requires a random
  token that only its own page has. Pages are a fixed list. The page adds text from outside as text nodes only, under a strict
  content policy, and never asks for a key.
