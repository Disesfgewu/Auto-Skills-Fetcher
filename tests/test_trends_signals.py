from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from auto_skills_fetcher.registry import SkillRegistry
from auto_skills_fetcher.trends import signals as sig
from auto_skills_fetcher.trends.store import Snapshot, TrendScore, TrendStore

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def _snap(days_ago: float, stars: int, forks: int = 0) -> Snapshot:
    return Snapshot(
        repo="o/r",
        ts=NOW - timedelta(days=days_ago),
        stars=stars,
        forks=forks,
        watchers=0,
        open_issues=0,
        pushed_at=None,
    )


def _signals(repo: str, **kw) -> sig.RepoSignals:
    base = dict(
        repo=repo,
        age_days=400,
        stars=1000,
        forks=100,
        stars_d7=10.0,
        stars_d30=40.0,
        stars_estimated=False,
        forks_d7=1,
        forks_d30=4,
        commits_4w=5,
        hn_points=0,
        lists_count=0,
        newly_listed=False,
        skill_last_commit_days={},
    )
    base.update(kw)
    return sig.RepoSignals(**base)


class DeltaTests(unittest.TestCase):
    def test_delta_none_on_cold_start_and_interpolates(self):
        # Single snapshot: cold start -> None (never 0).
        self.assertIsNone(sig.delta([_snap(0, 100)], "stars", 7, now=NOW))
        # History not old enough -> None.
        self.assertIsNone(sig.delta([_snap(3, 90), _snap(0, 100)], "stars", 7, now=NOW))
        # Exact snapshot at 7 days.
        snaps = [_snap(10, 50), _snap(7, 70), _snap(0, 100)]
        self.assertAlmostEqual(sig.delta(snaps, "stars", 7, now=NOW), 30.0)
        # Interpolation between 10d (40) and 4d (100): at 7d -> 70; latest 130 -> +60.
        snaps = [_snap(4, 100), _snap(10, 40), _snap(0, 130)]  # unsorted on purpose
        self.assertAlmostEqual(sig.delta(snaps, "stars", 7, now=NOW), 60.0)
        # Works for other fields.
        snaps = [_snap(8, 0, forks=2), _snap(0, 0, forks=12)]
        self.assertAlmostEqual(sig.delta(snaps, "forks", 8, now=NOW), 10.0)
        # Codex review r3: no observation after the window start -> unknown, not "no growth".
        self.assertIsNone(sig.delta([_snap(8, 100)], "stars", 7, now=NOW))
        self.assertIsNone(sig.delta([_snap(20, 50), _snap(8, 100)], "stars", 7, now=NOW))
        self.assertIsNone(sig.delta([_snap(7, 100)], "stars", 7, now=NOW))

    def test_fork_window_counts(self):
        ats = [NOW - timedelta(days=d) for d in (0.5, 3, 6.9, 8, 20, 29.9, 31, 400)]
        self.assertEqual(sig.fork_window_counts(ats, NOW), {"d7": 3, "d30": 6})
        self.assertEqual(sig.fork_window_counts([], NOW), {"d7": 0, "d30": 0})
        # windows are inclusive: exactly 7 / 30 days old still counts; a fork "from the future"
        # (clock skew) counts as brand new
        edge = [NOW - timedelta(days=7), NOW - timedelta(days=30), NOW + timedelta(hours=1),
                NOW - timedelta(days=7, seconds=1), NOW - timedelta(days=30, seconds=1)]
        self.assertEqual(sig.fork_window_counts(edge, NOW), {"d7": 2, "d30": 4})

    def test_estimate_star_delta(self):
        self.assertAlmostEqual(sig.estimate_star_delta(5, 1000, 100), 50.0)
        # No forks: ratio uses max(forks, 1), never divides by zero.
        self.assertAlmostEqual(sig.estimate_star_delta(0, 1000, 0), 0.0)

    def test_estimate_star_delta_never_exceeds_total_stars(self):
        # Live scan: mocasus/unprompted had 462 stars, forks_count=2 (lagging) but 3 forks listed
        # in the last 7 days, so 3 * 462/2 = 693 > 462 total stars. A repo cannot gain more stars
        # than it has; same for nexu-io/opengame (+4009.6 estimated vs 4003 stars).
        self.assertAlmostEqual(sig.estimate_star_delta(3, 462, 2), 462.0)
        self.assertAlmostEqual(sig.estimate_star_delta(607, 4003, 606), 4003.0)
        # zero forks counts as one fork: 1 new fork x 1000 stars, exactly at the cap
        self.assertAlmostEqual(sig.estimate_star_delta(1, 1000, 0), 1000.0)
        self.assertAlmostEqual(sig.estimate_star_delta(1, 1000, 1), 1000.0)
        self.assertAlmostEqual(sig.estimate_star_delta(5, 0, 0), 0.0)


