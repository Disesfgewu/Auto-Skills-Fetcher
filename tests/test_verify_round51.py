"""AC-149: isolated pytest outcome collection and complete phase reports."""
from __future__ import annotations

import json
import os
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import gates, runner, selfcheck


def git(root: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    subprocess.run(["git", *args], cwd=root, env=env, check=True, capture_output=True)


class OutcomesIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        git(self.root, "init", "-q", "-b", "main")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / ".verify").mkdir()
        (self.root / "pytest.ini").write_text("[pytest]\npythonpath = src\n")
        self.configure("['python3', '-m', 'pytest', '-q', '--junitxml=.verify/junit.xml']")
        self.home = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(self.root / "home")})
        self.home.start()

    def tearDown(self) -> None:
        self.home.stop()
        self.tmp.cleanup()

    def configure(self, command: str) -> None:
        (self.root / ".verify" / "config.yaml").write_text(
            f"test_command: {command}\njunit_path: .verify/junit.xml\n"
            "test_globs: ['tests/**']\nimpl_globs: ['src/**']\n")

    def _env_command_repo(self, cleared: bool) -> None:
        package = self.root / "src" / "sample_package"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("VALUE = 7\n")
        (self.root / "tests" / "test_sample.py").write_text(
            "from sample_package import VALUE\nimport pytest\n"
            "def test_pass():\n    assert VALUE == 7\n"
            "@pytest.mark." + "xf" + "ail(reason='resolved', strict=False)\n"
            "def test_unexpected_pass():\n    assert VALUE == 7\n")
        prefix = ["env", "-i", "PATH=" + os.environ.get("PATH", "")] if cleared else ["env", "PYTHONPATH=src"]
        command = [*prefix, sys.executable, "-m", "pytest", "-q",
                   "--junitxml=.verify/junit.xml", "tests"]
        self.configure(repr(command))
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "base")

    def test_ac_verify_engine_149_env_replaces_pythonpath_clean_and_nonclean(self) -> None:
        self._env_command_repo(cleared=False)
        for clean in (True, False):
            with self.subTest(clean=clean):
                result = runner.run_tests(self.root, gates.load_config(self.root), clean=clean, timeout=20)
                self.assertIsNone(result.error, result.error)
                self.assertEqual(result.exit_code, 0)
                self.assertEqual(sorted(c.status for c in result.cases), ["passed", "xpassed"])
                self.assertTrue((result.log_path.with_suffix(".junit.xml")).is_file())
                self.assertEqual(list(self.root.glob("_asf_verify_outcomes_*.py")), [])

    def test_ac_verify_engine_149_cleared_environment_loads_or_fails_closed(self) -> None:
        self._env_command_repo(cleared=True)
        result = runner.run_tests(self.root, gates.load_config(self.root), clean=True, timeout=20)
        self.assertEqual(result.exit_code, 0)
        self.assertIn("outcomes plugin could not be loaded", result.error)
        self.assertEqual(result.cases, [])
        self.assertEqual(list(self.root.glob("_asf_verify_outcomes_*.py")), [])

    def test_ac_verify_engine_149_clean_commit_imports_committed_package(self) -> None:
        pkg = self.root / "src" / "auto_skills_fetcher"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text("")
        value = pkg / "sample.py"
        value.write_text("VALUE = 'broken'\n")
        (self.root / "tests" / "test_sample.py").write_text(
            "from auto_skills_fetcher import sample\n"
            "def test_committed_value():\n    assert sample.VALUE == 'fixed'\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "broken")
        value.write_text("VALUE = 'fixed'\n")
        result = runner.run_tests(self.root, gates.load_config(self.root),
                                  commit="HEAD", timeout=20)
        self.assertIsNone(result.error, result.error)
        self.assertEqual([c.status for c in result.cases], ["failed"])

    def test_ac_verify_engine_149_wrapper_xpass_blocks_precommit(self) -> None:
        wrapper = self.root / "run-tests.sh"
        wrapper.write_text("#!/bin/sh\nexec python3 -m pytest -q --junitxml=.verify/junit.xml\n")
        wrapper.chmod(0o755)
        self.configure("['sh', 'run-tests.sh']")
        (self.root / "tests" / "test_sample.py").write_text("def test_plain():\n    assert True\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "base")
        (self.root / "tests" / "test_sample.py").write_text(
            "import importlib\nimport pytest\n"
            "mark = getattr(importlib.import_module('pytest'), 'mark')\n"
            "@getattr(mark, 'xf' + 'ail')(reason='off', strict=False)\n"
            "def test_sample():\n    assert True\n")
        git(self.root, "add", "tests/test_sample.py")
        result = runner.run_tests(self.root, gates.load_config(self.root),
                                  commit="HEAD", clean=False, timeout=20)
        self.assertIsNone(result.error, result.error)
        self.assertEqual([c.status for c in result.cases], ["xpassed"])
        ok, message = gates.gate(self.root, "precommit")
        self.assertFalse(ok, message)
        self.assertIn("xpassed", message)

    def test_ac_verify_engine_149_wrapper_missing_outcomes_fails_closed(self) -> None:
        (self.root / "run-tests.sh").write_text(
            "#!/bin/sh\nexec python3 -m pytest -q --junitxml=.verify/junit.xml\n")
        self.configure("['sh', 'run-tests.sh']")
        (self.root / "tests" / "test_sample.py").write_text("def test_plain():\n    assert True\n")
        original = runner._run_logged

        def remove_outcomes(cmd, cwd, log, timeout, **kwargs):
            code = original(cmd, cwd, log, timeout, **kwargs)
            Path(kwargs["env"]["AUTO_SKILLS_FETCHER_PYTEST_OUTCOMES"]).unlink(missing_ok=True)
            return code

        with mock.patch.object(runner, "_run_logged", side_effect=remove_outcomes):
            result = runner.run_tests(self.root, gates.load_config(self.root), clean=False, timeout=20)
        self.assertIsNotNone(result.error)
        self.assertIn("outcome", result.error.lower())

    def test_ac_verify_engine_149_unittest_subtests_pass_fail_and_skip(self) -> None:
        (self.root / "tests" / "test_sample.py").write_text(
            "import unittest\n"
            "class TestNested(unittest.TestCase):\n"
            "    def test_pass(self):\n"
            "        for n in (1, 2):\n"
            "            with self.subTest(n=n):\n"
            "                self.assertGreater(n, 0)\n"
            "    def test_fail(self):\n"
            "        for n in (1, 2):\n"
            "            with self.subTest(n=n):\n"
            "                self.assertEqual(n, 1)\n"
            "    def test_skip(self):\n"
            "        with self.subTest(n=1):\n"
            "            self." + "skipTest('one subtest skipped')\n"
            "        with self.subTest(n=2):\n"
            "            self.assertEqual(2, 2)\n")
        result = runner.run_tests(self.root, gates.load_config(self.root), clean=False, timeout=20)
        self.assertIsNone(result.error, result.error)
        self.assertEqual({c.name: c.status for c in result.cases},
                         {"test_pass": "passed", "test_fail": "failed", "test_skip": "skipped"})
        skipped = next(c for c in result.cases if c.name == "test_skip")
        self.assertTrue(skipped.skipped_subtest)

    def test_ac_verify_engine_149_fixture_subtests_are_separate_reports(self) -> None:
        (self.root / "tests" / "test_sample.py").write_text(
            "def test_pass(subtests):\n"
            "    for n in (1, 2):\n"
            "        with subtests.test(msg='pass', n=n):\n"
            "            assert n > 0\n"
            "def test_fail(subtests):\n"
            "    for n in (1, 2):\n"
            "        with subtests.test(msg='fail', n=n):\n"
            "            assert n == 1\n"
            "def test_skip(subtests):\n"
            "    import pytest\n"
            "    with subtests.test(msg='skip'):\n"
            "        pytest." + "skip('one subtest skipped')\n"
            "    with subtests.test(msg='pass'):\n"
            "        assert True\n")
        result = runner.run_tests(self.root, gates.load_config(self.root), clean=False, timeout=20)
        self.assertIsNone(result.error, result.error)
        self.assertEqual({c.name: c.status for c in result.cases},
                         {"test_pass": "passed", "test_fail": "failed", "test_skip": "skipped"})
        self.assertTrue(next(c for c in result.cases if c.name == "test_skip").skipped_subtest)

    def test_ac_verify_engine_149_inner_pytest_cannot_write_outer_outcomes(self) -> None:
        (self.root / "inner_tests").mkdir()
        (self.root / "inner_tests" / "test_inner.py").write_text("def test_inner():\n    assert True\n")
        (self.root / "tests" / "test_sample.py").write_text(
            "import os, subprocess, sys\n"
            "def test_outer():\n"
            "    p = subprocess.run([sys.executable, '-m', 'pytest', '-q', 'inner_tests'],\n"
            "                       env=os.environ.copy(), capture_output=True, text=True)\n"
            "    assert p.returncode == 0, p.stdout + p.stderr\n")
        self.configure("['python3', '-m', 'pytest', '-q', '--junitxml=.verify/junit.xml', 'tests']")
        result = runner.run_tests(self.root, gates.load_config(self.root), clean=False, timeout=20)
        self.assertIsNone(result.error, result.error)
        self.assertEqual([c.name for c in result.cases], ["test_outer"])
        self.assertEqual([c.status for c in result.cases], ["passed"])

    def test_ac_verify_engine_149_skipped_subtest_weakens_changed_file(self) -> None:
        case = runner.Case("test_sample", "tests.test_sample", "passed",
                           file="tests/test_sample.py", skipped_subtest=True)
        findings = selfcheck._dynamic_weakening(
            gates.load_config(self.root), {"tests/test_sample.py": {"status": "M"}}, [case])
        self.assertEqual(len(findings), 1)
        self.assertIn("skipped subtest", findings[0])


class OutcomePhasesTest(unittest.TestCase):
    def check(self, reports: list[dict], status: str = "passed") -> str | None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "outcomes.jsonl"
            path.write_text("".join(json.dumps(r) + "\n" for r in reports))
            case = runner.Case("test_sample", "tests.test_sample", status, file="tests/test_sample.py")
            return runner._apply_pytest_outcomes([case], path)

    @staticmethod
    def report(when: str, outcome: str, marked: bool = False) -> dict:
        return {"nodeid": "tests/test_sample.py::test_sample", "file": "tests/test_sample.py",
                "when": when, "outcome": outcome, "wasx" + "fail": marked}

    def test_ac_verify_engine_149_missing_call_and_valid_setup_skipped(self) -> None:
        xpass_reports = [self.report("setup", "passed"),
                         self.report("call", "passed", True),
                         self.report("teardown", "passed")]
        del xpass_reports[1]
        self.assertIsNotNone(self.check(xpass_reports))
        self.assertIsNone(self.check([self.report("setup", "skipped"),
                                      self.report("teardown", "passed")], "skipped"))

    def test_ac_verify_engine_149_conflicting_duplicate_and_junit_disagreement(self) -> None:
        records = [self.report("setup", "passed"), self.report("call", "passed", True),
                   self.report("call", "failed", True), self.report("teardown", "passed")]
        self.assertIsNotNone(self.check(records))
        self.assertIsNotNone(self.check([self.report("setup", "passed"),
                                         self.report("call", "failed"),
                                         self.report("teardown", "passed")]))

    def test_ac_verify_engine_149_foreign_token_rejected(self) -> None:
        records = [dict(self.report(when, "passed"), token="foreign")
                   for when in ("setup", "call", "teardown")]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "outcomes.jsonl"
            path.write_text("".join(json.dumps(r) + "\n" for r in records))
            case = runner.Case("test_sample", "tests.test_sample", "passed", file="tests/test_sample.py")
            self.assertIn("invalid reports", runner._apply_pytest_outcomes([case], path, "outer"))
