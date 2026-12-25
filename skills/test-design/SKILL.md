---
name: test-design
description: Write automated tests from requirements. Use when creating or repairing tests.
---
- Cover each acceptance criterion with at least one test. Name the test after the behaviour.
- Include failure paths: invalid input, missing or expired credentials, reuse, boundaries and repeated calls.
- Test through the public interface in the design. Do not assert on private details or invent requirements.
- Give each test its own state. Use fixtures, temporary folders and a controlled clock; never sleep or use the network.
- Assert on specific values and status codes. A test that cannot fail is a defect.
- Where the requirements are ambiguous, leave that case out and mention it in your summary.