class ScoringTests(unittest.TestCase):
    def test_cohort_boundaries(self):
        self.assertEqual(sig.cohort(0), "new")
        self.assertEqual(sig.cohort(30), "new")
        self.assertEqual(sig.cohort(31), "young")
        self.assertEqual(sig.cohort(180), "young")
        self.assertEqual(sig.cohort(181), "mature")

    def test_hot_score_formula(self):
        import math

        s = _signals("a/b", stars_d7=100.0, forks_d7=10, commits_4w=20, hn_points=50)
        expected = (
            1.0 * math.log1p(100) + 0.6 * math.log1p(10) + 0.3 * math.log1p(20) + 0.4 * math.log1p(50)
        )
        self.assertAlmostEqual(sig.hot_score(s), expected)

    def test_rising_prefers_accelerating_young_repo_over_big_old_repo(self):
        old = _signals("big/old", age_days=1500, stars=100_000, forks=9000, stars_d7=300.0, stars_d30=1500.0)
        new = _signals("small/new", age_days=20, stars=800, forks=40, stars_d7=500.0, stars_d30=600.0)
        scores = sig.rising_scores([old, new])
        self.assertGreater(scores["small/new"], scores["big/old"])

    def test_small_cohort_falls_back_to_global(self):
        # 5 mature repos form a valid cohort; 1 new repo alone (n<5) -> global stats.
        mature = [
            _signals(f"m/{i}", age_days=1000, stars_d7=float(10 + i * 5), stars_d30=float(60 + i * 10))
            for i in range(5)
        ]
        lonely = _signals("n/0", age_days=5, stars_d7=40.0, stars_d30=60.0)
        scores = sig.rising_scores(mature + [lonely])
        # Global z-score must be finite and non-zero (not divide-by-zero / not 0 by default).
        self.assertTrue(all(map(lambda v: v == v, scores.values())))  # no NaN
        self.assertNotEqual(scores["n/0"], 0.0)
        # Compare with explicit global computation for the lonely repo.
        everyone = mature + [lonely]
        g = sig.rising_scores(everyone, min_cohort=10**6)  # force global for all
        self.assertAlmostEqual(scores["n/0"], g["n/0"])
        # Mature cohort uses its own stats, which differ from global.
        self.assertNotAlmostEqual(scores["m/0"], g["m/0"])

    def test_single_sample_no_division_by_zero(self):
        scores = sig.rising_scores([_signals("only/one")])
        self.assertEqual(scores, {"only/one": 0.0})
        # Floating-point noise is not variance: 0.1 + 0.2 vs 0.3 stars must not become z = +-1.
        noisy = [_signals("f/a", stars_d7=0.1 + 0.2, stars_d30=30.0), _signals("f/b", stars_d7=0.3, stars_d30=30.0)]
        self.assertEqual(sig.rising_scores(noisy), {"f/a": 0.0, "f/b": 0.0})
        self.assertEqual(sig.rising_scores([]), {})

    def test_suspicious_star_burst_without_activity(self):
        s = _signals("x/burst", stars_d7=500.0, forks_d7=0, commits_4w=0)
        reason = sig.suspicious(s, {})
        self.assertIsNotNone(reason)
        self.assertIn("可疑", reason)
        self.assertIn("500", reason)
        # Normal activity -> not suspicious.
        ok = _signals("x/ok", stars_d7=500.0, forks_d7=3, commits_4w=0)
        self.assertIsNone(sig.suspicious(ok, {}))
        # the burst threshold is "more than 200"
        self.assertIsNone(sig.suspicious(_signals("x/200", stars_d7=200.0, forks_d7=0, commits_4w=0), {}))
        self.assertIn("+201 stars", sig.suspicious(_signals("x/201", stars_d7=201.0, forks_d7=0, commits_4w=0), {}) or "")

    def test_suspicious_ratio_above_cohort_p99(self):
        pool = [_signals(f"p/{i}", stars=1000 + i, forks=100) for i in range(100)]
        weird = _signals("w/eird", stars=50_000, forks=10)
        ratios = sig.cohort_ratios(pool + [weird])
        self.assertIn("可疑", sig.suspicious(weird, ratios) or "")
        self.assertIsNone(sig.suspicious(pool[50], ratios))
        # Strictly above p99: with 20 equal ratios p99 is that ratio and nobody is flagged.
        flat = [_signals(f"f/{i}", stars=1000, forks=100) for i in range(20)]
        self.assertIsNone(sig.suspicious(flat[0], sig.cohort_ratios(flat)))
        # Fewer than 20 samples: no percentile check at all, however extreme the ratio.
        few = [_signals(f"q/{i}", stars=1000, forks=100) for i in range(18)] + [weird]
        self.assertIsNone(sig.suspicious(weird, sig.cohort_ratios(few)))
        # A cohort under 5 repos uses the global pool: the lone new repo is compared with all.
        lone = _signals("n/ew", age_days=10, stars=50_000, forks=10)
        self.assertIn("可疑", sig.suspicious(lone, sig.cohort_ratios(pool + [lone])) or "")

    def test_reason_marks_estimated(self):
        s = _signals(
            "e/st",
            age_days=40,
            stars_d7=420.0,
            stars_d30=(420.0 / 7) * 30 / 3.1,
            stars_estimated=True,
            lists_count=2,
            newly_listed=True,
        )
        score = sig.label_and_explain(s, hot=9.0, rising=2.0, hot_cut=5.0, rising_cut=1.0, now=NOW)
        self.assertIsInstance(score, TrendScore)
        self.assertTrue(score.estimated)
        self.assertIn("估計", score.reason)
        self.assertIn("7 天 +420 stars（估計）", score.reason)
        self.assertIn("3.1 倍", score.reason)
        self.assertIn("2 份 awesome list", score.reason)
        self.assertEqual(set(score.labels), {"hot", "rising", "new"})
        self.assertTrue(score.evidence["estimated"])
        self.assertEqual(score.evidence["url"], "https://github.com/e/st")
        self.assertEqual(score.scanned_at, NOW)
        # Cut-offs are inclusive; no 30-day multiple without 30-day stars; the most recently
        # updated skill is named.
        s3 = _signals("e/dge", age_days=40, stars_d7=10.0, stars_d30=0.0,
                      skill_last_commit_days={"a/SKILL.md": 9, "b/SKILL.md": 2, "c/SKILL.md": 30})
        score3 = sig.label_and_explain(s3, hot=5.0, rising=1.0, hot_cut=5.0, rising_cut=1.0, now=NOW)
        self.assertEqual(score3.labels, ["hot", "rising"])
        self.assertNotIn("倍", score3.reason)
        self.assertIn("最近更新的 skill：b/SKILL.md（2 天前）", score3.reason)

        # Not estimated -> no 估計 marker; old repo never labelled rising.
        s2 = _signals("o/ld", age_days=900, stars_d7=420.0, stars_d30=1000.0)
        score2 = sig.label_and_explain(s2, hot=9.0, rising=2.0, hot_cut=5.0, rising_cut=1.0, now=NOW)
        self.assertFalse(score2.estimated)
        self.assertNotIn("估計", score2.reason)
        self.assertNotIn("rising", score2.labels)

    def test_suspicious_label_lowers_scores(self):
        s = _signals("x/burst", age_days=10, stars_d7=500.0, stars_d30=500.0, forks_d7=0, commits_4w=0)
        score = sig.label_and_explain(s, hot=9.0, rising=2.0, hot_cut=5.0, rising_cut=1.0, now=NOW)
        self.assertIn("suspicious", score.labels)
        self.assertIn("可疑", score.reason)
        self.assertEqual(score.hot, 4.5)  # halved
        self.assertEqual(score.rising, 1.0)  # minus 1



