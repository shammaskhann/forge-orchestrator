-- An index of the definition files, rebuilt from them at any time. Only `enabled` is the user's own choice.
CREATE TABLE agents (
  id TEXT PRIMARY KEY, version TEXT NOT NULL, name TEXT NOT NULL, department TEXT NOT NULL,
  definition_path TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, content_hash TEXT NOT NULL,
  present INTEGER NOT NULL DEFAULT 1  -- 0 once the file is gone; the row keeps the user's choice
);
CREATE TABLE capabilities (
  id TEXT PRIMARY KEY, description TEXT NOT NULL, compatible_capabilities TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE agent_capabilities (
  agent_id TEXT NOT NULL REFERENCES agents(id), capability_id TEXT NOT NULL, priority INTEGER NOT NULL,
  PRIMARY KEY (agent_id, capability_id)
);
-- project_id 0 holds the skills that ship with FORGE; project skills belong to their project.
CREATE TABLE skills (
  project_id INTEGER NOT NULL DEFAULT 0, id TEXT NOT NULL, version TEXT NOT NULL, path TEXT NOT NULL,
  description TEXT NOT NULL, metadata_json TEXT NOT NULL, content_hash TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1, present INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (project_id, id)
);
CREATE TABLE skill_dependencies (
  project_id INTEGER NOT NULL DEFAULT 0, skill_id TEXT NOT NULL, dependency_skill_id TEXT NOT NULL,
  version_constraint TEXT NOT NULL DEFAULT '', PRIMARY KEY (project_id, skill_id, dependency_skill_id)
);
CREATE TABLE agent_skills (
  agent_id TEXT NOT NULL REFERENCES agents(id), skill_id TEXT NOT NULL, relation TEXT NOT NULL,
  PRIMARY KEY (agent_id, skill_id)
);
CREATE TABLE project_skill_overrides (
  project_id INTEGER NOT NULL REFERENCES projects(id), skill_id TEXT NOT NULL, version TEXT NOT NULL,
  override_path TEXT NOT NULL, mode TEXT NOT NULL, PRIMARY KEY (project_id, skill_id, override_path)
);
ALTER TABLE projects ADD COLUMN manifest_path TEXT;
ALTER TABLE projects ADD COLUMN stack_json TEXT;
ALTER TABLE projects ADD COLUMN content_hash TEXT;

-- What one prompt was made of, and what was left out and why. Rows are never changed.
CREATE TABLE run_context_items (
  id INTEGER PRIMARY KEY, context_id TEXT NOT NULL, run_id TEXT NOT NULL REFERENCES workflow_runs(id),
  stage TEXT NOT NULL, task_id TEXT NOT NULL, agent_id TEXT NOT NULL, item_type TEXT NOT NULL,
  item_id TEXT NOT NULL, version TEXT NOT NULL, content_hash TEXT NOT NULL, included INTEGER NOT NULL,
  selection_reason TEXT NOT NULL, estimated_tokens INTEGER NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX run_context_items_run ON run_context_items(run_id, context_id, id);
CREATE TABLE registry_events (
  event_id INTEGER PRIMARY KEY, event_type TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL,
  timestamp TEXT NOT NULL, details_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX registry_events_entity ON registry_events(entity_type, entity_id, event_id);

ALTER TABLE agent_runs ADD COLUMN context_id TEXT;       -- the run_context_items behind this attempt
ALTER TABLE agent_runs ADD COLUMN context_hash TEXT;     -- of the composed prompt
ALTER TABLE agent_runs ADD COLUMN agent_version TEXT;
ALTER TABLE agent_runs ADD COLUMN agent_hash TEXT;
ALTER TABLE tasks ADD COLUMN capabilities TEXT NOT NULL DEFAULT '[]';
ALTER TABLE tasks ADD COLUMN agent_reason TEXT NOT NULL DEFAULT '';
