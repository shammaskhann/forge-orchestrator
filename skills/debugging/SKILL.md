---
name: debugging
description: Find the cause of a failure before changing code.
---
- Start from the first real error in the output, not the last line.
- Trace the failing value back to where it goes wrong, and name that line.
- Several failures often share one cause. Fix causes, not symptoms.
- Compare code and test with the requirement before deciding which is wrong.
- Never hide a failure by removing an assertion, widening an exception or skipping a test.
