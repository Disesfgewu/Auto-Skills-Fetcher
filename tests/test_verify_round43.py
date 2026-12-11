"""AC-141: disabling constructs increase the whole-file count."""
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
XF = "xf" + "ail"
PATH = "tests/test_sample.py"
BASE = "def test_sample():\n    assert True\n"


def git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, check=True,
                          capture_output=True, text=True).stdout


class WeakeningAstTest(unittest.TestCase):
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

    def check_source(self, source: str, *, staged: bool = False) -> dict:
        (self.root / PATH).write_text(source)
        if staged:
            git(self.root, "add", "-A")
        diff = selfcheck.diff_files(self.root, "--cached", self.base) if staged else selfcheck.diff_files(self.root, self.base)
        return selfcheck._check_weakening(self.cfg, diff, self.root, self.base, "" if staged else None)

    def test_ac_verify_engine_141_constructs_and_aliases(self) -> None:
        cases = [
            "import pytest\n" + "pytest." + SK + " ('off')",
            "import pytest as p\n" + "p." + SK + "('off')",
            "from pytest import " + SK + " as s\ns('off')",
            "import pytest\npytest." + XF + "('off')",
            "from pytest import " + XF + " as x\nx('off')",
            "import pytest\npytest.importor" + SK + "('module')",
            "import pytest\npytest.exit('off')",
            "self." + SK + "Test('off')",
            "import unittest as u\n@u." + SK + "\ndef test_other():\n    pass",
            "from unittest import " + SK + " as s\n@s\ndef test_other():\n    pass",
            "import unittest\n@unittest." + SK + "If(True, 'off')\ndef test_other():\n    pass",
            "import unittest\n@unittest." + SK + "Unless(False, 'off')\ndef test_other():\n    pass",
            "import unittest\n@unittest.expectedFailure\ndef test_other():\n    pass",
            "import pytest\n@pytest.mark." + SK + "\ndef test_other():\n    pass",
            "from pytest import mark\n@mark." + SK + "if(True)\ndef test_other():\n    pass",
            "import pytest as p\npytestmark = p.mark." + XF,
            "from pytest import mark as m\npytestmark = m." + SK,
            "import unittest\nraise unittest.SkipTest('off')",
            "from unittest import SkipTest as S\nraise S",
            "import pytest\nraise pytest." + SK + ".Exception",
            "import pytest\ngetattr(pytest, '" + SK + "')('off')",
            "import pytest as p\ngetattr(p.mark, '" + XF + "')",
            "import unittest as u\ngetattr(u, '" + SK + "If')(True, 'off')",
        ]
        for snippet in cases:
            self.assertFalse(self.check_source(BASE + "\n" + snippet + "\n")["ok"], snippet)

    def test_ac_verify_engine_141_token_spacing_and_negative_cases(self) -> None:
        for snippet in (
            "import pytest\npytest . " + SK + " ('off')",
            "import pytest\npytest." + SK + "\n('off')",
            "import pytest\npytest. # comment\n" + SK + "('off')",
            "import pytest\npytest.mark . " + SK + "if (True)",
            "import unittest\n@unittest . " + SK + "\ndef test_other():\n    pass",
        ):
            self.assertFalse(self.check_source(BASE + "\n" + snippet + "\n")["ok"], snippet)
        for snippet in (
            "from other import " + SK + "\n" + SK + "('fine')",
            "def " + SK + "():\n    return 1\n" + SK + "()",
            "'''pytest." + SK + "('text')'''",
        ):
            self.assertTrue(self.check_source(BASE + "\n" + snippet + "\n")["ok"], snippet)

    def test_ac_verify_engine_141_worktree_index_new_file_and_fallback(self) -> None:
        source = BASE + "\nimport pytest as p\np." + SK + " ('off')\n"
        self.assertFalse(self.check_source(source)["ok"])
        self.assertFalse(self.check_source(source, staged=True)["ok"])
        other = self.root / "tests" / "test_added.py"
        other.write_text("import pytest\npytest . " + SK + "('off')\n")
        diff = selfcheck.diff_files(self.root, self.base)
        self.assertFalse(selfcheck._check_weakening(self.cfg, diff, self.root, self.base)["ok"])
        other.unlink()
        self.assertFalse(self.check_source(BASE + "\npytest . " + SK + " ('off'\n")["ok"])

    def test_ac_verify_engine_141_javascript_spacing(self) -> None:
        for line in ("it . only ('x', fn)", "xit ( 'x', fn )", "t . SkipNow ( )"):
            diff = {"tests/sample.js": {"status": "modified", "added": [(1, line)], "removed": []}}
            self.assertFalse(selfcheck._check_weakening(self.cfg, diff)["ok"], line)

    def test_ac_verify_engine_141_precommit_and_ci(self) -> None:
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / "config.yaml").write_text("impl_globs: ['src/**']\ntest_globs: ['tests/**']\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "config")
        base = git(self.root, "rev-parse", "HEAD").strip()
        (self.root / PATH).write_text(BASE + "\nimport pytest\npytest." + SK + " ('off')\n")
        git(self.root, "add", "-A")
        with mock.patch.dict(os.environ, {"VERIFY_BASE": "", "GITHUB_BASE_REF": "", "SKILLPACK_HOME": str(self.root / "home") }):
            ok, message = gates.gate(self.root, "precommit", rerun_suite=False)
        self.assertFalse(ok, message)
        self.assertIn("測試被弱化", message)
        git(self.root, "commit", "-qm", "changed", "--no-verify")
        with mock.patch.dict(os.environ, {"VERIFY_BASE": base, "GITHUB_BASE_REF": "", "SKILLPACK_HOME": str(self.root / "home") }):
            ok, message = gates.gate(self.root, "ci", rerun_suite=False)
        self.assertFalse(ok, message)
        self.assertIn("測試被弱化", message)
