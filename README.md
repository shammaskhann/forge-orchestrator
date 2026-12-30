<div align="center">

<img src="src/forge/console/icon.svg" width="72" alt="FORGE logo">

# FORGE

**One request in. A planned, built, tested and reviewed git branch out.**

A local "AI software engineering company" that runs on one Windows PC with 8 GB of RAM.
AI agents do the work. Ordinary code decides what counts as done.

[How it works](#how-it-works) · [Results](#what-i-measured) · [How it differs](#how-it-differs) · [Quick start](#quick-start) · [Guide](docs/GUIDE.md)

![Replay of a FORGE run: agents light up on a map as they plan, build, fail a check, fix it and review](docs/images/replay.gif)

<sub>The Command Center replaying a run. All screenshots show the built-in demo, which uses made-up data.</sub>

</div>

## Why it exists

I built FORGE for my own work. A coding agent is good at one task, but on a larger change I was still the one planning,
running the tests, asking for a review and noticing when "done" was not done. I wanted that part to be reliable, on the PC
I already had.

It is also an independent research project around one question:

> **Can a software team of AI agents be made dependable by keeping control in ordinary code, and letting models only fill in
> the steps?**

FORGE is my working answer so far. It is a personal project at an early stage, and this page includes what is
[not proven yet](#limits).

## How it works

You describe a change. FORGE has it planned and stops for your approval. Then it runs each task with a suitable agent, runs
your project's own checks, gets a review, and stops again before anything is merged.

```mermaid
flowchart TD
    A([Your request]) --> B[Plan]
    B --> C{You approve?}
    C -- change it --> B
    C -- yes --> D[Design]
    D --> E[Build tasks<br/>code, tests, docs]
    E --> F{Your checks pass?}
    F -- no --> G[Triage: which side is wrong?]
    G --> H[Fix]
    H --> F
    F -- yes --> I{Review:<br/>serious finding?}
    I -- yes --> H
    I -- no --> J[Report]
    J --> K{You accept?}
    K -- ask for changes --> H
    K -- yes --> L([Branch delivered or merged])
```

Fix rounds are limited (two by default). After that the run stops and tells you why.

### Architecture

<p align="center">
  <img src="docs/images/architecture.svg" width="640" alt="Architecture: you talk to FORGE's Python core, which runs coding engines in separate worktrees, controls their tools through a gateway, and puts accepted work on a branch of your repository">
</p>

The models run in the cloud. Planning state, git, tests and the window run on your PC. The details are in
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

### Watching it work

The live map shows who is working, on which file, and which tools they call. The strip below it lets you go back to any
earlier moment.

![An agent fixes a failed check; the timeline shows a rejected attempt and a failed check in red](docs/images/hero.webp)

<table>
<tr>
<td width="50%"><img src="docs/images/fail.webp" alt="A red line to the tool gateway marks a refused call"><br><sub><b>A tool call is refused.</b> The agent tried to close a GitHub issue, which nobody had allowed.</sub></td>
<td width="50%"><img src="docs/images/approvals.webp" alt="An approval card with the exact text that would be sent"><br><sub><b>A call waits for you.</b> You see exactly what would be sent before you decide.</sub></td>
</tr>
<tr>
<td><img src="docs/images/tool-calls.webp" alt="A table of tool calls with target, risk, answer and time"><br><sub><b>Every tool call is on record</b>, allowed or refused.</sub></td>
<td align="center"><img src="docs/images/phone.webp" width="210" alt="The live map in a narrow window"><br><sub><b>It fits a narrow window too.</b></sub></td>
</tr>
</table>

<sub>Demo data. The demo shows several agents at once; by default FORGE runs one at a time, to fit in 8 GB.</sub>

## The design ideas

1. **Code owns the workflow.** A model proposes the work. FORGE adds the design, checks, review and report itself, so no plan
   can leave them out.
2. **Claims are not evidence.** After every attempt FORGE reads the real diff and applies
   [six gates](src/forge/validate.py). An agent saying "all tests pass" changes nothing.
3. **Nobody marks their own work.** Developers cannot edit tests, and the test engineer cannot edit code. No agent can change
   lint, test or CI settings. The reviewer comes from another engine than the author when one is available, and the report
   says when it did not.
4. **Agents get no shell and make no commits.** Each task has its own worktree. FORGE runs the checks and makes the commits.
5. **One gateway for tools.** Every call is checked and written down before it is made. What nobody has allowed is refused.
   If a server changes a tool after you reviewed it, that tool is off.
6. **A crash costs one attempt.** State changes are single SQLite transactions. After a restart only the interrupted task runs
   again.
7. **Send less.** Code, not a model, picks the files and skills each agent gets, and records why.
8. **Unknown stays unknown.** If an engine does not report its token use, FORGE says so. It never shows a guess or a zero.

## What I measured

All figures come from [docs/BENCHMARK.md](docs/BENCHMARK.md), which also explains the method and its weak points.

| Experiment | Result | Read it with care |
|---|---|---|
| **12 fixed coding tasks on real engines** (analysis, changes, debugging, docs, tests), judged by hidden tests or fixed answers, not by a model | 12 of 12 accepted first time; the tests the agents wrote caught all 10 planted mistakes | One run. The tasks were too easy to tell the engines apart |
| **11 workflows with planned trouble** (failed checks, rate limit, bad output, FORGE killed mid-task, cancel) | 11 of 11 ended in the expected state; the interrupted task was accepted exactly once | A scripted engine stands in for the models, so this tests only the orchestration |
| **Prompt size** in a run with three specialists | About 73% fewer prompt tokens than resending the full history | An estimate, with very short scripted answers |
| **Choosing skills**, 18 hand-written cases | All required skills sent; 97% of the skills sent were useful; about 76% fewer skill tokens than sending every skill | Offline. The 12 real tasks were **not** run again, so a saving in real use, or an effect on quality, is not shown |
| **A real app**, built from an empty project and then changed by a second run | Both delivered. FORGE was stopped twice during the build and carried on each time | 12 and 8 attempts for 4 planned tasks each, so it was not frugal |

**What did not go well**

- The real build needed a fix round because one of its own tests was wrong.
- When an earlier task had already done a later task's work, FORGE refused the empty result and
  [wasted a few attempts](docs/ARCHITECTURE.md#differences-from-the-original-specification).
- One engine sometimes goes silent and never exits, and another could write outside its workspace when tested, so FORGE uses
  that one only for reading. See [docs/ENGINES.md](docs/ENGINES.md).
- I have not compared FORGE with a single agent, or with the tools below, on the same tasks. I can't say it is faster, cheaper
  or better than they are.

## How it differs

None of the parts is new on its own. What I chose is the combination: a fixed engineering process in code, on top of coding
agents from different makers, on a small Windows PC. Checked against each tool's documentation on 31 December 2026:

| Tool | What it is | What it does better | What FORGE does differently |
|---|---|---|---|
| [LangGraph](https://docs.langchain.com/oss/python/langgraph/overview) | A low-level framework and runtime for stateful agents, with saved state and human approval | Works for any kind of agent, and does not prescribe how yours is built | A finished application for one job, with the process already decided |
| [CrewAI](https://docs.crewai.com/en/introduction) | A framework for teams of agents and event-driven flows; also has [checks on task output](https://docs.crewai.com/en/concepts/tasks) and [saved state](https://docs.crewai.com/en/concepts/flows) | General purpose; you define your own teams and flows | Worktrees, file ownership, project checks and review are built in |
| [Claude Code agent teams](https://code.claude.com/docs/en/agent-teams) | An experimental feature where a lead session coordinates others; [hooks](https://code.claude.com/docs/en/hooks-guide) can enforce rules | Agents talk to each other directly, and there is nothing extra to install | Code coordinates instead of a lead model, and work can go to other engines |
| [GitHub Copilot's cloud agent](https://docs.github.com/en/copilot/concepts/agents/coding-agent/about-coding-agent) | An agent that works in a cloud environment, where it can run tests and linters, and opens pull requests | Uses none of your PC's memory and is part of GitHub | State and checks stay on your PC, and nothing is ever pushed |
| [OpenHands](https://docs.openhands.dev/) | An open platform for coding agents, on a laptop, a VM, Docker or its cloud | Any LLM, several conversations in parallel, and [container isolation](https://docs.openhands.dev/openhands/usage/sandboxes/overview) | One fixed path from request to delivery, without Docker, but also without that isolation |

**Choose one of them** if you want to build your own agent system, need strong isolation, work in a team, or are not on Windows.

## How it grew

| Milestone | Date (2026) | What improved |
|---|---|---|
| **1. A working company** | 25–26 Dec | Plan, build, check, review and approve; worktrees; the first window |
| **2. One contract for every engine** | 29 Dec | The same request, result and gates for all three engines; retries and fallback; the first benchmark |
| **3. Agents and skills as files** | 29 Dec | Agents matched by capability; skills chosen by code, with a reason for each |
| **4. One saved task graph** | 29–30 Dec | Versions, leases, crash recovery, pause, and approval of single tasks |
| **5. Tools and the Command Center** | 30–31 Dec | The tool gateway, MCP, GitHub, encrypted keys, the live map. Holes found by two rounds of attack tests were closed and [kept as tests](tests/test_attacks.py) |
| **6. Operations** | in progress | Recovery, backups and day-to-day running |

FORGE was itself built with AI coding agents, mainly Claude Code, under my direction. The commit history says so.

## Quick start

You need Windows, [git](https://git-scm.com/) and [uv](https://docs.astral.sh/uv/). To run real work you also need at least one
engine: Claude Code, OpenCode or Antigravity.

```powershell
git clone https://github.com/shammaskhann/forge-orchestrator.git
cd forge-orchestrator
uv sync
.venv\Scripts\forge doctor
.venv\Scripts\forge ui
```

`doctor` shows which engines are ready. In the window, choose **See a demo first** to look around: it needs no engine and uses no
quota. To start real work, open a project folder and say what you want.

The [guide](docs/GUIDE.md) covers commands, settings, integrations, and adding your own agents and skills.

## Limits

- **Tests run agent-written code with your Windows user's rights.** There is no container. Do not use FORGE on repositories you
  don't trust.
- Your code and prompts go to the cloud services of the engines you use.
- Windows only, one run at a time, and one agent at a time by default. Parallel agents were tested with scripted engines only.
- The model APIs, GitHub with a token and OAuth sign-in were tested against local stand-ins, not the real services.
- The benchmarks are small, and I wrote them myself.

The full list is in the [guide](docs/GUIDE.md#limits-you-should-know) and the
[architecture notes](docs/ARCHITECTURE.md#differences-from-the-original-specification).

## What comes next

- Finish Milestone 6.
- Harder benchmark tasks, repeated runs, and a comparison with a single agent on the same work.
- Rerun the real tasks to see whether choosing skills helps in practice.
- Test parallel agents on real engines, on a PC with more memory.

## License

No license has been chosen yet. Until there is one, you may read the code here, but there is no general permission to reuse it.
