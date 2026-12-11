from __future__ import annotations

import base64
import json
import plistlib
import sqlite3
import tempfile
import unittest
import urllib.error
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


# Real GitHubCrawler discovery over a fake git tree. Only blobs whose basename is exactly
# "SKILL.md" are skills; look-alikes (NOTSKILL.md, my-SKILL.md, SKILL.md.bak, lowercase
# skill.md) must never be discovered, scored, stored or fetched.
REAL_SKILL_PATHS = ["a/SKILL.md", "SKILL.md"]
DECOY_PATHS = ["docs/NOTSKILL.md", "my-SKILL.md", "a/SKILL.md.bak", "skill.md", "b/skill.md"]
TREES = {
    "alpha/skills": DECOY_PATHS + REAL_SKILL_PATHS,
    "beta/skills": ["skills/lit-review/SKILL.md"],
    "gamma/noskill": ["docs/NOTSKILL.md"],
    "delta/skills": ["skills/lit-review/SKILL.md", "notes/NOTSKILL.md"],
}


class TreeHttp(FakeHttp):
    """FakeHttp plus the git tree and contents endpoints the real GitHubCrawler uses."""

    def __init__(self, now=NOW):
        super().__init__(now)
        self.contents: list[tuple[str, str]] = []

    def __call__(self, url, headers):
        parts = urllib.parse.urlsplit(url)
        segs = parts.path.strip("/").split("/")
        if parts.hostname == "api.github.com" and len(segs) > 4 and segs[0] == "repos":
            repo = f"{segs[1]}/{segs[2]}"
            if segs[3:5] == ["git", "trees"] and repo in TREES:
                self.calls.append(url)
                return _json({"tree": [{"path": p, "type": "blob", "size": 10, "sha": "s"} for p in TREES[repo]]})
            if segs[3] == "contents" and repo in TREES:
                self.calls.append(url)
                path = urllib.parse.unquote("/".join(segs[4:]))
                self.contents.append((repo, path))
                if path not in TREES[repo]:
                    return _json({"message": "Not Found"}, status=404)
                name = repo.split("/")[0] + "-" + (path.rsplit("/", 1)[0] if "/" in path else "root")
                body = base64.b64encode(SKILL_MD.format(name=name).encode()).decode()
                return _json({"content": body, "sha": "sha-" + name})
        return super().__call__(url, headers)


