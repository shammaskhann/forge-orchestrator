---
name: python-backend
description: Write Python backend code. Use for FastAPI, Flask or plain Python service work.
---
- Match the project's layout, typing style and dependencies. Use full type hints on public functions.
- Read secrets from configuration and fail clearly at startup if one is missing. Never commit a real or default secret.
- Use timezone-aware UTC datetimes. Make the clock injectable when behaviour depends on time.
- Make check-then-change operations atomic: one transaction, or a conditional UPDATE whose row count you test.
- Hash passwords with a dedicated password hash. Store only a hash of long-lived tokens.
- For JWTs, pin the accepted algorithms, require the expiry claim and check the token type.
- Raise specific exceptions; do not swallow errors.
