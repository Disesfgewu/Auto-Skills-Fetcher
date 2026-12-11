"""AC-150: clean import isolation and phase-accurate red evidence."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import engine, gates, runner


def git(root: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    subprocess.run(["git", *args], cwd=root, env=env, check=True, capture_output=True)


class CleanImportsTest(unittest.TestCase):
    def test_ac_verify_engine_150_hook_pythonpath_imports_committed_module(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git(root, "init", "-q", "-b", "main")
            (root / "src" / "sample_package").mkdir(parents=True)
            (root / "tests").mkdir()
            (root / ".verify").mkdir()
            (root / "run-tests.py").write_text(
                "import sys, pytest\n"
                "sys.path.append('src')\n"
                "sys.exit(pytest.main(['-q', '-s', '--junitxml=.verify/junit.xml', 'tests']))\n")
            module = root / "src" / "sample_package" / "__init__.py"
            module.write_text("VALUE = 'broken'\n")
            (root / "tests" / "test_sample.py").write_text(
                "import sample_package\n"
                "def test_committed():\n"
                "    print('MODULE_PATH=' + sample_package.__file__)\n"
                "    assert sample_package.VALUE == 'fixed'\n")
            (root / ".verify" / "config.yaml").write_text(
                "test_command: " + repr([sys.executable, "run-tests.py"]) + "\n"
                "junit_path: .verify/junit.xml\ntest_globs: ['tests/**']\nimpl_globs: ['src/**']\n")
            git(root, "add", "-A")
            git(root, "commit", "-qm", "broken")
            module.write_text("VALUE = 'fixed'\n")
            with mock.patch.object(gates, "SRC_DIR", root / "src"):
                gates._install_precommit(root)
            hook = (root / ".git" / "hooks" / "pre-commit").read_text()
            self.assertIn(str(root / "src"), hook)
            assignment = next(line.split(" exec ", 1)[0] for line in hook.splitlines()
                              if line.startswith("PYTHONPATH="))
            hook_path = subprocess.check_output(
                ["sh", "-c", assignment + " " + shlex.quote(sys.executable) + " -c " +
                 shlex.quote("import os; print(os.environ['PYTHONPATH'])")], text=True).strip()
            with mock.patch.dict(os.environ, {"PYTHONPATH": hook_path}):
                result = runner.run_tests(root, gates.load_config(root), commit="HEAD", timeout=30)
            self.assertIsNone(result.error, result.log_path.read_text())
            self.assertEqual([c.status for c in result.cases], ["failed"])
            log = result.log_path.read_text()
            self.assertIn("MODULE_PATH=", log)
            self.assertNotIn("MODULE_PATH=" + str(root / "src"), log)


class PhaseReportsTest(unittest.TestCase):
    @staticmethod
    def check(status: str, *phases: tuple[str, str]) -> tuple[str | None, runner.Case]:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "outcomes.jsonl"
            path.write_text("".join(json.dumps({"nodeid": "tests/test_sample.py::test_sample",
                "file": "tests/test_sample.py", "when": when, "outcome": outcome,
                "wasxfail": False}) + "\n" for when, outcome in phases))
            case = runner.Case("test_sample", "tests.test_sample", status, file="tests/test_sample.py")
            return runner._apply_pytest_outcomes([case], path), case

    def test_ac_verify_engine_150_skipped_without_teardown_rejected(self) -> None:
        error, _ = self.check("skipped", ("setup", "skipped"))
        self.assertIsNotNone(error)

    def test_ac_verify_engine_150_error_without_teardown_rejected(self) -> None:
        error, _ = self.check("error", ("setup", "failed"))
        self.assertIsNotNone(error)

    def test_ac_verify_engine_150_setup_failure_cannot_be_junit_failure(self) -> None:
        error, _ = self.check("failed", ("setup", "failed"), ("teardown", "passed"))
        self.assertIsNotNone(error)

    def test_ac_verify_engine_150_identical_duplicate_setup_rejected(self) -> None:
        error, _ = self.check("passed", ("setup", "passed"), ("setup", "passed"),
                              ("call", "passed"), ("teardown", "passed"))
        self.assertIsNotNone(error)

    def test_ac_verify_engine_150_setup_skip_with_teardown_accepted(self) -> None:
        error, case = self.check("skipped", ("setup", "skipped"), ("teardown", "passed"))
        self.assertIsNone(error)
        self.assertEqual(case.status, "skipped")

    def test_ac_verify_engine_150_fixture_failure_is_not_red(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git(root, "init", "-q", "-b", "main")
            (root / "tests").mkdir()
            (root / "specs").mkdir()
            (root / ".verify").mkdir()
            (root / "src").mkdir()
            (root / "src" / "calc.py").write_text("VALUE = 1\n")
            (root / "specs" / "calc.md").write_text(
                "---\nfeature: calc\npaths: [src/calc.py]\n---\n- [AC-calc-1] fixture evidence\n")
            (root / "tests" / "test_calc.py").write_text(
                "import pytest\n"
                "@pytest.fixture\n"
                "def broken_fixture():\n    assert False, 'fixture broke'\n"
                "def test_ac_calc_1_fixture(broken_fixture):\n    assert True\n")
            (root / ".verify" / "config.yaml").write_text(
                "test_command: " + repr([sys.executable, "-m", "pytest", "-q", "--junitxml=.verify/junit.xml", "tests"]) + "\n"
                "junit_path: .verify/junit.xml\ntest_globs: ['tests/**']\nimpl_globs: ['src/**']\n")
            git(root, "add", "-A")
            git(root, "commit", "-qm", "base")
            run = runner.run_tests(root, gates.load_config(root), select=["AC-calc-1"], timeout=30)
            self.assertIsNone(run.error, run.error)
            self.assertEqual([c.failed_phase for c in run.cases], ["setup"])
            result = engine.red(root, "calc", ["AC-calc-1"])
            self.assertFalse(result["ok"], result)