class ColdStartTests(unittest.TestCase):
    """Repos younger than 30 days with fork-estimated deltas (stars_d30 == stars_d7)."""

    def test_acceleration_window_uses_age_not_30_days(self):
        # 20-day-old repo, all stars in the last 7 days: 30d average rate must be
        # stars_d30 / 20 (not / 30), so acceleration is 20/7, not 30/7.
        s = _signals("y/oung", age_days=20, stars_d7=100.0, stars_d30=100.0, stars_estimated=True)
        self.assertAlmostEqual(sig.acceleration(s), 20 / 7, places=4)
        # Mature repos keep the 30-day window.
        m = _signals("m/ature", age_days=400, stars_d7=70.0, stars_d30=90.0)
        self.assertAlmostEqual(sig.acceleration(m), (70 / 7) / (90 / 30), places=4)
        # Younger than 7 days: both windows are the age, so steady growth is 1.0x.
        y5 = _signals("y/5", age_days=5, stars_d7=50.0, stars_d30=50.0)
        self.assertAlmostEqual(sig.acceleration(y5), 1.0, places=9)
        # The 30-day rate is floored at 0.1 stars/day: 1 star/day over (0.3 / 30) -> 10x, not 100x.
        flat = _signals("f/lat", age_days=400, stars_d7=7.0, stars_d30=0.3)
        self.assertAlmostEqual(sig.acceleration(flat), 10.0, places=9)
        self.assertAlmostEqual(sig.acceleration(_signals("f/z", age_days=400, stars_d7=7.0, stars_d30=0.0)), 10.0)

    def test_cold_start_reason_has_no_multiple(self):
        s = _signals("c/old", age_days=10, stars=606, forks=60, stars_d7=500.0, stars_d30=500.0,
                     stars_estimated=True, forks_d7=50, forks_d30=50)
        score = sig.label_and_explain(s, hot=9.0, rising=2.0, hot_cut=5.0, rising_cut=1.0, now=NOW)
        self.assertNotIn("倍", score.reason)
        self.assertNotIn("4.3", score.reason)
        self.assertIn("上線僅 10 天，尚無法計算加速度", score.reason)
        self.assertIsNone(score.evidence["acceleration"])
        self.assertTrue(score.evidence["cold_start"])
        # Same numbers but measured from snapshots (not estimated) -> a multiple is shown.
        s2 = _signals("w/arm", age_days=10, stars_d7=500.0, stars_d30=500.0, stars_estimated=False)
        score2 = sig.label_and_explain(s2, hot=9.0, rising=2.0, hot_cut=5.0, rising_cut=1.0, now=NOW)
        self.assertNotIn("尚無法計算加速度", score2.reason)
        # Cold start means younger than 14 days.
        self.assertTrue(sig.is_cold_start(_signals("c/13", age_days=13, stars_estimated=True)))
        self.assertFalse(sig.is_cold_start(_signals("c/14", age_days=14, stars_estimated=True)))

    def test_cold_start_rising_ignores_acceleration(self):
        base = [
            _signals(f"n/{i}", age_days=20 + i, stars_d7=float(20 + 10 * i), stars_d30=float(60 + 15 * i))
            for i in range(5)
        ]
        cold_a = _signals("c/a", age_days=9, stars_d7=300.0, stars_d30=300.0, stars_estimated=True)
        cold_b = _signals("c/a", age_days=9, stars_d7=300.0, stars_d30=2000.0, stars_estimated=True)
        ra = sig.rising_scores(base + [cold_a])
        rb = sig.rising_scores(base + [cold_b])
        # stars_d30 (hence acceleration) must not move the cold-start repo's rising score.
        self.assertAlmostEqual(ra["c/a"], rb["c/a"])
        # Nor the warm repos' scores: cold repos are left out of the acceleration statistics.
        for r in ra:
            self.assertAlmostEqual(ra[r], rb[r], places=12, msg=r)
        # And a strong cold-start repo still ranks at the top of its cohort.
        self.assertEqual(max(ra, key=ra.get), "c/a")

        # Codex r7: the cold-start term is the age-normalized rate stars_d7 / max(min(age, 7), 1).
        # Equal 7-day increments at ages 0, 1, 3, 7, 9 must give exact, age-dependent scores.
        import math
        import statistics

        inc = 70.0
        ages = {"c/0": 0, "c/1": 1, "c/3": 3, "c/7": 7, "c/9": 9}
        colds = [_signals(r, age_days=a, stars_d7=inc, stars_d30=inc, stars_estimated=True)
                 for r, a in ages.items()]
        zero = _signals("w/zero", age_days=25, stars_d7=0.0, stars_d30=30.0)  # acceleration 0
        everyone = base + [zero] + colds  # 11 repos, all <= 30 days: one "new" cohort with its own stats
        scores = sig.rising_scores(everyone)
        f0 = {s.repo: math.log1p(s.stars_d7) for s in everyone}
        f2 = {s.repo: math.log1p(s.stars_d7 / max(min(s.age_days, 7), 1)) for s in everyone}
        warm = base + [zero]
        f1 = {s.repo: math.log(max((s.stars_d7 / min(s.age_days, 7)) / max(s.stars_d30 / min(s.age_days, 30), 0.1),
                                   0.01)) for s in warm}

        def z(values: dict, r: str) -> float:
            return (values[r] - statistics.fmean(values.values())) / statistics.pstdev(values.values())

        for r in ages:
            self.assertAlmostEqual(scores[r], z(f0, r) + z(f2, r), places=9, msg=r)
        for s in warm:
            self.assertAlmostEqual(scores[s.repo], z(f0, s.repo) + z(f1, s.repo), places=9, msg=s.repo)
        # rate per day: 70 (ages 0 and 1), 70/3, 10 (7 and 9: window capped at 7 days)
        self.assertAlmostEqual(scores["c/0"], scores["c/1"], places=12)
        self.assertAlmostEqual(scores["c/7"], scores["c/9"], places=12)
        self.assertGreater(scores["c/1"] - scores["c/3"], 0.5)
        self.assertGreater(scores["c/3"] - scores["c/7"], 0.5)
        self.assertEqual(sorted(ages, key=lambda r: (-scores[r], r)), ["c/0", "c/1", "c/3", "c/7", "c/9"])

    def test_truncated_forks_shows_lower_bound(self):
        s = _signals("v/iral", age_days=5, stars=606, forks=1000, stars_d7=1000.0, stars_d30=1000.0,
                     stars_estimated=True, forks_d7=1000, forks_d30=1000, forks_truncated=True)
        score = sig.label_and_explain(s, hot=9.0, rising=2.0, hot_cut=5.0, rising_cut=1.0, now=NOW)
        self.assertIn("7 天 ≥+1000 stars（估計）", score.reason)
        self.assertIn("7 天新增 ≥1000 個 fork", score.reason)
        self.assertTrue(score.evidence["forks_truncated"])
        s2 = _signals("v/ok", forks_d7=3)
        score2 = sig.label_and_explain(s2, hot=1.0, rising=0.0, hot_cut=5.0, rising_cut=1.0, now=NOW)
        self.assertNotIn("≥", score2.reason)
        self.assertFalse(score2.evidence["forks_truncated"])

