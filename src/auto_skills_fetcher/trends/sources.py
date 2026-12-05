"""Candidate source adapters (S1-S6) and raw per-repo signal fetchers for the trend radar.

All HTTP goes through an injected ``http_get(url, headers) -> (status, headers, body_bytes)``
and every call is charged to ``Budget.spend(kind)`` first. When the budget runs out an
adapter stops and returns the partial result it already has; it never raises for that.

Scope is SKILL.md skills only (incl. skills shipped in Claude plugin marketplaces); MCP
servers and Cursor rules are out of scope.
"""

from __future__ import annotations

import base64
import html
import http.client
import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from ..crawler import is_skill_md_path
from .budget import Budget

GITHUB_API = "https://api.github.com"
HN_API = "https://hn.algolia.com/api/v1"
USER_AGENT = "skillpack"
GH_HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}

SEARCH_CAP = 1000
MAX_SPLIT_DEPTH = 6
FORK_WINDOW_DAYS = 30
MAX_FORK_PAGES = 10  # 1000 forks; viral new repos exceed 500 in a week

DEFAULT_TOPICS = (
    "agent-skills",
    "claude-skills",
    "claude-code-skills",
    "agent-skill",
    "codex-skills",
    "gemini-skills",
    "claude-plugin",
    "claude-code-plugin",
)
DEFAULT_HN_QUERIES = ("claude skills", "agent skills", "SKILL.md", "claude code skill")
DEFAULT_SIZE_PARTITIONS = ("0..1500", "1501..4000", "4001..10000", "10001..25000", ">25000")

# First path segments on github.com that are never "owner/repo".
_RESERVED_OWNERS = {
    "about", "apps", "collections", "contact", "customer-stories", "enterprise", "events",
    "explore", "features", "github", "issues", "login", "marketplace", "new", "notifications",
    "orgs", "organizations", "pricing", "pulls", "search", "security", "settings", "site",
    "sponsors", "topics", "trending", "users", "join", "codespaces", "readme", "resources",
}
_GH_HOSTS = ("github.com", "www.github.com")
_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_HREF_RE = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
# Sentence punctuation that may follow a link in prose (ASCII and full-width), plus markdown
# emphasis / table-cell closers; never "\u2026".
_LINK_TAIL = frozenset(".,;:!?*|~\u3002\uff0c\u3001\uff1b\uff1a\uff01\uff1f\uff09\u300d\u300f\u3011")
# extract_repos tokenizer. Characters that can never appear in a URL (RFC 3986) and quotes end
# a segment of a whitespace token; "](" ends a markdown link label.
_HARD_DELIMS = frozenset("\"'<>`")
# Leading openers stripped before deciding what a segment is (brackets, emphasis, table pipe).
_OPENERS = "([{*|~\uff08\u300c\u300e\u3010"
_TAIL = _LINK_TAIL | frozenset(")]}")
# A segment containing any of these looks like part of a host/path/query; whatever follows it
# in the same whitespace token belongs to that URL and is never a link of its own.
_URLISH = frozenset("/.:@?#%&;,\\")
_ATTR_RE = re.compile(r"[A-Za-z][A-Za-z0-9_:-]*=")

HttpGet = Callable[[str, dict], tuple]


class BudgetExhausted(Exception):
    """Internal signal: stop the adapter and return what we have."""


@dataclass
class RepoCandidate:
    repo: str
    source: str
    meta: dict = field(default_factory=dict)


# ---------------------------------------------------------------- helpers


def normalize_repo(url_or_slug: str | None) -> str | None:
    """Normalize a GitHub URL / slug to lowercase ``owner/name``; None if not a repo link."""
    if not url_or_slug or not isinstance(url_or_slug, str):
        return None
    s = url_or_slug.strip().strip("<>()[]\"'")
    if s.startswith("git@github.com:"):
        s = s[len("git@github.com:"):]
    elif "://" in s or s.lower().startswith(("github.com/", "www.github.com/")):
        if "://" not in s:
            s = "https://" + s
        parts = urllib.parse.urlsplit(s)
        if (parts.hostname or "").lower() not in _GH_HOSTS:
            return None
        s = parts.path
    s = s.split("#", 1)[0].split("?", 1)[0].strip("/")
    segs = [p for p in s.split("/") if p]
    if len(segs) < 2:
        return None
    owner, name = segs[0], segs[1]
    if name.lower().endswith(".git"):
        name = name[:-4]
    if owner.lower() in _RESERVED_OWNERS or not _NAME_RE.match(owner) or not _REPO_RE.match(name):
        return None
    if name in (".", ".."):
        return None
    return f"{owner}/{name}".lower()


