"""AC-145: wildcard imports preserve possible disabling origins."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import gates, selfcheck
from auto_skills_fetcher.verify.config import VerifyConfig


SK = "sk" + "ip"
PATH = "tests/test_sample.py"
BASE = "def test_sample():\n    assert True\n"


def git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, check=True,
                          capture_output=True, text=True).stdout


class WildcardImportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        git(self.root, "init", "-q", "-b", "main")
        (self.root / "tests").mkdir()
        (self.root / PATH).write_text(BASE)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "base")
        self.base = git(self.root, "rev-parse", "HEAD").strip()
        self.cfg = VerifyConfig(test_globs=["tests/**"], impl_globs=["src/**"])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def weakening(self, source: str) -> dict:
        (self.root / PATH).write_text(source)
        return selfcheck._check_weakening(
            self.cfg, selfcheck.diff_files(self.root, self.base), self.root, self.base)

    def reviewer_source(self) -> str:
        return ("from unittest import *\nclass T(TestCase):\n"
                "    @" + SK + "('off')\n    def test_sample(self):\n"
                "        assert True\n")

    def test_ac_verify_engine_145_reviewer_repro(self) -> None:
        result = self.weakening(self.reviewer_source())
        self.assertFalse(result["ok"], result)
        self.assertIn("test-disabling construct", result["detail"])

    def test_ac_verify_engine_145_default_precommit(self) -> None:
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / "config.yaml").write_text(
            "impl_globs: ['src/**']\ntest_globs: ['tests/**']\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "config")
        (self.root / PATH).write_text(self.reviewer_source())
        git(self.root, "add", "-A")
        with mock.patch.dict(os.environ, {"VERIFY_BASE": "", "GITHUB_BASE_REF": "",
                                              "SKILLPACK_HOME": str(self.root / "home")}):
            ok, message = gates.gate(self.root, "precommit")
        self.assertFalse(ok, message)
        self.assertIn("測試被弱化", message)
        self.assertIn("test-disabling construct", message)

    def test_ac_verify_engine_145_wildcard_roots_and_submodules(self) -> None:
        for module in ("pytest", "unittest.case", "_pytest.outcomes", "_pytest.mark"):
            with self.subTest(module=module):
                source = (f"from {module} import *\n@" + SK
                          + "('off')\ndef test_sample():\n    assert True\n")
                self.assertGreater(selfcheck._py_disabling_count(source), 0)

    def test_ac_verify_engine_145_all_possible_names_and_mark(self) -> None:
        names = (SK, SK + "if", SK + "If", SK + "Unless", "xf" + "ail",
                 "importor" + SK, "exit", "expectedFailure", "SkipTest", SK + "Test")
        for name in names:
            with self.subTest(name=name):
                source = f"from pytest import *\n{name}('off')\n"
                self.assertGreater(selfcheck._py_disabling_count(source), 0)
        source = ("from pytest import *\n@mark." + SK
                  + "('off')\ndef test_sample():\n    assert True\n")
        self.assertGreater(selfcheck._py_disabling_count(source), 0)

    def test_ac_verify_engine_145_unrelated_wildcard_is_ignored(self) -> None:
        source = ("from os import *\ndef " + SK + "(reason):\n    return reason\n"
                  "def test_sample():\n    assert True\n    " + SK + "('off')\n")
        self.assertEqual(selfcheck._py_disabling_count(source), 0)
        unittest_source = ("from unittest import *\n@mark." + SK
                           + "('off')\ndef test_sample():\n    assert True\n")
        self.assertEqual(selfcheck._py_disabling_count(unittest_source), 0)
