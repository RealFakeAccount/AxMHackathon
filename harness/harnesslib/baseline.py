"""Pin the reviewed contract in a normal commit that travels with the submission."""
import hashlib
import os
import re
import stat
import subprocess

from .process import Failure

ENGINE = ("harness", "harnesslib", "AGENTS.md", ".github/workflows")
CONTRACT = ("event", "checks", "docs/plan.md", "docs/test-changes.md", "approvals")


def _git(root, *args):
    try:
        result = subprocess.run(["git", "--literal-pathspecs", *args], cwd=root, capture_output=True, timeout=60)
    except subprocess.TimeoutExpired as exc:
        raise Failure("Git timed out during acceptance baseline processing.") from exc
    if result.returncode:
        raise Failure("Git could not complete the approval operation. "
                      + result.stderr.decode(errors="replace").strip())
    return result.stdout


def _tree(root, revision, paths):
    entries = {}
    for record in _git(root, "ls-tree", "-r", "-z", revision, "--", *paths).split(b"\0"):
        if record:
            meta, name = record.split(b"\t", 1)
            mode, _, oid = meta.decode().split()
            entries[os.fsdecode(name)] = mode, oid
    return entries


def _working_tree(root, paths, hash_algorithm):
    entries = {}

    def visit(file):
        if file.is_symlink():
            raise Failure(f"Protected paths must not be symlinks: {file.relative_to(root)}")
        if file.is_dir():
            if file.name != "__pycache__":
                for child in file.iterdir():
                    visit(child)
        elif file.exists() and file.name != ".DS_Store":
            if not file.is_file():
                raise Failure(f"Unsupported protected file: {file.relative_to(root)}")
            data = file.read_bytes()
            blob = f"blob {len(data)}\0".encode() + data
            mode = "100755" if file.stat().st_mode & stat.S_IXUSR else "100644"
            entries[file.relative_to(root).as_posix()] = mode, hashlib.new(hash_algorithm, blob).hexdigest()

    for name in paths:
        file = root / name
        for parent in file.relative_to(root).parents:
            if (root / parent).is_symlink():
                raise Failure(f"Protected paths must not be symlinks: {parent}")
        visit(file)
    return entries


def _diff(reference, current):
    return sorted(path for path in reference.keys() | current.keys()
                  if reference.get(path) != current.get(path))


def _require_match(reference, current):
    changed = _diff(reference, current)
    if changed:
        raise Failure("Changed approved files: " + ", ".join(changed))


def _marker(spec):
    return f"approvals/{spec.stem}.md"


def approved(root, specs):
    """Find the original approval on this branch even after a later marker edit."""
    if not specs:
        return None
    if _git(root, "rev-parse", "--is-shallow-repository").strip() == b"true":
        raise Failure("Approval requires full Git history. Fetch it with git fetch --unshallow.")
    history = _git(root, "log", "--first-parent", "--reverse", "--diff-filter=A",
                   "--no-renames", "--format=%H", "--", _marker(specs[-1])).splitlines()
    return history[0].decode() if history else None


def _algorithm(root):
    return _git(root, "rev-parse", "--show-object-format").decode().strip()


def assert_engine(root, revision="HEAD"):
    """Check the harness and its CI definition against a known Git revision."""
    _require_match(_tree(root, revision, ENGINE), _working_tree(root, ENGINE, _algorithm(root)))


def regression_snapshot(root):
    """Fingerprint local regression tests and their helpers before a writable agent turn."""
    files = _working_tree(root, ("regressions",), "sha256")
    return {name: f"{mode} {digest}" for name, (mode, digest) in files.items()}


def assert_approved(root, specs):
    revision = approved(root, specs)
    if not revision:
        raise Failure("No approved baseline for this brief. Review the plan and checks, then run ./harness approve.")
    paths = ENGINE + CONTRACT
    _require_match(_tree(root, revision, paths), _working_tree(root, paths, _algorithm(root)))
    # A deleted newer brief must not select an older approval.
    _require_match(_tree(root, revision, ("approvals",)), _tree(root, "HEAD", ("approvals",)))
    return revision