def extract_repos(text: str) -> list[str]:
    """All distinct normalized repos linked from free text, in first-seen order.

    Text is split on whitespace into tokens, and a token into segments only at characters that
    cannot be part of a URL (quotes, ``<``, ``>``, backtick) or at a markdown ``](``. A segment
    containing ``://`` or starting with ``www.`` is one URL as a whole: it counts only when its
    hostname is exactly github.com / www.github.com, and nothing inside it is looked at again. A
    bare ``github.com/o/r`` counts only when its segment starts with it (after opening brackets).
    Once a segment other than markup (openers, ``href=``) appears, the rest of the token is part
    of it and contributes nothing (``example.com/"github.com/o/r`` is not a link), until a
    markdown label's ``](``.
    """
    seen: dict[str, None] = {}
    for token in (text or "").split():
        for seg in _segments(token):
            r = _segment_repo(seg)
            if r:
                seen.setdefault(r, None)
    return list(seen)


def _segments(token: str) -> list[str]:
    """Segments of one whitespace token that may hold a link of their own (see extract_repos)."""
    out: list[str] = []
    tainted = False
    seg_start = 0
    i = 0
    n = len(token)

    def close(seg: str) -> None:
        nonlocal tainted
        if not tainted and seg:
            out.append(seg)
        if not _is_markup(seg):
            tainted = True

    while i < n:
        ch = token[i]
        if ch in _HARD_DELIMS:
            close(token[seg_start:i])
            seg_start = i = i + 1
            continue
        if token.startswith("](", i):
            seg = token[seg_start:i]
            # A markdown label "[...](": the target starts a fresh link. Inside a URL ("x.com/](")
            # it is just more of that URL.
            if not tainted and (seg.startswith("[") or not _is_urlish(seg)):
                close(seg)
                tainted = False
                seg_start = i = i + 2  # the target starts right after "]("
                continue
        i += 1
    close(token[seg_start:])
    return out


def _is_markup(seg: str) -> bool:
    """Only markup may precede a link inside one token: nothing but openers or an HTML attribute
    start (``href=``). Any other text (a word, a host, a path, a tag name: ``x>github.com/o/r``
    may itself be a URL) means what follows is part of it."""
    s = seg.lstrip(_OPENERS)
    return not s or bool(_ATTR_RE.fullmatch(s))


def _is_urlish(seg: str) -> bool:
    return any(c in _URLISH for c in seg)


def _segment_repo(seg: str) -> str | None:
    s = seg.lstrip(_OPENERS)
    low = s.lower()
    # A URL is taken as a whole: normalize_repo accepts it only when the hostname is exactly
    # github.com / www.github.com (a scheme-less one only when it starts with that host).
    if "://" not in s and not low.startswith(("www.", "github.com/")):
        return None
    link = _strip_link_tail(s)
    if not link:
        return None
    try:
        r = normalize_repo(link)
    except ValueError:  # urlsplit: malformed IPv6 host
        return None
    # "github.com/o/na.../tree/x": the ellipsis can also sit before a path or query.
    return r if r and not r.endswith("...") else None


def _strip_link_tail(link: str) -> str | None:
    """Drop trailing sentence punctuation and closing brackets one char at a time; None when
    what remains is a shortened link label ("github.com/o/long-na..." / "...na\u2026", also
    before "!", ",", "\u3002", ")" ...). A repo name never contains a bracket."""
    while True:
        if link.endswith(("...", "\u2026")):
            return None
        if not link or link[-1] not in _TAIL:
            return link
        link = link[:-1]


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now(now: datetime | None) -> datetime:
    return now if now is not None else datetime.now(timezone.utc)


