"""Check a local Compose project and repeat the checks from a clean Git clone."""
import json
import os
import re
import shutil
import sys
import time
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .process import CommandFailure, CommandTimeout, Failure, atomic_text, command
from .suite import requirement_ids

SUITES = ("contract", "security", "load")


def verification_summary(evidence, revision):
    lines = ["# Verification", "", f"Latest tested brief: `{revision}`.", "",
             "| Suite | Tests passed | Runtime |", "| --- | ---: | ---: |"]
    measurements = []
    for name, output in re.findall(r"^## (\w+)\n\n(.*?)(?=^## |\Z)", evidence, re.M | re.S):
        count = re.search(r"^Ran (\d+) tests? in ([0-9.]+s)$", output, re.M)
        if count:
            lines.append(f"| {name} | {count[1]} | {count[2]} |")
        measurements.extend(re.findall(r"^\d+ concurrent calls: p50=[0-9.]+ms, p95=[0-9.]+ms$",
                                       output, re.M))
    if measurements:
        lines.extend(["", "## Observed latency", "", *["- " + item for item in measurements]])
    lines.extend(["", "Rerun the working-tree checks with `./harness verify`. Run `./harness judge` "
                  "after committing to repeat them from a fresh clone.", ""])
    return "\n".join(lines)


class InfrastructureFailure(Failure):
    """This run needs its tools or runtime restored before the app can be evaluated."""


class AcceptanceFailure(Failure):
    """All checks executed, with only unittest assertion failures causing the red result."""


def doctor(root):
    problems = []
    for args in (["git", "--version"], ["codex", "--version"], ["docker", "compose", "version"],
                 ["docker", "info", "--format", "{{.ServerVersion}}"]):
        try:
            print(command(args, root, timeout=15), flush=True)
        except (Failure, OSError) as exc:
            problem = str(exc)
            if args[1] == "info":
                problem += "\nStart Docker Desktop or the configured Docker engine, then rerun ./harness doctor."
            problems.append(problem)
    if problems:
        raise InfrastructureFailure("\n".join(problems))


def run_id():
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ") + "-" + uuid.uuid4().hex[:8]


class Run:
    def __init__(self, root, phase, baseline):
        self.root = root
        self.id = run_id()
        self.path = Path(".harness/evidence") / (self.id + ".json")
        self.private = Path(".harness/diagnostics") / self.id
        self.started = time.monotonic()
        self.data = {"phase": phase, "status": "interrupted", "baseline_sha": baseline,
                     "head_sha": None, "worktree_dirty": None, "requirement_ids": [],
                     "commands": [], "suites": {},
                     "remaining_risks": ["Organizer hidden tests and production-scale loads are unmeasured."]}

    def run(self, step, args, *, timeout, env=None, infrastructure=False):
        started = time.monotonic()
        row = {"step": step, "argv": list(map(str, args)), "exit_code": None}
        self.data["commands"].append(row)
        try:
            output = command(args, self.root, timeout=timeout, env=env)
        except (CommandFailure, CommandTimeout, OSError) as exc:
            row["exit_code"] = getattr(exc, "exit_code", None)
            output = exc.output if isinstance(exc, CommandFailure) else str(exc)
            diagnostic = self.private / (step + ".log")
            atomic_text(self.root / diagnostic, output + "\n")
            row["diagnostic"] = str(diagnostic)
            if isinstance(exc, CommandTimeout):
                row["timed_out"] = True
            # A daemon can disappear after "docker info", including during a Compose build.
            daemon_failed = args[0] == "docker" and re.search(
                r"cannot connect to the docker daemon|failed to connect to the docker api|"
                r"error during connect:|dial unix .*docker\.sock:|"
                r"failed to (?:solve|resolve).*dial tcp.*(?:i/o timeout|no such host)", output, re.I)
            failure = InfrastructureFailure if (
                infrastructure or daemon_failed or not isinstance(exc, CommandFailure)
            ) else Failure
            detail = "could not start" if row["exit_code"] is None else f"exit {row['exit_code']}"
            if row.get("timed_out"):
                detail = f"timed out after {timeout}s"
            raise failure(f"{step}: {detail}. Diagnostic: {diagnostic}") from exc
        else:
            row["exit_code"] = 0
            return output
        finally:
            row["duration_s"] = round(time.monotonic() - started, 3)

    def save(self):
        if self.data["suites"]:
            observed = {req for suite in self.data["suites"].values()
                        for req in suite["executed_requirement_ids"]}
            missing = sorted(set(self.data["requirement_ids"]) - observed)
            if missing:
                self.data["remaining_risks"].append(
                    "No executed test named these plan IDs: " + ", ".join(missing))
        self.data["duration_s"] = round(time.monotonic() - self.started, 3)
        atomic_text(self.root / self.path, json.dumps(self.data, indent=2) + "\n")
        print(f"{self.data['status']}  Evidence: {self.path}", flush=True)


