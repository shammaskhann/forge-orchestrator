"""The database's index of the definition files, the user's on/off choices and the record of each prompt.

The files are the definitions. Everything here but `enabled` can be rebuilt from them.
"""

import json
import sqlite3
import uuid

from .context import redact
from .db import DB, now
from .definitions import Composed, RegistryError, Skill
from .registry import Registry

_TABLES = {"agent": "agents", "skill": "skills"}
_MESSAGES = 20  # kept per validation event


def _json(value) -> str:
    return json.dumps(value, sort_keys=True)


class RegistryStore:
    def __init__(self, db: DB):
        self.db = db

    def _event(self, event_type: str, entity_type: str, entity_id, details: dict | None = None) -> None:
        self.db.insert(
            "registry_events", event_type=event_type, entity_type=entity_type, entity_id=str(entity_id),
            timestamp=now(), details_json=_json(details or {}),
        )  # fmt: skip

    # ---- the user's choices

    def off(self, project_id: int = 0) -> set[str]:
        """Ids of the agents and skills the user turned off."""
        rows = self.db.all(
            "SELECT id FROM agents WHERE enabled = 0 "
            "UNION SELECT id FROM skills WHERE enabled = 0 AND project_id IN (0, ?)",
            project_id,
        )
        return {r["id"] for r in rows}

    def set_enabled(self, kind: str, id: str, on: bool, project_id: int = 0) -> None:
        table = _TABLES[kind]
        where, args = "id = ?", [id]
        if kind == "skill":
            where += " AND project_id = ?"
            args.append(project_id if id.startswith("project.") else 0)
        with self.db.tx():
            row = self.db.one(f"SELECT enabled FROM {table} WHERE {where}", *args)
            if row is None:
                hint = "; register the project with `forge init`" if id.startswith("project.") else ""
                raise RegistryError(f"no {kind} {id} in the index; see `forge {kind} list`{hint}")
            if bool(row["enabled"]) != on:
                self.db.run(f"UPDATE {table} SET enabled = ? WHERE {where}", int(on), *args)
                details = {"project_id": args[1]} if len(args) > 1 and args[1] else {}
                self._event("enabled" if on else "disabled", kind, id, details)

    # ---- the index

    def sync(self, registry: Registry, project_id: int = 0) -> list[tuple[str, str, str]]:
        """Make the index match the files. Returns (event, kind, id) for each real change.

        Writes nothing when nothing changed. A file that is there but cannot be read keeps its old rows.
        """
        broken = {p.where for p in registry.problems}
        # Project skills can only be judged when both the folder and its project are known.
        projects = [0, project_id] if project_id and registry.project else [0]
        changes: list[tuple[str, str, str]] = []
        with self.db.tx():
            kept_agents = self._sync_agents(registry, broken, changes)
            kept_skills = self._sync_skills(registry, project_id, projects, broken, changes)
            self._sync_links(registry, project_id, projects, kept_agents, kept_skills)
        return changes

    def _sync_agents(self, registry: Registry, broken: set, changes: list) -> set[str]:
        """Returns the ids whose file could not be read."""
        old = {r["id"]: r for r in self.db.all("SELECT * FROM agents")}
        for id, a in sorted(registry.all_agents.items()):
            values = {
                "version": a.version, "name": a.name, "department": a.department,
                "definition_path": a.definition_path, "content_hash": a.content_hash, "present": 1,
            }  # fmt: skip
            self._put("agent", {"id": id}, values, old.get(id), changes)
        kept = set()
        for id in sorted(set(old) - set(registry.all_agents)):
            if old[id]["definition_path"] in broken:
                kept.add(id)
            else:
                self._gone("agent", {"id": id}, old[id], changes)
        return kept

    def _sync_skills(self, registry: Registry, project_id: int, projects: list, broken: set, changes: list):
        """Returns the (project_id, id) whose file could not be read."""
        marks = ", ".join("?" * len(projects))
        rows = self.db.all(f"SELECT * FROM skills WHERE project_id IN ({marks})", *projects)
        old = {(r["project_id"], r["id"]): r for r in rows}
        found = {}
        for s in registry.skills.values():
            pid = project_id if s.scope == "project" else 0
            if s.scope != "project" or pid in projects[1:]:
                found[pid, s.id] = s
        for (pid, id), s in sorted(found.items()):
            values = {
                "version": s.version, "path": s.path, "description": s.description,
                "metadata_json": _json(s.model_dump(exclude={"path", "content_hash"})),
                "content_hash": s.content_hash, "present": 1,
            }  # fmt: skip
            self._put("skill", {"project_id": pid, "id": id}, values, old.get((pid, id)), changes)
        kept = set()
        for pid, id in sorted(set(old) - set(found)):
            if old[pid, id]["path"] in broken:
                kept.add((pid, id))
            else:
                self._gone("skill", {"project_id": pid, "id": id}, old[pid, id], changes)
        return kept

    def _put(self, kind: str, key: dict, new: dict, old: sqlite3.Row | None, changes: list) -> None:
        """Insert or update one row. `enabled` is never written."""
        table = _TABLES[kind]
        if old is None:
            self.db.insert(table, **key, **new)
        elif any(old[c] != v for c, v in new.items()):
            self._set(table, key, new)
        details = {k: v for k, v in key.items() if k == "project_id" and v}
        if old is None or not old["present"]:
            event = "added"
            details |= {"version": new["version"], "hash": new["content_hash"]}
        elif old["content_hash"] != new["content_hash"] or old["version"] != new["version"]:
            event = "changed"
            details |= {
                "old_version": old["version"], "version": new["version"],
                "old_hash": old["content_hash"], "hash": new["content_hash"],
            }  # fmt: skip
            if old["version"] == new["version"]:
                details["version_unchanged"] = True
        else:
            return
        self._event(event, kind, key["id"], details)
        changes.append((event, kind, key["id"]))

    def _gone(self, kind: str, key: dict, old: sqlite3.Row, changes: list) -> None:
        if old["present"]:
            self._set(_TABLES[kind], key, {"present": 0})
            details = {k: v for k, v in key.items() if k == "project_id" and v}
            self._event("removed", kind, key["id"], details | {"version": old["version"]})
            changes.append(("removed", kind, key["id"]))

    def _set(self, table: str, key: dict, values: dict) -> None:
        sets = ", ".join(f"{c} = ?" for c in values)
        where = " AND ".join(f"{c} = ?" for c in key)
        self.db.run(f"UPDATE {table} SET {sets} WHERE {where}", *values.values(), *key.values())

    def _sync_links(self, registry, project_id, projects, kept_agents: set, kept_skills: set) -> None:
        capabilities = [(c.id, c.description, _json(c.compatible)) for c in registry.capabilities.values()]
        self._match("capabilities", ("id", "description", "compatible_capabilities"), capabilities)

        def resolve(ref: str) -> Skill | None:
            try:
                return registry.skill(ref)
            except RegistryError:
                return None  # the registry's checks report it

        offered, used = [], {}
        for a in registry.all_agents.values():
            offered += [(a.id, c, n) for n, c in enumerate(dict.fromkeys(a.capabilities))]
            # Required comes last, so it wins when a skill is listed both ways.
            for relation, refs in (("default", a.skills), ("required", a.required_skills)):
                for ref in refs:
                    # Project skills differ between projects, and this table has no project.
                    if (s := resolve(ref)) and s.scope != "project":
                        used[a.id, s.id] = relation
        self._match(
            "agent_capabilities", ("agent_id", "capability_id", "priority"), offered,
            keep=lambda r: r["agent_id"] in kept_agents,
        )  # fmt: skip
        self._match(
            "agent_skills", ("agent_id", "skill_id", "relation"), [(*k, v) for k, v in used.items()],
            keep=lambda r: r["agent_id"] in kept_agents,
        )  # fmt: skip

        needs, overrides = {}, []
        for s in registry.skills.values():
            pid = project_id if s.scope == "project" else 0
            if s.scope == "project" and pid not in projects[1:]:
                continue
            for ref, constraint in s.needs:
                found = resolve(ref)
                needs[pid, s.id, found.id if found else ref] = constraint
            if pid and s.overrides:
                overrides.append((pid, s.overrides, s.version, s.path, s.mode))
        self._match(
            "skill_dependencies", ("project_id", "skill_id", "dependency_skill_id", "version_constraint"),
            [(*k, v) for k, v in needs.items()],
            keep=lambda r: r["project_id"] not in projects or (r["project_id"], r["skill_id"]) in kept_skills,
        )  # fmt: skip
        self._match(
            "project_skill_overrides", ("project_id", "skill_id", "version", "override_path", "mode"),
            overrides,
            keep=lambda r: r["project_id"] not in projects[1:]
            or any(r["project_id"] == pid for pid, _ in kept_skills),
        )  # fmt: skip

    def _match(self, table: str, columns: tuple, rows: list, keep=lambda row: False) -> None:
        """Delete and insert only the rows that differ. Rows that `keep` accepts are left alone."""
        found = self.db.all(f"SELECT {', '.join(columns)} FROM {table}")
        have = {tuple(r) for r in found if not keep(r)}
        kept = {tuple(r) for r in found if keep(r)}
        want = set(rows) - kept
        where = " AND ".join(f"{c} = ?" for c in columns)
        for row in sorted(have - want):
            self.db.run(f"DELETE FROM {table} WHERE {where}", *row)
        for row in sorted(want - have):
            self.db.insert(table, **dict(zip(columns, row, strict=True)))

    # ---- projects and validation

    def record_project(
        self, project_id: int, manifest_path: str, stack: list[str], content_hash: str
    ) -> None:
        new = {"manifest_path": manifest_path, "stack_json": _json(stack), "content_hash": content_hash}
        with self.db.tx():
            old = self.db.one("SELECT * FROM projects WHERE id = ?", project_id)
            if old is None:
                raise RegistryError(f"no project {project_id}; register it with `forge init`")
            if any(old[c] != v for c, v in new.items()):
                self.db.update("projects", project_id, **new)
            if old["content_hash"] != content_hash:
                details = {"old_hash": old["content_hash"], "hash": content_hash}
                self._event("changed", "project", project_id, details)

    def record_validation(self, problems: list) -> None:
        ordered = sorted(problems, key=lambda p: (p.level != "error", str(p)))
        details = {
            "errors": sum(p.level == "error" for p in ordered),
            "warnings": sum(p.level != "error" for p in ordered),
            "messages": [redact(f"{p.level}: {p}") for p in ordered[:_MESSAGES]],
        }
        with self.db.tx():
            last = self.db.one(
                "SELECT details_json FROM registry_events WHERE event_type = 'validated' "
                "ORDER BY event_id DESC LIMIT 1"
            )
            if last is None or last["details_json"] != _json(details):
                self._event("validated", "registry", "registry", details)

    # ---- what prompts were made of

    def record_context(self, composed: Composed, *, run_id: str, stage: str, task_id: str) -> str:
        context_id, stamp = uuid.uuid4().hex, now()
        with self.db.tx():
            for e in composed.entries:
                self.db.insert(
                    "run_context_items", context_id=context_id, run_id=run_id, stage=stage,
                    task_id=task_id, agent_id=composed.agent, item_type=e.item_type, item_id=e.item_id,
                    version=e.version, content_hash=e.content_hash, included=int(e.included),
                    selection_reason=redact(e.reason), estimated_tokens=e.estimated_tokens, created_at=stamp,
                )  # fmt: skip
        return context_id

    def context(self, context_id: str) -> list[sqlite3.Row]:
        return self.db.all("SELECT * FROM run_context_items WHERE context_id = ? ORDER BY id", context_id)

    def contexts(self, run_id: str) -> list[sqlite3.Row]:
        """One row for each prompt of a run, oldest first, with the tokens of what was included."""
        return self.db.all(
            "SELECT context_id, stage, task_id, agent_id, "
            "SUM(CASE WHEN included THEN estimated_tokens ELSE 0 END) AS tokens, "
            "MIN(created_at) AS created_at FROM run_context_items WHERE run_id = ? "
            "GROUP BY context_id ORDER BY MIN(id)",
            run_id,
        )

    def events(self, limit: int = 50, entity: str | None = None) -> list[sqlite3.Row]:
        """The latest events, newest first. `entity` is an id or a kind such as `skill`."""
        where = "WHERE entity_id = ? OR entity_type = ?" if entity else ""
        args = (entity, entity) if entity else ()
        return self.db.all(
            f"SELECT * FROM registry_events {where} ORDER BY event_id DESC LIMIT ?", *args, limit
        )
