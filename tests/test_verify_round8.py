"""Codex round-8 fixes for verify-engine: the review verdict comes only from
classified findings (AC-109), Stryker report field types (AC-107), "not a
directory" is never "missing" (AC-100), and the gates' clean full-suite re-run
checks out exactly the gated version (AC-60 / AC-104)."""
from __future__ import annotations

import itertools
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import gates, mutation, review
from auto_skills_fetcher.verify.config import load_config
from auto_skills_fetcher.verify.mutation import parse_stryker_report, run_mutation
from auto_skills_fetcher.verify.receipts import read_entries
from auto_skills_fetcher.verify.spec import load_specs

DEFECT = {"kind": "defect", "file": "calc.py", "line": 2, "issue": "bug", "why": "reproduced"}
GAP = {"kind": "test-gap", "file": "t.py", "line": 1, "issue": "weak test", "why": "behaviour verified"}


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True,
                          check=True).stdout


class _Tmp(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "proj"
        self.root.mkdir()
        self._env = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(self.root.parent / "home"),
                                                 "VERIFY_BASE": "", "GITHUB_BASE_REF": ""})
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()


# ---------------------------------------------------------------- AC-109


class VerdictTableTest(unittest.TestCase):
    def normalize(self, verdict, blocking, non_blocking, block_on_test_gaps):
        with tempfile.TemporaryDirectory() as tmp:
            data = {"verdict": verdict, "blocking": blocking, "non_blocking": non_blocking,
                    "proposed_tests": [], "disputes_resolved": []}
            return review._normalize(data, Path(tmp), "calc", 1, "h", block_on_test_gaps)

    def test_ac_verify_engine_109_verdict_from_classified_findings_only(self) -> None:
        placements = {
            "none": ([], []),
            "gap in blocking": ([GAP], []),
            "gap in non_blocking": ([], [GAP]),
            "gaps in both": ([GAP], [GAP]),
            "defect in blocking": ([DEFECT], []),
            "defect in non_blocking": ([], [DEFECT]),
            "kindless in non_blocking": ([], [{"issue": "x"}]),
            "gap + defect": ([GAP], [DEFECT]),
        }
        for (name, (b, nb)), raw, strict in itertools.product(placements.items(), ("pass", "blocked"),
                                                               (False, True)):
            r = self.normalize(raw, b, nb, strict)
            findings = b + nb
            has_defect = any(not isinstance(f, dict) or f.get("kind") != "test-gap" for f in findings)
            if not findings:
                want = raw  # "blocked" with nothing listed stays blocked (malformed)
            else:
                want = "blocked" if has_defect or strict else "pass"
            label = (name, raw, strict)
            self.assertEqual(r["verdict"], want, label)
            self.assertEqual(bool(r["blocking"]), want == "blocked", label)
            kinds = {i["kind"] for i in r["non_blocking"]}
            self.assertLessEqual(kinds, {"test-gap"}, label)  # only test gaps are non-blocking
            self.assertEqual(len(r["blocking"]) + len(r["non_blocking"]), max(len(findings), want == "blocked"),
                             label)

    def test_ac_verify_engine_109_blocked_without_findings_is_recorded_as_malformed(self) -> None:
        r = self.normalize("blocked", [], [], False)
        self.assertEqual(r["verdict"], "blocked")
        self.assertEqual(r["blocking"][0]["kind"], "defect")
        self.assertIn("沒有列出任何問題", r["blocking"][0]["issue"])


# ---------------------------------------------------------------- AC-107

_MUTANT = {"mutatorName": "M", "replacement": "r", "status": "Killed",
           "location": {"start": {"line": 1, "column": 3}}}
_BAD_FIELDS = [
    ("status", ["Killed"]), ("status", {"a": 1}), ("status", 5), ("status", None), ("status", True),
    ("mutatorName", []), ("mutatorName", 5), ("mutatorName", None),
    ("replacement", {}), ("replacement", 7), ("replacement", None),
    ("location", "x"), ("location", {"start": []}), ("location", {"start": {"line": "1"}}),
    ("location", {"start": {"line": 1.0}}), ("location", {"start": {"line": True}}),
    ("location", {"start": {"line": 1, "column": "3"}}), ("location", {"start": {"line": 1, "column": [3]}}),
    ("location", {"start": {"line": 1, "column": None}}), ("location", {"start": {"line": 1}}),
    ("location", {"start": {"line": None, "column": 1}}), ("location", {"start": {"column": 1}}),
]
_REQUIRED = ["status", "mutatorName", "location"]  # `replacement` is optional (absent) in Stryker's schema


