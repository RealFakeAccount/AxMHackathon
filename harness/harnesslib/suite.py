"""Run approved unittest cases and emit a small receipt without copying test output."""
import json
import re
import sys
import unittest
from pathlib import Path


def requirement_ids(text):
    tokens = re.findall(r"(?<![A-Za-z0-9])(?:REQ[-_]\d+|R\d+)(?![A-Za-z0-9])", text, re.I)
    return sorted({token.upper().replace("_", "-") for token in tokens})


class Result(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.executed_ids = set()

    def record_ids(self, test):
        self.executed_ids.update(requirement_ids(test.id() + " " + (test.shortDescription() or "")))

    def addSuccess(self, test):
        super().addSuccess(test)
        self.record_ids(test)

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.record_ids(test)

    def addError(self, test, err):
        super().addError(test, err)
        self.record_ids(test)

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        self.record_ids(test)


def main(directory, result_file=None):
    path = Path(directory).resolve()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    if not path.is_dir():
        print(f"Missing test directory: {path.name}", file=sys.stderr)
        return 1
    suite = unittest.defaultTestLoader.discover(str(path), pattern="test_*.py")
    result = unittest.TextTestRunner(verbosity=2, resultclass=Result).run(suite)
    if result_file:
        # Subtest IDs can contain arbitrary fixture values. Report the parent method only.
        failed_tests = []
        for kind, failures in (("assertion", result.failures), ("error", result.errors)):
            for test, _trace in failures:
                method = getattr(test, "test_case", test)
                failed_tests.append({"test": method.id(), "kind": kind,
                                     "requirement_ids": requirement_ids(
                                         method.id() + " " + (method.shortDescription() or ""))})
        report = {"tests_run": result.testsRun, "failures": len(result.failures),
                  "errors": len(result.errors), "skipped": len(result.skipped),
                  "expected_failures": len(result.expectedFailures),
                  "unexpected_successes": len(result.unexpectedSuccesses),
                  "executed_requirement_ids": sorted(result.executed_ids),
                  "failed_tests": failed_tests[:20]}
        Path(result_file).write_text(json.dumps(report), encoding="utf-8")
    if not result.testsRun or result.skipped or result.expectedFailures:
        print("Each suite must execute real assertions; skips and expected failures need resolution.",
              file=sys.stderr)
        return 1
    return int(not result.wasSuccessful())


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