def identify_checkout(run):
    run.data["head_sha"] = run.run("git-head", ["git", "rev-parse", "--verify", "HEAD"],
                                   timeout=15, infrastructure=True)
    run.data["worktree_dirty"] = bool(run.run("git-status", ["git", "status", "--porcelain"],
                                              timeout=15, infrastructure=True))
    plan = run.root / "docs/plan.md"
    if plan.is_file():
        run.data["requirement_ids"] = requirement_ids(plan.read_text(encoding="utf-8"))
    if run.data["worktree_dirty"]:
        run.data["remaining_risks"].append("Uncommitted files affect this run. Judge a committed clone.")


def docker_environment():
    keys = {"PATH", "HOME", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "LANG",
            "XDG_RUNTIME_DIR", "SSH_AUTH_SOCK", "USER", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    return {key: value for key, value in os.environ.items()
            if key in keys or key.startswith(("DOCKER_", "LC_"))}


def check_runtime(run):
    env = docker_environment()
    run.run("docker-info", ["docker", "info", "--format", "{{.ServerVersion}}"],
            timeout=15, env=env, infrastructure=True)
    run.run("compose-version", ["docker", "compose", "version"], timeout=15, env=env, infrastructure=True)


def preflight(root, baseline):
    run = Run(root, "preflight", baseline)
    try:
        identify_checkout(run)
        check_runtime(run)
    except (Failure, OSError, ValueError) as exc:
        run.data.update(status="infrastructure_error", summary=str(exc))
        run.save()
        raise InfrastructureFailure(f"{exc}\nEvidence: {run.path}") from exc


def check_suite(run, directory, env):
    name = directory.name
    path = run.root / directory
    if path.is_symlink() or not path.is_dir():
        raise Failure(f"Expected a local test directory at {directory}.")
    report = run.private / (name + ".json")
    (run.root / report.parent).mkdir(parents=True, exist_ok=True)
    args = [sys.executable, "-B", "harnesslib/suite.py", str(directory), str(report)]
    failure = None
    output = ""
    try:
        output = run.run(name, args, env=env, timeout=180)
    except InfrastructureFailure:
        raise
    except Failure as exc:
        failure = exc
    if not (run.root / report).is_file():
        if failure:
            raise failure
        raise InfrastructureFailure(f"{name}: the test runner returned without a result file.")
    result = json.loads((run.root / report).read_text(encoding="utf-8"))
    result["status"] = "failed" if failure else "passed"
    result["duration_s"] = run.data["commands"][-1]["duration_s"]
    run.data["suites"][name] = result
    if failure:
        names = ", ".join(test["test"] for test in result["failed_tests"][:3])
        detail = (f"{name}: ran {result['tests_run']}, {result['failures']} assertions failed, "
                  f"{result['errors']} errors, {result['skipped']} skipped, "
                  f"{result['expected_failures']} expected failures, "
                  f"{result['unexpected_successes']} unexpected successes.")
        if names:
            detail += " Tests: " + names
        if (result["tests_run"] and result["failures"] and not any(result[k] for k in
                ("errors", "skipped", "expected_failures", "unexpected_successes"))):
            raise AcceptanceFailure(detail) from failure
        raise Failure(detail) from failure
    # Only numeric measurements enter the Markdown report and the builder's next context.
    measured = re.findall(r"^\d+ concurrent calls: p50=[0-9.]+ms, p95=[0-9.]+ms$", output, re.M)
    result["measurements"] = measured
    return "\n".join([f"Ran {result['tests_run']} tests in {result['duration_s']:.3f}s", *measured])


def verify(root, *, clean_boot=False, baseline=None, phase="verify"):
    run = Run(root, phase, baseline)
    project = "medina-" + uuid.uuid4().hex[:12]
    env = {**docker_environment(), "COMPOSE_PROJECT_NAME": project}
    compose = ["docker", "compose", "-p", project]
    summaries = []
    try:
        identify_checkout(run)
        check_runtime(run)
        run.run("compose-config", [*compose, "config", "--quiet"], timeout=60, env=env)
        try:
            build_flags = [] if clean_boot else ["--build"]
            run.run("compose-up", [*compose, "up", *build_flags, "--wait", "--wait-timeout", "120"],
                    timeout=600, env=env)
            failures = []
            directories = [Path("checks") / name for name in SUITES]
            if os.path.lexists(root / "regressions"):
                directories.append(Path("regressions"))
            for directory in directories:
                name = directory.name
                print(f"→ Running {name} suite", flush=True)
                try:
                    summary = check_suite(run, directory, env)
                except InfrastructureFailure:
                    raise
                except Failure as exc:
                    failures.append(exc)
                else:
                    summaries.extend([f"## {name}", summary])
            if failures:
                kind = AcceptanceFailure if all(isinstance(f, AcceptanceFailure) for f in failures) else Failure
                raise kind("\n".join(map(str, failures)))
        finally:
            # A teardown failure takes precedence: stop before attempting another build.
            run.run("compose-down", [*compose, "down", "--volumes", "--remove-orphans"],
                    timeout=60, env=env, infrastructure=True)
        run.data["status"] = "passed"
        return "\n\n".join(summaries)
    except (Failure, OSError, ValueError) as exc:
        kind = type(exc) if isinstance(exc, Failure) else InfrastructureFailure
        run.data["status"] = "infrastructure_error" if issubclass(kind, InfrastructureFailure) else "failed"
        run.data["summary"] = str(exc)
        run.data["remaining_risks"].append("This candidate has not passed all verification steps.")
        raise kind(f"{exc}\nEvidence: {run.path}") from exc
    finally:
        run.save()


def judge(root):
    if command(["git", "status", "--porcelain", "--untracked-files=normal"], root):
        raise Failure("Review and commit the files you want judged, then rerun ./harness judge.")
    revision = command(["git", "rev-parse", "HEAD"], root)
    with tempfile.TemporaryDirectory(prefix="medina-judge-") as tmp:
        clone = Path(tmp) / "entry"
        command(["git", "clone", "--quiet", "--no-local", "--no-checkout", str(root), str(clone)], root)
        command(["git", "checkout", "--quiet", "--detach", revision], clone)
        print(f"→ Judging commit {revision[:12]} from a clean clone", flush=True)
        environment = docker_environment()
        evidence_dir = clone / ".harness/evidence"
        previous = set(evidence_dir.glob("*.json"))
        problem = None
        try:
            if not any((clone / "sessions").glob("*/*.md")):
                raise Failure("The committed entry has no harness chat logs under sessions/.")
            result = command([sys.executable, str(clone / "harness"), "verify", "--clean-boot"],
                             clone, timeout=1680, env=environment)
        except (Failure, OSError) as exc:
            problem = exc
        packets = sorted(set(evidence_dir.glob("*.json")) - previous)
        if len(packets) != 1:
            # An approval or transcript check can block the inner verifier.
            receipt = Run(root, "judge", None)
            receipt.data.update(head_sha=revision, worktree_dirty=False,
                                status="failed", summary="Expected one new clean-clone verification receipt.")
            if problem:
                receipt.data["summary"] += " " + str(problem)[-600:]
            receipt.save()
            raise Failure(f"{receipt.data['summary']}\nEvidence: {receipt.path}") from problem
        packet = packets[0]
        data = json.loads(packet.read_text(encoding="utf-8"))
        data["phase"] = "judge"
        if data.get("head_sha") != revision or data.get("worktree_dirty") is not False:
            data.update(status="infrastructure_error", summary="Clean-clone revision or working tree mismatch.")
        if problem and data["status"] == "passed":
            data.update(status="infrastructure_error", summary="Verifier exited unsuccessfully after its checks.")
        destination = Path(".harness/evidence") / packet.name
        atomic_text(root / destination, json.dumps(data, indent=2) + "\n")
        private = Path(".harness/diagnostics") / packet.stem
        if (clone / private).is_dir():
            (root / private.parent).mkdir(parents=True, exist_ok=True)
            shutil.copytree(clone / private, root / private)
        print(f"Clean-clone evidence: {destination}", flush=True)
        if data["status"] != "passed":
            kind = InfrastructureFailure if data["status"] == "infrastructure_error" else Failure
            raise kind(f"{data.get('summary', 'Clean clone did not pass.')}\nEvidence: {destination}") from problem
        print(result)
    print(f"PASS  {revision}", flush=True)
