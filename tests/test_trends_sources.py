from __future__ import annotations

import base64
import json
import re
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from unittest import mock

from auto_skills_fetcher.trends import sources
from auto_skills_fetcher.trends.budget import Budget
from auto_skills_fetcher.trends.sources import (
    RepoCandidate,
    awesome_list_diff,
    code_search_skill_md,
    fetch_repo_signals_raw,
    fetch_signals_for,
    hn_search,
    marketplace_search,
    normalize_repo,
    skill_paths_last_commit,
    topic_search,
)

NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
UNLIMITED = {"core": 10_000, "search": 10_000, "code_search": 10_000, "graphql": 10_000, "external": 10_000}


def _json(payload, status=200, headers=None):
    return status, dict(headers or {}), json.dumps(payload).encode("utf-8")


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


class FakeHttp:
    """Routes requests to a handler(url) and records every call."""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[str] = []
        self.headers_seen: list[dict] = []

    def __call__(self, url, headers):
        self.calls.append(url)
        self.headers_seen.append(dict(headers))
        return self.handler(url)


def _query(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}


class NormalizeRepoTests(unittest.TestCase):
    def test_variants_normalize_to_owner_name(self):
        for raw in [
            "owner/name",
            "https://github.com/owner/name",
            "https://github.com/Owner/Name/",
            "http://www.github.com/owner/name.git",
            "https://github.com/owner/name/tree/main/skills/x",
            "github.com/owner/name#readme",
            "git@github.com:owner/name.git",
        ]:
            self.assertEqual(normalize_repo(raw), "owner/name", raw)

    def test_rejects_non_repo_links(self):
        for raw in [
            "https://github.com/topics/agent-skills",
            "https://github.com/owner",
            "https://example.com/owner/name",
            "https://github.com/orgs/foo/repos",
            "",
            None,
        ]:
            self.assertIsNone(normalize_repo(raw), raw)