def _call(http_get: HttpGet, budget: Budget, kind: str, url: str, headers: dict | None = None):
    """Spend budget then GET; returns (status, headers, parsed_json_or_None)."""
    if not budget.spend(kind):
        raise BudgetExhausted(kind)
    hdrs = dict(GH_HEADERS) if url.startswith(GITHUB_API) else {"Accept": "application/json"}
    hdrs.update(headers or {})
    status, resp_headers, body = http_get(url, hdrs)
    payload = None
    if body:
        try:
            payload = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            payload = None
    return status, resp_headers or {}, payload


def _b64_text(payload: Any) -> str | None:
    # An existing empty file has content "" and is a real (empty) text, not a missing one.
    if not isinstance(payload, dict) or not isinstance(payload.get("content"), str):
        return None
    try:
        return base64.b64decode(payload["content"]).decode("utf-8", errors="replace")
    except (ValueError, TypeError):
        return None


def _repo_meta(item: dict) -> dict:
    return {
        "stars": int(item.get("stargazers_count") or 0),
        "forks": int(item.get("forks_count") or 0),
        "created_at": item.get("created_at"),
        "pushed_at": item.get("pushed_at"),
        "description": item.get("description") or "",
        "html_url": item.get("html_url") or "",
        "topics": list(item.get("topics") or []),
    }


def _search_url(path: str, q: str, *, per_page: int, page: int, sort: str | None = None) -> str:
    params = {"q": q, "per_page": str(per_page), "page": str(page)}
    if sort:
        params.update({"sort": sort, "order": "desc"})
    return f"{GITHUB_API}/search/{path}?{urllib.parse.urlencode(params)}"


# ---------------------------------------------------------------- S1 topic search


def topic_search(
    http_get: HttpGet,
    budget: Budget,
    *,
    now: datetime | None = None,
    topics: Iterable[str] = DEFAULT_TOPICS,
    days: int = 90,
    min_stars: int = 10,
    per_page: int = 100,
    max_pages: int = 10,
    window_days: int = 7,
    max_depth: int = MAX_SPLIT_DEPTH,
) -> list[RepoCandidate]:
    """``topic:`` repo search split into weekly ``created:`` windows; a window whose
    total_count exceeds 1000 is halved recursively (at most ``max_depth`` levels)."""
    end = _now(now)
    start = end - timedelta(days=max(1, days))
    out: dict[str, RepoCandidate] = {}

    def keep(topic: str, items: list, q: str, total: int, truncated: bool) -> None:
        for item in items:
            repo = normalize_repo(item.get("full_name"))
            if not repo:
                continue
            if repo in out:
                if topic not in out[repo].meta["topics"]:
                    out[repo].meta["topics"].append(topic)
                continue
            meta = _repo_meta(item)
            meta["repo_topics"] = meta.pop("topics")
            meta.update({"topics": [topic], "query": q, "partition_total": total, "truncated": truncated})
            out[repo] = RepoCandidate(repo, "topic", meta)

    def run(topic: str, lo: datetime, hi: datetime, depth: int) -> None:
        q = f"topic:{topic} created:{_iso(lo)}..{_iso(hi)} stars:>={min_stars}"
        page = 1
        status, _, payload = _call(http_get, budget, "search", _search_url("repositories", q, per_page=per_page, page=page, sort="stars"))
        if status != 200 or not isinstance(payload, dict):
            return
        total = int(payload.get("total_count") or 0)
        if total > SEARCH_CAP and depth < max_depth and (hi - lo).total_seconds() > 2:
            mid = lo + (hi - lo) / 2
            try:
                run(topic, lo, mid, depth + 1)
                run(topic, mid, hi, depth + 1)
            finally:
                # The parent page was already paid for: keep its repos even when the budget
                # runs out inside the split (sub-window results, fetched first, take precedence).
                keep(topic, payload.get("items") or [], q, total, True)
            return
        truncated = total > SEARCH_CAP
        while True:
            items = payload.get("items") or []
            keep(topic, items, q, total, truncated)
            page += 1
            if len(items) < per_page or page > max_pages or (page - 1) * per_page >= SEARCH_CAP:
                return
            status, _, payload = _call(http_get, budget, "search", _search_url("repositories", q, per_page=per_page, page=page, sort="stars"))
            if status != 200 or not isinstance(payload, dict):
                return

    try:
        for topic in topics:
            hi = end
            while hi > start:
                lo = max(start, hi - timedelta(days=window_days))
                run(topic, lo, hi, 0)
                hi = lo
    except BudgetExhausted:
        pass
    return list(out.values())


