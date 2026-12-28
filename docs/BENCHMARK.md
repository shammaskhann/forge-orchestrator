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

No results recorded yet. Add them here with the date, the FORGE commit, the engines' models and the
report's tables.
