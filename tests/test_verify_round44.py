"""AC-142: imported origins and clean-suite outcomes expose disabled cases."""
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
BASE = "def test_sample():\n    assert True\n"
PATH = "tests/test_sample.py"


def git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, check=True,
                          capture_output=True, text=True).stdout


class OriginAndOutcomeTest(unittest.TestCase):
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

    def test_ac_verify_engine_142_reviewer_repro_and_origins(self) -> None:
        snippets = [
            "from unittest.case import SkipTest as S\nraise S('off')",
            "import unittest.case\nraise unittest.case.SkipTest('off')",
            "import unittest.case as u\nu." + SK + "('off')",
            "from _pytest.outcomes import " + SK + " as s\ns('off')",
            "from _pytest.mark import MARK_GEN as m\ngetattr(m, '" + SK + "')",
            "import _pytest.mark as m\nm." + SK + "if(True, 'off')",
            "from pytest import mark as m\n@m." + SK + "\ndef test_other():\n    pass",
            "from unittest.case import SkipTest as S\nraise S",
        ]
        for snippet in snippets:
            with self.subTest(snippet=snippet):
                self.assertFalse(self.weakening(BASE + "\n" + snippet + "\n")["ok"])

    def test_ac_verify_engine_142_unrelated_names_are_allowed(self) -> None:
        for snippet in ("from mylib import " + SK + "\n" + SK + "()",
                        "def " + SK + "():\n    return 1\n" + SK + "()"):
            with self.subTest(snippet=snippet):
                self.assertTrue(self.weakening(BASE + "\n" + snippet + "\n")["ok"])

    def test_ac_verify_engine_142_precommit_and_ci_without_rerun(self) -> None:
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / "config.yaml").write_text("impl_globs: ['src/**']\ntest_globs: ['tests/**']\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "config")
        base = git(self.root, "rev-parse", "HEAD").strip()
        (self.root / PATH).write_text(BASE + "\nfrom unittest.case import SkipTest as S\nraise S('off')\n")
        git(self.root, "add", "-A")
        with mock.patch.dict(os.environ, {"VERIFY_BASE": "", "GITHUB_BASE_REF": "", "SKILLPACK_HOME": str(self.root / "home")}):
            ok, message = gates.gate(self.root, "precommit", rerun_suite=False)
        self.assertFalse(ok, message)
        self.assertIn("測試被弱化", message)
        git(self.root, "commit", "-qm", "changed", "--no-verify")
        with mock.patch.dict(os.environ, {"VERIFY_BASE": base, "GITHUB_BASE_REF": "", "SKILLPACK_HOME": str(self.root / "home")}):
            ok, message = gates.gate(self.root, "ci", rerun_suite=False)
        self.assertFalse(ok, message)
        self.assertIn("測試被弱化", message)

    def test_ac_verify_engine_142_indirect_case_in_changed_file(self) -> None:
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "tests" / "helper.py").write_text(
            "import importlib\n\ndef turn_off():\n    raise getattr(importlib.import_module('unittest'), 'SkipTest')('off')\n")
        (self.root / "tests" / "test_existing.py").write_text(
            "import unittest\n\n@unittest." + SK + "('old')\ndef test_old():\n    assert True\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "fixtures")
        self.base = git(self.root, "rev-parse", "HEAD").strip()
        self.cfg.test_command = ["python3", "-m", "pytest", "-q", "--junitxml=.verify/junit.xml"]
        self.cfg.junit_path = ".verify/junit.xml"
        (self.root / PATH).write_text("from tests.helper import turn_off\n\ndef test_sample():\n    turn_off()\n    assert True\n")
        diff = selfcheck.changed_files(self.root, self.base)
        self.assertTrue(selfcheck._check_weakening(self.cfg, diff, self.root, self.base)["ok"])
        report = selfcheck.selfcheck(self.root, self.cfg, [], self.base)
        weak = next(item for item in report["items"] if item["id"] == "weakening")
        self.assertFalse(weak["ok"], report)
        self.assertIn("test_sample", weak["detail"])
        self.assertNotIn("test_old", weak["detail"])

    def test_ac_verify_engine_142_untouched_prior_case_is_allowed(self) -> None:
        (self.root / "tests" / "test_existing.py").write_text(
            "import unittest\n\n@unittest." + SK + "('old')\ndef test_old():\n    assert True\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "prior")
        self.base = git(self.root, "rev-parse", "HEAD").strip()
        self.cfg.test_command = ["python3", "-m", "pytest", "-q", "--junitxml=.verify/junit.xml"]
        self.cfg.junit_path = ".verify/junit.xml"
        (self.root / PATH).write_text("def test_sample():\n    assert 1 == 1\n")
        report = selfcheck.selfcheck(self.root, self.cfg, [], self.base)
        weak = next(item for item in report["items"] if item["id"] == "weakening")
        self.assertTrue(weak["ok"], report)

    def test_ac_verify_engine_142_config_change_exposes_prior_case(self) -> None:
        (self.root / "tests" / "test_existing.py").write_text(
            "import unittest\n\n@unittest." + SK + "('old')\ndef test_old():\n    assert True\n")
        (self.root / "pytest.ini").write_text("[pytest]\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "prior")
        self.base = git(self.root, "rev-parse", "HEAD").strip()
        self.cfg.test_command = ["python3", "-m", "pytest", "-q", "--junitxml=.verify/junit.xml"]
        self.cfg.junit_path = ".verify/junit.xml"
        (self.root / "pytest.ini").write_text("[pytest]\naddopts = -q\n")
        report = selfcheck.selfcheck(self.root, self.cfg, [], self.base)
        weak = next(item for item in report["items"] if item["id"] == "weakening")
        self.assertFalse(weak["ok"], report)
        self.assertIn("test_old", weak["detail"])

    def test_ac_verify_engine_142_gate_reruns_indirect_case(self) -> None:
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / "config.yaml").write_text(
            "impl_globs: ['src/**']\ntest_globs: ['tests/**']\n"
            "test_command: ['python3', '-m', 'pytest', '-q', '--junitxml=.verify/junit.xml']\n"
            "junit_path: .verify/junit.xml\n")
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "tests" / "helper.py").write_text(
            "import importlib\n\ndef turn_off():\n    raise getattr(importlib.import_module('unittest'), 'SkipTest')('off')\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "prior")
        base = git(self.root, "rev-parse", "HEAD").strip()
        (self.root / PATH).write_text("from tests.helper import turn_off\n\ndef test_sample():\n    turn_off()\n    assert True\n")
        git(self.root, "add", "-A")
        with mock.patch.dict(os.environ, {"VERIFY_BASE": "", "GITHUB_BASE_REF": "", "SKILLPACK_HOME": str(self.root / "home")}):
            ok, message = gates.gate(self.root, "precommit", rerun_suite=True)
        self.assertFalse(ok, message)
        self.assertIn("測試被弱化", message)
        self.assertIn("test_sample", message)
        git(self.root, "commit", "-qm", "changed", "--no-verify")
        with mock.patch.dict(os.environ, {"VERIFY_BASE": base, "GITHUB_BASE_REF": "", "SKILLPACK_HOME": str(self.root / "home")}):
            ok, message = gates.gate(self.root, "ci", rerun_suite=True)
        self.assertFalse(ok, message)
        self.assertIn("測試被弱化", message)
        self.assertIn("test_sample", message)
