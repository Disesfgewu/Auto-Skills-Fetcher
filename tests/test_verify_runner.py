from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from auto_skills_fetcher.verify.config import load_config
from auto_skills_fetcher.verify.runner import (
    Case,
    RunResult,
    cases_for_ac,
    parse_junit,
    run_tests,
)
from auto_skills_fetcher.verify.snapshot import clean_worktree, snapshot_commit


def _has_pytest() -> bool:
    try:
        return subprocess.run(
            ["python3", "-m", "pytest", "--version"], capture_output=True
        ).returncode == 0
    except OSError:
        return False


HAS_PYTEST = _has_pytest()

CALC = "def add(a, b):\n    return a + b\n"

TEST_CALC = '''import unittest

from calc import add


class CalcTest(unittest.TestCase):
    def test_ac_calc_1(self):
        self.assertEqual(add(1, 2), 3)

    def test_plain_helper(self):
        self.assertEqual(add(0, 0), 0)
'''

TEST_CALC_FAILING = '''import unittest

from calc import add


class CalcTest(unittest.TestCase):
    def test_ac_calc_1(self):
        self.assertEqual(add(1, 2), 4)
'''


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com",
    )
    return subprocess.run(
        ["git", *args], cwd=root, env=env, capture_output=True, text=True, check=True
    ).stdout


class _RepoCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "proj"
        self.root.mkdir()
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / "pyproject.toml").write_text("[project]\nname = 'calc'\nversion = '0'\n")
        (self.root / "calc.py").write_text(CALC)
        (self.root / ".gitignore").write_text("*.secret\n__pycache__/\n.pytest_cache/\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")
        # The test file is new and untracked: it must still reach the worktree.
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_calc.py").write_text(TEST_CALC)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _worktrees(self) -> list[str]:
        out = _git(self.root, "worktree", "list", "--porcelain")
        return [l.split(" ", 1)[1] for l in out.splitlines() if l.startswith("worktree ")]


class SnapshotTest(_RepoCase):
    def test_snapshot_includes_untracked_and_leaves_index_untouched(self) -> None:
        (self.root / "calc.py").write_text(CALC + "# edited\n")
        (self.root / "staged.py").write_text("X = 1\n")
        _git(self.root, "add", "staged.py")
        (self.root / "key.secret").write_text("nope\n")

        index = self.root / ".git" / "index"
        index_before = index.read_bytes()
        status_before = _git(self.root, "status", "--porcelain")
        head = _git(self.root, "rev-parse", "HEAD").strip()

        sha = snapshot_commit(self.root)

        self.assertEqual(index.read_bytes(), index_before)
        self.assertEqual(_git(self.root, "status", "--porcelain"), status_before)
        self.assertEqual(_git(self.root, "rev-parse", "HEAD").strip(), head)
        self.assertEqual(_git(self.root, "rev-parse", f"{sha}^").strip(), head)

        files = set(_git(self.root, "ls-tree", "-r", "--name-only", sha).split())
        self.assertIn("tests/test_calc.py", files)
        self.assertIn("staged.py", files)
        self.assertNotIn("key.secret", files)
        self.assertEqual(_git(self.root, "show", f"{sha}:calc.py"), CALC + "# edited\n")

    def test_snapshot_excludes_verify_runtime_dirs(self) -> None:
        (self.root / ".verify" / "logs").mkdir(parents=True)
        (self.root / ".verify" / "logs" / "x.log").write_text("log\n")
        (self.root / ".verify" / "junit.xml").write_text("<testsuite/>\n")
        sha = snapshot_commit(self.root)
        files = _git(self.root, "ls-tree", "-r", "--name-only", sha).split()
        self.assertFalse([f for f in files if f.startswith(".verify/logs/")])
        self.assertNotIn(".verify/junit.xml", files)

    def test_snapshot_works_when_verify_runtime_dirs_are_gitignored(self) -> None:
        (self.root / ".verify" / "logs").mkdir(parents=True)
        (self.root / ".verify" / "logs" / "x.log").write_text("log\n")
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\njunit.xml\n")
        (self.root / ".verify" / "receipts").mkdir()
        (self.root / ".verify" / "receipts" / "f.jsonl").write_text("{}\n")
        sha = snapshot_commit(self.root)
        files = _git(self.root, "ls-tree", "-r", "--name-only", sha).split()
        self.assertFalse([f for f in files if f.startswith(".verify/logs/")])
        self.assertIn(".verify/receipts/f.jsonl", files)

    def test_clean_worktree_removed_even_on_exception(self) -> None:
        sha = snapshot_commit(self.root)
        seen: list[Path] = []
        with self.assertRaises(RuntimeError):
            with clean_worktree(self.root, sha) as wt:
                seen.append(wt)
                self.assertTrue((wt / "tests" / "test_calc.py").is_file())
                self.assertEqual(wt.parent, self.root / ".verify" / "worktrees")
                raise RuntimeError("boom")
        self.assertFalse(seen[0].exists())
        self.assertEqual(self._worktrees(), [str(self.root)])