class StrykerFieldTypesTest(unittest.TestCase):
    def test_ac_verify_engine_107_every_wrong_field_type_is_value_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "m.json"
            for key, value in _BAD_FIELDS:
                for line_selected in ({1}, {99}):  # validated even when the line is not a target
                    p.write_text(json.dumps({"files": {"a.js": {"mutants": [{**_MUTANT, key: value}]}}}))
                    with self.assertRaises(ValueError, msg=(key, value)):
                        parse_stryker_report(p, {"a.js": line_selected})
            for key in _REQUIRED:  # a missing required field is malformed, never defaulted
                p.write_text(json.dumps({"files": {"a.js": {"mutants": [
                    {k: v for k, v in _MUTANT.items() if k != key}]}}}))
                with self.assertRaises(ValueError, msg=f"missing {key}"):
                    parse_stryker_report(p, {"a.js": {1}})
            no_replacement = {k: v for k, v in _MUTANT.items() if k != "replacement"}
            p.write_text(json.dumps({"files": {"a.js": {"mutants": [_MUTANT, no_replacement]}}}))
            k, s = parse_stryker_report(p, {"a.js": {1}})
            self.assertEqual([m.description for m in k], ["M -> r", "M"])
            self.assertEqual(s, [])


class StrykerParseCrashRunTest(_Tmp):
    def test_ac_verify_engine_107_unexpected_parse_errors_are_run_errors(self) -> None:
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / "pyproject.toml").write_text("[project]\nname='c'\nversion='0'\n")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_ok.py").write_text("def test_ok():\n    assert 1 == 1\n")
        (self.root / "a.js").write_text("export const f = () => 1;\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "init")
        cfg = load_config(self.root)
        real = mutation._run

        def run(cmd, cwd, log, timeout):
            if cmd[:3] == ["npx", "--no-install", "stryker"]:
                out = Path(cwd) / "reports" / "mutation" / "mutation.json"
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text("{}")
                return 0
            return real(cmd, cwd, log, timeout)

        for exc in (TypeError("boom"), KeyError("k"), AttributeError("a")):
            with mock.patch.multiple(mutation, _run=run, _stryker_available=lambda cwd: True), \
                    mock.patch.object(mutation, "parse_stryker_report", side_effect=exc):
                res = run_mutation(self.root, cfg, {"a.js": {1}}, [])
            self.assertTrue(res["error"], exc)
            self.assertIn("stryker report unreadable", res["error"])
            self.assertIsNone(res["score"])


# ---------------------------------------------------------------- AC-100


class NotADirectoryTest(_Tmp):
    def test_ac_verify_engine_100_files_in_place_of_directories_raise(self) -> None:
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / "specs").write_text("not a directory")
        with self.assertRaises(NotADirectoryError):
            load_specs(self.root)
        (self.root / "specs").unlink()
        # .verify is a file: not "uninitialized".
        (self.root / ".verify").write_text("x")
        ok, msg = gates.gate(self.root, "stop")  # fails closed, never raises
        self.assertFalse(ok)
        self.assertIn("NotADirectoryError", msg)
        # config.yaml is a directory / receipts is a file: unreadable, never "missing".
        (self.root / ".verify").unlink()
        (self.root / ".verify" / "config.yaml").mkdir(parents=True)
        with self.assertRaises(ValueError):
            load_config(self.root)
        (self.root / ".verify" / "receipts").write_text("x")
        with self.assertRaises(NotADirectoryError):
            read_entries(self.root, "calc")


# ---------------------------------------------------------------- AC-60 / AC-104

PASSING = "def test_ok():\n    assert 1 == 1\n"
FAILING = "def test_ok():\n    assert 1 == 2\n"


