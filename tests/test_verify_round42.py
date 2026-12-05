"""AC-140: changed lines come from raw versions, independent of git diff policy."""
from __future__ import annotations

import difflib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import gates, mutation, selfcheck
from auto_skills_fetcher.verify.config import VerifyConfig


def git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, check=True,
                          capture_output=True, text=True).stdout


OLD = "import pytest\n\ndef test_a():\n    assert True\n"
ADDED = "    pytest." + "sk" + "ip('off')"
NEW = "import pytest\n\ndef test_a():\n" + ADDED + "\n    assert True\n"
PATH = "tests/test_x.py"


class RawDiffTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "repo"
        self.root.mkdir()
        self.env = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(Path(self.tmp.name) / "home"),
                                                "VERIFY_BASE": "", "GITHUB_BASE_REF": ""})
        self.env.start()
        git(self.root, "init", "-q", "-b", "main")
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\n")
        (self.root / ".verify" / "config.yaml").write_text("impl_globs: ['src/**']\ntest_globs: ['tests/**']\n")
        (self.root / "tests").mkdir()
        (self.root / PATH).write_text(OLD)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "base")
        self.base = git(self.root, "rev-parse", "HEAD").strip()
        self.cfg = VerifyConfig(test_globs=["tests/**"], impl_globs=["src/**"])

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def configure(self, setting: str) -> None:
        if setting == "threshold":
            git(self.root, "config", "core.bigFileThreshold", "1")
        elif setting in ("-diff", "binary", "driver", "filter"):
            rule = {"-diff": "*.py -diff\n", "binary": "*.py binary\n",
                    "driver": "*.py diff=foo\n", "filter": "*.py filter=cleaner\n"}[setting]
            (self.root / ".gitattributes").write_text(rule)
            if setting == "driver":
                git(self.root, "config", "diff.foo.textconv", "cat")
            if setting == "filter":
                git(self.root, "config", "filter.cleaner.clean", "cat")
                git(self.root, "config", "filter.cleaner.smudge", "cat")
        elif setting == "blank":
            git(self.root, "config", "diff.suppressBlankEmpty", "true")
        elif setting == "context":
            git(self.root, "config", "diff.interHunkContext", "10")

    def truth(self) -> dict:
        old = OLD.splitlines()
        new = NEW.splitlines()
        added, removed, removed_lines = [], [], []
        for tag, i, j, k, m in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
            if tag in ("insert", "replace"):
                added.extend((n + 1, new[n]) for n in range(k, m))
            if tag in ("delete", "replace"):
                removed.extend(old[n] for n in range(i, j))
                removed_lines.extend((n + 1, old[n]) for n in range(i, j))
        return {"status": "modified", "added": added, "removed": removed, "removed_lines": removed_lines}

    def exercise(self, settings: tuple[str, ...]) -> None:
        for setting in ("threshold", *settings):
            self.configure(setting)
        (self.root / PATH).write_text(NEW)
        expected = self.truth()
        self.assertEqual(selfcheck.diff_files(self.root, self.base)[PATH], expected)
        self.assertEqual(mutation.changed_lines(self.root)[PATH], {n for n, _ in expected["added"]})
        git(self.root, "add", "-A")
        staged = selfcheck.diff_files(self.root, "--cached", self.base)
        self.assertEqual(staged[PATH], expected)
        self.assertFalse(selfcheck._check_weakening(self.cfg, staged, self.root, self.base, "")["ok"])
        ok, message = gates.gate(self.root, "precommit", rerun_suite=False)
        self.assertFalse(ok, message)
        self.assertIn("測試被弱化", message)
        git(self.root, "commit", "-qm", "changed", "--no-verify")
        self.assertEqual(selfcheck.diff_files(self.root, self.base, "HEAD")[PATH], expected)
        with mock.patch.dict(os.environ, {"VERIFY_BASE": self.base}):
            ok, message = gates.gate(self.root, "ci", rerun_suite=False)
        self.assertFalse(ok, message)
        self.assertIn("測試被弱化", message)

    def test_ac_verify_engine_140_threshold(self) -> None:
        self.exercise(("threshold",))

    def test_ac_verify_engine_140_attributes_no_diff(self) -> None:
        self.exercise(("-diff",))

    def test_ac_verify_engine_140_attributes_binary(self) -> None:
        self.exercise(("binary",))

    def test_ac_verify_engine_140_textconv_driver(self) -> None:
        self.exercise(("driver",))

    def test_ac_verify_engine_140_clean_smudge_filter(self) -> None:
        self.exercise(("filter",))

    def test_ac_verify_engine_140_blank_setting(self) -> None:
        self.exercise(("blank",))

    def test_ac_verify_engine_140_context_setting(self) -> None:
        self.exercise(("context",))

    def test_ac_verify_engine_140_all_settings(self) -> None:
        self.exercise(("threshold", "-diff", "binary", "driver", "filter", "blank", "context"))

    def test_ac_verify_engine_140_undecodable_test_fails_closed(self) -> None:
        (self.root / PATH).write_bytes(OLD.encode() + b"\xff\n")
        diff = selfcheck.diff_files(self.root, self.base)
        self.assertTrue(diff[PATH]["undecodable"])
        self.assertFalse(selfcheck._check_weakening(self.cfg, diff, self.root)["ok"])
        self.assertFalse(selfcheck._check_todo(self.root, self.cfg, diff)["ok"])
        git(self.root, "add", "-A")
        self.assertFalse(gates.gate(self.root, "precommit", rerun_suite=False)[0])
        git(self.root, "commit", "-qm", "binary", "--no-verify")
        with mock.patch.dict(os.environ, {"VERIFY_BASE": self.base}):
            self.assertFalse(gates.gate(self.root, "ci", rerun_suite=False)[0])

    def test_ac_verify_engine_140_undecodable_impl_fails_closed(self) -> None:
        (self.root / "src").mkdir()
        impl = self.root / "src" / "app.py"
        impl.write_text("value = 1\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "impl")
        baseline = git(self.root, "rev-parse", "HEAD").strip()
        impl.write_bytes(b"value = 2\n\xff")
        diff = selfcheck.diff_files(self.root, baseline)
        self.assertTrue(diff["src/app.py"]["undecodable"])
        self.assertFalse(selfcheck._check_todo(self.root, self.cfg, diff)["ok"])
        git(self.root, "add", "-A")
        ok, message = gates.gate(self.root, "precommit", rerun_suite=False)
        self.assertFalse(ok, message)
        self.assertIn("UTF-8", message)
        git(self.root, "commit", "-qm", "binary", "--no-verify")
        with mock.patch.dict(os.environ, {"VERIFY_BASE": baseline}):
            ok, message = gates.gate(self.root, "ci", rerun_suite=False)
        self.assertFalse(ok, message)
        self.assertIn("UTF-8", message)

    def test_ac_verify_engine_140_crlf_only_has_no_added_lines(self) -> None:
        (self.root / PATH).write_bytes(OLD.replace("\n", "\r\n").encode())
        info = selfcheck.diff_files(self.root, self.base)[PATH]
        self.assertEqual(info["added"], [])
        self.assertEqual(info["removed"], [])
