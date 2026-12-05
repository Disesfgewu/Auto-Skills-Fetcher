from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import engine, ruling, state
from auto_skills_fetcher.verify.receipts import append_entry, compute_status, read_entries, verify_chain
from auto_skills_fetcher.verify.spec import load_specs

# These tests run with a configured cap of 3 rounds (`codex.max_rounds: 3`);
# without one, rounds are unlimited (AC-verify-ruling-14).
CAP = 3
CAP_CONFIG = f"codex:\n  max_rounds: {CAP}\n"

SPEC = (
    "---\nfeature: calc\npaths: [calc.py]\n---\n"
    "- [AC-calc-1] add works\n"
)



@contextlib.contextmanager
def denied(*dirs: Path):
    """Simulate unreadable directories deterministically (any user, incl.
    root): stat/listdir/scandir/open of anything at or below `dirs` raise
    PermissionError -- so `Path.exists()` reports False, as on a real 000 dir."""
    prefixes = [str(Path(d)) for d in dirs]

    def hit(p) -> bool:
        try:
            s = os.fsdecode(os.fspath(p))
        except TypeError:
            return False
        return any(s == x or s.startswith(x + os.sep) for x in prefixes)

    def wrap(fn):
        def guarded(p=".", *a, **k):
            if hit(p):
                raise PermissionError(13, "Permission denied", os.fsdecode(os.fspath(p)))
            return fn(p, *a, **k)
        return guarded

    patches = {n: wrap(getattr(os, n)) for n in ("stat", "lstat", "listdir", "scandir")}
    with mock.patch.multiple(os, **patches), mock.patch("io.open", wrap(io.open)), \
            mock.patch("builtins.open", wrap(io.open)):
        yield


class FakeTTY(io.StringIO):
    def __init__(self, text: str = "", tty: bool = True):
        super().__init__(text)
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


