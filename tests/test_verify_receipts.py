from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from auto_skills_fetcher.verify import receipts
from auto_skills_fetcher.verify.receipts import (
    FeatureStatus,
    append_entry,
    compute_status,
    read_entries,
    verify_chain,
)
from auto_skills_fetcher.verify.spec import AC, Spec

TREE = "t" * 64
TFH = "a" * 64


def _spec(*acs: AC) -> Spec:
    return Spec(feature="login", paths=["src/**"], acs=list(acs))


def _case(name: str, status: str, *ac_ids: str) -> dict:
    return {"name": name, "classname": "tests.test_login", "status": status, "ac_ids": list(ac_ids)}


def _red(root: Path, ac_ids: list[str], cases: list[dict], tfh: str = TFH) -> None:
    append_entry(root, "login", "red", {
        "ac_ids": ac_ids, "test_files_hash": tfh, "impl_hash": "i" * 64,
        "snapshot": "c" * 40, "log_sha256": "l" * 64, "cases": cases,
    })


def _green(root: Path, cases: list[dict], tfh: str = TFH, tree: str = TREE) -> None:
    append_entry(root, "login", "green", {
        "cases": cases, "test_files_hash": tfh, "tree_hash": tree,
        "snapshot": "c" * 40, "log_sha256": "l" * 64,
    })


def _mutation(root: Path, score: float | None = 0.9, tree: str = TREE) -> None:
    append_entry(root, "login", "mutation", {
        "score": score, "total": 10, "killed": 9, "survived": 1, "unsupported": [], "tree_hash": tree,
    })


def _selfcheck(root: Path, ok: bool = True, tree: str = TREE) -> None:
    items = [{"name": "full-suite", "ok": ok, "detail": ""}]
    append_entry(root, "login", "selfcheck", {"ok": ok, "items": items, "tree_hash": tree})


def _review(root: Path, blocking: list | None = None, tree: str = TREE, rnd: int = 1) -> None:
    blocking = blocking or []
    append_entry(root, "login", "review", {
        "verdict": "blocked" if blocking else "pass", "blocking": blocking,
        "non_blocking": [], "round": rnd, "tree_hash": tree,
    })


def _all_green(root: Path) -> None:
    _red(root, ["AC-login-1"], [_case("test_ac_login_1", "failed", "AC-login-1")])
    _green(root, [_case("test_ac_login_1", "passed", "AC-login-1")])
    _mutation(root)
    _selfcheck(root)
    _review(root)


class ReceiptsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "tests").mkdir()  # the test file the recorded cases live in (AC-132)
        (self.root / "tests" / "test_login.py").write_text("def test_ac_login_1():\n    pass\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ------------------------------------------------------------ chain

    def test_chain_valid_then_tamper_detected(self) -> None:
        e1 = append_entry(self.root, "login", "claim", {
            "ac_id": "AC-login-1", "kind": "test", "ok": True, "detail": "", "log_sha256": "l" * 64,
        })
        e2 = append_entry(self.root, "login", "selfcheck", {"ok": True, "items": [], "tree_hash": TREE})
        self.assertEqual(e1["prev"], "0" * 64)
        self.assertEqual(e2["prev"], e1["hash"])
        self.assertEqual([e["seq"] for e in read_entries(self.root, "login")], [e1["seq"], e2["seq"]])
        self.assertTrue(verify_chain(self.root, "login"))
        self.assertTrue(verify_chain(self.root, "nothing-here"))

        path = self.root / ".verify" / "receipts" / "login.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        first = json.loads(lines[0])
        first["data"]["ok"] = False  # forge a single field, keep the stored hash
        lines[0] = json.dumps(first)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertFalse(verify_chain(self.root, "login"))

        spec = _spec(AC("AC-login-1", "x"), AC("AC-login-2", "y"))
        st = compute_status(self.root, spec, TREE)
        self.assertEqual(st.acs, {"AC-login-1": "tampered", "AC-login-2": "tampered"})
        self.assertFalse(st.green)
        self.assertTrue(any("竄改" in g for g in st.gaps))

    def test_chain_detects_recomputed_hash_and_garbage(self) -> None:
        _all_green(self.root)
        path = self.root / ".verify" / "receipts" / "login.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        # Rewrite an entry AND recompute its own hash: the next entry's prev breaks.
        e = json.loads(lines[1])
        e["data"]["tree_hash"] = "z" * 64
        body = {k: v for k, v in e.items() if k != "hash"}
        e["hash"] = receipts.entry_hash(body)
        lines[1] = json.dumps(e)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertFalse(verify_chain(self.root, "login"))

        path.write_text("not json\n", encoding="utf-8")
        self.assertFalse(verify_chain(self.root, "login"))

    def test_append_rejects_bad_kind_feature_and_missing_fields(self) -> None:
        with self.assertRaises(ValueError):
            append_entry(self.root, "login", "pass", {})
        with self.assertRaises(ValueError):
            append_entry(self.root, "../evil", "override", {"tampered": False, "reason": "x"})
        with self.assertRaises(ValueError):
            append_entry(self.root, "login", "green", {"cases": []})  # missing fields
        self.assertFalse((self.root / ".verify" / "receipts" / "login.jsonl").exists())

    # ------------------------------------------------------------ status

    def test_status_no_test_no_red_fail_pass(self) -> None:
        spec = _spec(AC("AC-login-1", "a"), AC("AC-login-2", "b"), AC("AC-login-3", "c"),
                     AC("AC-login-4", "d"), AC("AC-login-5", "legacy", legacy=True))

        # Nothing recorded yet: every AC lacks a test.
        st = compute_status(self.root, spec, TREE)
        self.assertEqual(set(st.acs.values()), {"no-test"})
        self.assertIsInstance(st, FeatureStatus)

        # AC-1: red then green  -> pass
        # AC-2: red, but green fails -> fail
        # AC-3: test only seen in green, never red -> no-red
        # AC-4: red recorded, then the test files changed before green -> no-red
        # AC-5: legacy, no red needed -> pass
        _red(self.root, ["AC-login-1", "AC-login-2"], [
            _case("test_ac_login_1", "failed", "AC-login-1"),
            _case("test_ac_login_2", "failed", "AC-login-2"),
        ])
        _red(self.root, ["AC-login-4"], [_case("test_ac_login_4", "failed", "AC-login-4")], tfh="b" * 64)
        _green(self.root, [
            _case("test_ac_login_1", "passed", "AC-login-1"),
            _case("test_ac_login_2", "failed", "AC-login-2"),
            _case("test_ac_login_3", "passed", "AC-login-3"),
            _case("test_ac_login_4", "passed", "AC-login-4"),
            _case("test_ac_login_5", "passed", "AC-login-5"),
        ])
        st = compute_status(self.root, spec, TREE)
        self.assertEqual(st.acs, {
            "AC-login-1": "pass",
            "AC-login-2": "fail",
            "AC-login-3": "no-red",
            "AC-login-4": "no-red",
            "AC-login-5": "pass",
        })
        self.assertFalse(st.green)
        self.assertTrue(any("AC-login-2" in g for g in st.gaps))
        self.assertTrue(any("AC-login-3" in g and "紅燈" in g for g in st.gaps))

    def test_ac_without_case_in_latest_green_fails(self) -> None:
        spec = _spec(AC("AC-login-1", "a"))
        _red(self.root, ["AC-login-1"], [_case("t1", "failed", "AC-login-1")])
        st = compute_status(self.root, spec, TREE)
        self.assertEqual(st.acs["AC-login-1"], "fail")  # red but never green
        _green(self.root, [_case("other", "passed")])
        st = compute_status(self.root, spec, TREE)
        self.assertEqual(st.acs["AC-login-1"], "fail")  # latest green has no case for it

    def test_all_green(self) -> None:
        _all_green(self.root)
        st = compute_status(self.root, _spec(AC("AC-login-1", "a")), TREE)
        self.assertEqual(st.acs, {"AC-login-1": "pass"})
        self.assertTrue(st.green, st.gaps)
        self.assertEqual(st.gaps, [])
        self.assertEqual(st.review, "pass")
        self.assertEqual(st.mutation_score, 0.9)
        self.assertEqual(st.tree_hash, TREE)

    def test_green_requires_matching_tree_hash(self) -> None:
        _all_green(self.root)
        spec = _spec(AC("AC-login-1", "a"))
        st = compute_status(self.root, spec, "x" * 64)
        self.assertEqual(st.acs, {"AC-login-1": "pass"})
        self.assertFalse(st.green)
        self.assertTrue(any("樹雜湊" in g for g in st.gaps))

        # Only the review is stale.
        _review(self.root, tree="old" + "0" * 61, rnd=2)
        st = compute_status(self.root, spec, TREE)
        self.assertFalse(st.green)
        self.assertTrue(any("審查" in g for g in st.gaps))

    def test_mutation_selfcheck_review_required(self) -> None:
        spec = _spec(AC("AC-login-1", "a"))
        _red(self.root, ["AC-login-1"], [_case("t1", "failed", "AC-login-1")])
        _green(self.root, [_case("t1", "passed", "AC-login-1")])
        st = compute_status(self.root, spec, TREE)
        self.assertFalse(st.green)
        self.assertEqual(st.review, "missing")
        self.assertIsNone(st.mutation_score)
        joined = "\n".join(st.gaps)
        self.assertIn("突變", joined)
        self.assertIn("自我檢查", joined)
        self.assertIn("審查", joined)

        _mutation(self.root, score=0.7)
        _selfcheck(self.root, ok=False)
        _review(self.root)
        st = compute_status(self.root, spec, TREE)
        self.assertFalse(st.green)
        self.assertEqual(st.mutation_score, 0.7)
        st_low = compute_status(self.root, spec, TREE, threshold=0.6)
        self.assertFalse(st_low.green)  # selfcheck still failing
        _selfcheck(self.root, ok=True)
        self.assertTrue(compute_status(self.root, spec, TREE, threshold=0.6).green)
        self.assertFalse(compute_status(self.root, spec, TREE).green)  # 0.7 < 0.8 default

    def test_review_blocking_blocks(self) -> None:
        _all_green(self.root)
        spec = _spec(AC("AC-login-1", "a"), AC("AC-login-2", "b", legacy=True))
        _green(self.root, [
            _case("test_ac_login_1", "passed", "AC-login-1"),
            _case("test_ac_login_2", "passed", "AC-login-2"),
        ])
        _review(self.root, blocking=[{"file": "src/login.py", "line": 3, "issue": "SQL injection"}], rnd=2)
        st = compute_status(self.root, spec, TREE)
        self.assertEqual(st.acs, {"AC-login-1": "review-blocked", "AC-login-2": "review-blocked"})
        self.assertEqual(st.review, "blocked")
        self.assertFalse(st.green)
        self.assertTrue(any("審查" in g for g in st.gaps))

        _review(self.root, rnd=3)  # a later clean round clears it
        st = compute_status(self.root, spec, TREE)
        self.assertEqual(st.review, "pass")
        self.assertTrue(st.green, st.gaps)

    def test_failed_claim_and_override(self) -> None:
        _all_green(self.root)
        spec = _spec(AC("AC-login-1", "a"))
        append_entry(self.root, "login", "claim", {
            "ac_id": "AC-login-1", "kind": "command", "ok": False, "detail": "exit 1", "log_sha256": "l" * 64,
        })
        st = compute_status(self.root, spec, TREE)
        self.assertEqual(st.acs["AC-login-1"], "fail")
        self.assertFalse(st.green)

        append_entry(self.root, "login", "claim", {
            "ac_id": "AC-login-1", "kind": "command", "ok": True, "detail": "", "log_sha256": "l" * 64,
        })
        self.assertTrue(compute_status(self.root, spec, TREE).green)

        append_entry(self.root, "login", "override", {"tampered": True, "reason": "抽查重驗結果與收據不符"})
        st = compute_status(self.root, spec, TREE)
        self.assertEqual(st.acs["AC-login-1"], "tampered")
        self.assertFalse(st.green)

        append_entry(self.root, "login", "override", {"tampered": False, "reason": "使用者重新核准"})
        self.assertTrue(compute_status(self.root, spec, TREE).green)


if __name__ == "__main__":
    unittest.main()
