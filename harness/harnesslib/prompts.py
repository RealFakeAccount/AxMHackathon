CONTEXT = """Read AGENTS.md and the numbered event/*.md files. The first brief is the original
spec. Amendments change the rules they address. The operator owns approvals, Git commits and
publication. Use synthetic local fixtures. Keep secrets and identifying data out of responses."""

PLAN = """Return Markdown for docs/plan.md. Map each requirement to a stable REQ-001 style ID,
expected observable result, test name and open question. Separate explicit rules from proposed
assumptions. Expose contradictions with the original wording so the operator can resolve them.
Read the previous plan when handling a twist. Preserve IDs for unchanged rules, mark superseded
IDs, name replacements, and identify migration or compatibility concerns. Include a short path
to the first working Compose boot. Do not implement the application."""

TESTS = """Read docs/plan.md. Write flat Python stdlib unittest modules for the contract in
checks/{contract,security,load}/test_*.py. Include requirement IDs like REQ_001 in test method
names or REQ-001 in docstrings. Exercise actual documented inputs and expected outcomes against
the local Compose app's public interface. Check errors, defaults and boundaries when specified.
For security, check a relevant defensive property using synthetic data. For load, issue bounded
concurrent local operations and assert an observable state invariant. Use finite I/O timeouts.
If the spec defines a retryable operation, verify a repeat leaves the expected final state.
Use harnesslib.load.race(clients, operation) for 2–32 synchronized calls when appropriate.
Each suite inherits COMPOSE_PROJECT_NAME for 'docker compose port SERVICE PORT' discovery.
Tests must be independently repeatable. Keep the suite dependencies in checks/ or the Python
standard library. On a twist, add the new behavior as a test that distinguishes the old app;
turn expected HTTP error responses into an explicit status assertion. Keep prior tests.
For an explicitly superseded assertion, append a section '## <latest brief filename>' to
docs/test-changes.md. List every renamed, edited or removed old check file on its own line,
'- checks/... | REQ-001 | reason from the new brief'. Edit only checks/ and that change record.
Leave ambiguous decisions in the handoff for the operator. Do not implement the application."""

BUILD = """Read docs/plan.md, the original briefs, and the approved acceptance checks. Build
the smallest working slice and run its project tests. On a twist, patch the relevant behavior
and preserve earlier guarantees. The operator approved the plan and acceptance tests. Preserve
them, their helpers, the harness and Git history. Follow the AGENTS.md correction rule for
operator feedback. Include the observed failing and passing check in the handoff, or say which
result you could not run. Add routine application unit tests with the app. Supply
a Compose project that boots with 'docker compose up' on a fresh clone without an .env, keys,
or extra setup. Include useful service readiness and project-scoped state. Write a judge-facing
README with the start command, a real worked input and expected output, architecture decisions,
how the load invariant is enforced, and known limitations. Link docs/plan.md, docs/HARNESS.md,
docs/verification.md and sessions/. Only report observed outcomes. The host will run acceptance
checks and record the results. Finish with a concise handoff, including unresolved risks."""

REPAIR = """Read the compact host diagnostic at the following path. Use its failing assertion
as the regression when it already captures the correction. Otherwise, add a focused test under
regressions/ that exposes the missing behavior before fixing the underlying fault. Fix the app or
documentation and keep existing regression assertions intact. Preserve the approved plan, briefs,
acceptance tests, harness and Git history. If you see a conflict with the contract, identify the
exact clauses in your handoff for the operator. The host will rerun the acceptance suite.
Diagnostic file: """
