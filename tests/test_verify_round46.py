"""AC-144: every binding form preserves possible disabling origins."""
from __future__ import annotations

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import gates, selfcheck
from auto_skills_fetcher.verify.config import VerifyConfig


SK = "sk" + "ip"
BASE = "def test_sample():\n    assert True\n"
PATH = "tests/test_sample.py"


def git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, check=True,
                          capture_output=True, text=True).stdout


class EveryBindingTest(unittest.TestCase):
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

    def test_ac_verify_engine_144_all_binding_forms(self) -> None:
        bindings = {
            "plain": "u = unittest",
            "tuple unpack": "u, other = (unittest, 1)",
            "list unpack": "[u, other] = [unittest, 1]",
            "chained": "u = other = unittest",
            "annotated": "u: object = unittest",
            "augmented": "u = os\nu += unittest",
            "walrus": "(u := unittest)",
            "for": "for u in [unittest]:\n    pass",
            "with": "with unittest as u:\n    pass",
            "list comprehension": "[None for u in [unittest]]",
            "dict comprehension": "{u: None for u in [unittest]}",
            "positional default": "def f(u=unittest):\n    pass",
            "keyword default": "def f(*, u=unittest):\n    pass",
            "lambda default": "f = lambda u=unittest: u",
            "tuple index": "u = (unittest, 1)[0]",
            "list index": "u = [unittest][0]",
            "dict index": 'u = dict(a=unittest)["a"]',
        }
        for label, binding in bindings.items():
            with self.subTest(label=label):
                source = (BASE + "import unittest, os\n" + binding + "\n@u." + SK
                          + "('off')\ndef test_other():\n    pass\n")
                self.assertFalse(self.weakening(source)["ok"], label)

    def test_ac_verify_engine_144_reviewer_repro(self) -> None:
        source = (BASE + "import unittest\nu: object = unittest\n@u." + SK
                  + "('off')\ndef test_other():\n    pass\n")
        self.assertFalse(self.weakening(source)["ok"])

    def test_ac_verify_engine_144_default_precommit(self) -> None:
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / "config.yaml").write_text(
            "impl_globs: ['src/**']\ntest_globs: ['tests/**']\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "config")
        source = (BASE + "import unittest\nu: object = unittest\n@u." + SK
                  + "('off')\ndef test_other():\n    pass\n")
        (self.root / PATH).write_text(source)
        git(self.root, "add", "-A")
        with mock.patch.dict(os.environ, {"VERIFY_BASE": "", "GITHUB_BASE_REF": "",
                                              "SKILLPACK_HOME": str(self.root / "home")}):
            ok, message = gates.gate(self.root, "precommit")
        self.assertFalse(ok, message)
        self.assertIn("測試被弱化", message)

    def test_ac_verify_engine_144_unrelated_origins_count_zero(self) -> None:
        source = ("import urllib, os\nu: object = urllib\n"
                  "v = [os][0]\n@u." + SK + "('off')\ndef test_other():\n    pass\n")
        self.assertEqual(selfcheck._py_disabling_count(source), 0)

    def test_ac_verify_engine_144_all_repo_tests_finish_quickly(self) -> None:
        repo_tests = Path(__file__).resolve().parents[1] / "tests"
        synthetic = "\n".join(
            ["import pytest", "u = pytest", "r = object()"]
            + ["x = x.attr", "r = f(r, a, b)"] * 998
            + ["u = u.case"]
        )
        started = time.perf_counter()
        results = [selfcheck._py_disabling_count(path.read_text(encoding="utf-8"))
                   for path in repo_tests.rglob("*.py")]
        results.append(selfcheck._py_disabling_count(synthetic))
        elapsed = time.perf_counter() - started
        self.assertTrue(all(isinstance(result, int) for result in results))
        self.assertLess(elapsed, 5, f"{len(results) - 1} repo test files took {elapsed:.3f}s")
