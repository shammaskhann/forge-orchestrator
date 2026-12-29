---
id: engineering.python-backend
name: Python backend
version: 1.1.0
description: Write Python backend code. Use for FastAPI, Flask or plain Python service work.
tags: [python, fastapi, flask]
capabilities: [backend.api, backend.integration]
dependencies: ["global.secure-coding@^1.0"]
project_types: [python]
paths: ["*.py"]
---
- Match the project's layout, typing style and dependencies. Use full type hints on public functions.
- Use timezone-aware UTC datetimes. Make the clock injectable when behaviour depends on time.
- Make check-then-change operations atomic: one transaction, or a conditional UPDATE whose row count you test.
- Raise specific exceptions; do not swallow errors.
