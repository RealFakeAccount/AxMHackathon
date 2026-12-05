"""Event-day commands for drafting, approving and verifying one spec revision."""
import argparse
import fcntl
import hashlib
import json
import subprocess
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import baseline, prompts
from .process import Failure, atomic_text, command
from .sessions import ask, draft_tests
from .verify import (
    AcceptanceFailure, InfrastructureFailure, SUITES, doctor, judge, preflight,
    verification_summary, verify,
)

ROOT = Path(__file__).resolve().parents[1]


def briefs(root):
    return sorted((root / "event").glob("[0-9][0-9][0-9]-*.md"))


def ingest(root, kind, source):
    data = source.read_bytes()
    contents = data.decode("utf-8")
    if not contents.strip():
        raise Failure("The organizer brief is empty.")
    previous = briefs(root)
    if previous and previous[-1].name.endswith(f"-{kind}.md") and previous[-1].read_bytes() == data:
        return
    if (kind == "kickoff") == bool(previous):
        raise Failure("Use kickoff for the first brief and twist for subsequent amendments.")
    if previous:
        baseline.assert_approved(root, previous)
    dest = root / "event" / f"{len(previous) + 1:03d}-{kind}.md"
    atomic_text(dest, contents)
    print(f"Saved {dest.relative_to(root)}", flush=True)


