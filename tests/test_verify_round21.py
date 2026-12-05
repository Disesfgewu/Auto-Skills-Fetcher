"""Codex round-21 fixes for verify-engine: a failed Stryker run never yields a
score, even with a stale report in the snapshot (AC-103); receipts never
truncate replayed evidence -- claims that cannot be stored faithfully are
rejected before anything runs (AC-121)."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import claims, engine, mutation
from auto_skills_fetcher.verify.boundary import RECEIPT_STRING
from auto_skills_fetcher.verify.config import load_config
from auto_skills_fetcher.verify.mutation import run_mutation
from auto_skills_fetcher.verify.receipts import append_entry, read_entries, verify_chain

LIMIT = RECEIPT_STRING[0]
SPEC = "---\nfeature: calc\npaths: [calc.py]\n---\n- [AC-calc-1] add adds\n"
STALE = {"files": {"a.js": {"mutants": [{"mutatorName": "M", "status": "Killed",
                                          "location": {"start": {"line": 1, "column": 1}}}]}}}


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True,
                          check=True).stdout


class _Repo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name).resolve()
        self.root = base / "proj"
        self.root.mkdir()
        self._env = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(base / "home")})
        self._env.start()
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / "pyproject.toml").write_text("[project]\nname='c'\nversion='0'\n")
        (self.root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(SPEC)
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_ok.py").write_text("def test_ok():\n    assert 1 == 1\n")
        (self.root / "a.js").write_text("export const f = () => 1;\n")
        # A stale Stryker report committed into the project: it lands in every snapshot.
        (self.root / "reports" / "mutation").mkdir(parents=True)
        (self.root / "reports" / "mutation" / "mutation.json").write_text(json.dumps(STALE))
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")
        self.cfg = load_config(self.root)

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()


class StaleStrykerReportTest(_Repo):
    def stryker(self, code: int, write: dict | None = None):
        real = mutation._run

        def run(cmd, cwd, log, timeout):
            if cmd[:3] == ["npx", "--no-install", "stryker"]:
                if write is not None:
                    out = Path(cwd) / "reports" / "mutation" / "mutation.json"
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_text(json.dumps(write))
                return code
            return real(cmd, cwd, log, timeout)

        return mock.patch.multiple(mutation, _run=run, _stryker_available=lambda cwd: True)

    def test_ac_verify_engine_103_failed_stryker_never_scores_from_a_stale_report(self) -> None:
        for code in (127, 2, 1):
            with self.stryker(code):  # writes nothing; the stale report is in the snapshot
                res = run_mutation(self.root, self.cfg, {"a.js": {1}}, [])
            self.assertTrue(res["error"], (code, res))
            self.assertIsNone(res["score"], code)
            self.assertEqual(res["total"], 0, code)

    def test_ac_verify_engine_103_failed_stryker_with_fresh_report_still_no_score(self) -> None:
        with self.stryker(1, write=STALE):
            res = run_mutation(self.root, self.cfg, {"a.js": {1}}, [])
        self.assertTrue(res["error"])
        self.assertIsNone(res["score"])

    def test_ac_verify_engine_103_successful_run_uses_its_own_report(self) -> None:
        fresh = {"files": {"a.js": {"mutants": [{"mutatorName": "N", "status": "Survived",
                                                  "location": {"start": {"line": 1, "column": 1}}}]}}}
        with self.stryker(0, write=fresh):
            res = run_mutation(self.root, self.cfg, {"a.js": {1}}, [])
        self.assertIsNone(res["error"], res)
        self.assertEqual((res["total"], res["killed"]), (1, 0))  # the fresh report, not the stale one
        with self.stryker(0):  # exit 0 but no report of its own: the stale one must not count
            res = run_mutation(self.root, self.cfg, {"a.js": {1}}, [])
        self.assertTrue(res["error"])
        self.assertIsNone(res["score"])


class FaithfulReceiptsTest(_Repo):
    def test_ac_verify_engine_121_claims_too_large_to_store_are_rejected_first(self) -> None:
        cases = [("command", {"argv": ["python3", "-c", "x" * (LIMIT + 1)]}, "argv"),
                 ("command", {"argv": ["true"], "stdout_contains": "y" * (LIMIT + 1)}, "stdout_contains"),
                 ("http", {"url": "http://x/" + "p" * LIMIT}, "url"),
                 ("artifact", {"path": "a.json", "json_schema": {"description": "d" * (LIMIT + 1)}}, "json_schema"),
                 ("artifact", {"path": "a.json", "json_schema": {"k" * (LIMIT + 1): {}}}, "json_schema")]
        for kind, spec, param in cases:
            err = claims.validate_claim(claims.Claim("AC-calc-1", kind, spec))
            self.assertIsNotNone(err, (kind, param))
            self.assertIn(param, err, (kind, param))
            self.assertEqual(err.count("\n"), 0)
        ok = claims.validate_claim(claims.Claim("AC-calc-1", "command", {"argv": ["python3", "-c", "x" * LIMIT]}))
        self.assertIsNone(ok)  # exactly at the limit is storable

    def test_ac_verify_engine_121_replayed_fields_are_never_truncated(self) -> None:
        program = "import sys\n" + "#" * (LIMIT - 30) + "\nsys.exit(7)"
        self.assertLessEqual(len(program), LIMIT)
        spec = {"argv": ["python3", "-c", program], "expect_exit": 7}
        res = engine.submit_claim(self.root, "calc", "AC-calc-1", "command", spec)
        self.assertIs(res["ok"], True, res)
        stored = [e["data"] for e in read_entries(self.root, "calc") if e["kind"] == "claim"][-1]
        self.assertEqual(stored["claim"]["spec"], spec)  # byte-for-byte what was run
        check = engine.check(self.root, "calc")
        self.assertIs(check["tampered"], False, check)
        # Replayed fields over the limit make append fail instead of truncating.
        with self.assertRaises(ValueError):
            append_entry(self.root, "calc", "claim", {"ac_id": "AC-calc-1", "kind": "command", "ok": True,
                                                      "detail": "d", "log_sha256": "l",
                                                      "claim": {"kind": "command", "spec": {"argv": ["z" * 5000]}}})
        case = {"name": "t" * 5000, "classname": "c", "status": "passed", "ac_ids": ["AC-calc-1"]}
        with self.assertRaises(ValueError):
            append_entry(self.root, "calc", "green", {"cases": [case], "test_files_hash": "t", "tree_hash": "h",
                                                      "snapshot": "s", "log_sha256": "l"})
        # Display-only fields are still bounded.
        append_entry(self.root, "calc", "override", {"tampered": False, "reason": "r" * 5000})
        self.assertEqual(len(read_entries(self.root, "calc")[-1]["data"]["reason"]), LIMIT)
        self.assertTrue(verify_chain(self.root, "calc"))


if __name__ == "__main__":
    unittest.main()
