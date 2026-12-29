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
2. **Say what you want.** Paste, drop or attach images and files (up to 10, 10 MB each).
3. **Approve the plan**, or type what should change.
4. **Watch the agents.** Select one on the map to see only its steps. *Tasks* shows attempts,
   *Changes* the diff, and *Engines* how each engine did.
5. **Merge the result**, accept it without merging, or ask for changes.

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
| `forge agents`, `forge skills` | List the workforce |

## Settings

Optional, in `~/.forge/config.yaml`:

```yaml
max_coding_agents: 1       # raise to 2 with 16 GB of RAM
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
```

Agents are in `agents/*.yaml` and their know-how in `skills/*/SKILL.md`. Edit them freely.

## Limits you should know

- **Tests run agent-written code with your Windows user's rights.** Do not use FORGE on repositories you don't trust.
- Agents have no shell and are held to their allowed files, but Antigravity can read files outside the repository.
- Code and prompts go to the engines' cloud services.
- `.env` files, keys and known credential patterns are kept out of prompts and records. This is a safety net, not a
  guarantee.
- One run at a time.

More: [architecture](docs/ARCHITECTURE.md), [engine test results](docs/ENGINES.md).

## Develop

```powershell
uv run pytest -n 4
uv run ruff check src tests
```

The tests use a scripted engine, real git repositories and real processes. They use no AI quota.