@contextmanager
def locked(root):
    private = root / ".harness"
    private.mkdir(mode=0o700, exist_ok=True)
    with (private / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Failure("Another harness command is using this checkout.") from exc
        yield


def read_state(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def check_worker_regressions(root, expected=None):
    pending = root / ".harness/pending-regressions.json"
    if expected is None:
        expected = read_state(pending)
    if expected:
        try:
            current = baseline.regression_snapshot(root)
            changed = sorted(name for name, digest in expected.items() if current.get(name) != digest)
            if changed:
                raise Failure("A builder turn changed existing regression files. Restore the originals "
                              "before continuing: " + ", ".join(changed))
        except (Failure, OSError):
            atomic_text(pending, json.dumps(expected))
            raise
    pending.unlink(missing_ok=True)


def run_directory(root):
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = root / ".harness" / (timestamp + "-" + uuid.uuid4().hex[:8])
    path.mkdir(mode=0o700)
    return path


def spec_digest(specs):
    digest = hashlib.sha256()
    for path in specs:
        digest.update(path.name.encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def draft(root, specs):
    if baseline.approved(root, specs):
        baseline.assert_approved(root, specs)
        print("This revision already has an approved baseline. Continue with ./harness run.")
        return
    original = spec_digest(specs)
    anchor = command(["git", "rev-parse", "HEAD"], root)

    def ensure_inputs():
        if command(["git", "rev-parse", "HEAD"], root) != anchor or spec_digest(briefs(root)) != original:
            raise Failure("The briefs or Git HEAD changed during drafting. Inspect the diff before continuing.")
        baseline.assert_engine(root, anchor)

    ensure_inputs()
    state_path = root / ".harness" / f"draft-{original}.json"
    state = read_state(state_path)
    run = run_directory(root)
    plan = root / "docs/plan.md"
    if not plan.exists() or not state.get("planned"):
        reply = ask(root, run, "plan", prompts.CONTEXT + "\n\n" + prompts.PLAN)
        ensure_inputs()
        atomic_text(plan, reply + "\n")
        state = {"planned": True}
        atomic_text(state_path, json.dumps(state))
    # Completed drafting leaves the operator's subsequent review edits intact on retries.
    if not state.get("tested"):
        draft_tests(root, run, prompts.CONTEXT + "\n\n" + prompts.TESTS)
        ensure_inputs()
        for suite in SUITES:
            if not any((root / "checks" / suite).glob("test_*.py")):
                raise Failure(f"No {suite} tests were drafted. Retry the same import or add the missing tests.")
        state["tested"] = True
        atomic_text(state_path, json.dumps(state))
    print("Review docs/plan.md and checks/ against " + specs[-1].name
          + ". Resolve important assumptions, then use ./harness approve and ./harness run.")


def packets(root, revision):
    items = []
    for path in sorted((root / ".harness/evidence").glob("*.json")):
        data = read_state(path)
        if data.get("baseline_sha") == revision:
            items.append((path, data))
    return items


def report(root, revision, brief, summary, comparison):
    evidence = packets(root, revision)
    lines = [verification_summary(summary, brief).rstrip(), "", "## Verification history", "",
             f"Approved baseline: `{revision}`.", "",
             "| Phase | Result | Checked HEAD | Working tree |", "| --- | --- | --- | --- |"]
    for _, data in evidence:
        tree = "modified" if data.get("worktree_dirty") else "clean"
        sha = data.get("head_sha") or "unknown"
        lines.append(f"| {data['phase']} | {data['status']} | `{sha}` | {tree} |")
    if comparison:
        lines += ["", "## Amendment comparison", "", comparison]
        for _, data in evidence:
            if data["phase"] == "before-twist-build":
                for name, suite in data["suites"].items():
                    for result in suite["failed_tests"]:
                        lines.append(f"- {name} · {result['kind']} · `{result['test']}`")
    if evidence:
        latest = evidence[-1][1]
        exercised = set()
        lines += ["", "## Requirements exercised in the passing run", "",
                  "| Suite | IDs from executed tests |", "| --- | --- |"]
        for name, suite in latest["suites"].items():
            ids = suite["executed_requirement_ids"]
            exercised.update(ids)
            lines.append(f"| {name} | {', '.join(ids) or 'No ID recorded'} |")
        unmapped = sorted(set(latest["requirement_ids"]) - exercised)
        if unmapped:
            lines += ["", "Plan IDs without an executed test label: " + ", ".join(unmapped) + "."]
    lines.extend(["", "Local command receipts and individual test results are in "
                  "`.harness/evidence/`. The organizer's hidden tests run separately.", ""])
    atomic_text(root / "docs/verification.md", "\n".join(lines))


def build(root, specs):
    revision = baseline.assert_approved(root, specs)
    preflight(root, revision)
    private = root / ".harness"
    state_path = private / ("build-" + revision + ".json")
    state = read_state(state_path)
    run = run_directory(root)

    def worker(name, prompt):
        baseline.assert_approved(root, specs)
        head = command(["git", "rev-parse", "HEAD"], root)
        existing = baseline.regression_snapshot(root)
        if existing:
            atomic_text(private / "pending-regressions.json", json.dumps(existing))
        try:
            ask(root, run, name, prompts.CONTEXT + "\n\n" + prompt, writable=True)
        finally:
            check_worker_regressions(root, existing)
        if command(["git", "rev-parse", "HEAD"], root) != head:
            raise Failure("Git HEAD changed during a builder turn. Inspect the commit before resuming.")
        baseline.assert_approved(root, specs)

    if len(specs) > 1 and "comparison" not in state:
        try:
            verify(root, baseline=revision, phase="before-twist-build")
        except InfrastructureFailure:
            raise
        except AcceptanceFailure:
            state["comparison"] = "The pre-change app failed an acceptance assertion. See the recorded test names."
        except Failure:
            state["comparison"] = "Comparison inconclusive. The pre-change app could not complete the new checks."
        else:
            state["comparison"] = "The pre-change app already passed the new checks. Review the mapping to the twist."
        print(state["comparison"], flush=True)
        atomic_text(state_path, json.dumps(state))
    if not state.get("built"):
        worker("build", prompts.BUILD + "\n" + state.get("comparison", ""))
        state["built"] = True
        atomic_text(state_path, json.dumps(state))

    for attempt in range(3):
        baseline.assert_approved(root, specs)
        try:
            summary = verify(root, baseline=revision, phase="after-build" if not attempt else f"after-repair-{attempt}")
        except InfrastructureFailure:
            raise
        except Failure as exc:
            if attempt == 2:
                raise Failure(f"Repair budget exhausted for this run. {exc}") from exc
            diagnostic = run / f"failure-{attempt}.txt"
            atomic_text(diagnostic, str(exc) + "\n")
            worker(f"repair-{attempt + 1}", prompts.REPAIR + str(diagnostic.relative_to(root)))
        else:
            baseline.assert_approved(root, specs)
            report(root, revision, specs[-1].name, summary, state.get("comparison"))
            print("PASS  Working tree passed its approved checks. Review the event files, commit, then run ./harness judge.")
            return


def status(root):
    specs = briefs(root)
    if not specs:
        print("Waiting for the organizer's spec. Start with ./harness kickoff FILE.")
        return
    print(f"Brief: event/{specs[-1].name}")
    revision = baseline.approved(root, specs)
    if not revision:
        draft_state = read_state(root / ".harness" / f"draft-{spec_digest(specs)}.json")
        if draft_state.get("tested"):
            print("Pending approval. Review docs/plan.md and checks/, then use ./harness approve.")
        else:
            kind = "kickoff" if len(specs) == 1 else "twist"
            print(f"Draft incomplete. Resume with ./harness {kind} event/{specs[-1].name}.")
        return
    baseline.assert_approved(root, specs)
    print(f"Approved baseline: {revision}")
    history = packets(root, revision)
    if history:
        path, data = history[-1]
        print(f"Last recorded result: {data['status']} ({data['phase']}, HEAD {data.get('head_sha')})")
        print(path.relative_to(root))
    else:
        print("No verification recorded for this baseline. Continue with ./harness run.")


def main():
    parser = argparse.ArgumentParser(description="Antler × Medina hackathon coding harness")
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("kickoff", "twist"):
        cmd = sub.add_parser(name, help=f"Save the {name} brief and draft its plan and tests")
        cmd.add_argument("brief", type=Path, help="UTF-8 plain text or Markdown")
    for name, help_text in (("approve", "Commit the reviewed acceptance baseline"),
                            ("run", "Build and verify the approved revision"),
                            ("status", "Show the current brief, approval and last verification"),
                            ("doctor", "Check the local toolchain"),
                            ("verify", "Run approved checks on the working tree"),
                            ("judge", "Verify the committed entry from a clean clone"),
                            ("selftest", "Rehearse the harness offline")):
        cmd = sub.add_parser(name, help=help_text)
        if name == "verify":
            cmd.add_argument("--clean-boot", action="store_true", help="Use the default Compose build policy")
    args = parser.parse_args()
    try:
        if args.action == "doctor":
            doctor(ROOT)
        elif args.action == "selftest":
            return subprocess.call([sys.executable, "-B", "-m", "unittest", "discover",
                                    "-s", str(ROOT / "tests"), "-v"], cwd=ROOT)
        elif args.action == "status":
            status(ROOT)
        else:
            with locked(ROOT):
                check_worker_regressions(ROOT)
                if args.action in ("kickoff", "twist"):
                    ingest(ROOT, args.action, args.brief)
                    draft(ROOT, briefs(ROOT))
                elif args.action == "approve":
                    print("Approved " + baseline.approve(ROOT, briefs(ROOT)) + ". Continue with ./harness run.")
                elif args.action == "run":
                    build(ROOT, briefs(ROOT))
                elif args.action == "verify":
                    approved = baseline.assert_approved(ROOT, briefs(ROOT))
                    verify(ROOT, baseline=approved, clean_boot=args.clean_boot,
                           phase="judge" if args.clean_boot else "verify")
                    baseline.assert_approved(ROOT, briefs(ROOT))
                else:
                    judge(ROOT)
    except (Failure, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"FAIL  {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted. Retry the same command to resume.", file=sys.stderr)
        return 130
    return 0
