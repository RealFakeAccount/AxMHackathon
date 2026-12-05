# Event coding instructions

- Read the numbered organizer briefs in `event/` in order. Each amendment supersedes only the requirements it addresses. Keep the originals intact.
- The planner owns `docs/plan.md`. Assign stable IDs such as `REQ-001` and map each to an observable outcome, a test and any open question or assumption.
- The test author owns `checks/` and `docs/test-changes.md`. Write independent tests against the public interface using disposable local data. Capture boundary behavior and a meaningful invariant after concurrent requests. Give every I/O operation a timeout.
- The builder owns the app, its tests, Compose startup and the judge-facing README. Preserve approved checks, briefs and harness files.
- Default to uncommented application code. Use comments for a non-obvious constraint or a required directive. Fix the underlying cause when a workaround needs a paragraph to justify it.
- When the operator catches a shortcut, reuse a check that already catches it or add a focused `unittest` in `regressions/test_*.py`. Show it failing on the old behavior, fix the cause, then rerun it. For a forbidden code pattern, make the lint error name the supported alternative. Keep existing regression assertions intact.
- Start the finished app with `docker compose up`. Include one reproducible input/output example, explain consequential design choices and link the verification results.
- The operator approves tests, reviews event transcripts and publishes. The host runs `./harness verify` and `./harness judge`. Report failures and remaining risks with the observed evidence. Keep credentials and raw logs out of commits.