# ---------------------------------------------------------------- S2 keyword search


def keyword_search(
    http_get: HttpGet,
    budget: Budget,
    *,
    now: datetime | None = None,
    queries: Iterable[str] = (),
    per_page: int = 30,
) -> list[RepoCandidate]:
    """Repo search for each query (e.g. ``GitHubCrawler.build_trending_repo_queries``), first page."""
    out: dict[str, RepoCandidate] = {}
    try:
        for q in queries:
            status, _, payload = _call(http_get, budget, "search", _search_url("repositories", q, per_page=per_page, page=1, sort="stars"))
            if status != 200 or not isinstance(payload, dict):
                continue
            for item in payload.get("items") or []:
                repo = normalize_repo(item.get("full_name"))
                if repo and repo not in out:
                    meta = _repo_meta(item)
                    meta["query"] = q
                    out[repo] = RepoCandidate(repo, "keyword", meta)
    except BudgetExhausted:
        pass
    return list(out.values())


# ---------------------------------------------------------------- S3 code search


def code_search_skill_md(
    http_get: HttpGet,
    budget: Budget,
    *,
    now: datetime | None = None,
    size_partitions: Iterable[str] = DEFAULT_SIZE_PARTITIONS,
    extra_query: str = "",
    per_page: int = 100,
) -> list[RepoCandidate]:
    """``filename:SKILL.md size:<bucket>`` code search; one candidate per repo with its paths."""
    out: dict[str, RepoCandidate] = {}
    try:
        for bucket in size_partitions:
            q = " ".join(p for p in ("filename:SKILL.md", extra_query, f"size:{bucket}") if p)
            status, _, payload = _call(http_get, budget, "code_search", _search_url("code", q, per_page=per_page, page=1))
            if status != 200 or not isinstance(payload, dict):
                continue
            for item in payload.get("items") or []:
                repo = normalize_repo((item.get("repository") or {}).get("full_name"))
                path = item.get("path") or ""
                # code search's filename: qualifier is not an exact basename match
                if not repo or not is_skill_md_path(path):
                    continue
                cand = out.setdefault(repo, RepoCandidate(repo, "code_search", {"paths": []}))
                if path not in cand.meta["paths"]:
                    cand.meta["paths"].append(path)
    except BudgetExhausted:
        pass
    return list(out.values())


# ---------------------------------------------------------------- S4 awesome list diff


def _readme_links(http_get: HttpGet, budget: Budget, list_repo: str, now: datetime, days: int):
    """Return (current_repos, old_repos_or_None)."""
    status, _, payload = _call(http_get, budget, "core", f"{GITHUB_API}/repos/{list_repo}/readme")
    current = _b64_text(payload) if status == 200 else None
    if current is None:
        return None, None
    path = (payload or {}).get("path") or "README.md"
    until = _iso(now - timedelta(days=days))
    params = urllib.parse.urlencode({"path": path, "until": until, "per_page": "1"})
    old = None
    try:
        status, _, commits = _call(http_get, budget, "core", f"{GITHUB_API}/repos/{list_repo}/commits?{params}")
        if status == 200 and isinstance(commits, list) and commits and commits[0].get("sha"):
            ref = urllib.parse.urlencode({"ref": commits[0]["sha"]})
            url = f"{GITHUB_API}/repos/{list_repo}/contents/{urllib.parse.quote(path)}?{ref}"
            status, _, old_payload = _call(http_get, budget, "core", url)
            text = _b64_text(old_payload) if status == 200 else None
            old = set(extract_repos(text)) if text is not None else None
    except BudgetExhausted:
        old = None  # keep the links already fetched; without a baseline nothing is "new"
    return extract_repos(current), old


