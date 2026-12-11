"""Codex round-7 fixes for verify-engine: findings classified from both lists
(AC-109), overflow-safe numbers (AC-101/106/113), gates decide initialization
and auto-detection from the gated version (AC-104), explicit nulls (AC-106/110)
and one git path-unquote helper (AC-108)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import claims, gates, mutation, review, selfcheck
from auto_skills_fetcher.verify.config import NULLABLE_KEYS, load_config
from auto_skills_fetcher.verify.receipts import (
    append_entry,
    compute_status,
    entry_hash,
    read_entries,
    read_verified_entries,
    verify_chain,
)
from auto_skills_fetcher.verify.spec import load_specs

SPEC = "---\nfeature: calc\npaths: [calc.py]\n---\n- [AC-calc-1] add adds\n"
DEFECT = {"kind": "defect", "file": "calc.py", "line": 2, "issue": "add subtracts", "why": "add(1, 2) == -1"}
GAP = {"kind": "test-gap", "file": "tests/t.py", "line": 1, "issue": "weak test", "why": "add verified correct"}


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True,
                          check=True).stdout


class FakeCodex:
    def __init__(self, data: dict):
        self.data = data

    def __call__(self, cmd, **kwargs):
        Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


def payload(verdict: str, blocking: list, non_blocking: list) -> dict:
    return {"verdict": verdict, "blocking": blocking, "non_blocking": non_blocking,
            "proposed_tests": [], "disputes_resolved": []}


class _Repo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name).resolve()
        self.root = base / "proj"
        self.root.mkdir()
        self._env = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(base / "home"), "VERIFY_BASE": "",
                                                 "GITHUB_BASE_REF": ""})
        self._env.start()
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / "pyproject.toml").write_text("[project]\nname='c'\nversion='0'\n")
        (self.root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(SPEC)
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def config(self, text: str):
        (self.root / ".verify" / "config.yaml").write_text(text)
        return load_config(self.root)


# ---------------------------------------------------------------- AC-109


class NonBlockingDefectTest(_Repo):
    def review(self, data: dict) -> dict:
        spec = load_specs(self.root)[0]
        return review.run_codex_review(self.root, spec, runner=FakeCodex(data), round_no=1)

    def test_ac_verify_engine_109_defect_in_non_blocking_blocks(self) -> None:
        r = self.review(payload("pass", [], [DEFECT]))
        self.assertEqual(r["verdict"], "blocked")
        self.assertEqual([b["issue"] for b in r["blocking"]], [DEFECT["issue"]])
        self.assertEqual(r["non_blocking"], [])

    def test_ac_verify_engine_109_kindless_non_blocking_item_blocks(self) -> None:
        for item in ({k: v for k, v in GAP.items() if k != "kind"}, {**GAP, "kind": "nit"}, "just a note"):
            r = self.review(payload("pass", [], [item]))
            self.assertEqual(r["verdict"], "blocked", item)
            self.assertEqual([b["kind"] for b in r["blocking"]], ["defect"], item)

    def test_ac_verify_engine_109_test_gaps_from_both_lists_do_not_block(self) -> None:
        r = self.review(payload("blocked", [GAP], [{**GAP, "issue": "second"}]))
        self.assertEqual(r["verdict"], "pass")
        self.assertEqual(r["blocking"], [])
        self.assertEqual([n["issue"] for n in r["non_blocking"]], ["weak test", "second"])
        self.assertEqual(r["test_gaps"], 2)
        r = review.run_codex_review(self.root, load_specs(self.root)[0], round_no=1, block_on_test_gaps=True,
                                    runner=FakeCodex(payload("pass", [], [GAP])))
        self.assertEqual(r["verdict"], "blocked")


# ---------------------------------------------------------------- AC-101 / AC-106 / AC-113


class HugeNumberTest(_Repo):
    def test_ac_verify_engine_101_huge_int_score_is_malformed_not_overflow(self) -> None:
        good = {"score": 0.5, "total": 2, "killed": 1, "survived": 1, "unsupported": [], "tree_hash": "h"}
        for score in (10 ** 400, -(10 ** 400), 2, -1):
            with self.assertRaises(ValueError, msg=score):
                append_entry(self.root, "calc", "mutation", {**good, "score": score})
        for score in (0, 1):
            append_entry(self.root, "calc", "mutation", {**good, "score": score, "killed": score, "survived": 1 - score,
                                                         "total": 1})
        self.assertTrue(verify_chain(self.root, "calc"))
        rec = self.root / ".verify" / "receipts" / "calc.jsonl"
        entries = read_entries(self.root, "calc")
        entries[-1]["data"]["score"] = 10 ** 400
        entries[-1]["hash"] = entry_hash(entries[-1])
        rec.write_text("".join(json.dumps(e) + "\n" for e in entries))
        self.assertIs(verify_chain(self.root, "calc"), False)
        with self.assertRaises(ValueError):
            read_verified_entries(self.root, "calc")
        st = compute_status(self.root, load_specs(self.root)[0], "h")
        self.assertEqual(set(st.acs.values()), {"tampered"})

    def test_ac_verify_engine_106_huge_int_threshold_is_config_error(self) -> None:
        for text in (f"mutation:\n  threshold: {10 ** 400}\n", f"mutation_threshold: {-(10 ** 400)}\n",
                     "mutation:\n  threshold: 1.5\n", "mutation:\n  threshold: -0.5\n", "mutation:\n  threshold: -1\n"):
            with self.assertRaises(ValueError, msg=text[:30]):
                self.config(text)
        self.assertEqual(self.config("mutation:\n  threshold: 1\n").mutation_threshold, 1.0)
        self.assertEqual(self.config("mutation:\n  threshold: 0\n").mutation_threshold, 0.0)
        self.assertEqual(self.config("mutation:\n  threshold: 1.0\n").mutation_threshold, 1.0)
        self.assertEqual(self.config("mutation:\n  threshold: 0.0\n").mutation_threshold, 0.0)

    def test_ac_verify_engine_113_bad_claim_durations_fail_the_claim(self) -> None:
        wt = self.root / ".verify" / "worktrees" / "w"
        wt.mkdir(parents=True)
        cfg = load_config(self.root)
        for bad in (10 ** 400, float("nan"), float("inf"), -1, "10", True, [1]):
            res = claims.execute_claim(self.root, cfg, claims.Claim("AC-calc-1", "command",
                                                                    {"argv": ["true"], "timeout_s": bad}), wt)
            self.assertIs(res["ok"], False, bad)
            self.assertIn("timeout_s", res["detail"], bad)
        # Boundaries (0 and MAX_SECONDS, int and float) are valid durations.
        for ok in (0, 0.0, claims.MAX_SECONDS, float(claims.MAX_SECONDS), 2.5):
            self.assertEqual(claims._seconds({"timeout_s": ok}, "timeout_s", 1.0), float(ok))
        for bad in (claims.MAX_SECONDS + 1, claims.MAX_SECONDS + 0.5, -0.5):
            with self.assertRaises(claims._Fail):
                claims._seconds({"timeout_s": bad}, "timeout_s", 1.0)
        self.assertEqual(claims._seconds({}, "wait_s", claims.DEFAULT_WAIT_S), 10.0)
        res = claims.execute_claim(self.root, cfg, claims.Claim("AC-calc-1", "http",
                                                                {"url": "http://127.0.0.1:9/", "wait_s": 10 ** 400}), wt)
        self.assertIs(res["ok"], False)
        self.assertIn("wait_s", res["detail"])


# ---------------------------------------------------------------- AC-104


class InitializedFromGatedVersionTest(_Repo):
    def test_ac_verify_engine_104_unstaged_verify_removal_does_not_bypass_precommit(self) -> None:
        (self.root / "other.py").write_text("X = 1\n")
        _git(self.root, "add", "other.py")
        shutil.rmtree(self.root / ".verify")  # unstaged deletion
        ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok, msg)
        self.assertIn("other.py", msg)

    def test_ac_verify_engine_104_ci_reads_initialization_from_head(self) -> None:
        (self.root / "other.py").write_text("X = 1\n")
        _git(self.root, "add", "other.py")
        _git(self.root, "commit", "-qm", "x", "--no-verify")
        shutil.rmtree(self.root / ".verify")
        ok, msg = gates.gate(self.root, "ci", rerun_suite=False)
        self.assertFalse(ok, msg)
        self.assertIn("other.py", msg)

    def test_ac_verify_engine_104_never_initialized_still_passes(self) -> None:
        bare = self.root.parent / "bare"
        bare.mkdir()
        _git(bare, "init", "-q", "-b", "main")
        (bare / "a.py").write_text("A = 1\n")
        _git(bare, "add", "a.py")
        ok, msg = gates.gate(bare, "precommit")
        self.assertTrue(ok, msg)
        self.assertIn("尚未", msg)

    def test_ac_verify_engine_104_auto_detection_reads_gated_version(self) -> None:
        (self.root / "other.py").write_text("X = 1\n")
        _git(self.root, "add", "other.py")
        (self.root / "pyproject.toml").unlink()  # unstaged: working tree has no Python markers
        self.assertEqual(load_config(self.root).impl_globs, [])
        self.assertEqual(load_config(self.root, "").impl_globs, ["**/*.py"])
        ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok, msg)
        self.assertIn("other.py", msg)


# ---------------------------------------------------------------- AC-106 / AC-110


class ExplicitNullTest(_Repo):
    def test_ac_verify_engine_110_block_on_test_gaps_null_is_error(self) -> None:
        with self.assertRaises(ValueError):
            self.config("codex:\n  block_on_test_gaps: null\n")
        self.assertIs(self.config("codex:\n  model: null\n").review_block_on_test_gaps, False)

    def test_ac_verify_engine_106_explicit_null_only_where_documented(self) -> None:
        bad = ["mutation: null\n", "codex: null\n", "codex: 5\n", "mutation: 3\n", "junit_path: null\n",
               "test_command: null\n", "test_globs: null\n", "impl_globs: null\n", "ignore: null\n",
               "lint_commands: null\n", "lint_commands: [null]\n", "mutation_threshold: null\n",
               "mutation:\n  threshold: null\n", "mutation:\n  max_mutants: null\n"]
        for text in bad:
            with self.assertRaises(ValueError, msg=text):
                self.config(text)
        self.assertEqual(NULLABLE_KEYS, {"install_command", "codex_model", "codex.model", "codex.max_rounds"})
        cfg = self.config("install_command: null\ncodex_model: null\ncodex:\n  model: null\n  max_rounds: null\n")
        self.assertIsNone(cfg.install_command)
        self.assertIsNone(cfg.codex_model)
        self.assertIsNone(cfg.review_max_rounds)


# ---------------------------------------------------------------- AC-108


class GitUnquoteTest(_Repo):
    def test_ac_verify_engine_108_odd_names_come_back_exactly(self) -> None:
        # No unquoting any more: names come from -z listings, hunks per file (AC-137).
        names = ["模\tab.py", "模.py", 'q"x\\y.py', "plain.py", " lead.py ", "line\nbreak.py"]
        for n in names:
            (self.root / n).write_text("X = 1\n")
        _git(self.root, "add", "-A")
        got = selfcheck.diff_files(self.root, "--cached", "HEAD")
        self.assertEqual(got["模\tab.py"]["added"], [(1, "X = 1")])
        self.assertEqual(got["模.py"]["status"], "added")
        self.assertEqual(got['q"x\\y.py']["added"], [(1, "X = 1")])
        self.assertEqual(got["plain.py"]["added"], [(1, "X = 1")])
        self.assertEqual(got[" lead.py "]["added"], [(1, "X = 1")])  # edge whitespace kept
        self.assertEqual(got["line\nbreak.py"]["added"], [(1, "X = 1")])
        self.assertIs(gates.diff_files, selfcheck.diff_files)  # one shared helper

    def test_ac_verify_engine_108_mutation_changed_lines_unquotes_names(self) -> None:
        name = 'q"x.py'
        (self.root / name).write_text("def f():\n    return 1\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "q", "--no-verify")
        (self.root / name).write_text("def f():\n    return 2\n")
        self.assertEqual(mutation.changed_lines(self.root).get(name), {2})


if __name__ == "__main__":
    unittest.main()
