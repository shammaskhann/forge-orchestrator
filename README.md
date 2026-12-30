# FORGE

FORGE turns one request into a reviewed, tested git branch. It plans the work, gives each part to a specialised AI
agent, runs the checks itself, gets a separate review, fixes problems, and stops for your approval.

It runs on Windows with 8 GB of RAM. The AI runs in the cloud; only the orchestration, git and tests run here.

## Set up

```powershell
uv sync
.venv\Scripts\forge doctor
```

`doctor` shows which engines are ready. FORGE uses Claude Code, Antigravity (`agy`) and OpenCode, and moves to the
next one when an engine is missing, signed out or out of quota. To sign in, run `claude auth login` or `agy login`.

## The app

```powershell
.venv\Scripts\forge ui --shortcut   # puts FORGE on your desktop
.venv\Scripts\forge ui              # or open it directly
```

1. **Open a project.** Pick any folder. FORGE suggests its setup and test commands; you confirm them.
2. **Say what you want.** Paste, drop or attach images and files (up to 10, 10 MB each). FORGE picks the kind of work,
   or you do.
3. **Approve the plan**, or type what should change.
4. **Watch the agents** on the floor plan: who works, on what, and which tools they call. Select a step for its details.
   The bar below replays the run from the start.
5. **Merge the result**, accept it without merging, or ask for changes.

*Approvals* holds everything that waits for you. Press Ctrl+K to find anything. *See a demo* shows sample data only, and
says so at the top.

Closing the window does not stop a run. The app's server listens only on this PC and stops after an hour without use.

## The command line

```powershell
cd C:\path\to\your\repo
forge init                 # first time: writes forge.yaml. Edit it, commit it, run init again
forge run "Add password reset by email"
forge approve <run>        # approve the plan; add --answer "..." if it asked questions
forge approve <run> --merge   # accept the result and merge it
```

`forge.yaml` lists the commands that decide whether work is good:

```yaml
name: shop
base_branch: main
setup:
  - {name: install, command: [uv, sync, --locked]}
checks:
  - {name: tests, command: [uv, run, pytest, -q]}
paths:                     # only the test engineer edits tests, only the writer edits docs
  tests: ["tests/**"]
  docs: ["docs/**", "README.md"]
```

After you edit it, run `forge init` again. FORGE uses the registered copy, so an agent cannot change its own checks.
A command can be a program on PATH or a file in the project, such as `./mvnw`. If `mvn` or `gradle` is not installed,
FORGE uses the project's own wrapper. If a program is missing altogether, the run stops before any agent starts.

| Command | Purpose |
|---|---|
| `forge status [run]`, `forge logs <run>` | See progress, artifacts and raw agent output |
| `forge reject <run> --reason "..."` | Send a plan or a result back |
| `forge resume <run>` | Continue after a crash, a restart or a stop. `--more-fixes` allows more fix rounds |
| `forge cancel <run>` | Stop, keeping finished work on the run's branch |
| `forge engines` | Which engines are ready, what each can do, and which work goes to which |
| `forge metrics [run]` | Success on the first try, retries, tokens and time for each engine |
| `forge events <run>` | Every step of every attempt: checks passed or failed, and what FORGE did next |
| `forge bench` | Compare engines on 12 fixed tasks. Uses your quota; see [the benchmark](docs/BENCHMARK.md) |
| `forge clean-logs` | Delete old logs of finished runs |
| `forge agent list`, `show`, `validate`, `enable`, `disable` | Look after the agents |
| `forge skill list [words]`, `show`, `validate`, `enable`, `disable` | Look after the skills |
| `forge skill explain-selection --task <run>/<task>` | Why each skill is sent or left out |
| `forge context preview --task <run>/<task>` | Exactly what an agent would be sent, without calling a model |
| `forge project validate [name]` | Check a project's `forge.yaml` and its own skills |
| `forge registry doctor`, `forge registry events` | Check all definitions; see what changed and when |
| `forge bench --selection`, `forge bench --workflows` | Measure skill selection, or the orchestration itself. Uses no quota |