class RerunGatedVersionTest(_Tmp):
    def setUp(self) -> None:
        super().setUp()
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / "pyproject.toml").write_text("[project]\nname='c'\nversion='0'\n")
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\njunit.xml\n")
        (self.root / "tests").mkdir()
        self.test = self.root / "tests" / "test_ok.py"
        self.test.write_text(PASSING)
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "init")
        self.base = _git(self.root, "rev-parse", "HEAD").strip()

    def gate(self, mode: str):
        with mock.patch.dict(os.environ, {"VERIFY_BASE": self.base}):
            return gates.gate(self.root, mode, rerun_suite=True)

    def test_ac_verify_engine_104_ci_rerun_uses_head_not_working_tree(self) -> None:
        (self.root / "tests" / "test_more.py").write_text(FAILING.replace("test_ok", "test_more"))
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "failing test", "--no-verify")
        (self.root / "tests" / "test_more.py").write_text(PASSING.replace("test_ok", "test_more"))  # uncommitted fix
        ok, msg = self.gate("ci")
        self.assertFalse(ok, msg)
        self.assertIn("乾淨環境重跑完整測試未通過", msg)
        _git(self.root, "commit", "-qam", "fix", "--no-verify")
        self.test.write_text(FAILING)  # uncommitted breakage must not matter
        (self.root / "tests" / "test_untracked.py").write_text(FAILING.replace("test_ok", "test_x"))
        ok, msg = self.gate("ci")
        self.assertTrue(ok, msg)

    def test_ac_verify_engine_104_precommit_rerun_uses_index_not_working_tree(self) -> None:
        new = self.root / "tests" / "test_new.py"
        new.write_text(FAILING.replace("test_ok", "test_new"))
        _git(self.root, "add", "tests/test_new.py")
        new.write_text(PASSING.replace("test_ok", "test_new"))  # unstaged fix
        ok, msg = self.gate("precommit")
        self.assertFalse(ok, msg)
        self.assertIn("乾淨環境重跑完整測試未通過", msg)
        _git(self.root, "add", "tests/test_new.py")
        self.test.write_text(FAILING)  # unstaged breakage must not matter
        (self.root / "tests" / "test_untracked.py").write_text(FAILING.replace("test_ok", "test_x"))
        ok, msg = self.gate("precommit")
        self.assertTrue(ok, msg)
        # The user's index is untouched by the index snapshot.
        self.assertEqual(_git(self.root, "diff", "--cached", "--name-only").split(), ["tests/test_new.py"])


if __name__ == "__main__":
    unittest.main()


class RerunFailureConditionTest(RerunGatedVersionTest):
    """Each side of the full-suite re-run failure condition blocks on its own
    (error / non-zero exit / failing case) -- AC-104."""

    def test_ac_verify_engine_104_each_rerun_failure_signal_blocks_alone(self) -> None:
        from auto_skills_fetcher.verify import runner

        ok_case = runner.Case("test_ok", "tests.test_ok", "passed")
        bad_case = runner.Case("test_bad", "tests.test_ok", "failed")

        def result(error=None, exit_code=0, cases=(ok_case,)):
            return runner.RunResult(exit_code=exit_code, cases=list(cases), log_path=self.root / "x.log",
                                    log_sha256="0" * 64, error=error, snapshot="s", duration_s=0.0)

        # (signal, the detail the message must name)
        signals = {"error": (result(error="broken suite"), "broken suite"),
                   "exit code": (result(exit_code=1), "exit 1"),
                   "failing case": (result(cases=(ok_case, bad_case)), "tests.test_ok.test_bad")}
        for label, (fake, detail) in signals.items():
            for mode in ("ci", "precommit"):
                with mock.patch.object(runner, "run_tests", return_value=fake):
                    ok, msg = self.gate(mode)
                self.assertFalse(ok, (label, mode, msg))
                self.assertIn("乾淨環境重跑完整測試未通過：" + detail, msg, (label, mode))
        with mock.patch.object(runner, "run_tests", return_value=result()):
            ok, msg = self.gate("ci")
        self.assertTrue(ok, msg)
