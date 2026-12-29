-- One graph holds all the work of a run: design, build, checks, review and report are tasks like any other.
UPDATE tasks SET status = CASE status WHEN 'done' THEN 'succeeded' WHEN 'superseded' THEN 'skipped' ELSE status END;
ALTER TABLE tasks ADD COLUMN revision INTEGER NOT NULL DEFAULT 0;   -- of the graph that added it
ALTER TABLE tasks ADD COLUMN priority INTEGER NOT NULL DEFAULT 0;
ALTER TABLE tasks ADD COLUMN resource TEXT NOT NULL DEFAULT 'standard';
ALTER TABLE tasks ADD COLUMN risk TEXT NOT NULL DEFAULT 'low';
ALTER TABLE tasks ADD COLUMN approval TEXT NOT NULL DEFAULT '';     -- why the user must approve it first
ALTER TABLE tasks ADD COLUMN optional INTEGER NOT NULL DEFAULT 0;
ALTER TABLE tasks ADD COLUMN files TEXT NOT NULL DEFAULT '[]';      -- what it is expected to change
ALTER TABLE tasks ADD COLUMN timeout_minutes INTEGER;
ALTER TABLE tasks ADD COLUMN max_attempts INTEGER;
ALTER TABLE tasks ADD COLUMN passed_over INTEGER NOT NULL DEFAULT 0; -- times another task went first
ALTER TABLE tasks ADD COLUMN reason TEXT NOT NULL DEFAULT '';       -- of the state it is in
ALTER TABLE tasks ADD COLUMN failure TEXT;                          -- category of the last failure
ALTER TABLE tasks ADD COLUMN result TEXT;                           -- TaskResult JSON, written by FORGE
ALTER TABLE task_dependencies ADD COLUMN condition TEXT NOT NULL DEFAULT 'succeeded';

ALTER TABLE workflow_runs ADD COLUMN graph_version INTEGER NOT NULL DEFAULT 0; -- the revision being executed
ALTER TABLE workflow_runs ADD COLUMN pause_requested INTEGER NOT NULL DEFAULT 0;
ALTER TABLE workflow_runs ADD COLUMN requested_by TEXT NOT NULL DEFAULT 'user';

-- Every version of the graph, including plans that were edited or refused. Rows are never changed, only approved.
CREATE TABLE workflow_revisions (
  id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES workflow_runs(id), revision INTEGER NOT NULL,
  graph_json TEXT NOT NULL, plan_hash TEXT NOT NULL, reason TEXT NOT NULL, author TEXT NOT NULL,
  created_at TEXT NOT NULL, approved_at TEXT, approved_by TEXT, UNIQUE (run_id, revision)
);
-- Who is working on a task now. The primary key lets only one attempt hold it.
CREATE TABLE task_leases (
  task_id INTEGER PRIMARY KEY REFERENCES tasks(id), run_uuid TEXT NOT NULL, owner TEXT NOT NULL,
  acquired_at REAL NOT NULL, expires_at REAL NOT NULL
);
-- Gates on a whole task or change. Those on a single attempt are in agent_runs.gates; the view joins both.
CREATE TABLE gate_results (
  id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES workflow_runs(id), task_id INTEGER REFERENCES tasks(id),
  run_uuid TEXT, gate_type TEXT NOT NULL, name TEXT NOT NULL, passed INTEGER, detail TEXT NOT NULL DEFAULT '',
  evidence TEXT NOT NULL DEFAULT '', at TEXT NOT NULL
);
CREATE INDEX gate_results_run ON gate_results(run_id, id);
CREATE VIEW quality_gate_results AS
  SELECT run_id, task_id, run_uuid, gate_type, name, passed, detail, evidence, at FROM gate_results
  UNION ALL
  SELECT a.run_id, a.task_id, a.uuid, 'attempt', json_extract(g.value, '$.gate'), json_extract(g.value, '$.passed'),
    json_extract(g.value, '$.detail'), a.log_dir, a.ended_at
  FROM agent_runs a, json_each(a.gates) g WHERE a.gates IS NOT NULL;

ALTER TABLE approvals ADD COLUMN task_id INTEGER REFERENCES tasks(id);
ALTER TABLE approvals ADD COLUMN revision INTEGER;
ALTER TABLE approvals ADD COLUMN payload TEXT NOT NULL DEFAULT '{}'; -- action, reason, files, risk, choices
ALTER TABLE agent_runs ADD COLUMN attempt INTEGER;                  -- of its task, counted from 1
ALTER TABLE agent_runs ADD COLUMN previous_uuid TEXT;               -- the attempt this one retries
ALTER TABLE artifacts ADD COLUMN task_id INTEGER REFERENCES tasks(id);
ALTER TABLE artifacts ADD COLUMN run_uuid TEXT;

-- Rows with a type are the audit trail: small facts for code to read. The others are messages for people.
ALTER TABLE events ADD COLUMN type TEXT;
ALTER TABLE events ADD COLUMN task_id INTEGER;
ALTER TABLE events ADD COLUMN run_uuid TEXT;
ALTER TABLE events ADD COLUMN actor TEXT NOT NULL DEFAULT 'forge';
ALTER TABLE events ADD COLUMN payload TEXT NOT NULL DEFAULT '{}';
