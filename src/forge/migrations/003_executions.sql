-- agent_runs stays the one-row-per-attempt table; these describe the execution behind each row.
ALTER TABLE agent_runs ADD COLUMN uuid TEXT;
ALTER TABLE agent_runs ADD COLUMN state TEXT;
ALTER TABLE agent_runs ADD COLUMN correlation_id TEXT;
ALTER TABLE agent_runs ADD COLUMN idempotency_key TEXT;
ALTER TABLE agent_runs ADD COLUMN prompt_hash TEXT;
ALTER TABLE agent_runs ADD COLUMN exit_code INTEGER;
ALTER TABLE agent_runs ADD COLUMN queued_at TEXT;
ALTER TABLE agent_runs ADD COLUMN retry_after_seconds REAL;
ALTER TABLE agent_runs ADD COLUMN context_tokens INTEGER;
ALTER TABLE agent_runs ADD COLUMN result TEXT;   -- ExecutionResult JSON
ALTER TABLE agent_runs ADD COLUMN gates TEXT;    -- JSON list of GateResult
ALTER TABLE agent_runs ADD COLUMN decision TEXT; -- what the retry policy chose next, and why
CREATE UNIQUE INDEX agent_runs_uuid ON agent_runs(uuid);

CREATE TABLE execution_events (
  id INTEGER PRIMARY KEY, run_uuid TEXT NOT NULL, run_id TEXT REFERENCES workflow_runs(id),
  task_id TEXT NOT NULL, engine TEXT NOT NULL, type TEXT NOT NULL, correlation_id TEXT NOT NULL,
  at TEXT NOT NULL, data TEXT NOT NULL
);
CREATE INDEX execution_events_run ON execution_events(run_uuid, id);

-- Old names for the error categories.
UPDATE agent_runs SET error_kind = CASE error_kind
  WHEN 'missing' THEN 'missing_binary' WHEN 'quota' THEN 'rate_limit' WHEN 'malformed' THEN 'invalid_output'
  WHEN 'rejected' THEN 'scope' WHEN 'error' THEN 'engine' ELSE error_kind END;