def awesome_list_diff(
    http_get: HttpGet,
    budget: Budget,
    *,
    now: datetime | None = None,
    list_repos: Iterable[str] = (),
    days: int = 7,
) -> list[RepoCandidate]:
    """Compare each curated list's README now vs ``days`` ago. One candidate per
    (list, repo); ``newly_added`` is True only when a baseline README existed and the
    link was absent from it (no baseline -> nothing is flagged new, ``baseline`` False)."""
    now_ = _now(now)
    out: list[RepoCandidate] = []
    skipped: list[str] = []
    try:
        for raw in list_repos:
            list_repo = normalize_repo(raw)
            if not list_repo:
                continue
            current, old = _readme_links(http_get, budget, list_repo, now_, days)
            if current is None:
                skipped.append(list_repo)
                continue
            for repo in current:
                if repo == list_repo:
                    continue
                out.append(
                    RepoCandidate(
                        repo,
                        "awesome",
                        {"list_repo": list_repo, "newly_added": old is not None and repo not in old, "baseline": old is not None},
                    )
                )
    except BudgetExhausted:
        pass
    return out


# ---------------------------------------------------------------- S5 plugin marketplace


def _marketplace_refs(manifest: Any) -> list[str]:
    refs: list[str] = []
    plugins = manifest.get("plugins") if isinstance(manifest, dict) else None
    for p in plugins or []:
        src = p.get("source") if isinstance(p, dict) else None
        cand = None
        if isinstance(src, dict):
            cand = src.get("repo") or src.get("url")
        elif isinstance(src, str) and not src.startswith("."):
            cand = src
        repo = normalize_repo(cand) if cand else None
        if repo and repo not in refs:
            refs.append(repo)
    return refs


def marketplace_search(
    http_get: HttpGet,
    budget: Budget,
    *,
    now: datetime | None = None,
    per_page: int = 50,
    max_manifests: int = 20,
) -> list[RepoCandidate]:
    """Find ``.claude-plugin/marketplace.json`` files; yield the marketplace repo and the
    GitHub repos its plugins point at (plugins with local ``./`` sources live in the marketplace repo)."""
    out: dict[str, RepoCandidate] = {}
    try:
        q = "filename:marketplace.json path:.claude-plugin"
        status, _, payload = _call(http_get, budget, "code_search", _search_url("code", q, per_page=per_page, page=1))
        if status != 200 or not isinstance(payload, dict):
            return []
        hits = []
        for item in payload.get("items") or []:
            repo = normalize_repo((item.get("repository") or {}).get("full_name"))
            if repo and repo not in out:
                out[repo] = RepoCandidate(repo, "marketplace", {"role": "marketplace", "manifest_path": item.get("path") or ""})
                hits.append((repo, item.get("path") or ".claude-plugin/marketplace.json"))
        for repo, path in hits[:max_manifests]:
            status, _, content = _call(http_get, budget, "core", f"{GITHUB_API}/repos/{repo}/contents/{urllib.parse.quote(path)}")
            text = _b64_text(content) if status == 200 else None
            if text is None:
                continue
            try:
                manifest = json.loads(text)
            except ValueError:
                continue
            for ref in _marketplace_refs(manifest):
                if ref not in out:
                    out[ref] = RepoCandidate(ref, "marketplace", {"role": "plugin", "marketplace": repo})
    except BudgetExhausted:
        pass
    return list(out.values())


# ---------------------------------------------------------------- S6 Hacker News


