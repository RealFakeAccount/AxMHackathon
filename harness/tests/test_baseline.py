"""Exercise human approval with real first-parent history, working files and a Git index."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from harnesslib.baseline import approve, approved, assert_approved, assert_engine
from harnesslib.process import Failure


class AcceptanceBaselineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "entry"
        self.root.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Rehearsal")
        self.git("config", "user.email", "rehearsal@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.write("harness", "run\n")
        self.write("harnesslib/verify.py", "pass\n")
        self.write("AGENTS.md", "Read the brief.\n")
        self.git("add", ".")
        self.git("commit", "-qm", "seed")
        self.specs = [self.write("event/001-kickoff.md", "First brief\n")]
        self.write("docs/plan.md", "R1, R2\n")
        for suite in ("contract", "security", "load"):
            self.write(f"checks/{suite}/test_fixture.py", "# fixture assertion\n")

    def write(self, path, content):
        target = self.root / path
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_text(content)
        return target

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True,
                                       env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull}).strip()

    def twist(self):
        self.specs.append(self.write("event/002-twist.md", "R1 now does something different.\n"))
        self.write("docs/plan.md", "R1 updated, R2 survives\n")

    def test_approval_is_path_scoped_idempotent_and_survives_clone(self):
        self.write("app.txt", "staged\n")
        self.git("add", "app.txt")
        self.write("app.txt", "working\n")
        sha = approve(self.root, self.specs)
        self.assertEqual(sha, approve(self.root, self.specs))
        self.assertEqual(self.git("rev-parse", "HEAD"), sha)
        self.assertEqual(self.git("show", ":app.txt"), "staged")
        self.assertEqual((self.root / "app.txt").read_text(), "working\n")
        self.assertNotIn("app.txt", self.git("ls-tree", "-r", "--name-only", sha).splitlines())
        clone = self.root.parent / "judge"
        self.git("clone", "-q", "--no-local", str(self.root), str(clone))
        self.assertEqual(assert_approved(clone, list((clone / "event").glob("*.md"))), sha)

    def test_shallow_clone_cannot_rebase_approval_onto_the_candidate(self):
        approve(self.root, self.specs)
        self.write("checks/load/test_fixture.py", "# changed after approval")
        self.git("add", "checks/load/test_fixture.py")
        self.git("commit", "-qm", "candidate")
        clone = self.root.parent / "shallow"
        self.git("clone", "--quiet", "--depth=1", self.root.as_uri(), str(clone))
        with self.assertRaisesRegex(Failure, "full Git history"):
            assert_approved(clone, list((clone / "event").glob("*.md")))

    def test_approval_rejects_even_committed_drift_and_a_recreated_marker(self):
        sha = approve(self.root, self.specs)
        self.git("rm", "approvals/001-kickoff.md")
        self.git("commit", "-qm", "remove marker")
        self.write("approvals/001-kickoff.md", "new marker")
        self.write("checks/load/test_fixture.py", "changed\n")
        self.git("add", ".")
        self.git("commit", "-qm", "replace checks")
        self.assertEqual(approved(self.root, self.specs), sha)
        with self.assertRaisesRegex(Failure, "checks/load/test_fixture"):
            approve(self.root, self.specs)

    def test_engine_anchor_refuses_new_helpers_before_first_approval(self):
        assert_engine(self.root)
        self.write("harnesslib/new_helper.py", "pass")
        with self.assertRaisesRegex(Failure, "harnesslib/new_helper.py"):
            assert_engine(self.root)
        with self.assertRaisesRegex(Failure, "harnesslib/new_helper.py"):
            approve(self.root, self.specs)

    def test_untracked_new_helper_and_engine_changes_fail(self):
        approve(self.root, self.specs)
        extra = self.write("checks/contract/ignored-helper.py", "pass")
        self.write(".gitignore", "ignored-helper.py\n")
        with self.assertRaisesRegex(Failure, "ignored-helper"):
            assert_approved(self.root, self.specs)
        extra.unlink()
        self.write("harnesslib/verify.py", "changed")
        with self.assertRaisesRegex(Failure, "harnesslib/verify.py"):
            assert_approved(self.root, self.specs)

    def test_refuses_symlinks_to_equivalent_contents(self):
        approve(self.root, self.specs)
        helper = self.root / "checks/load/test_fixture.py"
        copy = self.write("another.py", helper.read_text())
        helper.unlink()
        helper.symlink_to(copy)
        with self.assertRaisesRegex(Failure, "symlink"):
            assert_approved(self.root, self.specs)

    def test_twist_waiver_requires_path_rule_and_reason(self):
        first = approve(self.root, self.specs)
        self.twist()
        self.write("checks/load/test_fixture.py", "# new assertion\n")
        self.write("checks/contract/test_new.py", "# additional test\n")
        self.write("docs/test-changes.md", "## 002-twist.md\n- checks/load/test_fixture.py\n")
        with self.assertRaisesRegex(Failure, "R1"):
            approve(self.root, self.specs)
        self.write("docs/test-changes.md", "## 002-twist.md\n- checks/load/test_fixture.py | R1 | "
                   "The organizer changed the concurrency guarantee.\n")
        second = approve(self.root, self.specs)
        self.assertNotEqual(first, second)
        self.assertEqual(second, assert_approved(self.root, self.specs))
        self.assertEqual(first, approved(self.root, self.specs[:-1]))

    def test_twist_refuses_changed_prior_brief(self):
        approve(self.root, self.specs)
        self.twist()
        self.write("event/001-kickoff.md", "changed")
        with self.assertRaisesRegex(Failure, "event/001-kickoff.md"):
            approve(self.root, self.specs)

    def test_no_twist_without_preceding_approval(self):
        self.twist()
        with self.assertRaisesRegex(Failure, "previous brief"):
            approve(self.root, self.specs)

    def test_failed_commit_preserves_index_and_is_retryable(self):
        self.write("app.txt", "unrelated")
        self.git("add", "app.txt")
        hook = self.write(".git/hooks/pre-commit", "#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        with self.assertRaises(Failure):
            approve(self.root, self.specs)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "app.txt")
        self.assertFalse((self.root / "approvals/001-kickoff.md").exists())
        hook.unlink()
        self.assertIsNotNone(approve(self.root, self.specs))