def real_crawler(http):
    """A real GitHubCrawler whose network layer is the fake ``http``."""
    from auto_skills_fetcher.crawler import GitHubCrawler

    class _Crawler(GitHubCrawler):
        def _request_json(self, url, etag=None):
            status, _, body = http(url, {})
            if status != 200:
                raise urllib.error.HTTPError(url, status, "fake", None, None)
            return status, json.loads(body.decode("utf-8")), None

        def _fetch_raw_bytes(self, repo, path, branch, blob_sha=None):
            raise urllib.error.HTTPError(path, 404, "fake", None, None)

    return _Crawler(token="")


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
        self._assert_scores_follow_pool_statistics(out)
        self._assert_candidate_and_check_caps()
        self._assert_real_crawler_discovers_exact_skill_md_only()

    def _assert_candidate_and_check_caps(self):
        # max_candidates keeps the first N candidates (by HN points here: gamma 300, alpha 120,
        # zeta 50, beta 5); max_skill_checks stops the SKILL.md walk even before top_n is reached.
        for max_cands, max_checks, fetched, checked in ((4, 10, {"gamma/noskill", "alpha/skills", GONE, "beta/skills"}, 3),
                                                        (5, 2, set(REPOS) | {GONE}, 2),
                                                        (5, 3, set(REPOS) | {GONE}, 3)):
            db = Path(self.tmp.name) / f"caps-{max_cands}-{max_checks}.sqlite"
            cfg = {**SOURCES_CFG, "trends": {**SOURCES_CFG["trends"], "max_candidates": max_cands,
                                            "max_skill_checks": max_checks}}
            http, crawler = FakeHttp(), FakeCrawler()
            out = radar.scan(db, cfg, http_get=http, budget=Budget(UNLIMITED), top_n=10, days=30, now=NOW,
                             crawler=crawler, ingest=False, log=lambda _m: None, pins={})
            repos_called = {"/".join(urllib.parse.urlsplit(u).path.split("/")[2:4]) for u in http.calls
                            if urllib.parse.urlsplit(u).hostname == "api.github.com"}
            self.assertEqual(repos_called, fetched, (max_cands, max_checks))
            self.assertEqual(len(crawler.discovered), checked, (max_cands, max_checks))
            self.assertLessEqual(len(out), checked)
        # The walk follows z(hot) + rising, not raw hot (+ rising) nor hot alone: a young gamma with
        # the largest hot score but weak rising ranks below alpha.
        from unittest import mock

        with mock.patch.dict(REPOS, {"gamma/noskill": (5000, 500, 20, 10, 80)}):
            db = Path(self.tmp.name) / "rank.sqlite"
            cfg = {**SOURCES_CFG, "trends": {**SOURCES_CFG["trends"], "max_skill_checks": 1}}
            crawler = FakeCrawler()
            radar.scan(db, cfg, http_get=FakeHttp(), budget=Budget(UNLIMITED), top_n=10, days=30, now=NOW,
                       crawler=crawler, ingest=False, log=lambda _m: None, pins={})
        self.assertEqual(crawler.discovered, ["alpha/skills"])
        # Newly listed candidates come first (before HN points) when max_candidates cuts the pool,
        # and lists_count counts every list ever recorded for the repo, not only this scan's.
        from auto_skills_fetcher.trends import sources as src

        db = Path(self.tmp.name) / "order.sqlite"
        store = TrendStore(db)
        store.record_list_membership("l/old", "delta/skills", NOW - timedelta(days=40))
        store.close()
        hn_hits = [src.RepoCandidate("gamma/noskill", "hn", {"points": 300}),
                   src.RepoCandidate("alpha/skills", "hn", {"points": 120})]
        aw_hits = [src.RepoCandidate("delta/skills", "awesome", {"list_repo": "l/new", "newly_added": True})]
        cfg = {**SOURCES_CFG, "trends": {"sources": ["hn", "awesome"], "awesome_lists": ["l/new"],
                                         "max_candidates": 1}}
        http = FakeHttp()
        with mock.patch.object(src, "hn_search", return_value=hn_hits), \
                mock.patch.object(src, "awesome_list_diff", return_value=aw_hits):
            out = radar.scan(db, cfg, http_get=http, budget=Budget(UNLIMITED), top_n=10, days=30, now=NOW,
                             crawler=FakeCrawler(), ingest=False, log=lambda _m: None, pins={})
        self.assertEqual([s.repo for s in out], ["delta/skills"])
        self.assertEqual(out[0].evidence["lists_count"], 2)
        self.assertEqual(out[0].evidence["lists"], ["l/new", "l/old"])
        # Ingest gets the repo's real age and staleness; the star-farming check feeds the labels.
        seen: dict[str, dict] = {}

        def fake_ingest(reg, crawler, repo_info, **kw):
            seen[repo_info["repo"]] = repo_info
            return {"ingested": 1}

        db = Path(self.tmp.name) / "wiring.sqlite"
        SkillRegistry(db).close()
        with mock.patch.object(radar, "ingest_repo_skills", side_effect=fake_ingest), \
                mock.patch.object(radar, "suspicious", side_effect=lambda s, _r: "可疑：測試" if s.repo == "beta/skills" else None):
            out = radar.scan(db, SOURCES_CFG, http_get=FakeHttp(), budget=Budget(UNLIMITED), top_n=10, days=30,
                             now=NOW, crawler=FakeCrawler(), ingest=True, log=lambda _m: None, pins={})
        self.assertEqual((seen["alpha/skills"]["created_days_ago"], seen["alpha/skills"]["days_since_update"]), (20, 1))
        self.assertEqual(seen["delta/skills"]["created_days_ago"], 100)
        by = {s.repo: s for s in out}
        self.assertIn("suspicious", by["beta/skills"].labels)
        self.assertNotIn("suspicious", by["alpha/skills"].labels)

    def _assert_scores_follow_pool_statistics(self, out):
        # Scores, cut-offs and the rank are computed over every repo with signals (gamma too,
        # though it has no SKILL.md), from the raw numbers FakeHttp serves. Cold start: deltas are
        # fork-estimated, new forks x stars/forks.
        import math

        from auto_skills_fetcher.trends import signals as sig

        hn = {"alpha/skills": 120, "gamma/noskill": 300, "beta/skills": 5, "delta/skills": 1}
        pool = []
        for repo, (stars, forks, age, f7, commits) in REPOS.items():
            est = f7 * stars / forks
            pool.append(sig.RepoSignals(
                repo=repo, age_days=age, stars=stars, forks=forks, stars_d7=est, stars_d30=est,
                stars_estimated=True, forks_d7=f7, forks_d30=f7, commits_4w=commits // 4 * 4,
                hn_points=hn[repo], lists_count=0, newly_listed=False,
            ))
        hot = {s.repo: math.log1p(s.stars_d7) + 0.6 * math.log1p(s.forks_d7) + 0.3 * math.log1p(s.commits_4w)
               + 0.4 * math.log1p(s.hn_points) for s in pool}
        rising = sig.rising_scores(pool)
        mean = sum(hot.values()) / 4
        std = math.sqrt(sum((v - mean) ** 2 for v in hot.values()) / 4)

        def q80(values):  # linear interpolation, numpy's default
            v = sorted(values)
            pos = 0.8 * (len(v) - 1)
            lo = int(pos)
            return v[lo] + (v[lo + 1] - v[lo]) * (pos - lo)

        for score in out:
            ev, r = score.evidence, score.repo
            stars, forks, age, f7, _ = REPOS[r]
            self.assertEqual(ev["age_days"], age, r)
            self.assertAlmostEqual(ev["stars_d7"], f7 * stars / forks, msg=r)
            self.assertTrue(ev["stars_estimated"], r)
            self.assertAlmostEqual(score.hot, hot[r], places=9, msg=r)
            self.assertAlmostEqual(score.rising, rising[r], places=9, msg=r)
            self.assertAlmostEqual(ev["hot_cut"], q80(hot.values()), places=9)
            self.assertAlmostEqual(ev["rising_cut"], q80(rising.values()), places=9)
            self.assertAlmostEqual(ev["rank_score"], round((hot[r] - mean) / std + rising[r], 4), places=4, msg=r)

        # build_signals: 7 and 30 day windows each from their own fork counts; age in whole days.
        ats = [NOW - timedelta(days=d) for d in (1, 2, 10, 20, 29, 45)]
        raw = {"stars": 600, "forks": 60, "fork_created_ats": ats, "commits_4w": 7,
               "created_at": NOW - timedelta(days=12, hours=23)}
        s = radar.build_signals("x/y", raw, [], radar._Cand("x/y", hn_points=9), 2, NOW)
        self.assertEqual((s.age_days, s.forks_d7, s.forks_d30, s.commits_4w, s.hn_points, s.lists_count),
                         (12, 2, 5, 7, 9, 2))
        self.assertEqual((s.stars_d7, s.stars_d30, s.stars_estimated), (20.0, 50.0, True))

        # Candidates from several sources merge by repo: highest HN points (with its url), newly
        # listed by any list, largest star hint, first description, union of lists and topics.
        from unittest import mock

        from auto_skills_fetcher.trends import sources as src

        hn_hits = [src.RepoCandidate("a/b", "hn", {"points": 50, "hn_url": "u50"}),
                   src.RepoCandidate("a/b", "hn", {"points": 80, "hn_url": "u80"}),
                   src.RepoCandidate("a/b", "hn", {"points": 10, "hn_url": "u10"})]
        aw_hits = [src.RepoCandidate("a/b", "awesome", {"list_repo": "l/one", "newly_added": True, "stars": 40}),
                   src.RepoCandidate("a/b", "awesome", {"list_repo": "l/two", "newly_added": False, "stars": 7,
                                                        "description": "d", "topics": ["t"]})]
        cfg = {"trends": {"sources": ["hn", "awesome"], "awesome_lists": ["l/one"]}}
        with mock.patch.object(src, "hn_search", return_value=hn_hits), \
                mock.patch.object(src, "awesome_list_diff", return_value=aw_hits):
            cands = radar.collect_candidates(None, Budget(UNLIMITED), cfg, days=30, now=NOW, log=lambda _m: None)
        c = cands["a/b"]
        self.assertEqual((c.hn_points, c.hn_url, c.newly_listed, c.stars_hint, c.description),
                         (80, "u80", True, 40, "d"))
        self.assertEqual((c.sources, c.lists, c.topics), ({"hn", "awesome"}, {"l/one", "l/two"}, ["t"]))

    def _assert_real_crawler_discovers_exact_skill_md_only(self):
        # The real GitHubCrawler (not FakeCrawler, which hands back correct paths) must only
        # discover blobs named exactly SKILL.md, in both scan modes.
        for ingest in (False, True):
            with self.subTest(ingest=ingest):
                db = Path(self.tmp.name) / f"real-{ingest}.sqlite"
                SkillRegistry(db).close()
                http = TreeHttp()
                out = radar.scan(
                    db, SOURCES_CFG, http_get=http, budget=Budget(UNLIMITED), top_n=10, days=30,
                    now=NOW, crawler=real_crawler(http), ingest=ingest, log=lambda _m: None, pins={},
                )
                by_repo = {s.repo: s for s in out}
                self.assertNotIn("gamma/noskill", by_repo)
                self.assertEqual(sorted(by_repo["alpha/skills"].evidence["skill_paths"]), sorted(REAL_SKILL_PATHS))
                self.assertEqual(by_repo["delta/skills"].evidence["skill_paths"], ["skills/lit-review/SKILL.md"])
                for s in out:
                    for p in s.evidence["skill_paths"]:
                        self.assertEqual(p.rsplit("/", 1)[-1], "SKILL.md", p)
                store = TrendStore(db)
                try:
                    saved = {s.repo for s in store.top(None, 50)}
                finally:
                    store.close()
                self.assertNotIn("gamma/noskill", saved)
                self.assertEqual(saved, set(by_repo))
                fetched = {(r, p) for r, p in http.contents}
                reg = SkillRegistry(db)
                try:
                    skills = reg.list_skills()
                finally:
                    reg.close()
                if ingest:
                    self.assertEqual(
                        {p for r, p in fetched if r == "alpha/skills"}, set(REAL_SKILL_PATHS)
                    )
                    self.assertFalse(any(r == "gamma/noskill" for r, _ in fetched))
                    self.assertFalse(any(p.rsplit("/", 1)[-1] != "SKILL.md" for _, p in fetched), fetched)
                    self.assertNotIn("gamma/noskill", {s.repo for s in skills})
                    self.assertEqual(
                        sorted(s.path for s in skills if s.repo == "alpha/skills"), sorted(REAL_SKILL_PATHS)
                    )
                else:
                    self.assertEqual(fetched, set())
                    self.assertEqual(skills, [])

    def test_scan_logs_progress_per_phase_and_every_n_repos(self):
        # `trends scan` used to print nothing until the end; progress must stream via `log`.
        cfg = {**SOURCES_CFG, "trends": {**SOURCES_CFG["trends"], "progress_every": 2}}
        logs: list[str] = []
        # What had been logged at the moment of each HN search, repo signal fetch and SKILL.md check:
        # buffering the lines and emitting them at the end (even in the right order) fails here.
        seen_at_hn: list[list[str]] = []
        seen_at_repo: list[list[str]] = []
        seen_at_check: list[list[str]] = []

        class SpyHttp(FakeHttp):
            def __call__(self, url, headers):
                parts = urllib.parse.urlsplit(url)
                if parts.hostname == "hn.algolia.com":
                    seen_at_hn.append(list(logs))
                elif len(parts.path.strip("/").split("/")) == 3:  # /repos/o/r
                    seen_at_repo.append(list(logs))
                return super().__call__(url, headers)

        class SpyCrawler(FakeCrawler):
            def discover_skills_in_repo(self, repo, **kw):
                seen_at_check.append(list(logs))
                return super().discover_skills_in_repo(repo, **kw)

        radar.scan(
            self.db, cfg, http_get=SpyHttp(), budget=Budget(UNLIMITED), top_n=5, days=30,
            now=NOW, crawler=SpyCrawler(), ingest=False, log=logs.append, pins={},
        )

        def has(snapshot, fragment):
            return any(fragment in line for line in snapshot)

        self.assertEqual(len(seen_at_hn), 1)
        self.assertTrue(has(seen_at_hn[0], "phase 1/3") and has(seen_at_hn[0], "source hn: searching"))
        self.assertFalse(has(seen_at_hn[0], "candidate(s)"))
        self.assertEqual(len(seen_at_repo), 5)
        self.assertTrue(has(seen_at_repo[0], "phase 2/3"))
        self.assertTrue(has(seen_at_repo[0], "source hn: 5 candidate"))
        self.assertFalse(has(seen_at_repo[0], "] signals "))
        self.assertTrue(has(seen_at_repo[2], "signals 2/5"))  # logged before the 3rd repo is fetched
        self.assertFalse(has(seen_at_repo[2], "signals 4/5"))
        self.assertTrue(has(seen_at_repo[4], "signals 4/5"))
        self.assertFalse(has(seen_at_repo[4], "signals 5/5") or has(seen_at_repo[4], "phase 3/3"))
        self.assertEqual(len(seen_at_check), 4)
        self.assertTrue(has(seen_at_check[0], "signals 5/5") and has(seen_at_check[0], "phase 3/3"))
        self.assertFalse(has(seen_at_check[0], "SKILL.md check 2/"))
        self.assertTrue(has(seen_at_check[1], "SKILL.md check 2/"))  # the 2nd check is announced as it starts
        self.assertFalse(has(seen_at_check[2], "SKILL.md check 4/"))
        self.assertTrue(has(seen_at_check[3], "SKILL.md check 4/"))
        self.assertFalse(has(seen_at_check[3], "scored"))

        def idx(fragment):
            hits = [i for i, line in enumerate(logs) if fragment in line]
            self.assertTrue(hits, f"no log line containing {fragment!r}: {logs}")
            return hits[0]

        # phase headers come before the work they announce, in order
        self.assertLess(idx("phase 1/3"), idx("source hn: searching"))
        self.assertLess(idx("source hn: searching"), idx("source hn: 5 candidate"))
        self.assertLess(idx("source hn: 5 candidate"), idx("phase 2/3"))
        self.assertIn("5 repo", logs[idx("phase 2/3")])
        # every 2 repos, plus the final count
        self.assertLess(idx("phase 2/3"), idx("signals 2/5"))
        self.assertLess(idx("signals 2/5"), idx("signals 4/5"))
        self.assertLess(idx("signals 4/5"), idx("signals 5/5"))
        self.assertFalse([line for line in logs if "signals 1/5" in line or "signals 3/5" in line])
        self.assertLess(idx("signals 5/5"), idx("phase 3/3"))
        # SKILL.md checks: every 2 checks, with how many SKILL.md repos were found so far
        self.assertLess(idx("phase 3/3"), idx("SKILL.md check 2/"))
        self.assertLess(idx("SKILL.md check 2/"), idx("SKILL.md check 4/"))
        self.assertLess(idx("SKILL.md check 4/"), idx("SKILL.md repo(s) scored"))

    def test_scan_progress_every_below_one_logs_every_repo(self):
        cfg = {**SOURCES_CFG, "trends": {**SOURCES_CFG["trends"], "progress_every": 0}}
        logs: list[str] = []
        radar.scan(
            self.db, cfg, http_get=FakeHttp(), budget=Budget(UNLIMITED), top_n=5, days=30,
            now=NOW, crawler=FakeCrawler(), ingest=False, log=logs.append, pins={},
        )
        signal_lines = [line.split(" repo(s)")[0] for line in logs if "] signals " in line]
        self.assertEqual(signal_lines, [f"[trends] signals {i}/5" for i in range(1, 6)])
        checks = [line.split(":")[0] for line in logs if "SKILL.md check " in line]
        self.assertEqual(checks, [f"[trends] SKILL.md check {i}/4" for i in range(1, 5)])

    def _skills_rows(self):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute("SELECT * FROM skills ORDER BY skill_id").fetchall()
        finally:
            conn.close()

    def test_scan_without_ingest_does_not_write_skills(self):
        # An existing skill of a repo the scan finds must not be added to, replaced or removed.
        conn = sqlite3.connect(self.db)
        conn.execute(
            "INSERT INTO skills (skill_id, name, description, domain, repo, path, url, commit_sha, "
            "content_hash, raw_content, stars, score_total, updated_at) "
            "VALUES ('alpha/skills:old', 'old', 'old skill', 'base', 'alpha/skills', 'old/SKILL.md', "
            "'https://github.com/alpha/skills', 'oldsha', 'oldhash', 'old body', 7, 1.5, '2026-01-01T00:00:00Z')"
        )
        conn.commit()
        conn.close()
        before = self._skills_rows()
        self.assertEqual(len(before), 1)
        out, _, crawler, _ = self._scan(top_n=5, ingest=False)
        self.assertEqual({s.repo for s in out}, {"alpha/skills", "beta/skills", "delta/skills"})
        self.assertEqual(crawler.bundles, [])
        self.assertEqual(self._skills_rows(), before)  # same row count and identical content
        self.assertTrue(all("ingest" not in s.evidence for s in out))
        # control: the same scan with ingest=True does write the skills table
        out, _, _, _ = self._scan(top_n=5, ingest=True)
        after = self._skills_rows()
        self.assertGreater(len(after), len(before))
        self.assertIn(before[0], after)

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
        # Partial days round up; exactly `days` of history is enough.
        for span, status, need in ((13.5, "insufficient", 1), (13.99, "insufficient", 1), (14.0, "ok", None)):
            with tempfile.TemporaryDirectory() as tmp:
                db = Path(tmp) / "r.sqlite"
                store = TrendStore(db)
                store.record_snapshot("a/b", 10, 1, 0, 0, None, ts=NOW - timedelta(days=span))
                store.record_snapshot("a/b", 20, 1, 0, 0, None, ts=NOW)
                store.close()
                res = radar.backtest(db, days=14)
            self.assertEqual(res["status"], status, span)
            if need is not None:
                self.assertEqual(res["need_days"], need, span)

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

        # Codex r5: exact precision when the prediction partly misses. Early growth (before
        # T = NOW-14) is linear at `rate` stars/day, so the rising rank orders by rate; after T
        # the fastest repos stall and the slowest explode.
        def run(rates, post_gain, k=None):
            with tempfile.TemporaryDirectory() as tmp:
                db = Path(tmp) / "r.sqlite"
                store = TrendStore(db)
                for i, rate in enumerate(rates):
                    at_t = 1000 + rate * 30
                    for d in (44, 21, 14):
                        store.record_snapshot(f"o/p{i:02d}", 1000 + rate * (44 - d), 10, 0, 0, None,
                                              ts=NOW - timedelta(days=d))
                    store.record_snapshot(f"o/p{i:02d}", at_t + post_gain(i, rate), 10, 0, 0, None, ts=NOW)
                store.close()
                return radar.backtest(db, days=14) if k is None else radar.backtest(db, days=14, k=k)

        # 25 repos, k=20: predicted = p05..p24; p22-p24 stall, p00-p02 explode ->
        # actual top 20 = p00-p02 + p05..p21 -> 17 hits / 20.
        res = run(range(25), lambda i, r: 0 if i >= 22 else (5000 + i if i <= 2 else r * 14))
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["k"], 20)
        self.assertEqual(res["repos_evaluated"], 25)
        self.assertEqual(res["predicted"], [f"o/p{i:02d}" for i in range(24, 4, -1)])
        self.assertEqual(set(res["actual"]), {f"o/p{i:02d}" for i in (0, 1, 2, *range(5, 22))})
        self.assertEqual(res["hits"], 17)
        self.assertEqual(res["precision_at_20"], 17 / 20)
        # k=4 of 8 repos: predicted p04..p07; p07 stalls, p00 explodes -> actual {p00, p04, p05, p06}
        res = run(range(1, 9), lambda i, r: 0 if i == 7 else (9000 if i == 0 else r * 14), k=4)
        self.assertEqual(res["k"], 4)
        self.assertEqual(res["predicted"], ["o/p07", "o/p06", "o/p05", "o/p04"])
        self.assertEqual(res["actual"], ["o/p00", "o/p06", "o/p05", "o/p04"])
        self.assertEqual(res["hits"], 3)
        self.assertEqual(res["precision_at_20"], 3 / 4)
        # fewer repos than k: the actual k is the number of repos, so every repo is both
        # predicted and actual even when one stalls -> k=5, 5 hits.
        res = run(range(1, 6), lambda i, r: 0 if i == 4 else r * 14)
        self.assertEqual(res["k"], 5)
        self.assertEqual(res["hits"], 5)
        self.assertEqual(res["precision_at_20"], 1.0)
        # k=6 of 10 repos with 2 misses -> 4/6 (not 4/20, not 4/10)
        res = run(range(1, 11), lambda i, r: 0 if i >= 8 else (8000 + i if i <= 1 else r * 14), k=6)
        self.assertEqual(res["k"], 6)
        self.assertEqual(res["hits"], 4)
        self.assertEqual(res["precision_at_20"], 4 / 6)

        # The past age is the known age minus `days`: repos now 40 and 35 days old were 26 and 21
        # at T.
        from auto_skills_fetcher.trends.store import TrendScore

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "r.sqlite"
            store = TrendStore(db)
            for i in range(10):
                rate = (i % 5) + 1 + (0.5 if i < 5 else 0)
                repo = f"o/a{i}"
                for d in (44, 21, 14):
                    store.record_snapshot(repo, 1000 + rate * (44 - d), 10, 0, 0, None, ts=NOW - timedelta(days=d))
                store.record_snapshot(repo, 1000 + rate * 44, 10, 0, 0, None, ts=NOW)
                store.upsert_score(TrendScore(repo=repo, hot=0, rising=0, labels=[], reason="",
                                              evidence={"age_days": 40 if i < 5 else 35}, estimated=False,
                                              scanned_at=NOW))
            store.close()
            res = radar.backtest(db, days=14, k=4)
        # Ages 26 / 21 at T (both "new"): the 30-day windows clip to 26 and 21 days, so the 26-day
        # group shows the higher acceleration and fills the top 4. Using today's age (40 young /
        # 35 new, 30-day windows) ranks the cohorts separately and gives a4, a3, a0, a2.
        self.assertEqual(res["predicted"], ["o/a4", "o/a3", "o/a2", "o/a1"])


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