### Kinds of work

FORGE has templates in `config/workflows/`: `feature`, `bug-fix`, `refactor`, `dependency-upgrade`, `tests`,
`documentation`, `onboarding`, `review` and `release-readiness`. Name one with `forge run "..." --template bug-fix`, or let
FORGE choose from your words. FORGE never chooses by itself a template that limits what may change, such as `review`.
Put your own in `~/.forge/workflows`. A template can only narrow what agents may do.

### Step by step

`forge run` does all of this in one go. Use these to look at and change the plan first, or to stop in between:

| Command | Purpose |
|---|---|
| `forge workflow create --project <name> --request "..."` | Save a request; nothing starts |
| `forge workflow plan <run>` | Make the plan, or show it. `--save plan.yaml` writes it to a file, `--from plan.yaml` hands back your version |
| `forge workflow validate <run>` | Check the plan: unknown agents, circular dependencies, tasks that touch the same files |
| `forge workflow approve-plan <run>`, `start <run>` | Approve without starting; start later |
| `forge workflow status <run>` | Progress, what is stuck and why, open approvals, tokens. `--json` for scripts |
| `forge workflow inspect <run>`, `events <run>` | Every task and version of the plan; the full record of what happened |
| `forge workflow pause <run>`, `resume <run>` | Let running tasks finish, then stop; carry on |
| `forge workflow approve <run>`, `reject <run>` | Decide what the run asks. A question about one task needs `--task <key>` |
| `forge task retry <run>/<task>` | Try a failed task again, or be asked again about one you refused |

In a plan file you can give a task `approval: "why"` to be asked before it starts, `optional: true` if the work can be
delivered without it, and `priority`, `files`, `timeout_minutes` or `max_attempts`. FORGE asks by itself before a task the
planner calls high risk.

## Tools, services and models

Agents can use outside tools, but only through FORGE's gateway. It checks every call against your rules, writes it down
before it is made, and refuses whatever it does not know. New integrations are off, except FORGE's own tools and the
coding engines. The window's *Integrations* page does the same as these commands:

```powershell
forge integration list                       # everything FORGE can connect to
forge mcp test time                          # start the server and read its tools
forge mcp review time get_current_time       # you have read this tool; agents may use it
forge integration enable time
```

A tool that only reads is allowed after your review. One that changes something others can see asks you every time, with a
preview of exactly what will be sent. If a server changes a tool, the tool is off until you review it again.

**GitHub.** Reads issues, pull requests and checks. Without a key it can read public repositories. To give it one, make a
fine-grained token on GitHub with read-only access to the repositories you choose, then:

```powershell
forge secret set github/token                # asks for the token without showing it
forge integration enable github
```

**A model service with your own key.** This is separate from your Claude Code plan and is billed by the service.

```powershell
forge secret set anthropic/api-key
forge integration enable anthropic
forge integration test anthropic
```

`openai-compatible` works the same way; set its address and models in `~/.forge/integrations/openai-compatible.yaml`.
FORGE uses such a model only to sort a request when its words do not say what kind of work it is. It sends the request's text,
never your code.

Keys are encrypted by Windows for your user account. FORGE's files, records and window hold only their names.

| Command | Purpose |
|---|---|
| `forge integration validate`, `inspect <id>`, `test <id>`, `disable <id>` | Look after one integration |
| `forge integration new mcp_server` | Print a definition to copy into `~/.forge/integrations/<id>.yaml` |
| `forge integration preview <id> <tool> --args "@args.json"` | What a call would do, without doing it |
| `forge integration call <id> <tool> --args "@args.json"` | Make one call yourself |
| `forge tool approvals`, `approve <n>`, `reject <n>` | Calls that wait for your yes |
| `forge tool audit --workflow <run>` | Every call, allowed or refused |
| `forge provider list`, `models`; `forge runtime list`, `test <id>` | Model services; coding engines |
| `forge repo inspect`, `forge repo worktree create --task <name>` | Look at a repository; make a copy to work in |
| `forge secret list`, `remove <name>` | Names of stored keys, never their values |