class TopicSearchTests(unittest.TestCase):
    def _handler_by_width(self, big_width_days: float, big_total=2500, small_total=600):
        made: list[tuple[str, str, int]] = []

        def handler(url):
            q = _query(url)["q"]
            m = re.search(r"created:(\S+)\.\.(\S+)", q)
            start = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            end = datetime.strptime(m.group(2), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            width = (end - start).total_seconds() / 86400
            total = big_total if width > big_width_days else small_total
            page = int(_query(url).get("page", "1"))
            made.append((q, _query(url).get("page", "1"), total))
            items = [
                {
                    "full_name": f"o{int(start.timestamp())}/r{page}-{i}",
                    "stargazers_count": 100 + i,
                    "forks_count": 3,
                    "created_at": _iso(start),
                    "pushed_at": _iso(end),
                    "html_url": "https://github.com/x/y",
                }
                for i in range(2)
            ]
            return _json({"total_count": total, "items": items})

        return handler, made

    def test_topic_search_splits_when_over_1000(self):
        handler, made = self._handler_by_width(2.0)
        http = FakeHttp(handler)
        budget = Budget(dict(UNLIMITED))
        out = topic_search(http, budget, now=NOW, topics=["agent-skills"], days=7, min_stars=50, max_pages=1)
        # 7-day window -> 3.5 -> 1.75 days: 1 + 2 + 4 queries; only the 4 leaves contribute items.
        self.assertEqual(len(made), 7)
        for q, _, _ in made:
            self.assertIn("topic:agent-skills", q)
            self.assertIn("stars:>=50", q)
        self.assertEqual(len(out), 8)
        self.assertTrue(all(isinstance(c, RepoCandidate) and c.source == "topic" for c in out))
        self.assertTrue(all(c.meta["partition_total"] <= 1000 for c in out))
        self.assertEqual(sum(1 for _, _, t in made if t > 1000), 3)

    def test_topic_search_split_depth_capped_at_6(self):
        handler, made = self._handler_by_width(-1.0)  # always > 1000
        http = FakeHttp(handler)
        out = topic_search(http, Budget(dict(UNLIMITED)), now=NOW, topics=["t"], days=7, min_stars=0, max_pages=1)
        # Full binary tree of depth 6: 2^7 - 1 queries, 64 leaves kept despite truncation.
        self.assertEqual(len(made), 127)
        self.assertTrue(out)
        self.assertTrue(all(c.meta["truncated"] for c in out))

    def test_topic_search_weekly_windows_and_dedupe_across_topics(self):
        def handler(url):
            return _json({"total_count": 1, "items": [{"full_name": "Same/Repo", "stargazers_count": 60}]})

        http = FakeHttp(handler)
        out = topic_search(http, Budget(dict(UNLIMITED)), now=NOW, topics=["a", "b"], days=14, min_stars=50)
        self.assertEqual(len(http.calls), 4)  # 2 topics x 2 weekly windows
        self.assertEqual([c.repo for c in out], ["same/repo"])
        self.assertEqual(sorted(out[0].meta["topics"]), ["a", "b"])


class AwesomeDiffTests(unittest.TestCase):
    def test_awesome_diff_finds_newly_added_and_normalizes(self):
        current = "\n".join(
            [
                "- [one](https://github.com/a/one)",
                "- [one again](https://github.com/A/One/)",
                "- [two](https://github.com/b/two.git)",
                "- [three](https://github.com/c/three/tree/main/skills/x)",
                "- [topic](https://github.com/topics/agent-skills)",
                "- [self](https://github.com/list/awesome)",
            ]
        )
        old = "- [one](https://github.com/a/one)\n"

        def handler(url):
            path = urllib.parse.urlsplit(url).path
            q = _query(url)
            if path == "/repos/list/awesome/readme":
                return _json({"path": "README.md", "encoding": "base64", "content": _b64(current)})
            if path == "/repos/list/awesome/commits":
                self.assertEqual(q["path"], "README.md")
                self.assertTrue(q["until"].startswith("2026-11-23"))
                return _json([{"sha": "oldsha"}])
            if path == "/repos/list/awesome/contents/README.md" and q.get("ref") == "oldsha":
                return _json({"encoding": "base64", "content": _b64(old)})
            if path.startswith("/repos/gone/list"):
                return _json({"message": "Not Found"}, status=404)
            raise AssertionError(url)

        http = FakeHttp(handler)
        out = awesome_list_diff(http, Budget(dict(UNLIMITED)), now=NOW, list_repos=["gone/list", "https://github.com/list/awesome"], days=7)
        by_repo = {c.repo: c for c in out}
        self.assertEqual(sorted(by_repo), ["a/one", "b/two", "c/three"])
        self.assertFalse(by_repo["a/one"].meta["newly_added"])
        self.assertTrue(by_repo["b/two"].meta["newly_added"])
        self.assertTrue(by_repo["c/three"].meta["newly_added"])
        self.assertTrue(all(c.meta["list_repo"] == "list/awesome" and c.source == "awesome" for c in out))

    def test_awesome_without_baseline_marks_nothing_new(self):
        def handler(url):
            path = urllib.parse.urlsplit(url).path
            if path.endswith("/readme"):
                return _json({"path": "README.md", "content": _b64("https://github.com/x/y")})
            if path.endswith("/commits"):
                return _json([])
            raise AssertionError(url)

        out = awesome_list_diff(FakeHttp(handler), Budget(dict(UNLIMITED)), now=NOW, list_repos=["l/r"], days=7)
        self.assertEqual(len(out), 1)
        self.assertFalse(out[0].meta["newly_added"])
        self.assertFalse(out[0].meta["baseline"])


class HnTests(unittest.TestCase):
    def test_hn_extracts_github_repos_with_points(self):
        hits = [
            {"objectID": "1", "title": "Show HN: skills", "url": "https://github.com/Foo/Skills", "points": 120},
            {"objectID": "2", "title": "Blog", "url": "https://example.com/post", "points": 50,
             "story_text": 'see <a href="https://github.com/bar/kit/tree/main">kit</a>'},
            {"objectID": "3", "title": "no gh", "url": "https://example.com", "points": 999},
            {"objectID": "4", "title": "dup lower", "url": "https://github.com/foo/skills", "points": 7},
        ]

        def handler(url):
            self.assertTrue(url.startswith("https://hn.algolia.com/api/v1/"))
            q = _query(url)
            self.assertIn("created_at_i>", q["numericFilters"])
            return _json({"hits": hits if q["query"] == "claude skills" else []})

        http = FakeHttp(handler)
        out = hn_search(http, Budget(dict(UNLIMITED)), now=NOW, days=30, queries=["claude skills", "agent skills"])
        by_repo = {c.repo: c for c in out}
        self.assertEqual(sorted(by_repo), ["bar/kit", "foo/skills"])
        self.assertEqual(by_repo["foo/skills"].meta["points"], 120)
        self.assertEqual(by_repo["foo/skills"].meta["hn_url"], "https://news.ycombinator.com/item?id=1")
        self.assertEqual(by_repo["bar/kit"].meta["points"], 50)
        # Token must never be sent to non-GitHub hosts: adapters pass no Authorization.
        self.assertTrue(all("Authorization" not in h for h in http.headers_seen))


class BudgetTests(unittest.TestCase):
    def test_budget_exhaustion_returns_partial(self):
        def handler(url):
            q = _query(url)["q"]
            return _json({"total_count": 1, "items": [{"full_name": "o/" + q.split()[0].split(":")[1]}]})

        http = FakeHttp(handler)
        budget = Budget({"search": 2})
        out = topic_search(http, budget, now=NOW, topics=["a", "b", "c"], days=7, min_stars=1)
        self.assertEqual(len(http.calls), 2)
        self.assertEqual(len(out), 2)
        self.assertEqual(budget.remaining("search"), 0)
        self.assertFalse(budget.spend("search"))
        self.assertFalse(budget.spend("unknown-kind"))

    def test_repo_signals_partial_when_core_budget_runs_out(self):
        def handler(url):
            return _json({"full_name": "o/r", "stargazers_count": 5, "forks_count": 1})

        http = FakeHttp(handler)
        raw = fetch_repo_signals_raw(http, Budget({"core": 1}), "o/r", now=NOW)
        self.assertTrue(raw["ok"])
        self.assertTrue(raw["partial"])
        self.assertEqual(raw["stars"], 5)
        self.assertEqual(len(http.calls), 1)

    def test_refill_waits_at_most_60_seconds_total(self):
        clock = [0.0]
        slept: list[float] = []

        def fake_sleep(s):
            slept.append(s)
            clock[0] += s

        b = Budget({"search": 1}, refill={"search": (30, 60.0)}, clock=lambda: clock[0], sleep=fake_sleep)
        self.assertTrue(b.spend("search"))
        clock[0] = 20.0
        self.assertTrue(b.spend("search"))  # waits 40s, refills to 30
        self.assertEqual(slept, [40.0])
        self.assertEqual(b.remaining("search"), 29)
        for _ in range(29):
            self.assertTrue(b.spend("search"))
        self.assertFalse(b.spend("search"))  # another 60s wait would exceed the 60s cap
        self.assertEqual(sum(slept), 40.0)

    def test_from_github_reads_rate_limit(self):
        def handler(url):
            self.assertTrue(url.endswith("/rate_limit"))
            return _json({"resources": {
                "core": {"limit": 5000, "remaining": 4321},
                "search": {"limit": 30, "remaining": 12},
                "code_search": {"limit": 10, "remaining": 9},
                "graphql": {"limit": 5000, "remaining": 5000},
            }})

        b = Budget.from_github(FakeHttp(handler), "tok")
        self.assertEqual(b.remaining("core"), 4321)
        self.assertEqual(b.remaining("search"), 12)
        self.assertEqual(b.remaining("code_search"), 9)
        self.assertGreater(b.remaining("external"), 0)

    def test_from_github_falls_back_when_unreachable(self):
        b = Budget.from_github(FakeHttp(lambda url: (0, {}, b"")), "")
        self.assertEqual(b.remaining("core"), 60)
        self.assertEqual(b.remaining("code_search"), 0)


class RepoSignalTests(unittest.TestCase):
    def test_repo_404_skipped(self):
        def handler(url):
            path = urllib.parse.urlsplit(url).path
            if path.startswith("/repos/gone/repo"):
                return _json({"message": "Not Found"}, status=404)
            if path.startswith("/repos/old/name"):
                return 301, {"Location": "https://api.github.com/repositories/1"}, b""
            if path == "/repos/ok/repo":
                return _json({"full_name": "ok/repo", "stargazers_count": 10, "forks_count": 2})
            if path == "/repos/ok/repo/forks":
                return _json([])
            if path == "/repos/ok/repo/stats/participation":
                return 202, {}, b"{}"
            raise AssertionError(url)

        http = FakeHttp(handler)
        budget = Budget(dict(UNLIMITED))
        raw = fetch_repo_signals_raw(http, budget, "gone/repo", now=NOW)
        self.assertFalse(raw["ok"])
        self.assertEqual(raw["reason"], "not_found")

        results, skipped = fetch_signals_for(http, budget, ["gone/repo", "old/name", "ok/repo"], now=NOW)
        self.assertEqual(list(results), ["ok/repo"])
        self.assertEqual(dict(skipped), {"gone/repo": "not_found", "old/name": "moved"})
        self.assertIsNone(results["ok/repo"]["commits_4w"])  # 202 -> None
        self.assertEqual(results["ok/repo"]["stars"], 10)

    def test_renamed_repo_followed_redirect_is_flagged(self):
        def handler(url):
            return _json({"full_name": "Renamed/Name", "stargazers_count": 1}) if url.endswith("/repos/old/name") else _json([])

        raw = fetch_repo_signals_raw(FakeHttp(handler), Budget(dict(UNLIMITED)), "old/name", now=NOW)
        self.assertFalse(raw["ok"])
        self.assertEqual(raw["reason"], "moved")
        self.assertEqual(raw["moved_to"], "renamed/name")

    def test_fork_pagination_stops_at_30_days(self):
        def forks_page(page):
            if page == 1:
                return [{"created_at": _iso(NOW - timedelta(days=1 + i * 0.1))} for i in range(100)]
            if page == 2:  # crosses the 30-day cutoff halfway
                return [{"created_at": _iso(NOW - timedelta(days=20 + i * 0.37))} for i in range(100)]
            raise AssertionError(f"page {page} should not be requested")

        def handler(url):
            path = urllib.parse.urlsplit(url).path
            q = _query(url)
            if path == "/repos/o/r":
                return _json({
                    "full_name": "o/r", "stargazers_count": 900, "forks_count": 250,
                    "subscribers_count": 12, "open_issues_count": 3,
                    "created_at": "2026-10-01T00:00:00Z", "pushed_at": "2026-11-29T00:00:00Z",
                })
            if path == "/repos/o/r/forks":
                self.assertEqual(q["sort"], "newest")
                return _json(forks_page(int(q.get("page", "1"))))
            if path == "/repos/o/r/stats/participation":
                return _json({"all": [0] * 48 + [1, 2, 3, 4], "owner": [0] * 52})
            raise AssertionError(url)

        http = FakeHttp(handler)
        raw = fetch_repo_signals_raw(http, Budget(dict(UNLIMITED)), "o/r", now=NOW)
        self.assertTrue(raw["ok"])
        self.assertFalse(raw["partial"])
        fork_calls = [u for u in http.calls if "/forks" in u]
        self.assertEqual(len(fork_calls), 2)
        cutoff = NOW - timedelta(days=30)
        self.assertTrue(all(d >= cutoff for d in raw["fork_created_ats"]))
        self.assertEqual(len(raw["fork_created_ats"]), 100 + 28)  # 20 + i*0.37 <= 30 -> i in 0..27
        self.assertFalse(raw["forks_truncated"])
        self.assertEqual(raw["commits_4w"], 10)
        self.assertEqual(raw["watchers"], 12)
        self.assertEqual(raw["open_issues"], 3)
        self.assertEqual(raw["created_at"], datetime(2026, 10, 1, tzinfo=timezone.utc))

    def test_fork_pagination_capped_at_10_pages(self):
        def handler(url):
            path = urllib.parse.urlsplit(url).path
            if path == "/repos/o/r":
                return _json({"full_name": "o/r"})
            if path == "/repos/o/r/forks":
                return _json([{"created_at": _iso(NOW - timedelta(hours=1))}] * 100)
            return 202, {}, b""

        http = FakeHttp(handler)
        raw = fetch_repo_signals_raw(http, Budget(dict(UNLIMITED)), "o/r", now=NOW)
        # Viral new repos (e.g. 606 forks in a week) need more than 5 pages.
        self.assertEqual(sum(1 for u in http.calls if "/forks" in u), 10)
        self.assertEqual(len(raw["fork_created_ats"]), 1000)
        self.assertTrue(raw["forks_truncated"])

    def test_606_forks_counted_fully(self):
        def handler(url):
            path = urllib.parse.urlsplit(url).path
            if path == "/repos/o/r":
                return _json({"full_name": "o/r", "stargazers_count": 3000, "forks_count": 606})
            if path == "/repos/o/r/forks":
                page = int(_query(url).get("page", "1"))
                n = max(0, min(100, 606 - (page - 1) * 100))
                return _json([{"created_at": _iso(NOW - timedelta(hours=1))}] * n)
            return 202, {}, b""

        raw = fetch_repo_signals_raw(FakeHttp(handler), Budget(dict(UNLIMITED)), "o/r", now=NOW)
        self.assertEqual(len(raw["fork_created_ats"]), 606)
        self.assertFalse(raw["forks_truncated"])

    def test_skill_paths_last_commit(self):
        def handler(url):
            q = _query(url)
            if q["path"] == "skills/a/SKILL.md":
                return _json([{"commit": {"committer": {"date": _iso(NOW - timedelta(days=3))}}}])
            return _json([])

        out = skill_paths_last_commit(FakeHttp(handler), Budget(dict(UNLIMITED)), "o/r",
                                      ["skills/a/SKILL.md", "skills/b/SKILL.md"], now=NOW)
        self.assertEqual(out, {"skills/a/SKILL.md": 3})


class CodeAndMarketplaceTests(unittest.TestCase):
    def test_code_search_groups_paths_by_repo(self):
        def handler(url):
            q = _query(url)["q"]
            self.assertIn("filename:SKILL.md", q)
            self.assertIn("size:", q)
            return _json({"total_count": 2, "items": [
                {"path": "a/SKILL.md", "repository": {"full_name": "O/R"}},
                {"path": "b/SKILL.md", "repository": {"full_name": "o/r"}},
            ]})

        http = FakeHttp(handler)
        out = code_search_skill_md(http, Budget({"code_search": 1}), now=NOW, size_partitions=["0..1000", "1001..5000"])
        self.assertEqual(len(http.calls), 1)  # budget for one call only
        self.assertEqual([c.repo for c in out], ["o/r"])
        self.assertEqual(out[0].meta["paths"], ["a/SKILL.md", "b/SKILL.md"])

    def test_marketplace_search_parses_plugin_sources(self):
        manifest = {"plugins": [
            {"name": "local", "source": "./plugins/local"},
            {"name": "gh", "source": {"source": "github", "repo": "Ext/Plugin"}},
            {"name": "url", "source": {"source": "url", "url": "https://github.com/u/p.git"}},
        ]}

        def handler(url):
            path = urllib.parse.urlsplit(url).path
            if path == "/search/code":
                return _json({"items": [{"path": ".claude-plugin/marketplace.json", "repository": {"full_name": "m/market"}}]})
            if path == "/repos/m/market/contents/.claude-plugin/marketplace.json":
                return _json({"content": _b64(json.dumps(manifest))})
            raise AssertionError(url)

        out = marketplace_search(FakeHttp(handler), Budget(dict(UNLIMITED)), now=NOW)
        by_repo = {c.repo: c.meta for c in out}
        self.assertEqual(sorted(by_repo), ["ext/plugin", "m/market", "u/p"])
        self.assertEqual(by_repo["m/market"]["role"], "marketplace")
        self.assertEqual(by_repo["ext/plugin"]["marketplace"], "m/market")


class DefaultHttpGetTests(unittest.TestCase):
    def test_user_agent_token_scope_and_etag_cache(self):
        sent = []

        class Resp:
            def __init__(self, status, body, headers):
                self.status, self._body, self.headers = status, body, headers

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=0):
            sent.append(req)
            if req.get_header("If-none-match") == '"e1"':
                import urllib.error
                raise urllib.error.HTTPError(req.full_url, 304, "Not Modified", {}, None)
            return Resp(200, b'{"x": 1}', {"ETag": '"e1"'})

        get = sources.default_http_get("SECRET")
        with mock.patch("urllib.request.urlopen", fake_urlopen):
            s1, _, b1 = get("https://api.github.com/repos/o/r", {})
            s2, _, b2 = get("https://api.github.com/repos/o/r", {})
            get("https://hn.algolia.com/api/v1/search?query=x", {})
        self.assertEqual((s1, b1), (200, b'{"x": 1}'))
        self.assertEqual((s2, b2), (200, b'{"x": 1}'))  # served from ETag cache on 304
        self.assertEqual(sent[0].get_header("User-agent"), "skillpack")
        self.assertEqual(sent[0].get_header("Authorization"), "Bearer SECRET")
        self.assertIsNone(sent[2].get_header("Authorization"))
        self.assertEqual(sent[2].get_header("User-agent"), "skillpack")


if __name__ == "__main__":
    unittest.main()
