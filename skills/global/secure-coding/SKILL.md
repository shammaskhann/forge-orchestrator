---
id: global.secure-coding
name: Secure coding
version: 1.0.0
description: Security rules for every change to code. A project can add to them but not weaken them.
tags: [security, secrets, passwords]
policy: true
rules:
  secrets-in-code: never
  default-secret: never
  sensitive-data-in-logs: never
---
- Read secrets from configuration and fail clearly at startup if one is missing. Never commit a real or default secret.
- Treat input as hostile: bound parameters for SQL, no shell strings built from it, no paths that leave their folder.
- Check on the server that this user may do this, for every request and every record.
- Hash passwords with a dedicated password hash. Store only a hash of long-lived tokens.
- For JWTs, pin the accepted algorithms, require the expiry claim and check the token type.
- Keep passwords, tokens and personal data out of logs, errors and responses.
