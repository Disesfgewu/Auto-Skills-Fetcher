from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from auto_skills_fetcher.verify.claims import Claim, execute_claim, run_claims
from auto_skills_fetcher.verify.config import VerifyConfig
from auto_skills_fetcher.verify.selfcheck import changed_files, selfcheck
from auto_skills_fetcher.verify.snapshot import clean_worktree, snapshot_commit
from auto_skills_fetcher.verify.spec import load_specs

CALC = "def add(a, b):\n    return a + b\n\n\n# TODO: pre-existing note, not part of this diff\n"

TEST_CALC = '''import unittest

from calc import add


class CalcTest(unittest.TestCase):
    def test_ac_calc_1(self):
        self.assertEqual(add(1, 2), 3)
        assert add(0, 0) == 0
'''

# A tiny "test runner" that always writes a passing JUnit report; keeps the
# suite independent of pytest being installed.
WRITE_JUNIT = '''import pathlib
out = pathlib.Path(".verify/junit.xml")
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(
    '<testsuite name="s" tests="2">'
    '<testcase classname="tests.test_calc.CalcTest" name="test_ac_calc_1"/>'
    '<testcase classname="tests.test_calc.CalcTest" name="test_plain"/>'
    '</testsuite>'
)
'''

SPEC = """---
feature: calc
paths: [calc.py]
---
# calc
- [AC-calc-1] add adds
"""


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com",
    )
    return subprocess.run(
        ["git", *args], cwd=root, env=env, capture_output=True, text=True, check=True
    ).stdout


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _RepoCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "proj"
        self.root.mkdir()
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / "calc.py").write_text(CALC)
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_calc.py").write_text(TEST_CALC)
        (self.root / "write_junit.py").write_text(WRITE_JUNIT)
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(SPEC)
        (self.root / "data.json").write_text('{"name": "calc", "n": 3}\n')
        (self.root / ".gitignore").write_text("*.secret\n__pycache__/\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")
        self.cfg = VerifyConfig(
            test_command=[sys.executable, "write_junit.py"],
            test_globs=["tests/**"],
            impl_globs=["**/*.py"],
            ignore=["docs/**", "*.md", ".verify/**", "specs/**", "write_junit.py"],
        )
        self.specs = load_specs(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _check(self, **kw) -> dict:
        return selfcheck(self.root, kw.pop("cfg", self.cfg), self.specs, **kw)

    @staticmethod
    def _item(result: dict, item_id: str) -> dict:
        return next(i for i in result["items"] if i["id"] == item_id)


class SelfcheckTest(_RepoCase):
    def test_clean_tree_passes_all_items(self) -> None:
        result = self._check()
        ids = [i["id"] for i in result["items"]]
        self.assertEqual(
            ids, ["full_suite", "weakening", "untested_changes", "todo", "lint", "claims"]
        )
        self.assertTrue(result["ok"], result)

    def test_weakening_detected_on_added_skip(self) -> None:
        text = TEST_CALC.replace(
            "    def test_ac_calc_1", '    @unittest.skip("later")\n    def test_ac_calc_1'
        )
        (self.root / "tests" / "test_calc.py").write_text(text)
        result = self._check()
        item = self._item(result, "weakening")
        self.assertFalse(item["ok"])
        self.assertIn("tests/test_calc.py", item["detail"])
        self.assertFalse(result["ok"])

    def test_weakening_detected_on_deleted_assert(self) -> None:
        text = TEST_CALC.replace("        assert add(0, 0) == 0\n", "")
        (self.root / "tests" / "test_calc.py").write_text(text)
        item = self._item(self._check(), "weakening")
        self.assertFalse(item["ok"])
        self.assertIn("assert", item["detail"])

    def test_ac_verify_engine_84_deleted_assert_on_shared_line_detected(self) -> None:
        text = TEST_CALC.replace("        assert add(0, 0) == 0\n",
                                 "        assert add(0, 0) == 0; assert add(2, 2) == 4\n")
        (self.root / "tests" / "test_calc.py").write_text(text)
        _git(self.root, "commit", "-qam", "two asserts on one line")
        (self.root / "tests" / "test_calc.py").write_text(
            text.replace("; assert add(2, 2) == 4", ""))
        item = self._item(self._check(), "weakening")
        self.assertFalse(item["ok"])
        self.assertIn("assert", item["detail"])

    def test_ac_verify_engine_90_commented_or_quoted_assert_does_not_count(self) -> None:
        text = TEST_CALC.replace("        assert add(0, 0) == 0\n",
                                 "        assert add(0, 0) == 0; assert add(2, 2) == 4\n")
        (self.root / "tests" / "test_calc.py").write_text(text)
        _git(self.root, "commit", "-qam", "two asserts")
        for weaker in ("        assert add(0, 0) == 0  # assert add(2, 2) == 4\n",
                       "        assert add(0, 0) == 0; note = 'assert add(2, 2) == 4'\n"):
            with self.subTest(weaker=weaker):
                (self.root / "tests" / "test_calc.py").write_text(
                    text.replace("        assert add(0, 0) == 0; assert add(2, 2) == 4\n", weaker))
                item = self._item(self._check(), "weakening")
                self.assertFalse(item["ok"], item["detail"])

    def test_ac_verify_engine_91_assert_inside_multiline_string_does_not_count(self) -> None:
        text = TEST_CALC.replace("        assert add(0, 0) == 0\n",
                                 "        assert add(0, 0) == 0\n        assert add(2, 2) == 4\n")
        (self.root / "tests" / "test_calc.py").write_text(text)
        _git(self.root, "commit", "-qam", "two asserts")
        weaker = text.replace("        assert add(2, 2) == 4\n",
                              '        note = """\n        assert add(2, 2) == 4\n        """\n')
        (self.root / "tests" / "test_calc.py").write_text(weaker)
        item = self._item(self._check(), "weakening")
        self.assertFalse(item["ok"], item["detail"])
        # A real assertion moved into a helper call keeps the count: not weakening.
        (self.root / "tests" / "test_calc.py").write_text(
            text.replace("        assert add(2, 2) == 4\n", "        self.assertEqual(add(2, 2), 4)\n"))
        self.assertTrue(self._item(self._check(), "weakening")["ok"])

    def test_weakening_detected_in_new_untracked_test_file(self) -> None:
        (self.root / "tests" / "test_new.py").write_text(
            "import pytest\n\n@pytest.mark.xfail\ndef test_x():\n    assert 1 == 2\n"
        )
        item = self._item(self._check(), "weakening")
        self.assertFalse(item["ok"])
        self.assertIn("tests/test_new.py", item["detail"])

    def test_untested_change_flagged(self) -> None:
        (self.root / "lib").mkdir()
        (self.root / "lib" / "extra.py").write_text("def mul(a, b):\n    return a * b\n")
        (self.root / "calc.py").write_text(CALC + "\n\ndef sub(a, b):\n    return a - b\n")
        item = self._item(self._check(), "untested_changes")
        self.assertFalse(item["ok"])
        self.assertIn("lib/extra.py", item["detail"])
        self.assertNotIn("calc.py", item["detail"].replace("lib/extra.py", ""))

    def test_covered_change_not_flagged(self) -> None:
        (self.root / "calc.py").write_text(CALC + "\n\ndef sub(a, b):\n    return a - b\n")
        self.assertTrue(self._item(self._check(), "untested_changes")["ok"])

    def test_todo_flagged(self) -> None:
        (self.root / "calc.py").write_text(
            CALC + "\n\ndef sub(a, b):\n    # FIXME handle floats\n    return a - b\n"
        )
        item = self._item(self._check(), "todo")
        self.assertFalse(item["ok"])
        self.assertIn("FIXME", item["detail"])
        # The TODO committed before `base` is not part of the diff.
        self.assertNotIn("pre-existing", item["detail"])

    def test_empty_function_body_flagged(self) -> None:
        (self.root / "calc.py").write_text(
            CALC + '\n\ndef sub(a, b):\n    """Subtract."""\n    pass\n\n\ndef neg(a):\n    ...\n'
        )
        item = self._item(self._check(), "todo")
        self.assertFalse(item["ok"])
        self.assertIn("sub", item["detail"])
        self.assertIn("neg", item["detail"])

    def test_not_implemented_flagged(self) -> None:
        (self.root / "calc.py").write_text(
            CALC + "\n\ndef sub(a, b):\n    raise NotImplementedError\n"
        )
        self.assertFalse(self._item(self._check(), "todo")["ok"])

    def test_lint_commands_must_exit_zero(self) -> None:
        good = replace(self.cfg, lint_commands=[[sys.executable, "-c", "pass"]])
        self.assertTrue(self._item(self._check(cfg=good), "lint")["ok"])
        bad = replace(
            self.cfg,
            lint_commands=[[sys.executable, "-c", "pass"], [sys.executable, "-c", "raise SystemExit(3)"]],
        )
        result = self._check(cfg=bad)
        item = self._item(result, "lint")
        self.assertFalse(item["ok"])
        self.assertIn("3", item["detail"])
        self.assertFalse(result["ok"])

    def test_full_suite_broken_command_fails(self) -> None:
        broken = replace(self.cfg, test_command=[sys.executable, "-c", "raise SystemExit(5)"])
        result = self._check(cfg=broken)
        self.assertFalse(self._item(result, "full_suite")["ok"])
        self.assertFalse(result["ok"])

    def test_claims_item_requires_every_claim_ok(self) -> None:
        good = [{"ac_id": "AC-calc-1", "kind": "command", "ok": True}]
        self.assertTrue(self._item(self._check(claim_results=good), "claims")["ok"])
        bad = good + [{"ac_id": "AC-calc-1", "kind": "ui", "ok": False, "detail": "unsupported"}]
        result = self._check(claim_results=bad)
        self.assertFalse(self._item(result, "claims")["ok"])
        self.assertFalse(result["ok"])
        # A truthy-but-not-True value is not a pass.
        weird = [{"ac_id": "AC-calc-1", "kind": "command", "ok": "yes"}]
        self.assertFalse(self._item(self._check(claim_results=weird), "claims")["ok"])

    def test_changed_files_include_untracked(self) -> None:
        (self.root / "new.py").write_text("X = 1\n")
        (self.root / "key.secret").write_text("nope\n")
        files = changed_files(self.root, "HEAD")
        self.assertIn("new.py", files)
        self.assertNotIn("key.secret", files)
        self.assertEqual(files["new.py"]["added"], [(1, "X = 1")])


class ClaimTest(_RepoCase):
    def _run_one(self, claim: Claim) -> dict:
        return run_claims(self.root, self.cfg, [claim])[0]

    def _assert_logged(self, res: dict) -> None:
        log = Path(res["log_path"])
        self.assertTrue(log.is_file())
        self.assertEqual(hashlib.sha256(log.read_bytes()).hexdigest(), res["log_sha256"])
        self.assertTrue(str(log).startswith(str(self.root / ".verify" / "logs")))

    def test_command_claim_ok_and_fail(self) -> None:
        ok = self._run_one(Claim("AC-calc-1", "command", {
            "argv": [sys.executable, "-c", "from calc import add; print('sum', add(1, 2))"],
            "expect_exit": 0, "stdout_contains": "sum 3", "stdout_regex": r"sum \d+",
        }))
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(ok["ac_id"], "AC-calc-1")
        self.assertEqual(ok["kind"], "command")
        self._assert_logged(ok)

        wrong_out = self._run_one(Claim("AC-calc-1", "command", {
            "argv": [sys.executable, "-c", "print('sum', 4)"], "stdout_contains": "sum 3",
        }))
        self.assertFalse(wrong_out["ok"])
        wrong_exit = self._run_one(Claim("AC-calc-1", "command", {
            "argv": [sys.executable, "-c", "raise SystemExit(2)"], "expect_exit": 0,
        }))
        self.assertFalse(wrong_exit["ok"])
        self.assertIn("2", wrong_exit["detail"])
        missing = self._run_one(Claim("AC-calc-1", "command", {"argv": ["no-such-binary-xyz"]}))
        self.assertFalse(missing["ok"])
        self._assert_logged(missing)

    def test_command_claim_runs_in_clean_worktree_not_cwd(self) -> None:
        (self.root / "only_here.secret").write_text("agent state\n")
        res = self._run_one(Claim("AC-calc-1", "command", {
            "argv": [sys.executable, "-c",
                     "import os, pathlib; print(os.getcwd()); "
                     "raise SystemExit(1 if pathlib.Path('only_here.secret').exists() else 0)"],
        }))
        self.assertTrue(res["ok"], res)
        log = Path(res["log_path"]).read_text()
        self.assertIn(".verify/worktrees/", log)

    def test_execute_claim_refuses_agent_cwd(self) -> None:
        res = execute_claim(
            self.root, self.cfg,
            Claim("AC-calc-1", "command", {"argv": [sys.executable, "-c", "pass"]}),
            self.root,
        )
        self.assertFalse(res["ok"])
        self.assertIn("worktree", res["detail"])

    def test_artifact_claim_sha(self) -> None:
        digest = hashlib.sha256((self.root / "data.json").read_bytes()).hexdigest()
        ok = self._run_one(Claim("AC-calc-1", "artifact", {
            "path": "data.json", "sha256": digest, "contains": '"calc"',
            "json_schema": {"type": "object", "required": ["name", "n"],
                            "properties": {"n": {"type": "integer"}}},
        }))
        self.assertTrue(ok["ok"], ok)
        self._assert_logged(ok)
        bad_sha = self._run_one(Claim("AC-calc-1", "artifact", {"path": "data.json", "sha256": "0" * 64}))
        self.assertFalse(bad_sha["ok"])
        bad_schema = self._run_one(Claim("AC-calc-1", "artifact", {
            "path": "data.json", "json_schema": {"type": "object", "required": ["missing"]},
        }))
        self.assertFalse(bad_schema["ok"])
        escape = self._run_one(Claim("AC-calc-1", "artifact", {"path": "../outside.txt"}))
        self.assertFalse(escape["ok"])
        absent = self._run_one(Claim("AC-calc-1", "artifact", {"path": "nope.txt"}))
        self.assertFalse(absent["ok"])

    def test_artifact_produced_by_command_in_same_worktree(self) -> None:
        results = run_claims(self.root, self.cfg, [
            Claim("AC-calc-1", "command", {
                "argv": [sys.executable, "-c", "open('out.txt', 'w').write('built 3')"]}),
            Claim("AC-calc-1", "artifact", {"path": "out.txt", "contains": "built 3"}),
        ])
        self.assertTrue(all(r["ok"] for r in results), results)
        self.assertFalse((self.root / "out.txt").exists())

    def test_test_claim(self) -> None:
        ok = self._run_one(Claim("AC-calc-1", "test", {"tests": ["test_ac_calc_1"]}))
        self.assertTrue(ok["ok"], ok)
        self._assert_logged(ok)
        missing = self._run_one(Claim("AC-calc-1", "test", {"tests": ["test_does_not_exist"]}))
        self.assertFalse(missing["ok"])

    def test_http_claim_starts_server_and_kills_it(self) -> None:
        port = _free_port()
        res = self._run_one(Claim("AC-calc-1", "http", {
            "start": [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"],
            "url": f"http://127.0.0.1:{port}/data.json", "method": "GET",
            "expect_status": 200, "body_contains": '"calc"', "wait_s": 10,
        }))
        self.assertTrue(res["ok"], res)
        self._assert_logged(res)
        with socket.socket() as s:  # the server process group is gone
            s.settimeout(2)
            with self.assertRaises(OSError):
                s.connect(("127.0.0.1", port))
        not_found = self._run_one(Claim("AC-calc-1", "http", {
            "start": [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"],
            "url": f"http://127.0.0.1:{port}/missing", "expect_status": 200, "wait_s": 10,
        }))
        self.assertFalse(not_found["ok"])
        self.assertIn("404", not_found["detail"])

    def test_http_claim_times_out_when_nothing_listens(self) -> None:
        port = _free_port()
        res = self._run_one(Claim("AC-calc-1", "http", {
            "start": None, "url": f"http://127.0.0.1:{port}/", "expect_status": 200, "wait_s": 1,
        }))
        self.assertFalse(res["ok"])

    @unittest.skipIf(importlib.util.find_spec("playwright") is not None, "playwright installed")
    def test_ui_claim_unsupported_without_playwright(self) -> None:
        res = self._run_one(Claim("AC-calc-1", "ui", {
            "url": "http://127.0.0.1:1/", "steps": [], "assert_selector": "#x",
        }))
        self.assertFalse(res["ok"])
        self.assertEqual(res["detail"], "unsupported: playwright 未安裝")
        self.assertTrue(res.get("unsupported"))
        self._assert_logged(res)

    def test_unknown_kind_rejected(self) -> None:
        res = self._run_one(Claim("AC-calc-1", "prose", {"text": "trust me"}))
        self.assertFalse(res["ok"])


if __name__ == "__main__":
    unittest.main()
