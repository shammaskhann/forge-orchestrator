---
id: engineering.api-design
name: API design
version: 1.1.0
description: Design or implement HTTP APIs and module interfaces. Use when defining endpoints, payloads or error responses.
tags: [api, rest, http]
capabilities: [architecture.design, backend.api, frontend.integration]
---
- Follow the project's existing URL, naming and error-body style before any general rule.
- Specify every endpoint: method, path, auth, request body, success status and body, and each error status.
- Use 401 for missing or invalid credentials, 403 for a known user without permission, 409 for conflicts and
  422 (or the framework's default) for invalid input.
- Do not reveal which part of a login failed.
- Validate at the boundary and keep business rules out of route handlers.
