"""【使用者】2026-12-01: Codex review blocks only on implementation defects;
`test-gap` findings are recorded and shown but never block (AC-109..AC-112)."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from auto_skills_fetcher.verify import engine, gates, review
from auto_skills_fetcher.verify import init as verify_init
from auto_skills_fetcher.verify.config import load_config
from auto_skills_fetcher.verify.hashing import feature_hash
from auto_skills_fetcher.verify.receipts import append_entry, compute_status, read_entries
from auto_skills_fetcher.verify.ruling import rounds_from_entries
from auto_skills_fetcher.verify.spec import load_specs

SPEC = "---\nfeature: calc\npaths: [calc.py]\n---\n- [AC-calc-1] add adds\n"
DEFECT = {"kind": "defect", "file": "calc.py", "line": 2, "issue": "add subtracts", "why": "add(1, 2) == -1"}
GAP = {"kind": "test-gap", "file": "tests/test_calc.py", "line": 4, "issue": "only one input checked",
       "why": "add verified correct; a constant-returning add would pass"}


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True,
                          check=True).stdout


def payload(verdict: str, blocking: list, non_blocking: list | None = None) -> dict:
    return {"verdict": verdict, "blocking": blocking, "non_blocking": non_blocking or [],
            "proposed_tests": [], "disputes_resolved": []}


class FakeCodex:
    def __init__(self, data: dict):
        self.data = data
        self.calls = 0

    def __call__(self, cmd, **kwargs):
        self.calls += 1
        Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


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
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")
        self.spec = load_specs(self.root)[0]

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def config(self, text: str) -> None:
        (self.root / ".verify" / "config.yaml").write_text(text)

    def run_review(self, data: dict) -> dict:
        return engine.review(self.root, "calc", runner=FakeCodex(data))

    def latest_review(self) -> dict:
        return [e["data"] for e in read_entries(self.root, "calc") if e["kind"] == "review"][-1]

    def write_green(self, review_data: dict) -> str:
        case = {"name": "test_ac_calc_1", "classname": "tests.test_calc", "status": "passed", "ac_ids": ["AC-calc-1"]}
        t = self.root / "tests" / "test_calc.py"  # where the recorded case lives (AC-132)
        if not t.exists():
            t.parent.mkdir(exist_ok=True)
            t.write_text("def test_ac_calc_1():\n    pass\n")
        th = feature_hash(self.root, load_config(self.root), self.spec, green_cases=[case])
        common = {"snapshot": "0" * 40, "log_sha256": "0" * 64}
        append_entry(self.root, "calc", "red", {**common, "ac_ids": ["AC-calc-1"], "test_files_hash": "t",
                                                "impl_hash": "i", "cases": [{**case, "status": "failed"}]})
        append_entry(self.root, "calc", "green", {**common, "cases": [case], "test_files_hash": "t", "tree_hash": th})
        append_entry(self.root, "calc", "mutation", {"score": 1.0, "total": 2, "killed": 2, "survived": 0,
                                                     "unsupported": [], "tree_hash": th})
        append_entry(self.root, "calc", "selfcheck", {"ok": True, "items": [], "tree_hash": th})
        append_entry(self.root, "calc", "review", {**review_data, "round": 1, "tree_hash": th})
        return th


# ---------------------------------------------------------------- AC-109


class FindingKindTest(_Repo):
    def test_ac_verify_engine_109_defect_blocks(self) -> None:
        r = review.run_codex_review(self.root, self.spec, runner=FakeCodex(payload("blocked", [DEFECT, GAP])),
                                    round_no=1)
        self.assertEqual(r["verdict"], "blocked")
        self.assertEqual([b["kind"] for b in r["blocking"]], ["defect"])
        self.assertEqual([n["kind"] for n in r["non_blocking"]], ["test-gap"])
        self.assertEqual(r["test_gaps"], 1)
        res = self.run_review(payload("blocked", [DEFECT]))
        self.assertFalse(res["ok"])
        self.assertEqual(self.latest_review()["verdict"], "blocked")

    def test_ac_verify_engine_109_test_gap_only_passes_and_is_recorded(self) -> None:
        for verdict in ("blocked", "pass"):
            r = review.run_codex_review(self.root, self.spec, runner=FakeCodex(payload(verdict, [GAP])), round_no=1)
            self.assertEqual(r["verdict"], "pass", verdict)
            self.assertEqual(r["blocking"], [])
            self.assertEqual(r["non_blocking"][0]["kind"], "test-gap")
            self.assertEqual(r["non_blocking"][0]["issue"], GAP["issue"])
        res = self.run_review(payload("blocked", [GAP], [{**GAP, "issue": "second gap"}]))
        self.assertTrue(res["ok"], res)
        rec = self.latest_review()
        self.assertEqual(rec["verdict"], "pass")
        self.assertEqual(rec["blocking"], [])
        self.assertEqual([n["kind"] for n in rec["non_blocking"]], ["test-gap", "test-gap"])
        st = compute_status(self.root, self.spec, "h")
        self.assertEqual(st.review, "pass")
        self.assertEqual(st.test_gaps, 2)
        # A test-gap-only review is a passing review: the round budget restarts.
        self.assertEqual(rounds_from_entries(read_entries(self.root, "calc"), 3), (0, 3))

    def test_ac_verify_engine_109_unknown_or_missing_kind_is_defect(self) -> None:
        for issue in ({k: v for k, v in GAP.items() if k != "kind"}, {**GAP, "kind": "nit"},
                      {**GAP, "kind": "TEST-GAP"}, {**GAP, "kind": None}, "plain string issue"):
            r = review.run_codex_review(self.root, self.spec, runner=FakeCodex(payload("pass", [issue])), round_no=1)
            self.assertEqual(r["verdict"], "blocked", issue)
            self.assertEqual([b["kind"] for b in r["blocking"]], ["defect"], issue)
        # A bare "blocked" verdict with no findings stays blocked.
        r = review.run_codex_review(self.root, self.spec, runner=FakeCodex(payload("blocked", [])), round_no=1)
        self.assertEqual(r["verdict"], "blocked")

    def test_ac_verify_engine_109_schema_and_prompt_define_kinds(self) -> None:
        issue = review.REVIEW_SCHEMA["properties"]["blocking"]["items"]
        self.assertIn("kind", issue["required"])
        self.assertEqual(issue["properties"]["kind"]["enum"][:2], ["defect", "test-gap"])  # AC-116 adds hardening
        prompt = review.build_prompt("spec", "diff", "tests", "status", [])
        for phrase in ("`defect`", "`test-gap`", "目前的實作", "檢查過目前的行為是正確的", "不確定時一律標 `defect`"):
            self.assertIn(phrase, prompt)


# ---------------------------------------------------------------- AC-110


class BlockOnTestGapsConfigTest(_Repo):
    def test_ac_verify_engine_110_config_true_blocks_test_gaps(self) -> None:
        self.assertIs(load_config(self.root).review_block_on_test_gaps, False)
        self.config("codex:\n  block_on_test_gaps: true\n")
        self.assertIs(load_config(self.root).review_block_on_test_gaps, True)
        res = self.run_review(payload("blocked", [GAP]))
        self.assertFalse(res["ok"])
        rec = self.latest_review()
        self.assertEqual(rec["verdict"], "blocked")
        self.assertEqual([b["kind"] for b in rec["blocking"]], ["test-gap"])
        r = review.run_codex_review(self.root, self.spec, runner=FakeCodex(payload("pass", [GAP])), round_no=1,
                                    block_on_test_gaps=True)
        self.assertEqual(r["verdict"], "blocked")

    def test_ac_verify_engine_110_config_must_be_bool_and_init_writes_it(self) -> None:
        for bad in ("'no'", "1", "[]", "{}"):
            self.config(f"codex:\n  block_on_test_gaps: {bad}\n")
            with self.assertRaises(ValueError, msg=bad):
                load_config(self.root)
        self.config("codex:\n  block_on_test_gaps: false\n")
        self.assertIs(load_config(self.root).review_block_on_test_gaps, False)
        (self.root / ".verify" / "config.yaml").unlink()
        doc = yaml.safe_load(verify_init._config_yaml(self.root))
        self.assertIs(doc["codex"]["block_on_test_gaps"], False)


# ---------------------------------------------------------------- AC-111


class TestGapStatusTest(_Repo):
    def test_ac_verify_engine_111_status_shows_test_gap_count_and_stays_green(self) -> None:
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a\n")
        self.write_green({"verdict": "pass", "blocking": [], "non_blocking": [GAP, {**GAP, "issue": "x"}],
                          "test_gaps": 2})
        st = engine.status(self.root)[0]
        self.assertTrue(st.green, st.gaps)
        self.assertEqual(st.test_gaps, 2)
        line = engine.summary_line(st)
        self.assertIn("測試可加強 2 項，不阻擋", line)
        ok, msg = gates.gate(self.root, "stop")
        self.assertTrue(ok, msg)
        _git(self.root, "add", "-A")
        ok, msg = gates.gate(self.root, "precommit")
        self.assertTrue(ok, msg)

    def test_ac_verify_engine_111_no_test_gaps_no_note(self) -> None:
        self.write_green({"verdict": "pass", "blocking": [], "non_blocking": []})
        st = engine.status(self.root)[0]
        self.assertEqual(st.test_gaps, 0)
        self.assertNotIn("測試可加強", engine.summary_line(st))


# ---------------------------------------------------------------- AC-112


class CompactStopMessageTest(_Repo):
    def test_ac_verify_engine_112_stop_message_is_one_line_per_feature(self) -> None:
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a\n")
        self.write_green({"verdict": "blocked", "blocking": [DEFECT, {**DEFECT, "issue": "b"}], "non_blocking": []})
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a + 0\n")  # stales everything
        ok, msg = gates.gate(self.root, "stop")
        self.assertFalse(ok, msg)
        lines = [ln for ln in msg.splitlines() if ln.startswith("- ")]
        self.assertEqual(lines, ["- calc：Codex 審查擋下 2 項；需重跑：綠燈、突變、自我檢查、Codex 審查"], msg)
        self.assertNotIn("AC-calc-1=", msg)
        self.assertNotIn("    · ", msg)
        self.assertIn("verify status", msg)
        # pre-commit keeps the detailed listing.
        _git(self.root, "add", "-A")
        ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok)
        self.assertIn("AC-calc-1=", msg)

    def test_ac_verify_engine_112_unmet_acs_are_counted_not_listed(self) -> None:
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a\n")
        ok, msg = gates.gate(self.root, "stop")
        self.assertFalse(ok)
        self.assertIn("- calc：1 條 AC 未通過；缺少自我檢查；缺少突變測試；缺少 Codex 審查", msg)
        self.assertNotIn("AC-calc-1", msg)


if __name__ == "__main__":
    unittest.main()
