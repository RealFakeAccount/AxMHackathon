"""Persist the conversation for the event. Tool streams stay in the ignored run folder."""
import json
import os
import shutil
import tempfile
from pathlib import Path

from .process import CommandTimeout, Failure, atomic_text, command, invoke
from .verify import SUITES


def plain_path(root, relative):
    """Check all components before copying a selected file across workspaces."""
    relative = Path(relative)
    if relative.is_absolute() or ".." in relative.parts:
        raise Failure(f"Expected a workspace-relative path: {relative}")
    path = root / relative
    for component in (relative, *relative.parents):
        candidate = root / component
        if candidate.is_symlink():
            raise Failure(f"Unexpected symlink: {relative}")
    if path.exists() and not path.is_dir() and (not path.is_file() or path.stat().st_nlink != 1):
        raise Failure(f"Expected a plain file: {relative}")
    return path


def plain_file(root, relative):
    path = plain_path(root, relative)
    if path.is_dir():
        raise Failure(f"Expected a file: {relative}")
    return path


def check_directory(root):
    checks = plain_path(root, "checks")
    if checks.exists() and not checks.is_dir():
        raise Failure("Expected a checks/ directory.")
    for path in checks.rglob("*"):
        if path.name == ".git":
            raise Failure("Unexpected nested Git metadata under checks/.")
        plain_path(root, path.relative_to(root))
    return checks


def review_snapshot(root):
    checks = check_directory(root)
    files = [plain_file(root, name) for name in ("docs/plan.md", "docs/test-changes.md")]
    result = {}
    for path in [*files, checks, *checks.rglob("*")]:
        if path.exists():
            info = path.stat()
            result[path.relative_to(root)] = (info.st_ino, info.st_ctime_ns, info.st_size, info.st_mode)
    return result


def copy_file(source_root, destination_root, relative):
    source = plain_file(source_root, relative)
    if source.exists():
        destination = plain_file(destination_root, relative)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)


def codex_environment():
    keys = ("HOME", "USER", "LOGNAME", "PATH", "SHELL", "TMPDIR", "TEMP", "TMP",
            "LANG", "LC_ALL", "LC_CTYPE", "TERM", "XDG_RUNTIME_DIR", "CODEX_HOME",
            "CODEX_API_KEY", "OPENAI_API_KEY", "SSL_CERT_FILE", "SSL_CERT_DIR")
    return {key: os.environ[key] for key in keys if key in os.environ}


def conversation(events):
    with events.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            item = event.get("item")
            if event.get("type") == "item.completed" and isinstance(item, dict):
                if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                    yield item["text"]


def ask(root, run_dir, stage, task, *, writable=False):
    try:
        timeout = int(os.environ.get("HARNESS_AGENT_SECONDS", "1500"))
        if timeout <= 0:
            raise ValueError
    except ValueError as exc:
        raise Failure("HARNESS_AGENT_SECONDS must be a positive integer.") from exc
    print(f"→ {stage}   (live events: {run_dir.relative_to(root)}/{stage}.jsonl)", flush=True)
    run_dir.chmod(0o700)
    events = run_dir / f"{stage}.jsonl"
    errors = run_dir / f"{stage}.stderr"
    reply = run_dir / f"{stage}.reply"
    prompt = run_dir / f"{stage}.prompt"
    prompt.write_text(task, encoding="utf-8")
    args = ["codex", "exec", "--ephemeral", "--ignore-user-config",
            "-c", 'shell_environment_policy.inherit="core"',
            "-c", "shell_environment_policy.ignore_default_excludes=false",
            "--cd", str(root), "--sandbox",
            "workspace-write" if writable else "read-only", "--json", "-o", str(reply)]
    if os.environ.get("HARNESS_MODEL"):
        args.extend(["--model", os.environ["HARNESS_MODEL"]])
    args.append("-")
    exit_note = "process did not start"
    try:
        with prompt.open("rb") as data, events.open("wb") as out, errors.open("wb") as err:
            status = invoke(args, root, timeout=timeout, env=codex_environment(),
                            stdin=data, stdout=out, stderr=err)
            exit_note = str(status)
    except CommandTimeout as exc:
        exit_note = f"{exc.exit_code} (timed out)"
        raise
    except KeyboardInterrupt:
        exit_note = "interrupted"
        raise
    finally:
        for output in (events, reply):
            plain_file(root, output.relative_to(root))
        messages = list(conversation(events)) if events.is_file() else []
        final = reply.read_text(encoding="utf-8").strip() if reply.is_file() else ""
        if final and (not messages or final != messages[-1].strip()):
            messages.append(final)
        sections = [f"# {stage}", "## User", task]
        for message in messages:
            sections.extend(["## Assistant", message])
        sections.append(f"Process exit: {exit_note}")
        transcript = plain_file(root, Path("sessions") / run_dir.name / f"{stage}.md")
        atomic_text(transcript, "\n\n".join(sections) + "\n")
    if status or not final:
        raise Failure(f"{stage} ended without a successful reply. See {errors} and {events}. "
                      "Correct the issue and retry the stage.")
    return final


def draft_tests(root, run_dir, task):
    """The test author gets only the contract. Import its proposed test files after exit."""
    notes = Path("docs/test-changes.md")
    run_path = run_dir.relative_to(root)
    initial = review_snapshot(root)
    with tempfile.TemporaryDirectory(prefix="medina-tests-") as tmp:
        workspace = Path(tmp)
        command(["git", "init", "--quiet"], workspace)
        inputs = ["AGENTS.md", "docs/plan.md", notes, "harnesslib/__init__.py", "harnesslib/load.py"]
        inputs.extend(path.relative_to(root) for path in (root / "event").glob("[0-9][0-9][0-9]-*.md"))
        for relative in inputs:
            copy_file(root, workspace, relative)
        current = check_directory(root)
        if current.exists():
            shutil.copytree(current, workspace / "checks", ignore=shutil.ignore_patterns("__pycache__"))
        isolated_run = workspace / run_path
        isolated_run.mkdir(parents=True, mode=0o700)
        try:
            reply = ask(workspace, isolated_run, "tests", task, writable=True)
        finally:
            for filename in ("tests.prompt", "tests.jsonl", "tests.reply", "tests.stderr"):
                copy_file(workspace, root, run_path / filename)
            copy_file(workspace, root, Path("sessions") / run_dir.name / "tests.md")

        proposed = check_directory(workspace)
        if not all(any(path.is_file() for path in (proposed / suite).glob("test_*.py")) for suite in SUITES):
            raise Failure("The draft must include contract, security and load test modules.")
        source_notes = plain_file(workspace, notes)
        target_notes = plain_file(root, notes)
        if review_snapshot(root) != initial:
            raise Failure("The plan or tests changed while the draft ran. Retry to preserve your edits.")
        with tempfile.TemporaryDirectory(dir=run_dir) as staging:
            staging = Path(staging)
            new = staging / "proposed"
            old = staging / "previous"
            shutil.copytree(proposed, new, ignore=shutil.ignore_patterns("__pycache__"))
            if source_notes.exists():
                shutil.copy2(source_notes, staging / "notes")
            if current.exists():
                current.rename(old)
            try:
                new.rename(current)
                if source_notes.exists():
                    (staging / "notes").replace(target_notes)
            except BaseException:
                if current.exists():
                    current.rename(new)
                if old.exists():
                    old.rename(current)
                raise
        return reply
