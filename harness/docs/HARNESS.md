# Event-day operator guide

## Machine setup

Use Python 3.9+, Git, a running Docker engine with Compose and a Codex CLI that supports `codex exec --ephemeral --ignore-user-config`. The builder uses your saved ChatGPT login or an explicit `CODEX_API_KEY` or `OPENAI_API_KEY`. Set `HARNESS_MODEL` to choose a model for the run. `HARNESS_AGENT_SECONDS` sets the timeout for each agent turn in whole seconds. Run the harness in a dedicated checkout with synthetic test data.

## The first contract

1. Save the organizer's brief outside the checkout as UTF-8 text or Markdown. Run `./harness kickoff ~/Downloads/spec.md`. The harness preserves the original in `event/001-kickoff.md` and drafts a plan. A test author receives a separate temporary checkout with the briefs, plan, existing checks and load helper. The harness imports the proposed tests for your review.
2. Read `docs/plan.md` against the brief. For each ID, check the expected public behavior, the named test and any assumption. Inspect assertions in `checks/`. An invalid request, a boundary value and a concurrency result often expose different mistakes. Choose cases that follow from this spec.
3. Run `./harness approve` after review. This records the approved contract and test suite in Git. The approval travels with repository history. Keep the branch history when publishing.
4. Run `./harness run`. One builder implements the app. The host boots Compose, waits for readiness and exercises all three suites. An app failure can trigger up to two repair attempts per run. A missing Docker engine requires an environment fix. Each verification attempt records its outcome.
5. Read `docs/verification.md` after a passing run. Review the diff and event chat logs, then commit the working v1 before the twist. This gives you a specific revision to demonstrate.

### What each suite checks

| Suite | Example of what to assert |
| --- | --- |
| `checks/contract/` | For a specified input, assert the exact response and resulting state, including any ordering or error behavior the brief promises. |
| `checks/security/` | Using synthetic local records and identities, verify a promised access boundary or input-validation rule. |
| `checks/load/` | Run concurrent operations, then read the final state and assert an invariant. Apply a latency threshold only when the brief specifies one. |

Use Python stdlib `unittest` modules named `test_*.py`. Include the requirement ID in each test name or docstring. A test can resolve a port with `docker compose port SERVICE PORT` using the inherited Compose project name. The helper `harnesslib.load.race(clients, operation)` starts 2–32 local operations together, propagates exceptions and reports p50/p95 latency. Each call needs its own timeout.

## A correction during the build

Once the active harness command returns or you interrupt it, open Codex in this checkout. Describe the input, the shortcut you saw and the expected outcome. For example, if the spec promises stable ordering, say “Two entries have the same timestamp. The second request swapped them. Show the failing check, fix it, and rerun it.” Codex can reuse an existing failing check or add a new flat `regressions/test_*.py` module after approval. For a lint rule, make the test exercise the rule and include the supported fix in its diagnostic. Save the reviewed event chat under `sessions/` with the other submission logs.

Run `./harness verify` against the original behavior to capture the failure, then run it again after the fix. Each verification receipt includes a `regressions` suite when the directory exists. Commit the test with the fix so the clean clone includes it. The host checks that builder and repair turns preserve previously written regression files. When an organizer amendment changes a regression's expected behavior, review and update that app-owned test before starting the new builder turn. The approved tests under `checks/` follow the amendment procedure below.

## The amendment

Run `./harness twist ~/Downloads/twist.md`. The new original is saved as `event/002-twist.md`. In the plan, identify the requirements the amendment adds or replaces. Preserve coverage for every surviving rule. For each prior test file changed or removed, record the path, rule and reason under the amendment's filename in `docs/test-changes.md`. For example, if the organizer changed an ordering requirement, the entry could read as follows.

```md
## 002-twist.md

- checks/contract/test_order.py | REQ-004 | The amendment now requires newest first.
```

Review the new checks and the diff against v1, then run `./harness approve` and `./harness run`. The host first exercises the amended suite against the existing app, then verifies the patched app. For the demo, pick one new test, show its observed result before the change, and show the full suite afterward. If the old app already passed it, report that outcome. A broken comparison is recorded as inconclusive. A Docker infrastructure failure stops the run so you can repair the environment.

## Verification and recovery

| Command or location | Use |
| --- | --- |
| `./harness status` | Inspect the current stage and approval before resuming. |
| `./harness verify` | Boot and check the working tree against the approved baseline. |
| `./harness judge` | Check the committed entry in a clean clone with a filtered environment. Use the printed SHA as the candidate for submission. |
| `.harness/evidence/` | Inspect the local JSON for a verification attempt, including revision, commands, statuses and timings. |
| `docs/verification.md` | Read the compact verification summary produced by a passing pipeline run. |
| `sessions/` | Review the phase prompts and visible assistant replies for the event submission. Raw model events and diagnostics stay under the ignored `.harness/` directory. |

Keep one harness command active per checkout. After an interruption, read `./harness status` and follow the indicated stage. If Docker is unavailable, start the engine and run `./harness doctor` again. Stop any manually launched copy of your own app that occupies the required port. If a builder changed an approved file, compare it with the approval commit and restore the reviewed version before rerunning.

## Handoff to the judges

1. Edit the app README so a judge sees the app's purpose, `docker compose up`, one worked example with expected output, the architecture and any assumptions. Include `./harness verify` and link to the plan, verification summary and event transcripts.
2. Read the chat logs under `sessions/` before including them. Add reviewed logs for any separate event coding sessions. Inspect the staged diff and earlier commits for credentials or private text before making the history public. The ignored raw streams stay local.
3. Commit the app, Compose files, reviewed transcripts and docs. With a clean tree, run `./harness judge`. GitHub Actions rehearses the harness on pushes and pull requests. Once the repository contains `docs/verification.md`, it also judges the candidate commit and retains the resulting JSON receipt. An amendment can turn CI red until the implementation catches up.
4. Publish the judged commit. For a local checkout with no remote, use `gh repo create medina-code-harness --public --source=. --remote=origin --push`. For a checkout that already has a private GitHub remote, push the judged commit, then make the intended repository public in its GitHub settings.
5. Run `gh repo view --json url,visibility` and submit the public URL. The judges need the public repository, harness files, coding-session logs and an app that starts with Compose using its defaults. [Organizer's submission rules](https://luma.com/o8vtmi41)

The acceptance checkpoint, independent checks and before-and-after amendment rehearsal draw on the CODE Summit sessions about executable corrections, stable test suites and successive requirements. [Lauren Tan](https://ai.engineer/code/2026/talks/lauren-tan) · [Jarred Sumner](https://ai.engineer/code/2026/talks/jarred-sumner) · [Dexter Horthy](https://ai.engineer/code/2026/talks/dexter-horthy)
