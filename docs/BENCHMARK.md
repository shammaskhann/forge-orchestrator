# Benchmark

Twelve small, fixed tasks that measure what each route delivers and what it costs. Run it before and
after changing routing, prompts, context selection or retry rules, and compare.

## What is measured

| Category | Tasks | Agent | Routing profile | Accepted when |
|---|---|---|---|---|
| Repository analysis | `analysis-imports`, `analysis-rules`, `analysis-trace` | architect, cto | planning | every field of the structured answer matches |
| Code change | `change-by-author`, `change-renew`, `change-overdue` | backend-dev | code_implementation | hidden tests and the existing tests pass |
| Documentation | `docs-fees`, `docs-cli` | technical-writer | documentation | the required headings and facts are there |
| Test writing | `tests-isbn`, `tests-holds` | test-engineer | test_writing | the tests pass on the correct code and fail on every seeded mutant |
| Debugging | `debug-returns`, `debug-limit` | backend-dev | code_implementation | hidden tests and the existing tests pass |

No model judges a result. Every task starts from the same commit of `benchmark/repo`, a small lending
library in plain Python. The hidden tests (`benchmark/hidden`), expected answers and mutants are never
put in the worktree or the prompt. They are still ordinary files on this PC, so an engine that reads
outside its worktree could find them; check the logs if a result looks too good.

## Running it

```
forge bench                                    # all tasks, routed by the profiles
forge bench --only debug-limit,docs-fees       # a subset
forge bench --engine claude                    # one engine for everything it can do
forge bench --yes                              # no confirmation question
```

A forced read-only engine (Antigravity) runs the analysis tasks and reports the rest as skipped.
Ctrl+C stops the run and writes a report of the tasks that finished.

Each run has its own folder, `~/.forge/bench/<stamp>/`, with the database, `report.json`, `report.md`,
the diff of every task (`patches/`) and the output of the checks (`checks/`). Engine logs are in
`~/.forge/runs/bench-<stamp>/`. The metrics of your real projects are not touched.

## What it costs

A benchmark run uses your own plan quota. A full run starts 12 agent sessions if everything passes first
time. Each failed check adds one repair session, so expect 12 to 24. Retries and fallbacks after errors
can add more. One session is several model turns. With the default profiles, Claude gets the analysis,
change and debugging tasks (8) and OpenCode the documentation and test tasks (4), unless one falls back.

## Reading the report

- **First pass**: accepted with no repair. **Final**: accepted after at most one repair. In a repair the
  agent is told only which stated criteria were not met.
- **Blocked** (no engine could finish) and **error** (the benchmark itself failed on that task) count as
  not accepted. Skipped tasks are left out of every rate.
- **Retried**: the share of tasks that needed more than one attempt, the repair included.
- **Reported tokens**: only what an engine or its CLI reported, per engine, over all of its attempts,
  failed ones included. "Unreported" is the number of attempts with no figure; if it is above zero the
  total is a lower bound. Unknown is never counted as zero. Engines count tokens differently, so do not
  add or compare their totals as if they were the same unit. When a task falls back to another engine,
  the first engine keeps the tokens it used but the accepted task counts for the second.
- **Context tokens (est.)**: what FORGE put in the prompts, estimated at four bytes per token.
- **Seconds**: wall-clock time, including waiting and the checks.
- **Quota share**: the share of a plan window as the provider reported it, first and last. No money cost
  is calculated.
- **Human correction rate**: not measured automatically. If you fix delivered work by hand, count it
  yourself.

One run of 12 tasks is a small sample. Repeat it before drawing conclusions from a difference of one task.

## The optimisation rule

Choose the lowest-cost route that meets the quality bar. Decide the bar first (final acceptance and
first-pass acceptance per category), then compare tokens, quota and time only among routes that meet it.
Never trade correctness for tokens: a cheaper route that accepts fewer tasks is not an improvement.

## Results

### 29 December 2026, commit 0c2c7d2

Default routing. Claude Code 2.1.358 with its default model; OpenCode 1.19.6 with `deepseek-v4.1-flash-free`.
All 12 tasks were accepted on the first attempt, so there were no repairs or fallbacks. One run is a small sample,
and tasks this easy do not separate the engines: harder tasks are needed before changing a route.

|  | Tasks | First pass | Final | Retried | Context tokens (est.) | Seconds |
| --- | --- | --- | --- | --- | --- | --- |
| all | 12 | 100% | 100% | 0% | 5,888 | 190 |
| analysis | 3 | 100% | 100% | 0% | 435 | 32 |
| change | 3 | 100% | 100% | 0% | 3,700 | 46 |
| debugging | 2 | 100% | 100% | 0% | 941 | 34 |
| docs | 2 | 100% | 100% | 0% | 152 | 42 |
| tests | 2 | 100% | 100% | 0% | 660 | 36 |
| **claude** | 8 | 100% | 100% | 0% | 5,076 | 112 |
| **opencode** | 4 | 100% | 100% | 0% | 812 | 78 |

The written tests caught all 10 planted mistakes (4 of 4 and 6 of 6).

| Engine | Input | Output | Cached | Attempts without a figure |
| --- | --- | --- | --- | --- |
| claude | 74,750 | 10,618 | 182,822 | 0 |
| opencode | 21,483 | 4,999 | 66,560 | 0 |

## Skill selection

An offline check of which agent is matched and which skills are sent. No engine or model is called, so it
costs nothing. The 18 cases in `benchmark/selection.yaml` say what a careful engineer would want: the agent,
the skills that must be sent and the others that would be useful. Run it with `forge bench --selection`.

Precision is the share of sent skills that are useful; recall is the share of required skills that were sent.
Tokens are estimates, summed over the cases, against sending every skill every time. Times are from one PC.

