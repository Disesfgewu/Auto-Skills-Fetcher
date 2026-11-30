from __future__ import annotations

import json
import plistlib
import sqlite3
import tempfile
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

from auto_skills_fetcher.registry import SkillRegistry
from auto_skills_fetcher.trends import radar
from auto_skills_fetcher.trends.budget import Budget
from auto_skills_fetcher.trends.store import TrendStore

NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
UNLIMITED = {"core": 10_000, "search": 10_000, "code_search": 10_000, "graphql": 10_000, "external": 10_000}


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _json(payload, status=200):
    return status, {}, json.dumps(payload).encode("utf-8")


SKILL_MD = """---
name: {name}
description: Helps with {name} tasks for literature review and citation work.
---

# {name}

Use this skill to do {name} things step by step.
"""

# repo -> (stars, forks, age_days, new forks in last 7d, commits 4w)
REPOS = {
    "alpha/skills": (900, 90, 20, 12, 40),
    "beta/skills": (300, 30, 60, 3, 10),
    "gamma/noskill": (5000, 500, 400, 50, 80),  # big and hot, but no SKILL.md
    "delta/skills": (50, 5, 100, 0, 1),
}
GONE = "zeta/gone"


class FakeHttp:
    def __init__(self, now=NOW):
        self.now = now
        self.calls: list[str] = []

    def __call__(self, url, headers):
        self.calls.append(url)
        parts = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parts.query)
        if parts.hostname == "hn.algolia.com":
            hits = [
                {"objectID": "1", "title": "Alpha skills", "points": 120, "url": "https://github.com/alpha/skills"},
                {"objectID": "2", "title": "Gamma", "points": 300, "url": "https://github.com/gamma/noskill"},
                {"objectID": "3", "title": "Gone", "points": 50, "url": "https://github.com/zeta/gone"},
                {"objectID": "4", "title": "Beta", "points": 5, "url": "https://github.com/beta/skills"},
                {"objectID": "5", "title": "Delta", "points": 1, "url": "https://github.com/delta/skills/tree/main"},
            ]
            return _json({"hits": hits})
        path = parts.path
        if path.startswith("/search/repositories"):
            return _json({"total_count": 0, "items": []})
        segs = path.strip("/").split("/")
        if segs[0] != "repos":
            return 404, {}, b""
        repo = f"{segs[1]}/{segs[2]}"
        if repo == GONE or repo not in REPOS:
            return _json({"message": "Not Found"}, status=404)
        stars, forks, age, f7, commits = REPOS[repo]
        rest = segs[3:]
        if not rest:
            return _json({
                "full_name": repo, "stargazers_count": stars, "forks_count": forks,
                "subscribers_count": 3, "open_issues_count": 2,
                "created_at": _iso(self.now - timedelta(days=age)),
                "pushed_at": _iso(self.now - timedelta(days=1)),
            })
        if rest == ["forks"]:
            if q.get("page", ["1"])[0] != "1":
                return _json([])
            items = [{"created_at": _iso(self.now - timedelta(days=1, hours=i))} for i in range(f7)]
            items.append({"created_at": _iso(self.now - timedelta(days=60))})
            return _json(items)
        if rest == ["stats", "participation"]:
            return _json({"all": [0] * 48 + [commits // 4] * 4})
        if rest == ["commits"]:
            return _json([{"commit": {"committer": {"date": _iso(self.now - timedelta(days=3))}}}])
        return 404, {}, b""


class FakeCrawler:
    def __init__(self):
        self.discovered: list[str] = []
        self.bundles: list[tuple[str, str]] = []

    def fetch_repo_metadata(self, repo):
        return {"stars": REPOS.get(repo, (0,))[0], "days_since_update": 1, "license_spdx": "MIT",
                "default_branch": "main", "description": "literature review skills", "topics": []}

    def discover_skills_in_repo(self, repo, *, branch=None, domain_keywords=None, max_skills=5):
        self.discovered.append(repo)
        if repo == GONE:
            raise RuntimeError("404")
        if repo.endswith("/skills"):
            return ["skills/lit-review/SKILL.md"]
        return []

    def fetch_skill_bundle(self, repo, path, *, ref=None, max_files=50):
        self.bundles.append((repo, path))
        return SKILL_MD.format(name=repo.split("/")[0] + "-lit"), "sha123", {}


SOURCES_CFG = {
    "domain_queries": {
        "academic": {"keywords": ['"literature review"', '"citation"']},
        "project_mgmt": {"keywords": ['"sprint"']},
    },
    "trends": {"sources": ["hn"], "hn_queries": ["claude skills"]},
}


class ScanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "registry.sqlite"
        SkillRegistry(self.db).close()

    def tearDown(self):
        self.tmp.cleanup()

    def _scan(self, top_n, crawler=None, ingest=True):
        http = FakeHttp()
        crawler = crawler or FakeCrawler()
        logs: list[str] = []
        out = radar.scan(
            self.db, SOURCES_CFG, http_get=http, budget=Budget(UNLIMITED), top_n=top_n, days=30,
            now=NOW, crawler=crawler, ingest=ingest, log=logs.append, pins={},
        )
        return out, http, crawler, logs

    def test_scan_records_snapshots_scores_and_ingests_top_n_with_skill_md(self):
        out, http, crawler, logs = self._scan(top_n=2)
        store = TrendStore(self.db)
        try:
            for repo in REPOS:
                self.assertEqual(len(store.snapshots(repo)), 1, repo)
            self.assertEqual(store.snapshots(GONE), [])
            saved = {s.repo for s in store.top(None, 50)}
        finally:
            store.close()
        repos = [s.repo for s in out]
        # gamma has no SKILL.md -> never in output; zeta is 404 -> skipped without aborting
        self.assertNotIn("gamma/noskill", repos)
        self.assertNotIn(GONE, repos)
        self.assertEqual(len(out), 2)
        self.assertEqual(repos[0], "alpha/skills")
        self.assertEqual(saved, set(repos))
        # only top_n repos with SKILL.md were ingested
        self.assertEqual({r for r, _ in crawler.bundles}, set(repos))
        reg = SkillRegistry(self.db)
        try:
            skills = reg.list_skills()
        finally:
            reg.close()
        self.assertEqual({s.repo for s in skills}, set(repos))
        self.assertTrue(all(s.domain == "academic" for s in skills))
        # cold start: estimated star deltas, explained as such
        alpha = out[0]
        self.assertTrue(alpha.estimated)
        self.assertIn("估計", alpha.reason)
        self.assertIn("HN 120 分", alpha.reason)
        self.assertIn("skills/lit-review/SKILL.md", alpha.evidence["skill_paths"])
        self.assertEqual(alpha.evidence["skill_last_commit_days"], {"skills/lit-review/SKILL.md": 3})
        self.assertTrue(any("zeta/gone" in line for line in logs))

    def test_scan_without_ingest_does_not_write_skills(self):
        out, _, crawler, _ = self._scan(top_n=5, ingest=False)
        self.assertEqual({s.repo for s in out}, {"alpha/skills", "beta/skills", "delta/skills"})
        self.assertEqual(crawler.bundles, [])

    def test_second_scan_uses_snapshot_deltas(self):
        store = TrendStore(self.db)
        store.record_snapshot("alpha/skills", 500, 80, 3, 2, None, ts=NOW - timedelta(days=8))
        store.record_snapshot("alpha/skills", 100, 50, 3, 2, None, ts=NOW - timedelta(days=31))
        store.close()
        out, _, _, _ = self._scan(top_n=1)
        alpha = out[0]
        self.assertEqual(alpha.repo, "alpha/skills")
        self.assertFalse(alpha.evidence["stars_estimated"])
        self.assertAlmostEqual(alpha.evidence["stars_d7"], 350.0, places=3)


class DomainTest(unittest.TestCase):
    def test_classify_domain(self):
        from auto_skills_fetcher.ingest import classify_domain

        self.assertEqual(classify_domain("a Literature Review helper", SOURCES_CFG), "academic")
        self.assertEqual(classify_domain("sprint planning board", SOURCES_CFG), "project_mgmt")
        self.assertEqual(classify_domain("random stuff", SOURCES_CFG), "base")


class BacktestTest(unittest.TestCase):
    def test_insufficient_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "r.sqlite"
            store = TrendStore(db)
            store.record_snapshot("a/b", 10, 1, 0, 0, None, ts=NOW - timedelta(days=3))
            store.record_snapshot("a/b", 20, 1, 0, 0, None, ts=NOW)
            store.close()
            res = radar.backtest(db, days=14)
        self.assertEqual(res["status"], "insufficient")
        self.assertEqual(res["need_days"], 11)

    def test_empty_db_is_insufficient(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = radar.backtest(Path(tmp) / "r.sqlite", days=14)
        self.assertEqual(res["status"], "insufficient")
        self.assertEqual(res["need_days"], 14)

    def test_precision_with_enough_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "r.sqlite"
            store = TrendStore(db)
            # 25 repos; snapshots at T-30, T-7, T (T = NOW-14) and NOW.
            # repos whose early growth is fast keep growing fast.
            for i in range(25):
                rate = i  # stars/day
                for d in (44, 21, 14, 0):
                    store.record_snapshot(f"o/r{i}", 1000 + rate * (44 - d), 10, 0, 0, None, ts=NOW - timedelta(days=d))
            store.close()
            res = radar.backtest(db, days=14)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["k"], 20)
        self.assertGreaterEqual(res["precision_at_20"], 0.9)
        self.assertLessEqual(res["precision_at_20"], 1.0)


class PlistTest(unittest.TestCase):
    def test_plist_content(self):
        xml = radar.schedule_plist("/usr/bin/python3", "/tmp/x & y/registry.sqlite")
        data = plistlib.loads(xml.encode("utf-8"))
        self.assertEqual(data["Label"], "com.skillpack.trends")
        self.assertEqual(
            data["ProgramArguments"],
            ["/usr/bin/python3", "-m", "auto_skills_fetcher.cli", "trends", "scan", "--db", "/tmp/x & y/registry.sqlite"],
        )
        self.assertEqual(data["StartCalendarInterval"], {"Hour": 9, "Minute": 0})
        self.assertIn("&amp;", xml)


if __name__ == "__main__":
    unittest.main()
