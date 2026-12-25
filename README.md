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

## Use it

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

| Command | Purpose |
|---|---|
| `forge status [run]`, `forge logs <run>` | See progress, artifacts and raw agent output |
| `forge reject <run> --reason "..."` | Send a plan or a result back |
| `forge resume <run>` | Continue after a crash, a restart or a stop. `--more-fixes` allows more fix rounds |
| `forge cancel <run>` | Stop, keeping finished work on the run's branch |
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
```

Agents are in `agents/*.yaml` and their know-how in `skills/*/SKILL.md`. Edit them freely.

## Limits you should know

- **Tests run agent-written code with your Windows user's rights.** Do not use FORGE on repositories you don't trust.
- Agents have no shell and are held to their allowed files, but Antigravity can read files outside the repository.
- Code and prompts go to the engines' cloud services.
- One run at a time.

More: [architecture](docs/ARCHITECTURE.md), [engine test results](docs/ENGINES.md).

## Develop

```powershell
uv run pytest -n 4
uv run ruff check src tests
```

The tests use a scripted engine, real git repositories and real processes. They use no AI quota.