| Measure | Result |
| --- | --- |
| Cases | 18 |
| Agent match accuracy | 100% |
| Skill precision (relevant / selected) | 97% |
| Required skill recall | 100% |
| Skill tokens (est.), against every skill | 4,596 of 18,846 (76% less) |
| Prompt tokens (est.), against every skill | 7,491 of 21,741 (66% less) |
| Match, select and compose per case | 0.7 ms median, 1.0 ms worst |
| Registry.load | 26 ms |
| Repeatable | yes |
| Broken definitions reported | 12 of 12 |

Where it differs from the judgement in the cases:

- A new Spring Boot project with no files yet is also sent `python-backend`: the stack is not known, so the
  backend developer's default skill is kept although the task names Java.
- A design task that includes tables gets `api-design` only. `database-design` would help, but the architect
  does not list it and the work does not need a database capability. The cases count it as useful, not required.

The cases are few and written by hand, so read the figures as a regression check, not as a general accuracy.

The 12 engine tasks above were not run again after skill selection was added, so their results are from before it.

## Workflow benchmark

Measures the orchestrator, not the models. Eleven fixed workflows run on the scripted engine, each with a
known end state and known files on the branch, in a throwaway `FORGE_HOME` and repository. It costs no
quota. Repeat it with `forge bench --workflows`, or `uv run python -m forge.bench_workflow` to pick (`--only success,pause`,
`--out FILE`).

The KPIs are read from each scenario's database. Several scenarios fail, stop or refuse on purpose, so the
rates below are a baseline to compare against, not a score: only the completion rate should be 100%.

- **First pass**: build and fix tasks that succeeded with one attempt, of those attempted. **Final
  acceptance**: build and fix tasks that ended succeeded, of all of them, never-started ones included.
- **Tokens** reported by the scripted engine are fixed numbers (1,000 in, 100 out per attempt), so they
  check the sums and say nothing about cost. An interrupted or cancelled attempt has no figure, and the
  parallel scenario reports none. Runs with any unknown are left out of tokens per accepted task.
- **Critical-path duration**: the time a run was running, without waiting for the user or being paused.
  Event timestamps are whole seconds, and the time depends on the PC and what else it runs.
- **Human intervention**: runs where the user did more than approve the plan and the delivery.
- **Full history**: what each prompt would cost if every earlier prompt and answer of the run were sent
  with it. Both sides are estimates at four bytes per token. Scripted answers are tiny, so real answers
  would change both figures.

### 30 December 2026, commit c6093ed with uncommitted changes

| KPI | Result |
| --- | --- |
| Workflow completion rate (ended in the expected state) | 100% |
| Task first-pass success (build and fix tasks) | 85% |
| Final acceptance rate (of all build and fix tasks) | 89% |
| Retry rate (tasks with more than one attempt) | 8% |
| Retries by failure category | engine 1, interrupted 1, invalid_output 1, rate_limit 1 |
| Reported tokens, input and output (scripted) | 61,600 |
| Attempts with unknown usage | 9 of 65 |
| Tokens per accepted task (scripted, runs with no unknown) | 2,782 |
| Critical-path duration, median and longest | 18 s, 25 s |
| Recovery correctness (interrupted tasks accepted exactly once) | 100% of 1 |
| Human intervention rate (runs) | 36% |

| Scenario | Expected | Ended | As expected | Seconds |
| --- | --- | --- | --- | --- |
| three specialists succeed | delivered | delivered | yes | 18 |
| two code tasks in parallel | delivered | delivered | yes | 20 |
| failing check, one fix round | delivered | delivered | yes | 21 |
| serious review finding fixed | delivered | delivered | yes | 27 |
| rate limit, other engine | delivered | delivered | yes | 22 |
| malformed answer repaired | delivered | delivered | yes | 22 |
| FORGE killed mid-task, resumed | delivered | delivered | yes | 20 |
| optional task fails | delivered | delivered | yes | 19 |
| refused task never runs | delivered | delivered | yes | 16 |
| pause and resume | delivered | delivered | yes | 17 |
| cancel mid-task | cancelled | cancelled | yes | 11 |

Prompt tokens (estimated) of the three-specialist run, against sending the full history:

| Task | Agent | Sent | Full history | Saved |
| --- | --- | --- | --- | --- |
| plan | cto | 706 | 706 | 0% |
| _design | architect | 447 | 1280 | 65% |
| api | backend-dev | 880 | 2180 | 60% |
| tests | test-engineer | 688 | 2872 | 76% |
| docs | technical-writer | 612 | 3490 | 82% |
| _review-1 | code-reviewer | 616 | 4110 | 85% |
| all |  | 3949 | 14638 | 73% |

Estimated tokens per accepted task, prompts and answers: 1,377 sent, 4,940 with full history (3 accepted tasks).

11 scenarios in 83 s.

## Live check of the workflow, 30 December 2026

A reading-list web app (standard-library Python API, SQLite, one page) built through FORGE from an empty project, then
changed by a second run. Default limits, so one agent at a time.

| | Build | Edit: add a rating |
| --- | --- | --- |
| Tasks planned | 4 | 4 |
| Attempts | 12 | 8 |
| Fix rounds | 1 (a wrong test, found by the check, sent to the right agent) | 0 |
| Failed attempts recovered | 1 engine error; 2 interrupted | 1 without any change |
| Serious review findings | 0 | 0 |
| Tokens in / out (reported) | 181,370 / 112,538 (2 attempts unknown) | 217,582 / 46,173 |

The build was edited as a file before its approval, paused for the approval of one task, and stopped twice while an
agent worked: once by killing FORGE only, once because its whole parent program closed. Each time `forge resume` retried
that task alone. The finished app was then used by hand, and the edited version opened the database of the first one.
