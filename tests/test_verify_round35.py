"""Codex round-35 fix for verify-engine: gate feature selection is the
inverse of `feature_files` -- a changed file selects every feature whose
hashed file set (spec paths, test files named by its receipt cases through
the classname path or the JUnit `file`, legacy targets, the config) contains
it, judged from the receipts of the gated version and of the old one; broken
receipts select the feature (AC-133)."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import gates
from auto_skills_fetcher.verify.config import load_config
from auto_skills_fetcher.verify.engine import features_for_file
from auto_skills_fetcher.verify.hashing import _git_files, feature_files, feature_hash, receipt_cases
from auto_skills_fetcher.verify.receipts import append_entry
from auto_skills_fetcher.verify.spec import load_specs

SPEC = "---\nfeature: calc\npaths: [calc.py]\n---\n# calc\n- [AC-calc-1] mul multiplies\n"
OTHER = "---\nfeature: other\npaths: [other.py]\n---\n# other\n- [AC-other-1] x\n"
DYN = "tests/dyn_check.py"  # the AC test name is produced by the reporter: no AC token in the file


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True, check=True).stdout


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
        (self.root / "calc.py").write_text("def mul(a, b):\n    return a * b\n")
        (self.root / "other.py").write_text("X = 1\n")
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(SPEC)
        (self.root / "specs" / "other.md").write_text(OTHER)
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\n")
        (self.root / ".verify" / "config.yaml").write_text("impl_globs: ['calc.py', 'other.py']\n"
                                                           "test_globs: ['tests/**']\n")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "dyn_check.py").write_text("def check():\n    assert 2 * 3 == 6\n")
        (self.root / "tests" / "test_calc.py").write_text("def test_mul():\n    pass\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "init")
        self.base = _git(self.root, "rev-parse", "HEAD").strip()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def write_green(self) -> None:
        cases = [{"name": "ac_calc_1 (generated)", "classname": "Dynamic", "status": "passed",
                  "ac_ids": ["AC-calc-1"], "file": DYN},
                 {"name": "test_mul", "classname": "tests.test_calc", "status": "passed", "ac_ids": ["AC-calc-1"]}]
        spec = next(s for s in load_specs(self.root) if s.feature == "calc")
        th = feature_hash(self.root, load_config(self.root), spec, green_cases=cases)
        common = {"snapshot": "0" * 40, "log_sha256": "0" * 64}
        append_entry(self.root, "calc", "red", {**common, "ac_ids": ["AC-calc-1"], "test_files_hash": "t",
                                                "impl_hash": "i", "cases": [{**c, "status": "failed"} for c in cases]})
        append_entry(self.root, "calc", "green", {**common, "cases": cases, "test_files_hash": "t", "tree_hash": th})
        append_entry(self.root, "calc", "mutation", {"score": 1.0, "total": 2, "killed": 2, "survived": 0,
                                                     "unsupported": [], "tree_hash": th})
        append_entry(self.root, "calc", "selfcheck", {"ok": True, "items": [], "tree_hash": th})
        append_entry(self.root, "calc", "review", {"verdict": "pass", "blocking": [], "non_blocking": [],
                                                   "round": 1, "tree_hash": th})
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "green", "--no-verify")


class SelectionIsTheInverseOfFeatureFilesTest(_Repo):
    def test_ac_verify_engine_133_every_hashed_file_selects_its_feature_in_all_modes(self) -> None:
        self.write_green()
        cfg = load_config(self.root)
        specs = load_specs(self.root)
        modes = {"stop": (None, "HEAD"), "precommit": ("", "HEAD"), "ci": ("HEAD", self.base)}
        checked = 0
        for spec in specs:
            hashed = feature_files(cfg, spec, _git_files(self.root), receipt_cases(self.root, spec.feature))
            self.assertIn(".verify/config.yaml", hashed)
            for rel in hashed:
                for mode, revs in modes.items():
                    self.assertIn(spec.feature, features_for_file(self.root, specs, cfg, rel, revs), (mode, rel))
                    checked += 1
        calc = next(s for s in specs if s.feature == "calc")
        self.assertIn(DYN, feature_files(cfg, calc, _git_files(self.root), receipt_cases(self.root, "calc")))
        self.assertGreater(checked, 6)
        # Old receipts alone (the base of a later change) still select it.
        self.assertIn("calc", features_for_file(self.root, specs, cfg, DYN, ("HEAD",)))
        self.assertNotIn("calc", features_for_file(self.root, specs, cfg, DYN, (self.base,)))
        self.assertNotIn("other", features_for_file(self.root, specs, cfg, DYN, ("HEAD",)))

    def test_ac_verify_engine_133_broken_receipts_select_the_feature(self) -> None:
        self.write_green()
        rec = self.root / ".verify" / "receipts" / "calc.jsonl"
        rec.write_text(rec.read_text() + "garbage\n")
        cfg = load_config(self.root)
        specs = load_specs(self.root)
        self.assertIn("calc", features_for_file(self.root, specs, cfg, "tests/unrelated_helper.py", (None,)))


class DynamicNameGatesTest(_Repo):
    def test_ac_verify_engine_133_gutting_a_reporter_named_test_blocks_every_gate(self) -> None:
        self.write_green()
        green_head = _git(self.root, "rev-parse", "HEAD").strip()
        ok, msg = gates.gate(self.root, "stop")
        self.assertTrue(ok, msg)
        (self.root / DYN).write_text("def check():\n    assert True\n")
        ok, msg = gates.gate(self.root, "stop")
        self.assertFalse(ok, msg)
        self.assertIn("calc", msg)
        _git(self.root, "add", DYN)
        ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok, msg)
        self.assertIn("feature calc", msg)
        _git(self.root, "commit", "-qm", "gut", "--no-verify")
        with mock.patch.dict(os.environ, {"VERIFY_BASE": green_head}):
            ok, msg = gates.gate(self.root, "ci", rerun_suite=False)
        self.assertFalse(ok, msg)
        self.assertIn("feature calc", msg)

    def test_ac_verify_engine_133_deleting_the_test_file_blocks(self) -> None:
        self.write_green()
        green_head = _git(self.root, "rev-parse", "HEAD").strip()
        _git(self.root, "rm", "-q", DYN)
        ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok, msg)
        self.assertIn("feature calc", msg)
        _git(self.root, "commit", "-qm", "rm", "--no-verify")
        with mock.patch.dict(os.environ, {"VERIFY_BASE": green_head}):
            ok, msg = gates.gate(self.root, "ci", rerun_suite=False)
        self.assertFalse(ok, msg)


    def test_ac_verify_engine_133_dropping_the_receipts_cannot_hide_the_test_file(self) -> None:
        self.write_green()
        (self.root / DYN).write_text("def check():\n    assert True\n")
        _git(self.root, "rm", "-q", ".verify/receipts/calc.jsonl")
        _git(self.root, "add", DYN)
        ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok, msg)
        self.assertIn("feature calc", msg)


if __name__ == "__main__":
    unittest.main()