class _Repo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(SPEC, encoding="utf-8")
        (self.root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / "config.yaml").write_text(CAP_CONFIG, encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def review_entry(self, rnd: int, verdict: str = "blocked", issue: str = "off-by-one in add") -> None:
        append_entry(self.root, "calc", "review", {
            "verdict": verdict, "round": rnd, "tree_hash": "x", "non_blocking": [],
            "blocking": [] if verdict == "pass" else [{"issue": issue, "file": "calc.py"}],
        })

    def exhaust(self) -> None:
        for n in range(1, CAP + 1):
            self.review_entry(n)

    def rounds(self) -> tuple[int, int]:
        return ruling.review_rounds(self.root, "calc", CAP)

    def state_file(self) -> Path:
        return self.root / state.STATE_FILE

    def grant(self, typed: str, *, stdin_tty=True, stdout_tty=True, code="AB12CD", feature="calc"):
        out = FakeTTY(tty=stdout_tty)
        rc = ruling.grant_round(
            self.root, feature, reason="fixed after round 3",
            stdin=FakeTTY(typed, tty=stdin_tty), stdout=out, make_code=lambda: code,
        )
        return rc, out.getvalue()


class GrantRoundTest(_Repo):
    def test_ac_verify_ruling_1_refuses_without_tty(self) -> None:
        self.exhaust()
        before = read_entries(self.root, "calc")
        for kw in ({"stdin_tty": False}, {"stdout_tty": False}):
            rc, out = self.grant("AB12CD\n", **kw)
            self.assertEqual(rc, 2)
            self.assertNotIn("AB12CD", out)
        self.assertEqual(self.rounds(), (3, 3))
        self.assertEqual(read_entries(self.root, "calc"), before)
        self.assertFalse(self.state_file().exists())

    def test_ac_verify_ruling_2_wrong_code_changes_nothing(self) -> None:
        self.exhaust()
        before = read_entries(self.root, "calc")
        for typed in ("ZZZZZZ\n", "\n", ""):
            rc, out = self.grant(typed)
            self.assertEqual(rc, 1)
            self.assertIn("AB12CD", out)
        self.assertEqual(self.rounds(), (3, 3))
        self.assertEqual(read_entries(self.root, "calc"), before)
        self.assertFalse(self.state_file().exists())

    def test_ac_verify_ruling_3_correct_code_grants_exactly_one_round(self) -> None:
        self.exhaust()
        self.assertEqual(self.rounds(), (3, 3))
        rc, _ = self.grant("  ab12cd \n")
        self.assertEqual(rc, 0)
        self.assertEqual(self.rounds(), (3, 4))
        # The receipt is the only write: state.json is never touched.
        self.assertFalse(self.state_file().exists())

    def test_ac_verify_ruling_3_grant_allows_exactly_one_more_review(self) -> None:
        self.exhaust()
        calls: list = []

        def codex(cmd, **kwargs):
            cmd = list(cmd)
            calls.append(cmd)
            Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps({
                "verdict": "blocked", "blocking": [{"issue": "still wrong"}], "non_blocking": [],
                "proposed_tests": [], "disputes_resolved": [],
            }), encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        refused = engine.review(self.root, "calc", runner=codex)
        self.assertFalse(refused["ok"])
        self.assertEqual(calls, [])
        self.assertEqual(self.grant("AB12CD\n")[0], 0)
        ran = engine.review(self.root, "calc", runner=codex)
        self.assertEqual(len(calls), 1)
        self.assertEqual(ran.get("round"), CAP + 1)
        self.assertEqual(ran.get("verdict"), "blocked")
        self.assertEqual(self.rounds(), (4, 4))
        again = engine.review(self.root, "calc", runner=codex)
        self.assertFalse(again["ok"])
        self.assertIn("grant-round", again["error"])
        self.assertEqual(len(calls), 1)

    def test_ac_verify_ruling_4_receipt_failure_grants_nothing(self) -> None:
        self.exhaust()
        before = read_entries(self.root, "calc")
        with mock.patch.object(ruling, "append_entry", side_effect=OSError("disk full")):
            rc, out = self.grant("AB12CD\n")
        self.assertEqual(rc, 1)
        self.assertIn("disk full", out)
        self.assertEqual(self.rounds(), (3, 3))
        self.assertEqual(read_entries(self.root, "calc"), before)
        self.assertFalse(self.state_file().exists())

    def test_ac_verify_ruling_3_write_error_after_receipt_landed_keeps_grant(self) -> None:
        self.exhaust()
        real = ruling.append_entry

        def landed_then_fsync_fails(*a, **k):
            real(*a, **k)
            raise OSError("fsync failed")

        with mock.patch.object(ruling, "append_entry", side_effect=landed_then_fsync_fails):
            rc, out = self.grant("AB12CD\n")
        self.assertEqual(rc, 0)
        self.assertEqual(self.rounds(), (3, 4))
        self.assertEqual(read_entries(self.root, "calc")[-1]["kind"], "ruling")
        self.assertIn("fsync failed", out)

    def test_ac_verify_ruling_3_unwritable_state_file_does_not_matter(self) -> None:
        # Double fault of the old two-write design: state.json unwritable and
        # the receipt write erroring. Only the receipt counts now.
        self.exhaust()
        self.state_file().parent.mkdir(parents=True, exist_ok=True)
        self.state_file().mkdir()  # any write to state.json fails
        rc, _ = self.grant("AB12CD\n")
        self.assertEqual(rc, 0)
        self.assertEqual(self.rounds(), (3, 4))
        self.assertTrue(self.state_file().is_dir())

    def test_ac_verify_ruling_4_appends_ruling_receipt(self) -> None:
        self.exhaust()
        self.grant("AB12CD\n")
        last = read_entries(self.root, "calc")[-1]
        self.assertEqual(last["kind"], "ruling")
        self.assertEqual(last["data"], {
            "action": "grant-round", "reason": "fixed after round 3", "rounds_before": 3,
        })
        self.assertTrue(verify_chain(self.root, "calc"))

    def test_ac_verify_ruling_5_refuses_when_rounds_remain(self) -> None:
        self.review_entry(1)
        before = read_entries(self.root, "calc")
        rc, out = self.grant("AB12CD\n")
        self.assertEqual(rc, 1)
        self.assertNotIn("AB12CD", out)
        self.assertEqual(self.rounds(), (1, 3))
        self.assertEqual(read_entries(self.root, "calc"), before)
        # A granted round not yet used: still nothing to rule on.
        self.review_entry(2)
        self.review_entry(3)
        self.assertEqual(self.grant("AB12CD\n")[0], 0)
        rc, out = self.grant("AB12CD\n")
        self.assertEqual(rc, 1)
        self.assertNotIn("AB12CD", out)
        self.assertEqual(self.rounds(), (3, 4))

    def test_ac_verify_ruling_6_unknown_feature(self) -> None:
        rc, _ = self.grant("AB12CD\n", feature="nope")
        self.assertEqual(rc, 2)

    def test_ac_verify_ruling_7_ruling_does_not_change_status(self) -> None:
        self.exhaust()
        spec = load_specs(self.root)[0]
        before = compute_status(self.root, spec, "x")
        self.grant("AB12CD\n")
        after = compute_status(self.root, spec, "x")
        self.assertEqual(after.acs, before.acs)
        self.assertEqual(after.green, before.green)
        self.assertFalse(after.green)
        self.assertEqual(after.gaps, before.gaps)

    def test_ac_verify_ruling_8_codes_are_random(self) -> None:
        a, b = ruling.make_code(), ruling.make_code()
        self.assertGreaterEqual(len(a), 6)
        self.assertNotEqual(a, b)
        picks = iter("QWERTY")
        with mock.patch.object(ruling.secrets, "choice", side_effect=lambda seq: next(picks)) as ch:
            self.assertEqual(ruling.make_code(), "QWERTY")
        self.assertEqual(ch.call_count, 6)

    def test_ac_verify_ruling_11_shows_last_blocking_items(self) -> None:
        self.exhaust()
        _, out = self.grant("nope\n")
        self.assertIn("off-by-one in add", out)
        self.assertLess(out.index("off-by-one in add"), out.index("AB12CD"))


class ReceiptRoundsTest(_Repo):
    def test_ac_verify_ruling_12_rounds_derived_from_receipts_since_last_pass(self) -> None:
        self.assertEqual(self.rounds(), (0, CAP))
        self.exhaust()
        self.assertEqual(self.grant("AB12CD\n")[0], 0)
        self.review_entry(4)
        self.assertEqual(self.rounds(), (4, 4))
        # A passing review (no blocking) starts a fresh budget: older reviews
        # and rulings no longer count.
        self.review_entry(5, verdict="pass")
        self.assertEqual(self.rounds(), (0, 3))
        self.review_entry(1)
        self.assertEqual(self.rounds(), (1, 3))
        # "pass" that still lists blocking items is not a passing review.
        append_entry(self.root, "calc", "review", {
            "verdict": "pass", "round": 2, "tree_hash": "x", "non_blocking": [],
            "blocking": [{"issue": "x"}],
        })
        self.assertEqual(self.rounds(), (2, 3))
        # Other kinds and other ruling actions do not count.
        append_entry(self.root, "calc", "ruling", {"action": "other", "reason": "r", "rounds_before": 2})
        append_entry(self.root, "calc", "selfcheck", {"ok": True, "items": [], "tree_hash": "x"})
        self.assertEqual(self.rounds(), (2, 3))

    def test_ac_verify_ruling_12_state_file_review_rounds_are_ignored(self) -> None:
        # Old state.json files carrying review_rounds load fine but count for nothing.
        self.exhaust()
        self.state_file().parent.mkdir(parents=True, exist_ok=True)
        self.state_file().write_text(json.dumps({"review_rounds": {"calc": 0}, "stop_blocks": {"calc": 2}}))
        self.assertEqual(state.stop_blocks(self.root, "calc"), 2)
        res = engine.review(self.root, "calc", runner=lambda *a, **k: self.fail("codex must not run"))
        self.assertFalse(res["ok"])
        self.assertIn("grant-round", res["error"])
        self.assertEqual(self.rounds(), (3, 3))

    def test_ac_verify_ruling_13_corrupt_receipts_refuse_review_and_grant(self) -> None:
        self.exhaust()
        rec = self.root / ".verify" / "receipts" / "calc.jsonl"
        rec.write_text(rec.read_text() + "not json\n")
        with self.assertRaises(ValueError):
            ruling.review_rounds(self.root, "calc", CAP)
        res = engine.review(self.root, "calc", runner=lambda *a, **k: self.fail("codex must not run"))
        self.assertFalse(res["ok"])
        self.assertIn("收據", res["error"])
        rc, out = self.grant("AB12CD\n")
        self.assertEqual(rc, 1)
        self.assertNotIn("AB12CD", out)
        self.assertIn("收據", out)


    def test_ac_verify_ruling_18_unreadable_receipts_refuse_review_and_grant(self) -> None:
        # Path.exists() swallows PermissionError (returns False): a receipts
        # directory that cannot even be stat'ed must not read as "0 rounds".
        self.exhaust()
        with denied(self.root / ".verify" / "receipts"):
            with self.assertRaises(OSError):
                ruling.review_rounds(self.root, "calc", CAP)
            res = engine.review(self.root, "calc", runner=lambda *a, **k: self.fail("codex must not run"))
            self.assertFalse(res["ok"])
            self.assertIn("收據", res["error"])
            rc, out = self.grant("AB12CD\n")
            self.assertEqual(rc, 1)
            self.assertNotIn("AB12CD", out)
            self.assertNotIn("0/3", out)
            self.assertIn("收據", out)
        self.assertEqual(self.rounds(), (CAP, CAP))  # nothing was written

    def test_ac_verify_ruling_18_unobtainable_lock_refuses_without_writing(self) -> None:
        self.exhaust()
        before = read_entries(self.root, "calc")
        locks = self.root / ".verify" / "logs"
        locks.mkdir(parents=True, exist_ok=True)
        (locks / "locks").write_text("not a directory")
        rc, out = self.grant("AB12CD\n")
        self.assertEqual(rc, 1)
        self.assertIn("檔案鎖", out)
        self.assertNotIn("已核准", out)
        self.assertEqual(read_entries(self.root, "calc"), before)


class NoCapTest(_Repo):
    def setUp(self) -> None:
        super().setUp()
        (self.root / ".verify" / "config.yaml").unlink()

    def test_ac_verify_ruling_14_no_cap_grant_round_needs_no_ruling(self) -> None:
        for n in range(1, CAP + 3):
            self.review_entry(n)
        self.assertEqual(ruling.review_rounds(self.root, "calc", None), (CAP + 2, None))
        before = read_entries(self.root, "calc")
        rc, out = self.grant("AB12CD\n")
        self.assertEqual(rc, 1)
        self.assertNotIn("AB12CD", out)
        self.assertIn("上限", out)
        self.assertIn("不需要裁決", out)
        self.assertEqual(read_entries(self.root, "calc"), before)
        self.assertFalse(self.state_file().exists())
        # Grants never add to an unlimited budget.
        append_entry(self.root, "calc", "ruling", {"action": "grant-round", "reason": "r", "rounds_before": 5})
        self.assertEqual(ruling.review_rounds(self.root, "calc", None), (CAP + 2, None))
        # Explicit null behaves the same.
        (self.root / ".verify" / "config.yaml").write_text("codex:\n  max_rounds: null\n", encoding="utf-8")
        rc, out = self.grant("AB12CD\n")
        self.assertEqual(rc, 1)
        self.assertNotIn("AB12CD", out)


def _rewrite(root: Path, edit) -> None:
    """Edit receipt lines in place without re-hashing (still parseable)."""
    rec = root / ".verify" / "receipts" / "calc.jsonl"
    lines = [json.loads(ln) for ln in rec.read_text().splitlines()]
    edit(lines)
    rec.write_text("".join(json.dumps(e) + "\n" for e in lines))


class TamperedChainTest(_Repo):
    def assert_refused(self) -> None:
        with self.assertRaises(ValueError):
            ruling.review_rounds(self.root, "calc", CAP)
        before = read_entries(self.root, "calc")
        rc, out = self.grant("AB12CD\n")
        self.assertEqual(rc, 1)
        self.assertNotIn("AB12CD", out)
        self.assertIn("雜湊鏈", out)
        res = engine.review(self.root, "calc", runner=lambda *a, **k: self.fail("codex must not run"))
        self.assertFalse(res["ok"])
        self.assertIn("雜湊鏈", res["error"])
        self.assertEqual(read_entries(self.root, "calc"), before)

    def test_ac_verify_ruling_15_blocked_review_rewritten_to_pass_is_refused(self) -> None:
        self.exhaust()

        def to_pass(lines):
            lines[-1]["data"].update(verdict="pass", blocking=[])

        _rewrite(self.root, to_pass)
        # Unverified counting would see a fresh budget (0/3).
        self.assertEqual(ruling.rounds_from_entries(read_entries(self.root, "calc"), CAP), (0, CAP))
        self.assert_refused()

    def test_ac_verify_ruling_15_edited_last_hash_is_refused(self) -> None:
        self.exhaust()

        def bad_hash(lines):
            lines[-1]["hash"] = "f" * 64

        _rewrite(self.root, bad_hash)
        self.assert_refused()

    def test_ac_verify_ruling_15_intact_chain_still_counts(self) -> None:
        self.exhaust()
        self.assertEqual(ruling.review_rounds(self.root, "calc", CAP), (3, 3))
        self.assertEqual(ruling.review_rounds(self.root, "nope", CAP), (0, 3))


class ConcurrentGrantTest(_Repo):
    def typing(self, during):
        """A stdin whose readline runs `during()` (the other terminal) while
        the user is still typing, then returns the code."""
        stdin = FakeTTY("")

        def readline():
            during()
            return "AB12CD\n"

        stdin.readline = readline  # type: ignore[method-assign]
        return stdin

    def grant_with(self, stdin):
        out = FakeTTY()
        rc = ruling.grant_round(self.root, "calc", reason="fixed after round 3", stdin=stdin, stdout=out,
                                make_code=lambda: "AB12CD")
        return rc, out.getvalue()

    def rulings(self) -> list:
        return [e for e in read_entries(self.root, "calc") if e["kind"] == "ruling"]

    def test_ac_verify_ruling_16_second_terminal_grant_while_typing_is_rechecked(self) -> None:
        self.exhaust()
        other: list = []
        rc, out = self.grant_with(self.typing(lambda: other.append(self.grant("AB12CD\n"))))
        self.assertEqual(other[0][0], 0)  # the other terminal granted first
        self.assertEqual(rc, 1)
        self.assertIn("3/4", out)
        self.assertIn("未做任何變更", out)
        self.assertNotIn("已核准", out)
        self.assertEqual(len(self.rulings()), 1)
        self.assertEqual(self.rounds(), (3, 4))
        self.assertTrue(verify_chain(self.root, "calc"))

    def test_ac_verify_ruling_16_review_while_typing_keeps_grant_eligible(self) -> None:
        # A review ran (with an earlier grant) while typing: still exhausted
        # under the lock, so the grant lands with the up-to-date count.
        self.exhaust()

        def review_ran():
            append_entry(self.root, "calc", "ruling", {"action": "grant-round", "reason": "x", "rounds_before": 3})
            self.review_entry(4)

        rc, out = self.grant_with(self.typing(review_ran))
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rulings()[-1]["data"]["rounds_before"], 4)
        self.assertEqual(self.rounds(), (4, 5))

    def test_ac_verify_ruling_16_append_is_in_the_locked_section(self) -> None:
        self.exhaust()
        real = ruling.append_entry
        racing: list = []

        def append_while_other_terminal_grants(*a, **k):
            if not racing:  # second terminal, same moment (once)
                racing.append(self.grant("AB12CD\n"))
            return real(*a, **k)

        with mock.patch.object(ruling, "append_entry", side_effect=append_while_other_terminal_grants):
            rc, out = self.grant_with(FakeTTY("AB12CD\n"))
        self.assertEqual(rc, 0, out)
        self.assertEqual(racing[0][0], 1)
        self.assertIn("未做任何變更", racing[0][1])
        self.assertEqual(len(self.rulings()), 1)
        self.assertEqual(self.rounds(), (3, 4))

    def test_ac_verify_ruling_16_lock_held_by_review_refuses_then_releases(self) -> None:
        from auto_skills_fetcher.verify.receipts import feature_lock

        self.exhaust()
        before = read_entries(self.root, "calc")
        with feature_lock(self.root, "calc"):
            rc, out = self.grant("AB12CD\n")
        self.assertEqual(rc, 1)
        self.assertIn("未做任何變更", out)
        self.assertEqual(read_entries(self.root, "calc"), before)
        # Lock released (also after a refusal or a failed write): grants work again.
        with mock.patch.object(ruling, "append_entry", side_effect=OSError("disk full")):
            self.assertEqual(self.grant("AB12CD\n")[0], 1)
        self.assertEqual(self.grant("AB12CD\n")[0], 0)
        self.assertEqual(self.rounds(), (3, 4))

    def test_ac_verify_ruling_16_chain_broken_while_typing_refuses(self) -> None:
        self.exhaust()

        def tamper():
            _rewrite(self.root, lambda lines: lines[-1]["data"].update(round=99))

        rc, out = self.grant_with(self.typing(tamper))
        self.assertEqual(rc, 1)
        self.assertIn("雜湊鏈", out)
        self.assertIn("未做任何變更", out)
        self.assertEqual(self.rulings(), [])


