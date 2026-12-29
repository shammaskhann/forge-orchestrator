---
id: quality.code-review
name: Code review
version: 1.1.0
description: Review a change for correctness, security and test quality.
tags: [review, security]
capabilities: [review.change, security.review]
---
- Trace each requirement to the code that meets it and to the test that proves it.
- Correctness: edge cases, error paths, races between check and update, resource cleanup.
- Security: authentication gaps, injection, secrets in code or logs, weak randomness or hashing, tokens accepted
  with the wrong type or algorithm, data exposed across users.
- Configuration: what happens when each setting is missing or empty? It must fail safely, never fall back to a
  known secret.
- Tests: do they assert the behaviour, and would they fail if the feature broke?
- Confirm a suspicion by reading the code around it before you report it. Say what input causes what wrong result.
- Style preferences are not findings.
