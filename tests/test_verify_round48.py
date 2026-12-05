"""AC-146: the staged precommit run is authoritative for disabled cases."""
from __future__ import annotations

import io
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import cli_verify, gates, selfcheck


TEST = "tests/test_sample.py"
BASE = "import unittest\n\nclass Sample(unittest.TestCase):\n    def test_sample(self):\n        self.assertTrue(True)\n"
SK = "sk" + "ip"


def git(root: Path, *args: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, check=True,
                          capture_output=True, text=True).stdout


class PrecommitDynamicTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        git(self.root, "init", "-q", "-b", "main")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / TEST).write_text(BASE)
        (self.root / "pyproject.toml").write_text("[project]\nname = 'sample'\nversion = '0.1'\n")
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / "config.yaml").write_text(
            "test_command: ['python3', '-m', 'pytest', '-q', '--junitxml=.verify/junit.xml']\n"
            "junit_path: .verify/junit.xml\n"
            "test_globs: ['tests/**']\nimpl_globs: ['src/**']\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "base")
        self.env = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(self.root / "home")})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def reviewer_source(self) -> str:
        return ("import unittest\n\nclass Sample(unittest.TestCase):\n"
                "    def test_sample(self):\n"
                "        getattr(self, '" + SK + "Test')('off')\n"
                "        self.assertTrue(True)\n")

    def test_ac_verify_engine_146_reviewer_staged_default_blocks(self) -> None:
        (self.root / TEST).write_text(self.reviewer_source())
        git(self.root, "add", TEST)
        ok, message = gates.gate(self.root, "precommit")
        self.assertFalse(ok, message)
        self.assertIn("test_sample", message)
        self.assertIn("skipped", message)

    def test_ac_verify_engine_146_importlib_helper_staged_default_blocks(self) -> None:
        (self.root / "tests" / "helper.py").write_text(
            "import importlib\n\ndef turn_off():\n"
            "    raise getattr(importlib.import_module('unittest'), 'Skip' + 'Test')('off')\n")
        git(self.root, "add", "tests/helper.py")
        git(self.root, "commit", "-qm", "helper")
        changed = ("from tests.helper import turn_off\n\n"
                   "def test_sample():\n    turn_off()\n    assert True\n")
        (self.root / TEST).write_text(changed)
        git(self.root, "add", TEST)
        diff = selfcheck.diff_files(self.root, "--cached", "HEAD")
        cfg = gates.load_config(self.root, "")
        self.assertTrue(selfcheck._check_weakening(cfg, diff, self.root, "HEAD", "")["ok"])
        ok, message = gates.gate(self.root, "precommit")
        self.assertFalse(ok, message)
        self.assertIn("test_sample", message)
        self.assertIn("skipped", message)

    def test_ac_verify_engine_146_impl_only_does_not_rerun(self) -> None:
        (self.root / "src").mkdir()
        (self.root / "src" / "impl.py").write_text("VALUE = 1\n")
        git(self.root, "add", "src/impl.py")
        with mock.patch("auto_skills_fetcher.verify.runner.run_tests") as run:
            gates.gate(self.root, "precommit")
        run.assert_not_called()

    def test_ac_verify_engine_146_support_change_checks_existing_case(self) -> None:
        (self.root / TEST).write_text(
            "import unittest\n\nclass Sample(unittest.TestCase):\n"
            "    def test_sample(self):\n"
            "        self." + SK + "Test('old')\n")
        git(self.root, "add", TEST)
        git(self.root, "commit", "-qm", "prior disabled case")
        (self.root / "tests" / "nested").mkdir()
        (self.root / "tests" / "nested" / "conftest.py").write_text("# test support change\n")
        git(self.root, "add", "tests/nested/conftest.py")
        ok, message = gates.gate(self.root, "precommit")
        self.assertFalse(ok, message)
        self.assertIn("test_sample", message)
        self.assertIn("skipped", message)

    def test_ac_verify_engine_146_unexpected_pass_blocks(self) -> None:
        (self.root / "tests" / "helper.py").write_text(
            "import importlib\n\ndef mark_case():\n"
            "    return getattr(importlib.import_module('pytest'), 'mark')."
            + "xf" + "ail(reason='off', strict=False)\n")
        git(self.root, "add", "tests/helper.py")
        git(self.root, "commit", "-qm", "helper")
        (self.root / TEST).write_text(
            "from tests.helper import mark_case\n\n@mark_case()\n"
            "def test_sample():\n    assert True\n")
        git(self.root, "add", TEST)
        ok, message = gates.gate(self.root, "precommit")
        self.assertFalse(ok, message)
        self.assertIn("test_sample", message)
        self.assertIn("xpassed", message)

    def test_ac_verify_engine_146_explicit_no_rerun_catches_constant_getattr(self) -> None:
        (self.root / TEST).write_text(self.reviewer_source())
        git(self.root, "add", TEST)
        output = io.StringIO()
        with mock.patch("auto_skills_fetcher.verify.runner.run_tests") as run:
            with redirect_stderr(output):
                code = cli_verify.main(["gate", "--root", str(self.root), "--mode", "precommit", "--no-rerun"])
        run.assert_not_called()
        self.assertEqual(code, 1, output.getvalue())
        self.assertIn("test-disabling construct", output.getvalue())
