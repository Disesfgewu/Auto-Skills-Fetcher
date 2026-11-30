"""Candidate source adapters (S1-S6) and raw per-repo signal fetchers for the trend radar.

All HTTP goes through an injected ``http_get(url, headers) -> (status, headers, body_bytes)``
and every call is charged to ``Budget.spend(kind)`` first. When the budget runs out an
adapter stops and returns the partial result it already has; it never raises for that.

Scope is SKILL.md skills only (incl. skills shipped in Claude plugin marketplaces); MCP
servers and Cursor rules are out of scope.
"""

from __future__ import annotations

import base64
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
_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_GH_LINK_RE = re.compile(r"(?:https?://)?(?:www\.)?github\.com/[A-Za-z0-9_.\-/]+", re.IGNORECASE)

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
        if (parts.hostname or "").lower() not in ("github.com", "www.github.com"):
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
    """All distinct normalized repos linked from free text, in first-seen order."""
    seen: dict[str, None] = {}
    for m in _GH_LINK_RE.finditer(text or ""):
        r = normalize_repo(m.group(0).rstrip(".,;:"))
        if r:
            seen.setdefault(r, None)
    return list(seen)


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
    if not isinstance(payload, dict) or not payload.get("content"):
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

    def run(topic: str, lo: datetime, hi: datetime, depth: int) -> None:
        q = f"topic:{topic} created:{_iso(lo)}..{_iso(hi)} stars:>={min_stars}"
        page = 1
        status, _, payload = _call(http_get, budget, "search", _search_url("repositories", q, per_page=per_page, page=page, sort="stars"))
        if status != 200 or not isinstance(payload, dict):
            return
        total = int(payload.get("total_count") or 0)
        if total > SEARCH_CAP and depth < max_depth and (hi - lo).total_seconds() > 2:
            mid = lo + (hi - lo) / 2
            run(topic, lo, mid, depth + 1)
            run(topic, mid, hi, depth + 1)
            return
        truncated = total > SEARCH_CAP
        while True:
            items = payload.get("items") or []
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
                if not repo:
                    continue
                cand = out.setdefault(repo, RepoCandidate(repo, "code_search", {"paths": []}))
                if path and path not in cand.meta["paths"]:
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
    status, _, commits = _call(http_get, budget, "core", f"{GITHUB_API}/repos/{list_repo}/commits?{params}")
    old = None
    if status == 200 and isinstance(commits, list) and commits and commits[0].get("sha"):
        ref = urllib.parse.urlencode({"ref": commits[0]["sha"]})
        url = f"{GITHUB_API}/repos/{list_repo}/contents/{urllib.parse.quote(path)}?{ref}"
        status, _, old_payload = _call(http_get, budget, "core", url)
        text = _b64_text(old_payload) if status == 200 else None
        old = set(extract_repos(text)) if text is not None else None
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
                text = " ".join(str(hit.get(k) or "") for k in ("url", "story_text"))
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
        forks_truncated=False,
        commits_4w=None,
    )
    try:
        cutoff = now_ - timedelta(days=fork_days)
        reached_cutoff = False
        for page in range(1, max_fork_pages + 1):
            params = urllib.parse.urlencode({"sort": "newest", "per_page": "100", "page": str(page)})
            status, _, forks = _call(http_get, budget, "core", f"{GITHUB_API}/repos/{norm}/forks?{params}")
            if status != 200 or not isinstance(forks, list):
                reached_cutoff = True
                break
            for f in forks:
                dt = _parse_dt(f.get("created_at")) if isinstance(f, dict) else None
                if dt is None:
                    continue
                if dt < cutoff:
                    reached_cutoff = True
                else:
                    result["fork_created_ats"].append(dt)
            if reached_cutoff or len(forks) < 100:
                reached_cutoff = True
                break
        result["forks_truncated"] = not reached_cutoff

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
) -> tuple[dict[str, dict], list[tuple[str, str]]]:
    """Fetch raw signals for many repos; deleted/renamed/erroring repos are skipped and
    recorded in the second return value as (repo, reason). Stops early on budget."""
    results: dict[str, dict] = {}
    skipped: list[tuple[str, str]] = []
    for repo in repos:
        raw = fetch_repo_signals_raw(http_get, budget, repo, now=now)
        if raw["ok"]:
            results[raw["repo"]] = raw
            if raw["partial"]:
                break
            continue
        skipped.append((raw["repo"], raw["reason"]))
        if raw["reason"] == "budget":
            break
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
        if token and host == "api.github.com":
            hdrs["Authorization"] = f"Bearer {token}"
        cached = cache.get(url)
        if cached:
            hdrs["If-None-Match"] = cached[0]
        req = urllib.request.Request(url, headers=hdrs)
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
        except (urllib.error.URLError, TimeoutError, OSError):
            return 0, {}, b""
        etag = resp_headers.get("ETag") or resp_headers.get("etag")
        if status == 200 and etag:
            cache[url] = (etag, resp_headers, body)
        return status, resp_headers, body

    return http_get
