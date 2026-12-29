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