class RunnerTest(_RepoCase):
    def setUp(self) -> None:
        super().setUp()
        if not HAS_PYTEST:
            self.skipTest("pytest is not installed")
        self.cfg = load_config(self.root)

    def test_run_tests_in_clean_worktree_reports_cases_and_ac_ids(self) -> None:
        result = run_tests(self.root, self.cfg)
        self.assertIsInstance(result, RunResult)
        self.assertIsNone(result.error, result.error)
        self.assertEqual(result.exit_code, 0)
        by_name = {c.name: c for c in result.cases}
        self.assertEqual(by_name["test_ac_calc_1"].status, "passed")
        self.assertEqual(by_name["test_ac_calc_1"].ac_ids, ["AC-calc-1"])
        self.assertEqual(by_name["test_plain_helper"].ac_ids, [])
        self.assertEqual([c.name for c in cases_for_ac(result, "AC-calc-1")], ["test_ac_calc_1"])
        self.assertEqual(cases_for_ac(result, "AC-calc-2"), [])

        self.assertEqual(result.log_path.parent, self.root / ".verify" / "logs")
        self.assertTrue(result.log_path.is_file())
        self.assertEqual(
            result.log_sha256, hashlib.sha256(result.log_path.read_bytes()).hexdigest()
        )
        self.assertEqual(result.snapshot, _git(self.root, "rev-parse", result.snapshot).strip())
        # JUnit was produced inside the worktree, not in the user's tree.
        self.assertFalse((self.root / ".verify" / "junit.xml").exists())
        self.assertGreaterEqual(result.duration_s, 0.0)

    def test_failing_test_is_failure_not_error(self) -> None:
        (self.root / "tests" / "test_calc.py").write_text(TEST_CALC_FAILING)
        result = run_tests(self.root, self.cfg)
        self.assertIsNone(result.error, result.error)
        self.assertEqual(result.exit_code, 1)
        self.assertEqual([c.status for c in cases_for_ac(result, "AC-calc-1")], ["failed"])

    def test_select_by_ac_id(self) -> None:
        result = run_tests(self.root, self.cfg, select=["AC-calc-1"])
        self.assertIsNone(result.error, result.error)
        self.assertEqual([c.name for c in result.cases], ["test_ac_calc_1"])

    def test_ac_verify_engine_92_unselected_prefix_collision_does_not_fail_run(self) -> None:
        # `-k ac_calc_1` also collects test_ac_calc_10; its failure must not
        # leak into a run whose selected cases all passed.
        (self.root / "tests" / "test_calc.py").write_text(
            TEST_CALC + "\n    def test_ac_calc_10(self):\n        self.assertEqual(add(1, 1), 3)\n")
        result = run_tests(self.root, self.cfg, select=["AC-calc-1"])
        self.assertIsNone(result.error, result.error)
        self.assertEqual([c.name for c in result.cases], ["test_ac_calc_1"])
        self.assertEqual(result.exit_code, 0)
        failing = run_tests(self.root, self.cfg, select=["AC-calc-10"])
        self.assertEqual([(c.name, c.status) for c in failing.cases], [("test_ac_calc_10", "failed")])
        self.assertEqual(failing.exit_code, 1)

    def test_run_without_clean_uses_working_tree(self) -> None:
        result = run_tests(self.root, self.cfg, clean=False)
        self.assertIsNone(result.error, result.error)
        self.assertEqual(len(cases_for_ac(result, "AC-calc-1")), 1)

    def test_broken_test_command_sets_error(self) -> None:
        result = run_tests(self.root, replace(self.cfg, test_command=["false"]))
        self.assertIsNotNone(result.error)
        self.assertEqual(result.cases, [])

        missing = run_tests(
            self.root, replace(self.cfg, test_command=["definitely-not-a-command-xyz"])
        )
        self.assertIsNotNone(missing.error)

        # A syntax error in the test file is a broken suite, not a red test.
        (self.root / "tests" / "test_calc.py").write_text("def broken(:\n")
        syntax = run_tests(self.root, self.cfg)
        self.assertIsNotNone(syntax.error)

    def test_failing_install_command_sets_error(self) -> None:
        result = run_tests(self.root, replace(self.cfg, install_command=["false"]))
        self.assertIsNotNone(result.error)

    def test_worktree_removed_after_run(self) -> None:
        run_tests(self.root, self.cfg)
        run_tests(self.root, replace(self.cfg, test_command=["false"]))
        wt_dir = self.root / ".verify" / "worktrees"
        self.assertEqual(list(wt_dir.iterdir()) if wt_dir.exists() else [], [])
        self.assertEqual(self._worktrees(), [str(self.root)])


class ParseJunitTest(unittest.TestCase):
    def test_parse_statuses(self) -> None:
        xml = """<?xml version="1.0"?>
<testsuites><testsuite name="s">
  <testcase classname="tests.test_x.LoginTest" name="test_ac_login_1"/>
  <testcase classname="tests.test_x" name="test_b"><failure message="x"/></testcase>
  <testcase classname="AC-user-auth-12 suite" name="c"><error message="x"/></testcase>
  <testcase classname="tests.test_x" name="d"><skipped/></testcase>
</testsuite></testsuites>"""
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "j.xml"
            p.write_text(xml)
            cases = parse_junit(p)
        self.assertEqual(
            [(c.name, c.status, c.ac_ids) for c in cases],
            [
                ("test_ac_login_1", "passed", ["AC-login-1"]),
                ("test_b", "failed", []),
                ("c", "error", ["AC-user-auth-12"]),
                ("d", "skipped", []),
            ],
        )
        self.assertIsInstance(cases[0], Case)


if __name__ == "__main__":
    unittest.main()
