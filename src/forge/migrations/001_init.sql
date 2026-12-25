CREATE TABLE projects (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, path TEXT NOT NULL UNIQUE,
  config TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE workflow_runs (
  id TEXT PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id), request TEXT NOT NULL,
  notes TEXT NOT NULL DEFAULT '', stage TEXT NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
  base_sha TEXT NOT NULL, config TEXT NOT NULL, plan TEXT, design TEXT, review TEXT,
  fix_round INTEGER NOT NULL DEFAULT 0, cancel_requested INTEGER NOT NULL DEFAULT 0,
  owner_pid INTEGER, owner_started REAL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE tasks (
  id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES workflow_runs(id), key TEXT NOT NULL,
  kind TEXT NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL, agent TEXT NOT NULL,
  acceptance TEXT NOT NULL, status TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '', base_sha TEXT,
  UNIQUE (run_id, key)
);
CREATE TABLE task_dependencies (
  task_id INTEGER NOT NULL REFERENCES tasks(id), depends_on INTEGER NOT NULL REFERENCES tasks(id),
  PRIMARY KEY (task_id, depends_on)
);
-- One row per attempt. Rows are never reused for a retry.
CREATE TABLE agent_runs (
  id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES workflow_runs(id),
  task_id INTEGER REFERENCES tasks(id), stage TEXT NOT NULL, agent TEXT NOT NULL, engine TEXT NOT NULL,
  model TEXT, status TEXT NOT NULL, error_kind TEXT, error TEXT, pid INTEGER, pid_started REAL,
  peak_mb INTEGER, usage TEXT, changed_files TEXT, log_dir TEXT NOT NULL,
  started_at TEXT NOT NULL, ended_at TEXT
);
CREATE TABLE approvals (
  id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES workflow_runs(id), kind TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', comment TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL, decided_at TEXT
);
CREATE TABLE artifacts (
  id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES workflow_runs(id), kind TEXT NOT NULL,
  path TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE events (
  id INTEGER PRIMARY KEY, run_id TEXT REFERENCES workflow_runs(id), at TEXT NOT NULL,
  kind TEXT NOT NULL, message TEXT NOT NULL
);
CREATE INDEX events_run ON events(run_id, id);
CREATE INDEX agent_runs_run ON agent_runs(run_id, id);
