"""Exercise receipts using Git and real unittest subprocesses, replacing only Docker."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harnesslib import verify as verifier
from harnesslib.process import CommandFailure, Failure, command

SOURCE = Path(__file__).resolve().parents[1]
PASS = """import unittest
class Contract(unittest.TestCase):
    def test_REQ_001_example(self):
        self.assertEqual(1, 1)
"""


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / ".gitignore").write_text(".harness/\n")
        (self.root / "docs").mkdir()
        (self.root / "docs/plan.md").write_text("| REQ-001 | REQ-002 |\n")
        (self.root / "harnesslib").mkdir()
        shutil.copy(SOURCE / "harnesslib/suite.py", self.root / "harnesslib/suite.py")
        for suite in verifier.SUITES:
            self.case(suite, PASS)
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "baseline")
        self.sha = self.git("rev-parse", "HEAD")
        self.docker_failures = {}
        patches = patch.object(verifier, "command", side_effect=self.command)
        patches.start()
        self.addCleanup(patches.stop)

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True).strip()

    def case(self, suite, source):
        dest = self.root / "checks" / suite / "test_fixture.py"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(source)

    def command(self, args, cwd, **kwargs):
        if args[0] != "docker":
            return command(args, cwd, **kwargs)
        for verb, error in self.docker_failures.items():
            if verb in args:
                raise error
        return "Docker test double"

    def packet(self):
        path = sorted((self.root / ".harness/evidence").glob("*.json"))[-1]
        return json.loads(path.read_text())

    def test_pass_reports_scope_and_observed_ids_separately(self):
        summary = verifier.verify(self.root, baseline=self.sha, phase="build")
        self.assertIn("## load", summary)
        packet = self.packet()
        self.assertEqual(packet["head_sha"], self.sha)
        self.assertEqual(packet["baseline_sha"], self.sha)
        self.assertFalse(packet["worktree_dirty"])
        self.assertEqual(packet["requirement_ids"], ["REQ-001", "REQ-002"])
        self.assertEqual(packet["status"], "passed")
        self.assertEqual(packet["phase"], "build")
        self.assertIn("No executed test named these plan IDs: REQ-002", packet["remaining_risks"])
        self.assertEqual(packet["suites"]["contract"]["executed_requirement_ids"], ["REQ-001"])
        self.assertEqual(set(packet["suites"]), set(verifier.SUITES))
        self.assertTrue(all(c["exit_code"] == 0 for c in packet["commands"]))

    def test_recorded_correction_runs_before_and_after_fix(self):
        directory = self.root / "regressions"
        directory.mkdir()
        app = self.root / "formatter.py"
        app.write_text("def title(text): return text\n")
        (directory / "test_formatter.py").write_text(
            "import unittest\nfrom formatter import title\n\n"
            "class Formatting(unittest.TestCase):\n"
            "    def test_REQ_002_trims_spaces(self):\n"
            "        self.assertEqual(title(' hello '), 'hello')\n")
        with self.assertRaisesRegex(verifier.AcceptanceFailure, "regressions: ran 1"):
            verifier.verify(self.root, phase="before-twist-build")
        red = self.packet()
        self.assertEqual(red["suites"]["regressions"]["failed_tests"][0]["requirement_ids"], ["REQ-002"])
        self.assertTrue(all(red["suites"][name]["status"] == "passed" for name in verifier.SUITES))

        app.write_text("def title(text): return text.strip()\n")
        summary = verifier.verify(self.root, phase="after-repair-1")
        self.assertIn("## regressions", summary)
        self.assertEqual(self.packet()["suites"]["regressions"]["executed_requirement_ids"], ["REQ-002"])

    def test_present_regression_directory_must_execute_checks(self):
        directory = self.root / "regressions"
        directory.mkdir()
        with self.assertRaisesRegex(Failure, "regressions: ran 0"):
            verifier.verify(self.root)
        self.assertEqual(self.packet()["suites"]["regressions"]["status"], "failed")
        directory.rmdir()
        directory.touch()
        with self.assertRaisesRegex(Failure, "local test directory at regressions"):
            verifier.verify(self.root)

    def test_assertions_are_valid_red_evidence_and_keep_all_suites(self):
        self.case("contract", PASS.replace("self.assertEqual(1, 1)", "self.fail('PRIVATE-SAMPLE-VALUE')"))
        with self.assertRaisesRegex(verifier.AcceptanceFailure, "test_REQ_001_example"):
            verifier.verify(self.root, phase="red")
        packet = self.packet()
        self.assertTrue(packet["worktree_dirty"])
        self.assertEqual(packet["phase"], "red")
        self.assertEqual(packet["status"], "failed")
        self.assertEqual(packet["suites"]["load"]["status"], "passed")
        self.assertEqual(packet["suites"]["contract"]["failed_tests"][0]["requirement_ids"], ["REQ-001"])
        self.assertNotIn("PRIVATE-SAMPLE-VALUE", json.dumps(packet))
        row = next(c for c in packet["commands"] if c["step"] == "contract")
        self.assertEqual(row["exit_code"], 1)
        self.assertIn("PRIVATE-SAMPLE-VALUE", (self.root / row["diagnostic"]).read_text())

    def test_invalid_suites_cannot_supply_the_twist_red(self):
        for case, field, value in [
            ("import unittest", "tests_run", 0),
            (PASS.replace("    def test_", "    @unittest.skip('fixture')\n    def test_"), "skipped", 1),
            (PASS.replace("    def test_", "    @unittest.expectedFailure\n    def test_")
                 .replace("1, 1", "1, 2"), "expected_failures", 1),
            (PASS.replace("self.assertEqual(1, 1)", "raise ValueError()"), "errors", 1),
        ]:
            with self.subTest(field=field):
                self.case("security", case)
                with self.assertRaises(Failure) as error:
                    verifier.verify(self.root)
                self.assertNotIsInstance(error.exception, verifier.AcceptanceFailure)
                self.assertEqual(self.packet()["suites"]["security"][field], value)

    def test_preflight_stops_on_infrastructure_and_has_real_exit_code(self):
        verifier.preflight(self.root, self.sha)
        self.assertFalse((self.root / ".harness/evidence").exists())
        self.docker_failures["info"] = CommandFailure(["docker", "info"], 37, "engine unavailable")
        with self.assertRaises(verifier.InfrastructureFailure):
            verifier.preflight(self.root, self.sha)
        packet = self.packet()
        self.assertEqual(packet["phase"], "preflight")
        self.assertEqual(packet["status"], "infrastructure_error")
        self.assertEqual(packet["commands"][-1]["exit_code"], 37)
        self.assertEqual(packet["baseline_sha"], self.sha)

    def test_missing_docker_and_cleanup_are_infrastructure_but_invalid_compose_is_application(self):
        for verb, error, infra, code in [
            ("info", FileNotFoundError("docker missing"), True, None),
            ("down", CommandFailure(["docker", "compose", "down"], 13, "cleanup failed"), True, 13),
            ("up", CommandFailure(["docker", "compose", "up"], 17, "unhealthy"), False, 17),
        ]:
            with self.subTest(verb=verb):
                self.docker_failures = {verb: error}
                with self.assertRaises(Failure) as raised:
                    verifier.verify(self.root)
                self.assertEqual(isinstance(raised.exception, verifier.InfrastructureFailure), infra)
                self.assertNotIsInstance(raised.exception, verifier.AcceptanceFailure)
                packet = self.packet()
                self.assertEqual(packet["status"], "infrastructure_error" if infra else "failed")
                failed = next(c for c in packet["commands"] if c["exit_code"] != 0)
                self.assertEqual(failed["exit_code"], code)
