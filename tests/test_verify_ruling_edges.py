"""Edge cases for verify/ruling.py output and code format (no AC ids on purpose:
these extend coverage without touching the AC test files' red hash)."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import ruling, state
from auto_skills_fetcher.verify.receipts import append_entry
from test_verify_ruling import CAP, CAP_CONFIG, SPEC, FakeTTY


class RulingEdgeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(SPEC, encoding="utf-8")
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / "config.yaml").write_text(CAP_CONFIG, encoding="utf-8")
        # Rounds come from receipts: three blocked reviews with no items listed.
        for n in range(1, CAP + 1):
            append_entry(self.root, "calc", "review", {
                "verdict": "blocked", "round": n, "tree_hash": "x", "non_blocking": [], "blocking": [],
            })

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_grant(self, typed: str = "nope\n") -> tuple[int, str]:
        out = FakeTTY()
        rc = ruling.grant_round(self.root, "calc", reason="r", stdin=FakeTTY(typed),
                                stdout=out, make_code=lambda: "AB12CD")
        return rc, out.getvalue()

    def review(self, blocking: list) -> None:
        append_entry(self.root, "calc", "review", {
            "verdict": "blocked", "round": 3, "tree_hash": "x", "non_blocking": [], "blocking": blocking,
        })

    def test_code_is_six_unambiguous_chars(self) -> None:
        for _ in range(50):
            code = ruling.make_code()
            self.assertEqual(len(code), 6)
            self.assertTrue(set(code) <= set(ruling._ALPHABET))
        self.assertFalse(set("0O1I") & set(ruling._ALPHABET))

    def test_no_review_entry_says_no_record(self) -> None:
        _, out = self.run_grant()
        self.assertIn("（沒有紀錄）", out)

    def test_corrupt_receipts_refuse_without_code(self) -> None:
        (self.root / ".verify" / "receipts" / "calc.jsonl").write_text("not json\n", encoding="utf-8")
        rc, out = self.run_grant("AB12CD\n")
        self.assertEqual(rc, 1)
        self.assertNotIn("AB12CD", out)
        self.assertIn("收據", out)

    def test_refusal_message_shows_used_and_allowed(self) -> None:
        d = self.root / ".verify" / "receipts" / "calc.jsonl"
        d.unlink()
        append_entry(self.root, "calc", "review", {
            "verdict": "blocked", "round": 1, "tree_hash": "x", "non_blocking": [], "blocking": [],
        })
        rc, out = self.run_grant()
        self.assertEqual(rc, 1)
        self.assertIn("1/3", out)

    def test_exhausted_message_shows_used_and_allowed(self) -> None:
        _, out = self.run_grant()
        self.assertIn("3/3", out)

    def test_blocking_items_numbered_with_location_and_plain_strings(self) -> None:
        self.review([{"issue": "bad add", "file": "calc.py"}, {"issue": "no file"}, "plain text item"])
        _, out = self.run_grant()
        self.assertIn("  1. bad add（calc.py）", out)
        self.assertIn("  2. no file\n", out)
        self.assertIn("  3. plain text item", out)
        self.assertNotIn("（沒有紀錄）", out)

    def test_latest_review_wins(self) -> None:
        self.review(["old issue"])
        self.review(["new issue"])
        _, out = self.run_grant()
        self.assertIn("new issue", out)
        self.assertNotIn("old issue", out)

    def test_write_error_with_unreadable_receipts_grants_nothing(self) -> None:
        def corrupt_then_fail(*a, **k):
            (self.root / ".verify" / "receipts" / "calc.jsonl").write_text("not json\n", encoding="utf-8")
            raise OSError("disk full")

        with mock.patch.object(ruling, "append_entry", side_effect=corrupt_then_fail):
            rc, out = self.run_grant("AB12CD\n")
        self.assertEqual(rc, 1)
        self.assertIn("disk full", out)
        self.assertIn("未做任何變更", out)
        self.assertFalse((self.root / state.STATE_FILE).exists())

    def test_rounds_from_entries_ignores_non_dict_data(self) -> None:
        entries = [{"kind": "review", "data": None}, {"kind": "ruling", "data": "x"},
                   {"kind": "review", "data": {"verdict": "pass", "blocking": None}},
                   {"kind": "review", "data": {"verdict": "blocked"}}]
        self.assertEqual(ruling.rounds_from_entries(entries, CAP), (1, CAP))
        self.assertEqual(ruling.rounds_from_entries(entries, None), (1, None))

    def test_last_blocking_without_review_is_empty(self) -> None:
        self.assertEqual(ruling._last_blocking([]), [])
        self.assertEqual(ruling._last_blocking([{"kind": "ruling", "data": {}}]), [])
        self.assertEqual(ruling._last_blocking([{"kind": "review", "data": {"blocking": ["a"]}}]), ["a"])

    def test_rounds_from_entries_grants_and_pass_with_cap(self) -> None:
        grant = {"kind": "ruling", "data": {"action": "grant-round"}}
        blocked = {"kind": "review", "data": {"verdict": "blocked", "blocking": ["x"]}}
        passed = {"kind": "review", "data": {"verdict": "pass", "blocking": []}}
        self.assertEqual(ruling.rounds_from_entries([], 5), (0, 5))
        self.assertEqual(ruling.rounds_from_entries([blocked, grant, grant], 2), (1, 4))
        self.assertEqual(ruling.rounds_from_entries([blocked, grant, passed, blocked], 2), (1, 2))
        self.assertEqual(ruling.rounds_from_entries([blocked, grant, passed, blocked], None), (1, None))
        self.assertEqual(ruling.rounds_from_entries([grant, blocked, grant], None), (1, None))

    def test_no_cap_message_names_config_key(self) -> None:
        (self.root / ".verify" / "config.yaml").write_text("codex:\n  model: null\n", encoding="utf-8")
        rc, out = self.run_grant("AB12CD\n")
        self.assertEqual(rc, 1)
        self.assertIn("codex.max_rounds", out)
        self.assertIn("calc", out)
        self.assertNotIn("確認碼", out)

    def test_bad_config_refuses_without_code(self) -> None:
        (self.root / ".verify" / "config.yaml").write_text("codex:\n  max_rounds: 0\n", encoding="utf-8")
        rc, out = self.run_grant("AB12CD\n")
        self.assertEqual(rc, 1)
        self.assertNotIn("AB12CD", out)
        self.assertIn("max_rounds", out)
        self.assertNotIn("確認碼", out)

    def test_configured_cap_of_two_is_used(self) -> None:
        (self.root / ".verify" / "config.yaml").write_text("codex:\n  max_rounds: 2\n", encoding="utf-8")
        _, out = self.run_grant()
        self.assertIn("3/2", out)

if __name__ == "__main__":
    unittest.main()
