"""Offline rehearsal. Git, the CLI and the acceptance runner are real; Codex and Docker are local doubles."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from harnesslib.load import race
from harnesslib.sessions import conversation

SOURCE = Path(__file__).resolve().parents[1]
SHEBANG = "#!" + sys.executable + "\n"

CODEX = r"""
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
assert "FIXTURE_PRIVATE_ENV" not in os.environ
reply_file = Path(args[args.index('-o') + 1])
stage = reply_file.stem
root = Path.cwd()
task = sys.stdin.read()
twist = (root / 'event/002-twist.md').exists()
with Path(STAGE_LOG).open('a') as log:
    print(stage, file=log)

reply = 'Done ' + stage
if stage == 'plan':
    assert args[args.index('--sandbox') + 1] == 'read-only'
    reply = ('# Fixture contract\n\n'
             '| ID | Expected behavior | Test | Open question |\n'
             '| --- | --- | --- | --- |\n'
             '| REQ-001 | Ready marker exists | test_REQ_001_ready | None |\n')
    if twist:
        reply += '| REQ-002 | Amendment marker exists | test_REQ_002_amended | None |\n'
elif stage == 'tests':
    assert not (root / 'ready').exists(), 'test author can see the v1 implementation'
    assert not (root / 'compose.yaml').exists()
    assert (root / 'docs/plan.md').is_file()
    if twist:
        assert (root / 'checks/contract/test_fixture.py').is_file()
    assert args[args.index('--sandbox') + 1] == 'workspace-write'
    template = ("import unittest\nfrom pathlib import Path\n\nclass Check(unittest.TestCase):\n"
                "    def test_{name}(self):\n        self.assertTrue(Path('{marker}').exists())\n")
    for kind in ('contract', 'security', 'load'):
        target = root / 'checks' / kind / 'test_fixture.py'
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_text(template.format(name='REQ_001_ready', marker='ready'))
    if twist:
        (root / 'checks/contract/test_amendment.py').write_text(
            template.format(name='REQ_002_amended', marker='amended'))
elif stage == 'build' or stage.startswith('repair-'):
    mode_file = root / '.harness/mode'
    mode = mode_file.read_text() if mode_file.exists() else ''
    assert args[args.index('--sandbox') + 1] == 'workspace-write'
    (root / 'compose.yaml').write_text('services: {}\n')
    if mode != 'exhaust' and not (mode == 'repair' and stage == 'build'):
        (root / 'ready').touch()
        if twist:
            (root / 'amended').touch()
    if mode == 'tamper':
        (root / 'checks/load/test_fixture.py').write_text('pass\n')
    if mode == 'weaken-regression' and stage.startswith('repair-'):
        (root / 'regressions/test_keep.py').write_text(
            "import unittest\nclass Check(unittest.TestCase):\n"
            "    def test_REQ_001_message(self):\n        pass\n")
else:
    raise ValueError('Unexpected stage: ' + stage)

reply_file.write_text(reply)
for item in [{'type': 'command_execution', 'aggregated_output': 'PRIVATE-TOOL-MARKER'},
             {'type': 'agent_message', 'text': 'Intermediate note'},
             {'type': 'agent_message', 'text': reply}]:
    print(json.dumps({'type': 'item.completed', 'item': item}))
"""

DOCKER = r"""
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
with Path(TRACE).open('a') as log:
    print(json.dumps([str(Path.cwd()), args, os.environ.get('FIXTURE_PRIVATE_ENV')]), file=log)
if args[0] == 'info':
    if Path(DAEMON_DOWN).exists():
        print('Cannot connect to the Docker daemon.', file=sys.stderr)
        sys.exit(1)
    print('fixture engine')
elif 'version' in args:
    print('fixture compose')
elif 'config' in args:
    sys.exit(0 if Path('compose.yaml').is_file() else 5)
elif 'up' in args or 'down' in args or 'logs' in args:
    assert '-p' in args
else:
    sys.exit(7)
