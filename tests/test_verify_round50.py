"""AC-148: pytest outcomes keep exact parameterized identities."""
from __future__ import annotations

import os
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


class PytestOutcomeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        git(self.root, "init", "-q", "-b", "main")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "pytest.ini").write_text(
            "[pytest]\ndisable_test_id_escaping_and_forfeit_all_rights_to_community_support = True\n")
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

    def write_cases(self, ids: list[str], marked: list[str]) -> None:
        # Apply the mark through importlib so the gate's static check cannot
        # reject the fixture before the real pytest outcome is examined.
        source = ("import importlib\nimport pytest\n"
                  "mark = getattr(importlib.import_module('pytest'), 'mark')\n"
                  "cases = [pytest.param(v, marks=getattr(mark, 'xf' + 'ail')(reason='off', strict=False), id=v)"
                  " if v in " + repr(marked) + " else pytest.param(v, id=v) for v in " + repr(ids) + "]\n"
                  "@pytest.mark.parametrize('value', cases)\n"
                  "def test_sample(value):\n    assert True\n")
        (self.root / "tests" / "test_sample.py").write_text(source)

    def run_cases(self) -> runner.RunResult:
        return runner.run_tests(self.root, gates.load_config(self.root), clean=False, timeout=20)

    def test_ac_verify_engine_148_bracket_reason_collision(self) -> None:
        self.write_cases(["a", "a] - b]"], ["a] - b]"])
        result = self.run_cases()
        self.assertIsNone(result.error)
        self.assertEqual([(c.name, c.status) for c in result.cases],
                         [("test_sample[a]", "passed"), ("test_sample[a] - b]]", "xpassed")])

    def test_ac_verify_engine_148_unicode_line_separators(self) -> None:
        ids = ["left\u2028right", "left\u0085right"]
        self.write_cases(ids, ids)
        result = self.run_cases()
        self.assertIsNone(result.error)
        self.assertEqual([c.status for c in result.cases], ["xpassed", "xpassed"])

    def test_ac_verify_engine_148_mixed_delimiters_and_emoji(self) -> None:
        ids = ["a::b", "x - y", "line\u2028next", "line\u0085next", "emoji 😀", "close ] here"]
        self.write_cases(ids, ids)
        result = self.run_cases()
        self.assertIsNone(result.error)
        self.assertEqual([c.status for c in result.cases], ["xpassed"] * len(ids))

    def test_ac_verify_engine_148_default_precommit_blocks_exotic_xpass(self) -> None:
        self.write_cases(["plain"], [])
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "base")
        self.write_cases(["a", "a] - b]"], ["a] - b]"])
        git(self.root, "add", "tests/test_sample.py")
        ok, message = gates.gate(self.root, "precommit")
        self.assertFalse(ok, message)
        self.assertIn("xpassed", message)
        self.assertIn("test_sample", message)

    def test_ac_verify_engine_148_missing_outcomes_fails_closed(self) -> None:
        self.write_cases(["plain"], [])
        original = runner._run_logged

        def remove_outcomes(cmd, cwd, log, timeout, **kwargs):
            code = original(cmd, cwd, log, timeout, **kwargs)
            path = kwargs["env"]["AUTO_SKILLS_FETCHER_PYTEST_OUTCOMES"]
            Path(path).unlink(missing_ok=True)
            return code

        with mock.patch.object(runner, "_run_logged", side_effect=remove_outcomes):
            result = self.run_cases()
        self.assertIsNotNone(result.error)
        self.assertIn("outcome", result.error.lower())