## Settings

Optional, in `~/.forge/config.yaml`:

```yaml
max_coding_agents: 1       # agents that write code at the same time
max_parallel_tasks: 1      # agents of any kind; 2 adds a test or docs writer, if you have 16 GB of RAM
min_free_mb: 1000          # an agent waits until this much memory is free
max_fix_rounds: 2
engines:
  claude: {model: sonnet}
  antigravity: {enabled: false}
routing:                   # which engine does which work, best first
  profiles:
    documentation: {preferred: claude, fallback: [opencode]}
retry:
  max_attempts: 2          # tries on one engine before moving to the next
context_budget_tokens: 8000   # repository text sent with each task, estimated
skill_budget_tokens: 2000     # skills sent with each task, estimated
```

## Agents and skills

Agents are in `agents/*.yaml` and their know-how in `skills/<scope>/<name>/SKILL.md`. FORGE sends an agent only the skills
that fit the task and the project, and records why. To add one, add a file and run `forge registry doctor`:

```yaml
# agents/mobile-dev.yaml
id: mobile-dev
name: Mobile Developer
version: 1.0.0
department: engineering
purpose: Phone apps.               # the planner reads this
profile: code_implementation       # which engines, see routing above
capabilities: [frontend.ui]        # ids from config/capabilities.yaml
writes: code                       # code, tests, docs, or leave out for read-only
permissions: {write_paths: ["mobile/**"]}   # optional, narrows it further
required_skills: [secure-coding]   # always sent
skills: [debugging]                # sent when they fit the work
instructions: You build the phone app that the design describes.
```

```markdown
---
id: engineering.flutter
name: Flutter
version: 1.0.0
description: Build Flutter screens.
capabilities: [frontend.ui]
project_types: [flutter]           # only for projects with this in their stack
dependencies: ["global.secure-coding@^1.0"]
references:                        # optional files, sent only when the task mentions a word
  - {path: references/navigation.md, when: [navigation, route]}
---
- Short, concrete rules.
```

**Your project can have its own.** Put skills in `.forge/skills/<name>/SKILL.md` with the id `project.<name>`, and describe
the project in `forge.yaml`. All of this is optional:

```yaml
stack: [java, spring-boot]         # found from your files if left out
architecture: One module per feature; controllers call services.
conventions: [Amounts are in cents]
skills: [project.payments]         # send these whenever they cover the work
resolutions: {error-format: project.payments}   # whom to follow where two skills disagree
paths:
  protected: ["src/legacy/**"]     # no agent may change these
```

A project skill can add to a shared one with `overrides: global.debugging`, or replace it with `mode: replace`. The
security skill can only be added to. Keep passwords and keys out of `forge.yaml`: agents are sent this text.

## Limits you should know

- **Tests run agent-written code with your Windows user's rights.** Do not use FORGE on repositories you don't trust.
- Agents have no shell and are held to their allowed files, but Antigravity can read files outside the repository.
- Code and prompts go to the engines' cloud services.
- `.env` files, keys and known credential patterns are kept out of prompts and records. This is a safety net, not a
  guarantee.
- An MCP server is a program that runs on your PC with your rights, outside FORGE's control. Add only ones you trust, with an
  exact version.
- FORGE never pushes, and never opens a pull request by itself.
- One run at a time.

More: [architecture](docs/ARCHITECTURE.md), [engine test results](docs/ENGINES.md).

## Develop

```powershell
uv run pytest -n 4
uv run ruff check src tests
uv run forge bench --selection
```

The tests use a scripted engine, real git repositories and real processes. They use no AI quota.