"""


class HarnessRehearsal(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.root = self.tmp / "entry"
        self.root.mkdir()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for item in ("harness", "AGENTS.md", ".gitignore", "README.md"):
            shutil.copy2(SOURCE / item, self.root / item)
        for item in ("harnesslib", "docs", ".github"):
            shutil.copytree(SOURCE / item, self.root / item, ignore=shutil.ignore_patterns("__pycache__"))
        (self.root / ".harness").mkdir()
        self.trace = self.tmp / "docker.jsonl"
        self.stage_log = self.tmp / "codex-stages"
        self.daemon_down = self.tmp / "daemon-down"
        docker_preamble = f"TRACE = {str(self.trace)!r}\nDAEMON_DOWN = {str(self.daemon_down)!r}\n"
        codex_preamble = f"STAGE_LOG = {str(self.stage_log)!r}\n"
        for name, source in (("codex", codex_preamble + CODEX), ("docker", docker_preamble + DOCKER)):
            path = self.bin / name
            path.write_text(SHEBANG + source)
            path.chmod(0o755)
        self.env = {**os.environ, "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
                    "FIXTURE_PRIVATE_ENV": "test-only", "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull}
        self.git("init", "-b", "main")
        self.git("config", "user.email", "rehearsal@example.invalid")
        self.git("config", "user.name", "Rehearsal")
        self.commit()
        self.brief = self.tmp / "brief.md"
        self.brief.write_bytes(b"The ready marker must exist.\r\n")
        self.twist = self.tmp / "twist.md"
        self.twist.write_text("The amendment marker must also exist.\n")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, env=self.env, text=True)

    def cli(self, *args, success=True):
        result = subprocess.run([sys.executable, "harness", *map(str, args)], cwd=self.root,
                                env=self.env, capture_output=True, text=True, timeout=45)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode == 0, success, output)
        return output

    def approve_kickoff(self):
        self.cli("kickoff", self.brief)
        self.cli("approve")

    def mode(self, value):
        (self.root / ".harness/mode").write_text(value)

    def stages(self):
        return self.stage_log.read_text().splitlines()

    def calls(self):
        return [json.loads(line) for line in self.trace.read_text().splitlines()] if self.trace.exists() else []

    def evidence(self):
        return [json.loads(path.read_text()) for path in sorted((self.root / ".harness/evidence").glob("*.json"))]

    def commit(self):
        self.git("add", ".")
        self.git("commit", "-qm", "Rehearsal fixture")

    def test_kickoff_twist_and_clean_clone_judge(self):
        self.approve_kickoff()
        first_baseline = self.git("rev-parse", "HEAD").strip()
        self.assertEqual(self.stages(), ["plan", "tests"])
        self.assertFalse((self.root / "ready").exists())
        self.cli("run")
        self.assertTrue(any(p["baseline_sha"] == first_baseline and p["status"] == "passed" for p in self.evidence()))
        self.commit()

        self.cli("twist", self.twist)
        self.cli("approve")
        second_baseline = self.git("rev-parse", "HEAD").strip()
        self.assertNotEqual(first_baseline, second_baseline)
        self.assertFalse((self.root / "amended").exists())
        self.cli("run")
        self.assertEqual(self.stages(), ["plan", "tests", "build"] * 2)
        receipts = [p for p in self.evidence() if p["baseline_sha"] == second_baseline]
        before = next(p for p in receipts if p["phase"] == "before-twist-build")
        self.assertEqual(before["status"], "failed")
        self.assertEqual(before["suites"]["contract"]["failures"], 1)
        green = next(p for p in receipts if p["status"] == "passed")
        self.assertEqual(green["suites"]["contract"]["tests_run"], 2)
        self.assertEqual(set(green["requirement_ids"]), {"REQ-001", "REQ-002"})
        summary = (self.root / "docs/verification.md").read_text()
        self.assertIn(second_baseline, summary)
        self.assertIn("before-twist-build | failed", summary)
        self.assertIn("after-build | passed", summary)
        self.assertEqual((self.root / "event/001-kickoff.md").read_bytes(), self.brief.read_bytes())
        self.assertEqual((self.root / "event/002-twist.md").read_bytes(), self.twist.read_bytes())
        transcripts = list((self.root / "sessions").glob("*/*.md"))
        self.assertEqual(len(transcripts), len(self.stages()))
        for path in transcripts:
            content = path.read_text()
            self.assertIn("## User", content)
            self.assertIn("Intermediate note", content)
            self.assertNotIn("PRIVATE-TOOL-MARKER", content)

        self.commit()
        self.assertNotIn(".harness/", self.git("ls-files"))
        head = self.git("rev-parse", "HEAD").strip()
        self.assertIn(head, self.cli("judge"))
        judged = next(p for p in self.evidence() if p["phase"] == "judge")
        self.assertEqual((judged["status"], judged["head_sha"], judged["worktree_dirty"]),
                         ("passed", head, False))
        boots = [(cwd, args, env) for cwd, args, env in self.calls() if "up" in args]
        self.assertEqual(len(boots), 4)
        self.assertNotEqual(boots[-1][0], boots[0][0])
        self.assertIsNone(boots[-1][2])
        self.assertNotIn("--build", boots[-1][1])
        projects = [args[args.index("-p") + 1] for _, args, _ in boots]
        cleanups = [args[args.index("-p") + 1] for _, args, _ in self.calls() if "down" in args]
        self.assertEqual(projects, cleanups)
        self.assertEqual(len(set(projects)), len(projects))

    def test_mid_build_regression_is_replayed_after_twist_and_in_judge(self):
        self.approve_kickoff()
        self.cli("run")
        tests = self.root / "regressions"
        tests.mkdir()
        (tests / "test_ready.py").write_text(
            "import unittest\nfrom pathlib import Path\n\n"
            "class Ready(unittest.TestCase):\n"
            "    def test_REQ_001_ready_message(self):\n"
            "        self.assertEqual(Path('ready').read_text(), 'READY')\n")
        self.cli("verify", success=False)
        red = self.evidence()[-1]
        self.assertEqual(red["status"], "failed")
        self.assertEqual(red["suites"]["regressions"]["failures"], 1)

        (self.root / "ready").write_text("READY")
        self.cli("verify")
        self.assertEqual(self.evidence()[-1]["suites"]["regressions"]["tests_run"], 1)
        self.commit()
        self.cli("twist", self.twist)
        self.cli("approve")
        self.cli("run")
        self.commit()
        self.cli("judge")

        latest_by_phase = {packet["phase"]: packet for packet in self.evidence()}
        for phase in ("before-twist-build", "after-build", "judge"):
            with self.subTest(phase=phase):
                suite = latest_by_phase[phase]["suites"]["regressions"]
                self.assertEqual(suite["tests_run"], 1)
                self.assertEqual(suite["status"], "passed")
                self.assertEqual(suite["executed_requirement_ids"], ["REQ-001"])

    def test_idempotent_import_and_resume(self):
        self.cli("kickoff", self.brief)
        self.cli("kickoff", self.brief)
        self.assertEqual(self.stages(), ["plan", "tests"])
        self.assertEqual(len(list((self.root / "event").glob("*.md"))), 1)
        self.cli("approve")
        self.cli("run")
        self.cli("run")
        self.assertEqual(self.stages(), ["plan", "tests", "build"])
        passes = [p for p in self.evidence() if p["status"] == "passed" and p["suites"].get("load")]
        self.assertEqual(len(passes), 2)

    def test_missing_approval_blocks_build(self):
        self.cli("kickoff", self.brief)
        self.assertIn("approv", self.cli("run", success=False).lower())
        self.assertIn("Pending approval", self.cli("status"))
        self.assertEqual(self.stages(), ["plan", "tests"])
        self.assertFalse((self.root / "ready").exists())

    def test_real_test_failure_repaired_and_retested(self):
        self.approve_kickoff()
        self.mode("repair")
        self.cli("run")
        self.assertEqual(self.stages(), ["plan", "tests", "build", "repair-1"])
        self.assertEqual(sum("down" in args for _, args, _ in self.calls()), 2)
        self.assertIn("failed", [p["status"] for p in self.evidence()])
        self.assertIn("passed", [p["status"] for p in self.evidence()])

    def test_repairs_are_bounded(self):
        self.approve_kickoff()
        self.mode("exhaust")
        self.cli("run", success=False)
        self.assertEqual(self.stages(), ["plan", "tests", "build", "repair-1", "repair-2"])
        self.assertEqual(sum("down" in args for _, args, _ in self.calls()), 3)

    def test_builder_tamper_stays_blocked_across_retries(self):
        self.approve_kickoff()
        self.mode("tamper")
        self.cli("run", success=False)
        self.cli("run", success=False)
        self.cli("verify", success=False)
        self.cli("approve", success=False)
        self.assertEqual(self.stages(), ["plan", "tests", "build"])
        self.assertFalse(any("up" in args for _, args, _ in self.calls()))

    def test_repair_cannot_weaken_existing_regression(self):
        self.approve_kickoff()
        self.cli("run")
        check = self.root / "regressions/test_keep.py"
        check.parent.mkdir()
        original = ("import unittest\nfrom pathlib import Path\n\n"
                    "class Check(unittest.TestCase):\n"
                    "    def test_REQ_001_message(self):\n"
                    "        self.assertEqual(Path('ready').read_text(), 'READY')\n")
        check.write_text(original)
        self.mode("weaken-regression")
        self.assertIn("test_keep.py", self.cli("run", success=False))
        self.assertEqual(self.stages()[-1], "repair-1")
        self.assertNotEqual(check.read_text(), original)
        stages = self.stages()
        for action in ("run", "verify"):
            self.assertIn("test_keep.py", self.cli(action, success=False))
        self.assertEqual(self.stages(), stages)

        check.write_text(original)
        (self.root / "ready").write_text("READY")
        self.cli("verify")
        self.assertEqual(self.evidence()[-1]["suites"]["regressions"]["status"], "passed")

    def test_missing_daemon_stops_before_builder(self):
        self.approve_kickoff()
        self.daemon_down.touch()
        self.cli("run", success=False)
        self.assertEqual(self.stages(), ["plan", "tests"])
        self.assertFalse(any("up" in args for _, args, _ in self.calls()))
        self.assertEqual(self.evidence()[-1]["status"], "infrastructure_error")
        self.daemon_down.unlink()
        self.cli("run")
        self.assertEqual(self.stages(), ["plan", "tests", "build"])

    def test_clean_clone_rejects_ignored_local_dependency(self):
        self.approve_kickoff()
        self.cli("run")
        with (self.root / ".git/info/exclude").open("a") as ignores:
            ignores.write("\nready\n")
        self.commit()
        self.cli("verify")
        self.cli("judge", success=False)
        judged = next(p for p in self.evidence() if p["phase"] == "judge")
        self.assertEqual(judged["status"], "failed")
        self.assertEqual(judged["suites"]["contract"]["failures"], 1)

    def test_judge_requires_clean_entry_and_event_sessions(self):
        (self.root / "unstaged").touch()
        self.assertIn("commit the files", self.cli("judge", success=False))
        (self.root / "unstaged").unlink()
        self.assertIn("no harness chat logs", self.cli("judge", success=False))
        self.assertFalse(any("up" in args for _, args, _ in self.calls()))

    def test_briefs_require_order_and_contents(self):
        self.cli("run", success=False)
        self.cli("twist", self.twist, success=False)
        self.brief.write_text("\n")
        self.cli("kickoff", self.brief, success=False)
        self.assertFalse(list((self.root / "event").glob("*.md")))

    def test_load_helper_and_event_filter(self):
        self.assertEqual(race(4, lambda i: i*i), [0, 1, 4, 9])
        with self.assertRaises(ValueError):
            race(1, lambda i: i)
        with self.assertRaises(ZeroDivisionError):
            race(2, lambda i: 1 / i)
        self.trace.write_text("bad line\nnull\n" + json.dumps({"type": "turn.completed"}))
        self.assertEqual(list(conversation(self.trace)), [])
