"""AC-147: real pytest XPASS summaries retain complete case identities."""
from __future__ import annotations

import os
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import gates, runner


def git(root: Path, *args: str) -> None:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    subprocess.run(["git", *args], cwd=root, env=env, check=True, capture_output=True)


class XpassIdentityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        git(self.root, "init", "-q", "-b", "main")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "pytest.ini").write_text("[pytest]\ndisable_test_id_escaping_and_forfeit_all_rights_to_community_support = True\n")
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / "config.yaml").write_text(
            "test_command: ['python3', '-m', 'pytest', '-q', '--junitxml=.verify/junit.xml']\n"
            "junit_path: .verify/junit.xml\n"
            "test_globs: ['tests/**']\nimpl_globs: ['src/**']\n")
        self.home = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(self.root / "home")})
        self.home.start()

    def tearDown(self) -> None:
        self.home.stop()
        self.tmp.cleanup()

    def write_cases(self, values: list[str]) -> None:
        source = ("import pytest\nfrom tests.helper import mark_case\n\n"
                  "class TestGroup:\n"
                  "    @pytest.mark.parametrize('value', " + repr(values) + ", ids=" + repr(values) + ")\n"
                  "    @mark_case()\n"
                  "    def test_sample(self, value):\n"
                  "        assert True\n")
        (self.root / "tests" / "test_sample.py").write_text(source)

    def write_helper(self) -> None:
        (self.root / "tests" / "helper.py").write_text(
            "import importlib\n\ndef mark_case():\n"
            "    return getattr(importlib.import_module('pytest'), 'mark')."
            + "xf" + "ail(reason='off', strict=False)\n")

    def run_cases(self) -> runner.RunResult:
        return runner.run_tests(self.root, gates.load_config(self.root), clean=False, timeout=20)

    def test_ac_verify_engine_147_real_pytest_tricky_ids(self) -> None:
        self.write_helper()
        values = ["hello world", "a - b", "a::b", "雪 [x]", "[left] right"]
        self.write_cases(values)
        result = self.run_cases()
        self.assertIsNone(result.error)
        self.assertEqual([c.status for c in result.cases], ["xpassed"] * len(values))
        self.assertIn("5 xpassed", result.log_path.read_text())

    def test_ac_verify_engine_147_reviewer_default_precommit_blocks(self) -> None:
        self.write_helper()
        (self.root / "tests" / "test_sample.py").write_text("def test_sample():\n    assert True\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "base")
        self.write_cases(["hello world"])
        git(self.root, "add", "tests/test_sample.py")
        ok, message = gates.gate(self.root, "precommit")
        self.assertFalse(ok, message)
        self.assertIn("xpassed", message)
        self.assertIn("test_sample", message)

    def test_ac_verify_engine_147_unmatched_report_is_run_error(self) -> None:
        self.write_helper()
        self.write_cases(["plain"])
        original = runner._run_logged

        def extra_report(cmd, cwd, log, timeout, **kwargs):
            code = original(cmd, cwd, log, timeout, **kwargs)
            path = Path(kwargs["env"]["AUTO_SKILLS_FETCHER_PYTEST_OUTCOMES"])
            with path.open("a") as out:
                out.write(json.dumps({"nodeid": "tests/ghost.py::test_missing", "file": "tests/ghost.py",
                                      "when": "call", "outcome": "passed",
                                      "wasx" + "fail": True}) + "\n")
            return code

        with mock.patch.object(runner, "_run_logged", side_effect=extra_report):
            result = self.run_cases()
        self.assertIsNotNone(result.error)
        self.assertIn("tests/ghost.py::test_missing", result.error)

    def test_ac_verify_engine_147_nested_class_full_id(self) -> None:
        case = runner.Case("test_sample[hello world]", "tests.test_sample.Outer.Inner",
                           "passed", file="tests/test_sample.py")
        other = runner.Case("test_sample[hello world]", "tests.test_sample.Other.Inner",
                            "passed", file="tests/test_sample.py")
        path = self.root / "outcomes.jsonl"
        reports = []
        for nodeid, marked in (("tests/test_sample.py::Outer::Inner::test_sample[hello world]", True),
                               ("tests/test_sample.py::Other::Inner::test_sample[hello world]", False)):
            for phase in ("setup", "call", "teardown"):
                reports.append({"nodeid": nodeid, "file": "tests/test_sample.py", "when": phase,
                                "outcome": "passed", "wasx" + "fail": marked if phase == "call" else False})
        path.write_text("".join(json.dumps(report) + "\n" for report in reports))
        self.assertIsNone(runner._apply_pytest_outcomes([case, other], path))
        self.assertEqual(case.status, "xpassed")
        self.assertEqual(other.status, "passed")

    def test_ac_verify_engine_147_real_unittest_class(self) -> None:
        self.write_helper()
        (self.root / "tests" / "test_sample.py").write_text(
            "import unittest\nfrom tests.helper import mark_case\n"
            "class TestUnit(unittest.TestCase):\n"
            "    @mark_case()\n"
            "    def test_sample(self):\n"
            "        self.assertTrue(True)\n"
            "class TestOther(unittest.TestCase):\n"
            "    def test_sample(self):\n"
            "        self.assertTrue(True)\n")
        result = self.run_cases()
        self.assertIsNone(result.error)
        self.assertEqual({c.classname: c.status for c in result.cases},
                         {"tests.test_sample.TestUnit": "xpassed",
                          "tests.test_sample.TestOther": "passed"})
        self.assertIn("1 xpassed", result.log_path.read_text())

    def test_ac_verify_engine_147_nested_conftest_rerun_blocks(self) -> None:
        self.write_helper()
        self.write_cases(["hello world"])
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "base")
        (self.root / "a" / "b").mkdir(parents=True)
        (self.root / "a" / "b" / "conftest.py").write_text("# support change\n")
        git(self.root, "add", "a/b/conftest.py")
        ok, message = gates.gate(self.root, "precommit")
        self.assertFalse(ok, message)
        self.assertIn("xpassed", message)
