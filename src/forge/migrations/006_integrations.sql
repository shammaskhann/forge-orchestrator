-- An index of the integration definition files, plus the user's own choices about them. No credential is stored
-- anywhere in this database: auth_ref names an entry in Windows' protected storage.
CREATE TABLE integrations (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, adapter TEXT NOT NULL DEFAULT '',
  version TEXT NOT NULL, trust TEXT NOT NULL, source TEXT NOT NULL,       -- builtin, global or project:<id>
  definition_path TEXT NOT NULL, definition TEXT NOT NULL,                -- the effective definition as JSON
  auth_ref TEXT, config_hash TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 0, enabled_hash TEXT,                  -- the config_hash the user switched on
  present INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL
);
-- The last known state of each connection. project_id 0 means it is not about one project.
CREATE TABLE integration_connections (
  integration_id TEXT NOT NULL REFERENCES integrations(id), project_id INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', version TEXT, protocol_version TEXT, latency_ms INTEGER,
  failures INTEGER NOT NULL DEFAULT 0,                                    -- in a row
  checked_at TEXT NOT NULL, ok_at TEXT, PRIMARY KEY (integration_id, project_id)
);
-- Tools of MCP servers, connectors and FORGE itself. Being listed here allows nothing.
CREATE TABLE integration_operations (
  integration_id TEXT NOT NULL REFERENCES integrations(id), name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
  input_schema TEXT NOT NULL, output_schema TEXT, risk TEXT, idempotent INTEGER NOT NULL DEFAULT 0,
  scopes TEXT NOT NULL DEFAULT '[]', target TEXT NOT NULL DEFAULT '',
  schema_hash TEXT NOT NULL, reviewed_hash TEXT,                          -- the schema_hash the user reviewed
  present INTEGER NOT NULL DEFAULT 1, seen_at TEXT NOT NULL, PRIMARY KEY (integration_id, name)
);
CREATE TABLE provider_models (
  provider_id TEXT NOT NULL REFERENCES integrations(id), model TEXT NOT NULL, context_limit INTEGER,
  info TEXT NOT NULL, PRIMARY KEY (provider_id, model)
);
CREATE TABLE credential_refs (
  ref TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT 'token', scopes TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL,
  expires_at TEXT, updated_at TEXT NOT NULL, used_at TEXT
);
-- A call that waits for the user. The exact arguments are kept because approving runs exactly them, once.
CREATE TABLE tool_approvals (
  id INTEGER PRIMARY KEY, status TEXT NOT NULL DEFAULT 'pending',         -- approved, rejected, expired, used
  integration_id TEXT NOT NULL, operation TEXT NOT NULL, risk TEXT NOT NULL, target TEXT NOT NULL DEFAULT '',
  arguments TEXT NOT NULL, arguments_hash TEXT NOT NULL, config_hash TEXT NOT NULL,
  schema_hash TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', caller TEXT NOT NULL, run_id TEXT REFERENCES workflow_runs(id), task_id INTEGER REFERENCES tasks(id),
  idempotency_key TEXT NOT NULL DEFAULT '', correlation_id TEXT NOT NULL,
  comment TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, expires_at TEXT NOT NULL, decided_at TEXT
);
CREATE INDEX tool_approvals_status ON tool_approvals(status, id);
-- The audit trail: one row per call, also when it was refused. Rows are finished once and never changed again.
CREATE TABLE tool_invocations (
  id INTEGER PRIMARY KEY, correlation_id TEXT NOT NULL, integration_id TEXT NOT NULL, operation TEXT NOT NULL,
  config_hash TEXT, integration_version TEXT, risk TEXT, decision TEXT NOT NULL, -- allowed, denied, approval_required, preview
  reason TEXT NOT NULL DEFAULT '', approval_id INTEGER REFERENCES tool_approvals(id),
  actor TEXT NOT NULL, agent_id TEXT NOT NULL DEFAULT '', project_id INTEGER, run_id TEXT REFERENCES workflow_runs(id),
  task_id INTEGER, run_uuid TEXT, target TEXT NOT NULL DEFAULT '',
  arguments TEXT NOT NULL DEFAULT '{}',                                   -- redacted and cut short
  arguments_hash TEXT NOT NULL, idempotency_key TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL, error_code TEXT, error TEXT, attempts INTEGER NOT NULL DEFAULT 0, latency_ms INTEGER,
  provider_request_id TEXT, artifact TEXT, started_at TEXT NOT NULL, finished_at TEXT
);
CREATE INDEX tool_invocations_run ON tool_invocations(run_id, id);
CREATE INDEX tool_invocations_integration ON tool_invocations(integration_id, id);
CREATE UNIQUE INDEX tool_invocations_once ON tool_invocations(integration_id, operation, idempotency_key)
  WHERE idempotency_key != '' AND decision = 'allowed';
-- Direct model calls. Coding runtimes report theirs in agent_runs.usage; the view joins both.
CREATE TABLE model_calls (
  id INTEGER PRIMARY KEY, correlation_id TEXT NOT NULL, run_id TEXT REFERENCES workflow_runs(id), task_id INTEGER,
  provider_id TEXT NOT NULL, model TEXT NOT NULL, purpose TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
  error_code TEXT, finish_reason TEXT, input_tokens INTEGER, output_tokens INTEGER, cached_tokens INTEGER,
  cost REAL, currency TEXT, provenance TEXT NOT NULL,                     -- of the counts; unknown stays NULL
  latency_ms INTEGER, provider_request_id TEXT, at TEXT NOT NULL
);
-- Why work went to one model or runtime and not to another.
CREATE TABLE routing_decisions (
  id INTEGER PRIMARY KEY, run_id TEXT REFERENCES workflow_runs(id), task_id INTEGER, needs TEXT NOT NULL,
  chosen TEXT, fallback_from TEXT, candidates TEXT NOT NULL, at TEXT NOT NULL
);
CREATE VIEW usage_records AS
  SELECT 'model:' || id AS id, run_id, task_id, provider_id AS source, model, input_tokens, output_tokens,
    cached_tokens, cost, currency, provenance, status, at FROM model_calls
  UNION ALL
  SELECT 'agent:' || id, run_id, task_id, engine, model, json_extract(usage, '$.input_tokens'),
    json_extract(usage, '$.output_tokens'), json_extract(usage, '$.cached_tokens'),
    json_extract(usage, '$.estimated_usd'), CASE WHEN json_extract(usage, '$.estimated_usd') IS NULL THEN NULL ELSE 'USD' END,
    COALESCE(json_extract(usage, '$.usage_source'), 'unavailable'), status, started_at FROM agent_runs;

-- What the tool server of an attempt may assume about whoever calls it.
ALTER TABLE agent_runs ADD COLUMN cwd TEXT;
ALTER TABLE agent_runs ADD COLUMN writes TEXT;                            -- code, tests, docs or nothing
ALTER TABLE workflow_runs ADD COLUMN template TEXT NOT NULL DEFAULT '';   -- id@hash of the workflow template
ALTER TABLE workflow_runs ADD COLUMN tools TEXT;                          -- JSON patterns the template allows; NULL: no extra limit