def _check_amendment(root, previous, specs, current):
    old = _tree(root, previous, CONTRACT)
    fixed = [p for p in old if p.startswith(("event/", "approvals/"))]
    _require_match({p: old[p] for p in fixed}, {p: current.get(p) for p in fixed})
    old_notes = "docs/test-changes.md"
    notes = (root / old_notes).read_bytes() if old_notes in current else b""
    if old_notes in old and not notes.startswith(_git(root, "show", f"{previous}:{old_notes}")):
        raise Failure("Append new revision notes to docs/test-changes.md, preserving earlier decisions.")
    changed = [p for p in old if p.startswith("checks/") and old[p] != current.get(p)]
    if not changed:
        return
    heading = re.search(r"^## " + re.escape(specs[-1].name) + r"[ \t]*\n(.*?)(?=^## |\Z)",
                        notes.decode("utf-8"), re.M | re.S)
    section = heading[1] if heading else ""
    for path in changed:
        rule = (r"^\s*-\s+`?" + re.escape(path) + r"`?\s*\|\s*`?(?:R|REQ)-?\d+`?"
                r"\s*\|\s*\S[^\n]*$")
        if not re.search(rule, section, re.M):
            raise Failure(f"Explain the changed check under '## {specs[-1].name}' in {old_notes}: "
                          f"- {path} | R1 | Why the new requirement supersedes that assertion.")


def approve(root, specs):
    """Commit the reviewed inputs only. Re-approving a changed revision fails."""
    if not specs:
        raise Failure("Import the organizer brief before approving.")
    if approved(root, specs):
        return assert_approved(root, specs)
    expected = ["001-kickoff.md"] + [f"{n:03d}-twist.md" for n in range(2, len(specs) + 1)]
    if [p.name for p in specs] != expected:
        raise Failure("Approval requires consecutive, numbered organizer briefs starting with 001-kickoff.md.")
    previous = approved(root, specs[:-1])
    if len(specs) > 1 and not previous:
        raise Failure("The previous brief needs an approved baseline before this twist.")
    algorithm = _algorithm(root)
    assert_engine(root, previous or "HEAD")
    current = _working_tree(root, CONTRACT, algorithm)
    if sorted(p for p in current if p.startswith("event/")) != ["event/" + p for p in expected]:
        raise Failure("event/ must contain only the numbered organizer briefs.")
    if not (root / "docs/plan.md").is_file() or not (root / "docs/plan.md").read_text().strip():
        raise Failure("Review a nonempty docs/plan.md before approval.")
    for suite in ("contract", "security", "load"):
        if not any(p.is_file() for p in (root / "checks" / suite).glob("test_*.py")):
            raise Failure(f"The {suite} acceptance suite has no test module.")
    markers = {p for p in current if p.startswith("approvals/")}
    if markers != {_marker(p) for p in specs[:-1]}:
        raise Failure("Unexpected or missing approval markers. Restore the committed approvals/ directory.")
    _require_match(_tree(root, previous or "HEAD", ("approvals",)), _tree(root, "HEAD", ("approvals",)))
    if previous:
        _check_amendment(root, previous, specs, current)

    marker = _marker(specs[-1])
    # Include removed tests. A path-only Git commit preserves unrelated staged changes.
    paths = sorted(current.keys() | _tree(root, "HEAD", CONTRACT).keys() | {marker})
    tracked = {os.fsdecode(p) for p in _git(root, "ls-files", "-z", "--", *CONTRACT).split(b"\0") if p}
    new = [p for p in paths if p not in tracked and (p in current or p == marker)]
    (root / marker).parent.mkdir(exist_ok=True)
    (root / marker).write_text(f"# Approved acceptance baseline\n\nBrief: `{specs[-1].name}`.\n", encoding="utf-8")
    try:
        if new:
            _git(root, "add", "--intent-to-add", "--", *new)
        _git(root, "commit", "--only", "-m", f"Approve acceptance baseline for {specs[-1].name}",
             "--", *paths)
    except (Failure, KeyboardInterrupt):
        if not approved(root, specs):
            if new:
                _git(root, "reset", "--quiet", "HEAD", "--", *new)
            (root / marker).unlink(missing_ok=True)
        raise
    return assert_approved(root, specs)
