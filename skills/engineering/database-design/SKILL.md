---
id: engineering.database-design
name: Database design
version: 1.0.0
description: Design schemas, migrations and queries that are safe on existing data.
tags: [sql, migration, schema]
capabilities: [database.schema, database.query]
---
- Follow the project's migration tool, naming and numbering. Never edit a migration that may already have run.
- Make a migration safe on existing rows: add nullable or defaulted columns, fill them, then add the constraint.
- Put rules in the database: keys, NOT NULL, UNIQUE, CHECK. Choose what deleting a parent does to its children.
- Add an index for each lookup and join the design needs, and no others.
- Avoid one query per row in a loop. Bound every list that can grow.