def hn_search(
    http_get: HttpGet,
    budget: Budget,
    *,
    now: datetime | None = None,
    days: int = 30,
    queries: Iterable[str] = DEFAULT_HN_QUERIES,
    hits_per_page: int = 100,
) -> list[RepoCandidate]:
    """HN Algolia stories from the last ``days`` that link a GitHub repo; keeps max points per repo."""
    since = int((_now(now) - timedelta(days=days)).timestamp())
    out: dict[str, RepoCandidate] = {}
    try:
        for query in queries:
            params = urllib.parse.urlencode({
                "query": query, "tags": "story",
                "numericFilters": f"created_at_i>{since}", "hitsPerPage": str(hits_per_page),
            })
            status, _, payload = _call(http_get, budget, "external", f"{HN_API}/search_by_date?{params}")
            if status != 200 or not isinstance(payload, dict):
                continue
            for hit in payload.get("hits") or []:
                # story_text is HTML with "/" escaped as &#x2F; and long link labels cut short,
                # so repos come only from the story url and the href targets.
                hrefs = _HREF_RE.findall(html.unescape(str(hit.get("story_text") or "")))
                text = " ".join([str(hit.get("url") or ""), *hrefs])
                points = int(hit.get("points") or 0)
                for repo in extract_repos(text):
                    prev = out.get(repo)
                    if prev is not None and prev.meta["points"] >= points:
                        continue
                    out[repo] = RepoCandidate(repo, "hn", {
                        "points": points,
                        "hn_url": f"https://news.ycombinator.com/item?id={hit.get('objectID')}",
                        "title": hit.get("title") or "",
                        "created_at": hit.get("created_at"),
                    })
    except BudgetExhausted:
        pass
    return list(out.values())


# ---------------------------------------------------------------- per-repo raw signals


def fetch_repo_signals_raw(
    http_get: HttpGet,
    budget: Budget,
    repo: str,
    *,
    now: datetime | None = None,
    fork_days: int = FORK_WINDOW_DAYS,
    max_fork_pages: int = MAX_FORK_PAGES,
) -> dict:
    """Raw signals for one repo. ``ok`` False with ``reason`` in {not_found, moved, error,
    budget} means skip it. ``partial`` True means budget ran out after the repo call."""
    now_ = _now(now)
    norm = normalize_repo(repo) or repo
    result: dict[str, Any] = {"repo": norm, "ok": False, "partial": False}
    try:
        status, headers, payload = _call(http_get, budget, "core", f"{GITHUB_API}/repos/{norm}")
    except BudgetExhausted:
        result["reason"] = "budget"
        return result
    if status == 404:
        result["reason"] = "not_found"
        return result
    if status in (301, 302, 307, 308):
        result.update(reason="moved", location=headers.get("Location") or headers.get("location"))
        return result
    if status != 200 or not isinstance(payload, dict):
        result.update(reason="error", status=status)
        return result
    actual = normalize_repo(payload.get("full_name")) or norm
    if actual != norm:  # urllib followed a rename redirect
        result.update(reason="moved", moved_to=actual)
        return result

    result.update(
        ok=True,
        stars=int(payload.get("stargazers_count") or 0),
        forks=int(payload.get("forks_count") or 0),
        watchers=int(payload.get("subscribers_count") or 0),
        open_issues=int(payload.get("open_issues_count") or 0),
        created_at=_parse_dt(payload.get("created_at")),
        pushed_at=_parse_dt(payload.get("pushed_at")),
        fork_created_ats=[],
        # Until the listing provably reached the cutoff (or its end), counts are lower bounds.
        forks_truncated=True,
        commits_4w=None,
    )
    try:
        cutoff = now_ - timedelta(days=fork_days)
        for page in range(1, max_fork_pages + 1):
            params = urllib.parse.urlencode({"sort": "newest", "per_page": "100", "page": str(page)})
            status, _, forks = _call(http_get, budget, "core", f"{GITHUB_API}/repos/{norm}/forks?{params}")
            if status != 200 or not isinstance(forks, list):
                break  # failed page: the list is incomplete, stays truncated
            reached_cutoff = False
            for f in forks:
                dt = _parse_dt(f.get("created_at")) if isinstance(f, dict) else None
                if dt is None:
                    continue
                if dt < cutoff:
                    reached_cutoff = True
                else:
                    result["fork_created_ats"].append(dt)
            if reached_cutoff or len(forks) < 100:
                result["forks_truncated"] = False
                break

        status, _, part = _call(http_get, budget, "core", f"{GITHUB_API}/repos/{norm}/stats/participation")
        if status == 200 and isinstance(part, dict) and isinstance(part.get("all"), list):
            result["commits_4w"] = int(sum(part["all"][-4:]))
    except BudgetExhausted:
        result["partial"] = True
    return result


