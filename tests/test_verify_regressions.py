"""Regression tests for verify-engine helpers found by mutation testing.

These cover existing behaviour (CLI exit codes, receipt case collection,
assertion counting) and are deliberately not tied to a spec AC."""
from __future__ import annotations

import io
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import cli_verify, engine, gates
from auto_skills_fetcher.verify.config import load_config
from auto_skills_fetcher.verify.hashing import receipt_cases
from auto_skills_fetcher.verify.receipts import append_entry
from auto_skills_fetcher.verify.selfcheck import _check_weakening, _py_assertions, changed_files


def _git(root: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, check=True)


class _Repo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "proj"
        self.root.mkdir()
        _git(self.root, "init", "-q", "-b", "main")

    def tearDown(self) -> None:
        self._tmp.cleanup()


class CliExitCodeTest(_Repo):
    def test_selfcheck_and_check_exit_codes_follow_engine_result(self) -> None:
        for name in ("selfcheck", "check", "review"):
            with self.subTest(command=name), redirect_stdout(io.StringIO()), \
                    mock.patch("sys.stderr", io.StringIO()):
                with mock.patch.object(engine, name, return_value={"ok": True}):
                    self.assertEqual(cli_verify.main([name, "--root", str(self.root), "calc"]), 0)
                with mock.patch.object(engine, name, return_value={"ok": False, "error": "x"}):
                    self.assertEqual(cli_verify.main([name, "--root", str(self.root), "calc"]), 1)

    def test_status_without_specs_is_ok(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli_verify.main(["status", "--root", str(self.root)]), 0)
        self.assertIn("沒有任何 spec", out.getvalue())


class ReceiptCasesTest(_Repo):
    def test_red_cases_are_included_without_a_green(self) -> None:
        case = {"name": "test_x", "classname": "tests.test_x", "status": "failed", "ac_ids": ["AC-f-1"]}
        append_entry(self.root, "f", "red", {"ac_ids": ["AC-f-1"], "test_files_hash": "t", "impl_hash": "i",
                                             "snapshot": "0" * 40, "log_sha256": "0" * 64, "cases": [case]})
        self.assertEqual(receipt_cases(self.root, "f"), [case])
        extra = {"name": "test_y", "classname": "tests.test_y", "status": "passed", "ac_ids": []}
        self.assertEqual(receipt_cases(self.root, "f", [extra]), [case, extra])


class PyAssertionsTest(unittest.TestCase):
    def test_counts_assert_statements_and_assert_or_expect_calls_only(self) -> None:
        src = ("def test():\n"
               "    assert f(1)\n"
               "    self.assertEqual(g(), 2)\n"
               "    expect(h()).toBe(3)\n"
               "    helper(4)\n"
               "    doc = 'assert nothing'\n")
        self.assertEqual(_py_assertions(src), 3)
        self.assertIsNone(_py_assertions("def broken(:\n"))


class CodeownerNoUserNameTest(_Repo):
    def test_missing_user_name_falls_back_to_owner_placeholder(self) -> None:
        home = self.root.parent / "home"
        home.mkdir()
        env = {"HOME": str(home), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
               "XDG_CONFIG_HOME": str(home)}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(gates._fallback_codeowner(self.root), "@OWNER")


class NonPythonWeakeningTest(_Repo):
    def test_non_python_test_file_is_compared_by_diff_lines_not_ast(self) -> None:
        # Valid Python by accident, but a .js test: only the diff lines count.
        t = self.root / "tests"
        t.mkdir()
        (t / "calc.test.js").write_text("expect(a)\nexpect(b)\n")
        (self.root / "pyproject.toml").write_text("[project]\nname='c'\nversion='0'\n")
        _git(self.root, "add", "-A")
        _git(self.root, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "init")
        (t / "calc.test.js").write_text("expect(a)\nn = \"\"\"\nexpect(b)\n\"\"\"\n")
        cfg = load_config(self.root)
        item = _check_weakening(cfg, changed_files(self.root), self.root, "HEAD")
        self.assertTrue(item["ok"], item["detail"])