class LandedRulingTest(_Repo):
    def test_ac_verify_ruling_17_landed_grant_found_after_later_appends(self) -> None:
        self.exhaust()
        real = ruling.append_entry

        def landed_then_other_append_then_error(*a, **k):
            real(*a, **k)
            append_entry(self.root, "calc", "selfcheck", {"ok": True, "items": [], "tree_hash": "x"})
            raise OSError("fsync failed")

        with mock.patch.object(ruling, "append_entry", side_effect=landed_then_other_append_then_error):
            rc, out = self.grant("AB12CD\n")
        self.assertEqual(rc, 0, out)
        self.assertIn("已核准", out)
        self.assertIn("fsync failed", out)
        self.assertEqual(self.rounds(), (3, 4))

    def test_ac_verify_ruling_17_identical_older_ruling_is_not_ours(self) -> None:
        # Same data as an earlier grant (same reason, same rounds_before),
        # landed before this attempt: a failed write must not count it.
        self.exhaust()
        self.assertEqual(self.grant("AB12CD\n")[0], 0)
        self.review_entry(4, verdict="pass")
        self.exhaust()
        self.assertEqual(self.rounds(), (3, 3))

        def other_append_then_error(*a, **k):
            append_entry(self.root, "calc", "selfcheck", {"ok": True, "items": [], "tree_hash": "x"})
            raise OSError("disk full")

        with mock.patch.object(ruling, "append_entry", side_effect=other_append_then_error):
            rc, out = self.grant("AB12CD\n")
        self.assertEqual(rc, 1)
        self.assertIn("未做任何變更", out)
        self.assertEqual(self.rounds(), (3, 3))

    def test_ac_verify_ruling_17_other_kind_or_data_after_ours_is_not_ours(self) -> None:
        self.exhaust()

        def lookalikes_then_error(*a, **k):
            data = dict(a[3])
            append_entry(self.root, "calc", "ruling", {**data, "reason": "someone else"})
            append_entry(self.root, "calc", "override", {"tampered": False, "reason": "x", **data})
            raise OSError("disk full")

        with mock.patch.object(ruling, "append_entry", side_effect=lookalikes_then_error):
            rc, out = self.grant("AB12CD\n")
        self.assertEqual(rc, 1)
        self.assertIn("未做任何變更", out)


class WiringTest(_Repo):
    def test_ac_verify_ruling_9_review_exhausted_hint(self) -> None:
        self.exhaust()
        res = engine.review(self.root, "calc", runner=lambda *a, **k: None)
        self.assertFalse(res["ok"])
        self.assertIn("skillpack verify grant-round calc", res["error"])

    def test_ac_verify_ruling_10_cli_registered(self) -> None:
        from auto_skills_fetcher.verify import cli_verify

        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            cli_verify.main(["grant-round", "--help"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("--reason", out.getvalue())
        # Non-interactive invocation (as from an agent shell) is refused.
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = cli_verify.main(["grant-round", "calc", "--root", str(self.root), "--reason", "r"])
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