class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "registry.sqlite"

    def tearDown(self):
        self.tmp.cleanup()

    def test_coexists_with_registry_tables(self):
        SkillRegistry(self.db)
        store = TrendStore(self.db)
        TrendStore(self.db)  # idempotent
        with sqlite3.connect(self.db) as conn:
            names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"skills", "trend_snapshots", "trend_scores", "trend_list_membership"} <= names)
        store.record_snapshot("o/r", 10, 1, 2, 3, "2026-11-01T00:00:00Z", ts=NOW)
        SkillRegistry(self.db)  # registry still opens fine afterwards

    def test_snapshots_roundtrip_sorted(self):
        store = TrendStore(self.db)
        store.record_snapshot("o/r", 20, 2, 0, 0, None, ts=NOW)
        store.record_snapshot("o/r", 10, 1, 0, 0, None, ts=NOW - timedelta(days=7))
        store.record_snapshot("x/y", 99, 9, 0, 0, None, ts=NOW)
        snaps = store.snapshots("o/r")
        self.assertEqual([s.stars for s in snaps], [10, 20])
        self.assertEqual(snaps[-1].ts, NOW)
        self.assertAlmostEqual(sig.delta(snaps, "stars", 7, now=NOW), 10.0)
        # default ts is "now" and timezone-aware
        store.record_snapshot("z/z", 1, 0, 0, 0, None)
        self.assertIsNotNone(store.snapshots("z/z")[0].ts.tzinfo)

    def test_scores_upsert_and_top(self):
        store = TrendStore(self.db)
        mk = lambda repo, hot, rising, labels: TrendScore(  # noqa: E731
            repo=repo, hot=hot, rising=rising, labels=labels, reason="理由",
            evidence={"n": 1}, estimated=False, scanned_at=NOW,
        )
        store.upsert_score(mk("a/a", 5.0, 0.1, ["hot"]))
        store.upsert_score(mk("b/b", 3.0, 2.5, ["rising", "new"]))
        store.upsert_score(mk("c/c", 1.0, 1.0, ["rising"]))
        store.upsert_score(mk("a/a", 7.0, 0.2, ["hot"]))  # update, not duplicate
        self.assertEqual([s.repo for s in store.top(None, 10)], ["a/a", "b/b", "c/c"])
        self.assertEqual(store.top(None, 10)[0].hot, 7.0)
        self.assertEqual([s.repo for s in store.top("rising", 10)], ["b/b", "c/c"])
        self.assertEqual([s.repo for s in store.top("new", 10)], ["b/b"])
        self.assertEqual(len(store.top(None, 1)), 1)
        # Codex review r1: a zero/negative limit returned one row
        self.assertEqual(store.top(None, 0), [])
        self.assertEqual(store.top("rising", -1), [])
        got = store.top("new", 1)[0]
        self.assertEqual(got.evidence, {"n": 1})
        self.assertEqual(got.labels, ["rising", "new"])
        self.assertEqual(got.scanned_at, NOW)

    def test_list_membership_keeps_earliest(self):
        store = TrendStore(self.db)
        d1 = NOW - timedelta(days=10)
        store.record_list_membership("awesome/a", "o/r", NOW)
        store.record_list_membership("awesome/a", "o/r", d1)
        store.record_list_membership("awesome/b", "o/r", NOW)
        # A later write after the earlier one must not overwrite the earliest first_seen.
        store.record_list_membership("awesome/a", "o/r", NOW + timedelta(days=5))
        self.assertEqual(store.lists_for("o/r"), [("awesome/a", d1), ("awesome/b", NOW)])
        self.assertEqual(store.lists_for("none/x"), [])


if __name__ == "__main__":
    unittest.main()
