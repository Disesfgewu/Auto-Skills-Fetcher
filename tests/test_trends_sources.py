from __future__ import annotations

import base64
import json
import re
import unittest
import urllib.error
import urllib.parse
import urllib.request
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
        # Codex r8: exact created: windows. 17 days = two full weeks plus a 3-day final partial
        # week, newest first, contiguous, non-overlapping, covering exactly [NOW-17d, NOW].
        http = FakeHttp(handler)
        topic_search(http, Budget(dict(UNLIMITED)), now=NOW, topics=["a"], days=17, min_stars=50)
        windows = [re.search(r"created:(\S+)\.\.(\S+)", _query(u)["q"]).groups() for u in http.calls]
        iso = lambda d: (NOW - timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
        self.assertEqual(windows, [(iso(7), iso(0)), (iso(14), iso(7)), (iso(17), iso(14))])
        self.assertEqual(windows[0][1], iso(0))
        self.assertEqual(windows[-1][0], iso(17))
        for newer, older in zip(windows, windows[1:]):
            self.assertEqual(older[1], newer[0])  # contiguous, no gap and no overlap
        # custom window size: 10 days in 4-day windows -> 4, 4, 2
        http = FakeHttp(handler)
        topic_search(http, Budget(dict(UNLIMITED)), now=NOW, topics=["a"], days=10, min_stars=0, window_days=4)
        windows = [re.search(r"created:(\S+)\.\.(\S+)", _query(u)["q"]).groups() for u in http.calls]
        self.assertEqual(windows, [(iso(4), iso(0)), (iso(8), iso(4)), (iso(10), iso(8))])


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


    def test_awesome_keeps_current_links_when_budget_runs_out_before_baseline(self):
        # Codex review r2: core budget of 1 fetched the README, then the history lookup ran dry and
        # the already-fetched links were dropped. They must be kept, with no baseline.
        def handler(url):
            if urllib.parse.urlsplit(url).path.endswith("/readme"):
                return _json({"path": "README.md", "content": _b64("- https://github.com/a/b")})
            raise AssertionError(url)

        out = awesome_list_diff(FakeHttp(handler), Budget({"core": 1}), now=NOW, list_repos=["l/r", "l/s"], days=7)
        self.assertEqual([(c.repo, c.meta["baseline"], c.meta["newly_added"]) for c in out], [("a/b", False, False)])

    def test_awesome_unreadable_readme_payloads_are_skipped_not_fatal(self):
        # 200 responses that are not a file (non-JSON body, or JSON without "content") are skipped.
        def handler(url):
            path = urllib.parse.urlsplit(url).path
            if path == "/repos/bad/json/readme":
                return 200, {}, b"<html>oops</html>"
            if path == "/repos/no/content/readme":
                return _json({"message": "weird"})
            if path == "/repos/ok/list/readme":
                return _json({"path": "README.md", "content": _b64("https://github.com/a/b")})
            if path.endswith("/commits"):
                return _json([{"sha": "old"}])
            if path.endswith("/contents/README.md"):
                return _json([{"type": "dir"}])  # a listing, not a file -> no baseline
            raise AssertionError(url)

        out = awesome_list_diff(FakeHttp(handler), Budget(dict(UNLIMITED)), now=NOW,
                                list_repos=["bad/json", "no/content", "ok/list"], days=7)
        self.assertEqual([(c.repo, c.meta["list_repo"], c.meta["baseline"]) for c in out], [("a/b", "ok/list", False)])

    def test_awesome_empty_old_readme_is_a_real_baseline(self):
        # Codex review r2: an existing-but-empty historical README was treated as "no baseline".
        def handler(url):
            path = urllib.parse.urlsplit(url).path
            if path.endswith("/readme"):
                return _json({"path": "README.md", "encoding": "base64", "content": _b64("https://github.com/a/b")})
            if path.endswith("/commits"):
                return _json([{"sha": "old"}])
            if path.endswith("/contents/README.md"):
                return _json({"encoding": "base64", "content": "", "size": 0})
            raise AssertionError(url)

        out = awesome_list_diff(FakeHttp(handler), Budget(dict(UNLIMITED)), now=NOW, list_repos=["l/r"], days=7)
        self.assertEqual([(c.repo, c.meta["baseline"], c.meta["newly_added"]) for c in out], [("a/b", True, True)])


class HnTests(unittest.TestCase):
    def test_hn_extracts_github_repos_with_points(self):
        hits = [
            {"objectID": "1", "title": "Show HN: skills", "url": "https://github.com/Foo/Skills", "points": 120},
            {"objectID": "2", "title": "Blog", "url": "https://example.com/post", "points": 50,
             "story_text": 'see <a href="https://github.com/bar/kit/tree/main">kit</a>'},
            {"objectID": "3", "title": "no gh", "url": "https://example.com", "points": 999},
            {"objectID": "4", "title": "dup lower", "url": "https://github.com/foo/skills", "points": 7},
            {"objectID": "5", "title": "embedded", "url": "https://example.com/@github.com/fake/one", "points": 80,
             "story_text": '<a href="https://example.com/?next=github.com/fake/two">x</a>'},
            {"objectID": "6", "title": "kit again", "url": "https://github.com/bar/kit", "points": 77},
            {"objectID": "7", "title": "kit tie", "url": "https://github.com/bar/kit", "points": 77},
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
        # a later story with more points replaces the earlier one; a tie keeps the first
        self.assertEqual(by_repo["bar/kit"].meta["points"], 77)
        self.assertEqual(by_repo["bar/kit"].meta["hn_url"], "https://news.ycombinator.com/item?id=6")
        # Token must never be sent to non-GitHub hosts: adapters pass no Authorization.
        self.assertTrue(all("Authorization" not in h for h in http.headers_seen))

    def test_hn_takes_repo_from_href_not_truncated_link_label(self):
        # Live scan logged `sybil-solutions/inference-optimisation-skil` not_found: HN shortens long
        # link labels ("...") and HTML-escapes "/" as &#x2F; in story_text. Only the href is complete.
        story = (
            'Built this: <a href="https:&#x2F;&#x2F;github.com&#x2F;sybil-solutions&#x2F;'
            'inference-optimisation-skills" rel="nofollow">https:&#x2F;&#x2F;github.com&#x2F;'
            'sybil-solutions&#x2F;inference-optimisation-skil...</a> and '
            '<a href="https://github.com/acme/kit">https://github.com/acme/ki…</a>'
        )
        hits = [{"objectID": "9", "title": "Show HN", "url": "", "points": 42, "story_text": story}]
        http = FakeHttp(lambda url: _json({"hits": hits}))
        out = hn_search(http, Budget(dict(UNLIMITED)), now=NOW, days=30, queries=["claude skills"])
        self.assertEqual(sorted(c.repo for c in out), ["acme/kit", "sybil-solutions/inference-optimisation-skills"])
        self.assertEqual(out[0].meta["points"], 42)


class ExtractReposTests(unittest.TestCase):
    def test_only_github_hosts_match(self):
        # Codex review r2: "github.com" inside another host name was extracted as a GitHub repo.
        text = ("https://notgithub.com/owner/repo https://evil-github.com/x/y gist.github.com/u/abc "
                "https://example.com/github.com/path/embedded "
                "and (https://github.com/real/one) www.github.com/real/two")
        self.assertEqual(sources.extract_repos(text), ["real/one", "real/two"])
        # Codex review r4: "github.com/..." inside another URL's path or query is not a GitHub link.
        for embedded in (
            "https://example.com/@github.com/owner/repo",
            "https://example.com/?next=github.com/owner/repo",
            "https://example.com/redirect?to=https://github.com/owner/repo",
            "https://github.com@evil.example/owner/repo",
            "example.com/@github.com/owner/repo",
            "example.com/?next=github.com/owner/repo",
            "user@github.com/owner/repo",
        ):
            self.assertEqual(sources.extract_repos(embedded), [], embedded)
        self.assertEqual(sources.extract_repos("<https://www.github.com/A/B?tab=readme> 'github.com/c/d'"),
                         ["a/b", "c/d"])
        # Codex r7: "(" inside a non-GitHub URL restarted matching. Generative check: no
        # separator in any non-GitHub URL (with or without scheme, in any wrapper) may expose a
        # "github.com/owner/repo" behind it; real GitHub links in the same wrappers still count.
        hosts = ("example.com", "evil.github.com.attacker.io", "github.com.evil", "notgithub.com", "localhost",
                 "user@example.com")
        seps = ("/", "/(", "/@", "/?next=", "#", "/%28", "/[", "/<", '/"', "/'", ";", ",", "|", '"', "'", "<", ">",
                "(", "[",
                "/](", "/)(", "/>", "/`", "/*", "/?u=https://", "/redirect?to=https://www.")
        wrappers = ("{}", "see {} now", "({})", "[t]({})", "[t]({}).", "<{}>", 'href="{}"', "href='{}'",
                    '<a href="{}">x</a>', "**{}**", "`{}`", "|{}|", "（{}）")
        n = 0
        for host in hosts:
            for scheme in ("https://", "http://", "", "www."):
                for sep in seps:
                    url = f"{scheme}{host}{sep}github.com/owner/repo"
                    for w in wrappers:
                        txt = w.format(url)
                        self.assertEqual(sources.extract_repos(txt), [], repr(txt))
                        n += 1
        self.assertGreater(n, 8000)
        for link in ("https://github.com/owner/repo", "http://www.github.com/Owner/Repo/tree/main",
                     "github.com/owner/repo", "www.github.com/owner/repo#readme", "GitHub.com/owner/repo"):
            for w in wrappers:
                txt = w.format(link)
                self.assertEqual(sources.extract_repos(txt), ["owner/repo"], repr(txt))
        self.assertEqual(sources.extract_repos("https://example.com/(github.com/owner/repo)"), [])
        self.assertEqual(sources.extract_repos("[https://example.com](https://github.com/a/b) <github.com/c/d>"),
                         ["a/b", "c/d"])
        # A markdown label after a non-GitHub URL in the same token does not start a fresh link;
        # nor does github.com glued to a preceding word.
        for txt in ('https://example.com/"[x](github.com/o/r)', "example.com/'[x](https://github.com/o/r)",
                    "foo(github.com/o/r)", "example.com](github.com/o/r)", 'next=example.com/"github.com/o/r',
                    "www.example.com@github.com/o/r", "https://x.io](github.com/o/r)", "foo[github.com/o/r]", "a.b<github.com/o/r>"):
            self.assertEqual(sources.extract_repos(txt), [], txt)
        self.assertEqual(sources.extract_repos("see [my site](github.com/o/r) and [a b](https://github.com/c/d)"),
                         ["o/r", "c/d"])
        # Trailing brackets and dots are all tail, in any order.
        for txt in ("(see github.com/o/r.)", "(https://github.com/o/r.)", "[github.com/o/r!]", "{https://github.com/o/r,}"):
            self.assertEqual(sources.extract_repos(txt), ["o/r"], txt)
        self.assertEqual(sources.extract_repos("https://[::1/x https://github.com/o/r"), ["o/r"])
        # Full URLs and bare links interleave in text order.
        self.assertEqual(sources.extract_repos("see https://github.com/a/b then github.com/c/d and "
                                               "https://github.com/e/f, finally github.com/g/h"),
                         ["a/b", "c/d", "e/f", "g/h"])

    def test_rejects_ellipsis_truncated_slugs(self):
        text = (
            "full https://github.com/owner/full-name, cut https://github.com/owner/full-na... "
            "and https://github.com/owner/other-na\u2026 plus [x](https://github.com/b/c)."
        )
        self.assertEqual(sources.extract_repos(text), ["owner/full-name", "b/c"])
        # Codex r5: trailing punctuation after the ellipsis hid the truncation
        # ("trunc...," / "trunc...!" were returned as acme/trunc). Every combination of an
        # ellipsis followed by sentence punctuation is still a truncated label.
        tails = ["", ",", "!", ".", ";", ":", "?", "*", "!.", ".,", ",.", "?!", ")", ").", "),", "].", "}", "!)",
                 "\u3002", "\uff0c", "\uff01", "\u3001", "\uff09\u3002"]
        for ellipsis in ("...", "\u2026", "....", ".\u2026", "\u2026.", "\u2026\u2026", "\u2026..."):
            for tail in tails:
                for prefix in ("https://github.com/", "https://www.github.com/", "github.com/"):
                    link = f"{prefix}acme/trunc{ellipsis}{tail}"
                    for txt in (link, f"see {link} now", f"({link})", f"[x]({link})"):
                        self.assertEqual(sources.extract_repos(txt), [], repr(txt))
        for cut in ("https://github.com/acme/trunc.../tree/main", "github.com/acme/trunc...?tab=readme",
                    "https://github.com/acme/trunc...#readme", "https://github.com/acme/trunc\u2026/blob/x"):
            self.assertEqual(sources.extract_repos(cut), [], cut)
        # Plain sentence punctuation (any mix, also full-width) after a complete link is not truncation.
        for tail in ("", ".", ",", "!", "?", ";", ":", "*", "..", "!.", ".,", "?!.", ",;:", ")", ").",
                     "\u3002", "\uff0c", "\uff01\u3002", "\u3001", "\uff1b", "\uff1a", "\uff1f", "\uff09\u3002"):
            for prefix in ("https://github.com/", "github.com/"):
                txt = f"try {prefix}Acme/Full.Name{tail} today"
                self.assertEqual(sources.extract_repos(txt), ["acme/full.name"], repr(txt))
        # dots inside a name are kept; only the trailing ones are sentence punctuation
        self.assertEqual(sources.extract_repos("github.com/a/b.c.d. and github.com/e/f..g!"), ["a/b.c.d", "e/f..g"])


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
        self._split_exhaustion_keeps_every_fetched_item()
        self._other_sources_keep_fetched_items()

    def _split_exhaustion_keeps_every_fetched_item(self):
        # Codex r5: a window with total_count > 1000 is split; when the budget ran out inside
        # the recursion, the items of the already-fetched parent pages were thrown away.
        def make_handler(split_wider_than_days):
            def handler(url):
                q = _query(url)
                m = re.search(r"created:(\S+)\.\.(\S+)", q["q"])
                lo = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                hi = datetime.strptime(m.group(2), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                width = (hi - lo).total_seconds() / 86400
                page = int(q.get("page", "1"))
                tag = f"w{int(width * 100)}-{int((NOW - lo).total_seconds() // 3600)}h"
                total = 2500 if width > split_wider_than_days else 600
                if total > 1000:  # split windows: one page of the window's top repos
                    items = [{"full_name": "shared/repo"}, {"full_name": f"{tag}/only"}]
                elif page == 1:  # leaf: a full page (asks for page 2) incl. the shared repo
                    items = [{"full_name": "shared/repo"}, {"full_name": f"{tag}/p1"}]
                else:
                    items = [{"full_name": f"{tag}/p2"}]
                return _json({"total_count": total, "items": items})
            return handler

        def run(search_budget, split_wider_than_days=4.0):
            http = FakeHttp(make_handler(split_wider_than_days))
            out = topic_search(http, Budget({"search": search_budget}), now=NOW, topics=["t"], days=7,
                               min_stars=0, per_page=2, max_pages=3)
            return http, {c.repo: c for c in out}

        # 7d root splits into two 3.5d leaves (left = older half first).
        http, out = run(1)  # root fetched, first leaf call has no budget
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(sorted(out), ["shared/repo", "w700-168h/only"])
        for c in out.values():
            self.assertEqual(c.meta["partition_total"], 2500)
            self.assertTrue(c.meta["truncated"])
            self.assertEqual(c.meta["topics"], ["t"])
        http, out = run(2)  # root + left leaf page 1; page 2 has no budget
        self.assertEqual(len(http.calls), 2)
        self.assertEqual(sorted(out), ["shared/repo", "w350-168h/p1", "w700-168h/only"])
        self.assertEqual(out["shared/repo"].meta["partition_total"], 600)  # the leaf result wins
        self.assertFalse(out["shared/repo"].meta["truncated"])
        self.assertEqual(out["w700-168h/only"].meta["partition_total"], 2500)
        http, out = run(3)  # + left leaf page 2; right leaf has no budget
        self.assertEqual(sorted(out), ["shared/repo", "w350-168h/p1", "w350-168h/p2", "w700-168h/only"])
        http, out = run(100)  # complete run still keeps the parent's own items
        self.assertEqual(len(http.calls), 5)
        self.assertEqual(sorted(out), ["shared/repo", "w350-168h/p1", "w350-168h/p2", "w350-84h/p1",
                                       "w350-84h/p2", "w700-168h/only"])
        self.assertEqual(out["shared/repo"].meta["partition_total"], 600)
        # two split levels: grandparent and parent pages both survive exhaustion in a grandchild
        http, out = run(2, split_wider_than_days=2.0)
        self.assertEqual(len(http.calls), 2)
        self.assertEqual(sorted(out), ["shared/repo", "w350-168h/only", "w700-168h/only"])
        http, out = run(3, split_wider_than_days=2.0)
        self.assertEqual(sorted(out), ["shared/repo", "w175-168h/p1", "w350-168h/only", "w700-168h/only"])
        self.assertEqual(out["shared/repo"].meta["partition_total"], 600)

    def _other_sources_keep_fetched_items(self):
        # marketplace: the search hits survive when the manifest fetch has no core budget
        def market(url):
            return _json({"items": [{"repository": {"full_name": "M/Market"}, "path": ".claude-plugin/marketplace.json"}]})

        out = marketplace_search(FakeHttp(market), Budget({"code_search": 1}), now=NOW)
        self.assertEqual([(c.repo, c.meta["role"]) for c in out], [("m/market", "marketplace")])
        # awesome: the first list's links survive when the second list has no budget
        def awesome(url):
            path = urllib.parse.urlsplit(url).path
            if path.endswith("/readme"):
                return _json({"path": "README.md", "content": _b64("[x](https://github.com/a/one)")})
            return _json([])

        out = awesome_list_diff(FakeHttp(awesome), Budget({"core": 2}), now=NOW, list_repos=["l/one", "l/two"])
        self.assertEqual([(c.repo, c.meta["list_repo"], c.meta["baseline"]) for c in out], [("a/one", "l/one", False)])
        # hn / keyword: earlier queries survive when a later query has no budget
        hn = FakeHttp(lambda url: _json({"hits": [{"objectID": "1", "points": 3, "url": "https://github.com/h/one"}]}))
        self.assertEqual([c.repo for c in hn_search(hn, Budget({"external": 1}), now=NOW, queries=["a", "b"])], ["h/one"])
        kw = FakeHttp(lambda url: _json({"items": [{"full_name": "K/" + _query(url)["q"]}]}))
        out = sources.keyword_search(kw, Budget({"search": 1}), now=NOW, queries=["a", "b"])
        self.assertEqual([c.repo for c in out], ["k/a"])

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
                "graphql": {"limit": 5000, "remaining": 4999},
            }})

        b = Budget.from_github(FakeHttp(handler), "tok")
        self.assertEqual(b.remaining("core"), 4321)
        self.assertEqual(b.remaining("search"), 12)
        self.assertEqual(b.remaining("code_search"), 9)
        self.assertEqual(b.remaining("graphql"), 4999)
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

    def test_fork_list_cut_by_budget_or_error_is_marked_truncated(self):
        # Codex review r2: a fork list cut short by the budget or a failed page was reported as complete.
        def handler_for(page2_status):
            def handler(url):
                path = urllib.parse.urlsplit(url).path
                if path == "/repos/o/r":
                    return _json({"full_name": "o/r"})
                if path == "/repos/o/r/forks":
                    if _query(url)["page"] == "1":
                        return _json([{"created_at": _iso(NOW - timedelta(hours=1))}] * 100)
                    return _json({"message": "boom"}, status=page2_status)
                return _json({"all": [1] * 52})
            return handler

        raw = fetch_repo_signals_raw(FakeHttp(handler_for(500)), Budget({"core": 2}), "o/r", now=NOW)
        self.assertTrue(raw["ok"] and raw["partial"])
        self.assertEqual(len(raw["fork_created_ats"]), 100)
        self.assertTrue(raw["forks_truncated"])
        raw = fetch_repo_signals_raw(FakeHttp(handler_for(500)), Budget(dict(UNLIMITED)), "o/r", now=NOW)
        self.assertFalse(raw["partial"])
        self.assertTrue(raw["forks_truncated"])
        self.assertEqual(raw["commits_4w"], 4)
        # a complete short list is not truncated
        raw = fetch_repo_signals_raw(FakeHttp(lambda u: _json([]) if "/forks" in u else _json({"full_name": "o/r"})),
                                     Budget(dict(UNLIMITED)), "o/r", now=NOW)
        self.assertFalse(raw["forks_truncated"])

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

    def test_fetch_signals_for_reports_progress_every_n(self):
        def handler(url):
            repo = urllib.parse.urlsplit(url).path.split("/")[3]
            if "/forks?" in url:
                return _json([])
            if url.endswith("/stats/participation"):
                return _json({"all": [1] * 52})
            return _json({"full_name": f"o/{repo}", "stargazers_count": 1, "forks_count": 0})

        logs: list[str] = []
        res, skipped = fetch_signals_for(
            FakeHttp(handler), Budget(dict(UNLIMITED)), ["o/a", "o/b", "o/c"], now=NOW,
            log=logs.append, progress_every=2,
        )
        self.assertEqual(sorted(res), ["o/a", "o/b", "o/c"])
        self.assertEqual(skipped, [])
        self.assertEqual(logs, ["[trends] signals 2/3 repo(s) (ok 2, skipped 0)",
                                "[trends] signals 3/3 repo(s) (ok 3, skipped 0)"])
        # the final count is printed once, even when it also lands on a multiple of N
        logs.clear()
        fetch_signals_for(FakeHttp(handler), Budget(dict(UNLIMITED)), ["o/a", "o/b"], now=NOW,
                          log=logs.append, progress_every=2)
        self.assertEqual(logs, ["[trends] signals 2/2 repo(s) (ok 2, skipped 0)"])
        # progress_every below 1 means every repo (never a modulo-by-zero)
        logs.clear()
        fetch_signals_for(FakeHttp(handler), Budget(dict(UNLIMITED)), ["o/a", "o/b"], now=NOW,
                          log=logs.append, progress_every=0)
        self.assertEqual([m.split(" (")[0] for m in logs], ["[trends] signals 1/2 repo(s)", "[trends] signals 2/2 repo(s)"])
        # default: silent (no log callback)
        res2, _ = fetch_signals_for(FakeHttp(handler), Budget(dict(UNLIMITED)), ["o/a"], now=NOW)
        self.assertEqual(list(res2), ["o/a"])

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

        # With enough budget every size partition is queried and results merge across partitions.
        per_size = {
            "0..1000": [{"path": "a/SKILL.md", "repository": {"full_name": "O/R"}},
                        {"path": "x/SKILL.md", "repository": {"full_name": "p/q"}}],
            "1001..5000": [{"path": "a/SKILL.md", "repository": {"full_name": "o/r"}},
                           {"path": "c/SKILL.md", "repository": {"full_name": "o/R"}},
                           {"path": "y/SKILL.md", "repository": {"full_name": "s/t"}}],
        }

        def handler2(url):
            size = _query(url)["q"].split("size:", 1)[1].split()[0]
            items = per_size[size]
            return _json({"total_count": len(items), "items": items})

        http2 = FakeHttp(handler2)
        out2 = code_search_skill_md(http2, Budget(dict(UNLIMITED)), now=NOW,
                                    size_partitions=["0..1000", "1001..5000"])
        sizes = sorted(_query(u)["q"].split("size:", 1)[1].split()[0] for u in http2.calls)
        self.assertEqual(sizes, ["0..1000", "1001..5000"])
        by_repo = {c.repo: c.meta["paths"] for c in out2}
        self.assertEqual(sorted(by_repo), ["o/r", "p/q", "s/t"])
        self.assertEqual(by_repo["o/r"], ["a/SKILL.md", "c/SKILL.md"])
        self.assertEqual(by_repo["p/q"], ["x/SKILL.md"])
        self.assertEqual(by_repo["s/t"], ["y/SKILL.md"])

        # Only blobs named exactly SKILL.md count; look-alike hits are dropped, and a repo whose
        # only hits are look-alikes is not a candidate at all.
        def handler3(url):
            return _json({"total_count": 6, "items": [
                {"path": "docs/NOTSKILL.md", "repository": {"full_name": "n/only"}},
                {"path": "my-SKILL.md", "repository": {"full_name": "n/only"}},
                {"path": "SKILL.md.bak", "repository": {"full_name": "m/ixed"}},
                {"path": "skill.md", "repository": {"full_name": "m/ixed"}},
                {"path": "SKILL.md", "repository": {"full_name": "m/ixed"}},
                {"path": "a/SKILL.md", "repository": {"full_name": "m/ixed"}},
            ]})

        out3 = code_search_skill_md(FakeHttp(handler3), Budget(dict(UNLIMITED)), now=NOW, size_partitions=["0..1000"])
        self.assertEqual({c.repo: c.meta["paths"] for c in out3}, {"m/ixed": ["SKILL.md", "a/SKILL.md"]})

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

    def test_token_not_forwarded_on_cross_host_redirect(self):
        # Codex review r1: urllib's redirect handler copied Authorization to the redirect target,
        # so a 30x from api.github.com to another host would leak the token.
        sent = []

        class Resp:
            status, headers = 200, {}

            def read(self):
                return b"{}"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=0):
            sent.append(req)
            return Resp()

        get = sources.default_http_get("SECRET")
        with mock.patch("urllib.request.urlopen", fake_urlopen):
            get("https://api.github.com/repos/o/r", {})
        req = sent[0]
        self.assertEqual(req.get_header("Authorization"), "Bearer SECRET")
        target = "https://other.example/sink"
        redirected = urllib.request.HTTPRedirectHandler().redirect_request(
            req, None, 302, "Found", {"location": target}, target)
        self.assertIsNone(redirected.get_header("Authorization"))
        self.assertEqual(redirected.get_header("User-agent"), "skillpack")

    def test_http_error_status_kept_when_error_body_is_truncated(self):
        # An HTTP error status is real information (404 -> not_found, 301 -> moved) even when its
        # body cannot be read; only a failed *successful* response is a network failure (status 0).
        import http.client
        import io

        class BadBody(io.BytesIO):
            def read(self, *a):
                raise http.client.IncompleteRead(b"", 5)

        def fake_urlopen(req, timeout=0):
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, BadBody())

        get = sources.default_http_get(None)
        with mock.patch("urllib.request.urlopen", fake_urlopen):
            self.assertEqual(get("https://api.github.com/repos/o/gone", {}), (404, {}, b""))
        # Codex r8: every error status (and its headers) survives an unreadable body, and the repo
        # fetcher classifies it: 404 not_found, 30x moved (with Location), anything else error.
        expected = {
            301: {"reason": "moved", "location": "https://api.github.com/repositories/1"},
            302: {"reason": "moved", "location": "https://api.github.com/repositories/1"},
            403: {"reason": "error", "status": 403},
            404: {"reason": "not_found"},
            410: {"reason": "error", "status": 410},
            500: {"reason": "error", "status": 500},
        }
        for code, want in expected.items():
            hdrs = {"Location": "https://api.github.com/repositories/1"} if code in (301, 302) else {"X-Code": str(code)}

            def raising(req, timeout=0, code=code, hdrs=hdrs):
                raise urllib.error.HTTPError(req.full_url, code, "err", hdrs, BadBody())

            with mock.patch("urllib.request.urlopen", raising):
                self.assertEqual(get("https://api.github.com/repos/o/r", {}), (code, hdrs, b""), code)
                res = sources.fetch_repo_signals_raw(get, Budget(dict(UNLIMITED)), "o/r", now=NOW)
            self.assertFalse(res["ok"], code)
            self.assertEqual({k: res[k] for k in want}, want, code)
            self.assertEqual(res.get("status"), want.get("status"), code)

    def test_default_http_get_truncated_body_is_a_network_failure(self):
        # Live scan crashed with http.client.IncompleteRead (an HTTPException, not an OSError)
        # when GitHub cut a large /forks response short; one flaky response must not kill a scan.
        import http.client

        class Resp:
            status, headers = 200, {}

            def read(self):
                raise http.client.IncompleteRead(b"partial", 10)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        get = sources.default_http_get("SECRET")
        with mock.patch("urllib.request.urlopen", lambda req, timeout=0: Resp()):
            self.assertEqual(get("https://api.github.com/repos/o/r/forks", {}), (0, {}, b""))
        with mock.patch("urllib.request.urlopen",
                        mock.Mock(side_effect=http.client.RemoteDisconnected("closed"))):
            self.assertEqual(get("https://api.github.com/repos/o/r", {}), (0, {}, b""))


if __name__ == "__main__":
    unittest.main()
