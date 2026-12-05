import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harnesslib.process import CommandTimeout, Failure
from harnesslib.sessions import ask, draft_tests


class EventSessionTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run_dir = self.root / ".harness" / "example-run"
        self.run_dir.mkdir(parents=True)
        self.transcript = self.root / "sessions/example-run/build.md"

    def test_public_transcript_and_worker_environment(self):
        env = {"HOME": "/example/home", "PATH": "/example/bin", "HARNESS_MODEL": "example",
               "AWS_SESSION_TOKEN": "unrelated", "CODEX_API_KEY": "test-only"}

        def run(args, cwd, *, env, stdout, stderr, stdin, timeout):
            self.assertEqual(args[args.index("--sandbox") + 1], "workspace-write")
            self.assertIn("--ephemeral", args)
            self.assertIn("--ignore-user-config", args)
            self.assertEqual(args[args.index("--model") + 1], "example")
            self.assertEqual(env, {"HOME": "/example/home", "PATH": "/example/bin",
                                   "CODEX_API_KEY": "test-only"})
            self.assertEqual(stdin.read(), b"Implement the approved tests.")
            for item in ({"type": "agent_message", "text": "Building."},
                         {"type": "command_execution", "aggregated_output": "private output"},
                         {"type": "reasoning", "text": "private reasoning"},
                         {"type": "agent_message", "text": "Built."}):
                stdout.write((json.dumps({"type": "item.completed", "item": item}) + "\n").encode())
            stderr.write(b"private diagnostic")
            Path(args[args.index("-o") + 1]).write_text("Built.\n")
            return 0

        with patch.dict(os.environ, env, clear=True), patch("harnesslib.sessions.invoke", run):
            self.assertEqual(ask(self.root, self.run_dir, "build", "Implement the approved tests.",
                                 writable=True), "Built.")
        result = self.transcript.read_text()
        for value in ("Implement the approved tests.", "Building.", "Process exit: 0"):
            self.assertIn(value, result)
        self.assertEqual(result.count("Built."), 1)
        for value in ("private output", "private reasoning", "private diagnostic", "test-only"):
            self.assertNotIn(value, result)

    def test_timeout_keeps_actual_outcome_in_transcript(self):
        timeout = CommandTimeout(["codex"], 15, -9)
        with patch("harnesslib.sessions.invoke", side_effect=timeout), self.assertRaises(CommandTimeout):
            ask(self.root, self.run_dir, "build", "Build.")
        self.assertIn("Process exit: -9 (timed out)", self.transcript.read_text())


class TestAuthorIsolation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run_dir = self.root / ".harness" / "example-run"
        self.run_dir.mkdir(parents=True)
        self.old = self.root / "checks/contract/test_old.py"
        for name in ("contract", "security", "load"):
            suite = self.root / "checks" / name
            suite.mkdir(parents=True)
            (suite / "test_old.py").write_text("previous")
        for name in ("docs/plan.md", "event/001-kickoff.md", "event/private.txt", "AGENTS.md",
                     "app.py", ".env", ".harness/private", "sessions/earlier/build.md"):
            file = self.root / name
            file.parent.mkdir(exist_ok=True, parents=True)
            file.write_text(name)

    def draft(self, change, *, status=0):
        def run(args, workspace, *, stdout, **kwargs):
            for path in ("event/001-kickoff.md", "docs/plan.md", "checks/load/test_old.py", ".git"):
                self.assertTrue((workspace / path).exists(), path)
            for path in ("app.py", ".env", ".harness/private", "event/private.txt", "sessions/earlier"):
                self.assertFalse((workspace / path).exists(), path)
            change(workspace)
            stdout.write(b'{"type":"item.completed","item":{"type":"agent_message","text":"draft notes"}}\n')
            Path(args[args.index("-o") + 1]).write_text("draft notes")
            return status

        with patch("harnesslib.sessions.invoke", run):
            draft_tests(self.root, self.run_dir, "Draft the checks.")

    def test_only_reviewed_output_paths_transfer(self):
        def change(workspace):
            (workspace / "checks/contract/test_old.py").unlink()
            (workspace / "checks/contract/test_new.py").write_text("new requirement")
            (workspace / "docs/test-changes.md").write_text("changed requirement")
            (workspace / "app.py").write_text("unrelated")
            (workspace / "docs/plan.md").write_text("unrelated")

        self.draft(change)
        self.assertFalse(self.old.exists())
        self.assertEqual((self.old.parent / "test_new.py").read_text(), "new requirement")
        self.assertEqual((self.root / "docs/test-changes.md").read_text(), "changed requirement")
        self.assertEqual((self.root / "app.py").read_text(), "app.py")
        self.assertEqual((self.root / "docs/plan.md").read_text(), "docs/plan.md")

    def test_invalid_draft_preserves_original_checks_and_logs(self):
        def change(workspace):
            (workspace / "checks/contract/test_old.py").write_text("proposed")
            (workspace / "checks/load/extra.py").symlink_to(self.root / ".env")

        with self.assertRaisesRegex(Failure, "symlink"):
            self.draft(change)
        self.assertEqual(self.old.read_text(), "previous")
        transcript = self.root / "sessions/example-run/tests.md"
        self.assertIn("draft notes", transcript.read_text())
        self.assertTrue((self.run_dir / "tests.jsonl").exists())

    def test_failed_agent_discards_draft_and_preserves_exit(self):
        with self.assertRaisesRegex(Failure, "ended without a successful reply"):
            self.draft(lambda w: (w / "checks/contract/test_old.py").unlink(), status=1)
        self.assertTrue(self.old.exists())
        self.assertIn("Process exit: 1", (self.root / "sessions/example-run/tests.md").read_text())

    def test_keeps_concurrent_operator_edit(self):
        with self.assertRaisesRegex(Failure, "changed while"):
            self.draft(lambda w: self.old.write_text("operator correction"))
        self.assertEqual(self.old.read_text(), "operator correction")