def fetch_signals_for(
    http_get: HttpGet,
    budget: Budget,
    repos: Iterable[str],
    *,
    now: datetime | None = None,
    log: Callable[[str], None] | None = None,
    progress_every: int = 25,
) -> tuple[dict[str, dict], list[tuple[str, str]]]:
    """Fetch raw signals for many repos; deleted/renamed/erroring repos are skipped and
    recorded in the second return value as (repo, reason). Stops early on budget.
    With ``log``, reports progress every ``progress_every`` repos and once at the end."""
    results: dict[str, dict] = {}
    skipped: list[tuple[str, str]] = []
    repos = list(repos)
    every = max(1, int(progress_every))
    done = 0

    def report(final: bool) -> None:
        if log is not None and (final or done % every == 0):
            log(f"[trends] signals {done}/{len(repos)} repo(s) (ok {len(results)}, skipped {len(skipped)})")

    for repo in repos:
        raw = fetch_repo_signals_raw(http_get, budget, repo, now=now)
        done += 1
        if raw["ok"]:
            results[raw["repo"]] = raw
            stop = raw["partial"]
        else:
            skipped.append((raw["repo"], raw["reason"]))
            stop = raw["reason"] == "budget"
        if stop:
            break
        if done < len(repos):
            report(False)
    report(True)
    return results, skipped


def skill_paths_last_commit(
    http_get: HttpGet,
    budget: Budget,
    repo: str,
    paths: Iterable[str],
    *,
    now: datetime | None = None,
) -> dict[str, int]:
    """Days since the last commit touching each SKILL.md path (paths with no data are omitted)."""
    now_ = _now(now)
    out: dict[str, int] = {}
    try:
        for path in paths:
            params = urllib.parse.urlencode({"path": path, "per_page": "1"})
            status, _, commits = _call(http_get, budget, "core", f"{GITHUB_API}/repos/{repo}/commits?{params}")
            if status != 200 or not isinstance(commits, list) or not commits:
                continue
            c = commits[0].get("commit") or {}
            dt = _parse_dt((c.get("committer") or {}).get("date") or (c.get("author") or {}).get("date"))
            if dt is not None:
                out[path] = max(0, (now_ - dt).days)
    except BudgetExhausted:
        pass
    return out


# ---------------------------------------------------------------- real HTTP


def resolve_token() -> str:
    """``GITHUB_TOKEN`` first, then ``gh auth token``; empty string if neither works."""
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        return token
    try:
        proc = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def default_http_get(token: str | None, *, timeout: int = 20) -> HttpGet:
    """urllib-based ``http_get`` with User-Agent ``skillpack`` and an in-memory ETag cache.
    The token is only sent to api.github.com. HTTP errors are returned, not raised;
    network failures return status 0."""
    cache: dict[str, tuple[str, dict, bytes]] = {}

    def http_get(url: str, headers: dict) -> tuple[int, dict, bytes]:
        hdrs = {k: v for k, v in (headers or {}).items() if k.lower() not in ("user-agent", "authorization")}
        hdrs["User-Agent"] = USER_AGENT
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        cached = cache.get(url)
        if cached:
            hdrs["If-None-Match"] = cached[0]
        req = urllib.request.Request(url, headers=hdrs)
        if token and host == "api.github.com":
            # Unredirected: urllib does not copy it onto a redirect, so a 30x to another host
            # never receives the token (a same-host redirect is retried without it).
            req.add_unredirected_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                resp_headers = dict(resp.headers.items()) if hasattr(resp.headers, "items") else dict(resp.headers)
                status = resp.status
        except urllib.error.HTTPError as exc:
            if exc.code == 304 and cached:
                return 200, dict(cached[1]), cached[2]
            try:
                body = exc.read() if exc.fp else b""
            except Exception:  # noqa: BLE001
                body = b""
            return exc.code, dict(exc.headers.items()) if exc.headers else {}, body
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
            # HTTPException covers IncompleteRead (body cut short) and other protocol errors.
            return 0, {}, b""
        etag = resp_headers.get("ETag") or resp_headers.get("etag")
        if status == 200 and etag:
            cache[url] = (etag, resp_headers, body)
        return status, resp_headers, body

    return http_get
