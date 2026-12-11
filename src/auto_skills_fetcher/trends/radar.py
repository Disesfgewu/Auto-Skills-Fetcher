"""Trend radar orchestration (spec §8.4, plan P4 Task T3).

``scan`` collects candidates from the source adapters, records snapshots, computes
signals / scores, keeps only repos that really contain a SKILL.md, ingests the top N
through the normal security + scoring pipeline and writes ``trend_scores``.
``backtest`` measures precision@20 of the rising rank once enough history exists.
"""

from __future__ import annotations

import math
import plistlib
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..ingest import classify_domain, ingest_repo_skills
from . import sources as src
from .budget import Budget
from .signals import (
    RepoSignals,
    cohort_ratios,
    delta,
    estimate_star_delta,
    fork_window_counts,
    hot_score,
    label_and_explain,
    rising_scores,
    suspicious,
)
from .store import Snapshot, TrendScore, TrendStore

ALL_SOURCES = ("topic", "keyword", "code_search", "awesome", "marketplace", "hn")
DEFAULT_MAX_CANDIDATES = 300
DEFAULT_LABEL_QUANTILE = 0.8
DEFAULT_MAX_SKILLS_PER_REPO = 5
DEFAULT_PROGRESS_EVERY = 25
UNKNOWN_AGE_DAYS = 365
PLIST_LABEL = "com.skillpack.trends"
BACKTEST_K = 20


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)


def _quantile(values: Sequence[float], q: float) -> float:
    if not values:
        return math.inf
    ordered = sorted(values)
    pos = (len(ordered) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def _zscores(values: Mapping[str, float]) -> dict[str, float]:
    if not values:
        return {}
    vals = list(values.values())
    mean = sum(vals) / len(vals)
    std = math.sqrt(sum((v - mean) ** 2 for v in vals) / len(vals))
    if std <= 1e-12:
        return {k: 0.0 for k in values}
    return {k: (v - mean) / std for k, v in values.items()}


# --------------------------------------------------------------------------- candidates


@dataclass
class _Cand:
    repo: str
    sources: set[str] = field(default_factory=set)
    hn_points: int = 0
    hn_url: str | None = None
    newly_listed: bool = False
    lists: set[str] = field(default_factory=set)
    stars_hint: int = 0
    description: str = ""
    topics: list[str] = field(default_factory=list)


def _default_awesome_lists(sources_cfg: Mapping[str, Any]) -> list[str]:
    return [
        str(r.get("repo"))
        for r in sources_cfg.get("seed_repositories") or []
        if isinstance(r, Mapping) and r.get("trust_tier") == "curated" and r.get("repo")
    ]


def _keyword_queries(sources_cfg: Mapping[str, Any], days: int, min_stars: int) -> list[str]:
    from ..crawler import GitHubCrawler  # local: building queries needs no network

    builder = GitHubCrawler(token="")
    out: list[str] = []
    for dom, cfg in (sources_cfg.get("domain_queries") or {}).items():
        if isinstance(cfg, Mapping):
            for q in builder.build_trending_repo_queries(dom, dict(cfg), days=days, min_stars=min_stars):
                if q not in out:
                    out.append(q)
    return out


def collect_candidates(
    http_get: src.HttpGet,
    budget: Budget,
    sources_cfg: Mapping[str, Any],
    *,
    days: int,
    now: datetime,
    log: Callable[[str], None] = print,
) -> dict[str, _Cand]:
    """Run the enabled source adapters (``sources_cfg['trends']['sources']``) and merge by repo."""
    tcfg = dict(sources_cfg.get("trends") or {})
    enabled = list(tcfg.get("sources") or ALL_SOURCES)
    min_stars = int(tcfg.get("min_stars", 10))
    raw: list[src.RepoCandidate] = []
    for name in enabled:
        if name in ALL_SOURCES:
            log(f"[trends] source {name}: searching...")
        if name == "topic":
            got = src.topic_search(
                http_get, budget, now=now,
                topics=tcfg.get("topics") or src.DEFAULT_TOPICS,
                days=int(tcfg.get("topic_days", days)),
                min_stars=min_stars,
                max_pages=int(tcfg.get("topic_max_pages", 10)),
                window_days=int(tcfg.get("topic_window_days", 7)),
            )
        elif name == "keyword":
            queries = tcfg.get("keyword_queries") or _keyword_queries(sources_cfg, days, min_stars)
            got = src.keyword_search(http_get, budget, now=now, queries=queries)
        elif name == "code_search":
            got = src.code_search_skill_md(
                http_get, budget, now=now,
                size_partitions=tcfg.get("size_partitions") or src.DEFAULT_SIZE_PARTITIONS,
            )
        elif name == "awesome":
            got = src.awesome_list_diff(
                http_get, budget, now=now,
                list_repos=tcfg.get("awesome_lists") or _default_awesome_lists(sources_cfg),
                days=int(tcfg.get("awesome_days", 7)),
            )
        elif name == "marketplace":
            got = src.marketplace_search(http_get, budget, now=now)
        elif name == "hn":
            got = src.hn_search(
                http_get, budget, now=now, days=int(tcfg.get("hn_days", days)),
                queries=tcfg.get("hn_queries") or src.DEFAULT_HN_QUERIES,
            )
        else:
            log(f"[trends] unknown source '{name}' ignored")
            continue
        log(f"[trends] source {name}: {len(got)} candidate(s)")
        raw.extend(got)

    merged: dict[str, _Cand] = {}
    for c in raw:
        cand = merged.setdefault(c.repo, _Cand(c.repo))
        cand.sources.add(c.source)
        meta = c.meta or {}
        if c.source == "hn":
            pts = int(meta.get("points") or 0)
            if pts >= cand.hn_points:
                cand.hn_points, cand.hn_url = pts, meta.get("hn_url")
        if c.source == "awesome":
            if meta.get("list_repo"):
                cand.lists.add(str(meta["list_repo"]))
            cand.newly_listed = cand.newly_listed or bool(meta.get("newly_added"))
        cand.stars_hint = max(cand.stars_hint, int(meta.get("stars") or 0))
        if meta.get("description") and not cand.description:
            cand.description = str(meta["description"])
        for t in list(meta.get("repo_topics") or []) + list(meta.get("topics") or []):
            if t not in cand.topics:
                cand.topics.append(t)
    return merged


# --------------------------------------------------------------------------- signals


def build_signals(
    repo: str,
    raw: Mapping[str, Any],
    snaps: Sequence[Snapshot],
    cand: _Cand,
    lists_count: int,
    now: datetime,
) -> RepoSignals:
    stars, forks = int(raw.get("stars") or 0), int(raw.get("forks") or 0)
    windows = fork_window_counts(raw.get("fork_created_ats") or [], now)
    created = raw.get("created_at")
    age = max(0, (now - _aware(created)).days) if isinstance(created, datetime) else UNKNOWN_AGE_DAYS
    d7 = delta(snaps, "stars", 7, now=now)
    d30 = delta(snaps, "stars", 30, now=now)
    estimated = False
    if d7 is None:
        d7, estimated = estimate_star_delta(windows["d7"], stars, forks), True
    if d30 is None:
        d30, estimated = estimate_star_delta(windows["d30"], stars, forks), True
    return RepoSignals(
        repo=repo,
        age_days=age,
        stars=stars,
        forks=forks,
        stars_d7=d7,
        stars_d30=d30,
        stars_estimated=estimated,
        forks_d7=windows["d7"],
        forks_d30=windows["d30"],
        commits_4w=int(raw.get("commits_4w") or 0),
        hn_points=cand.hn_points,
        lists_count=lists_count,
        newly_listed=cand.newly_listed,
        forks_truncated=bool(raw.get("forks_truncated")),
    )


def _iso_or_none(value: Any) -> str | None:
    if isinstance(value, datetime):
        return _aware(value).astimezone(timezone.utc).isoformat()
    return value if isinstance(value, str) else None


# --------------------------------------------------------------------------- scan


def scan(
    db_path: str | Path,
    sources_cfg: Mapping[str, Any],
    *,
    http_get: src.HttpGet,
    budget: Budget,
    top_n: int = 40,
    days: int = 30,
    now: datetime | None = None,
    crawler: Any = None,
    ingest: bool = True,
    log: Callable[[str], None] = print,
    pins: Mapping[str, set[str]] | None = None,
) -> list[TrendScore]:
    """Run one radar pass and return the top ``top_n`` scored repos that contain SKILL.md.

    Steps: (1) collect + dedupe candidates, (2) fetch raw signals and record snapshots,
    (3) build signals, (4) hot / rising scores, (5) walk the ranking, keep repos where
    ``discover_skills_in_repo`` finds SKILL.md and ingest them, (6) per-skill last commit,
    (7) label/explain and write ``trend_scores``. Repos without SKILL.md keep their
    snapshot but are never labeled or stored as scores.
    """
    now_ = _aware(now) if now is not None else _utcnow()
    sources_cfg = dict(sources_cfg or {})
    tcfg = dict(sources_cfg.get("trends") or {})
    max_candidates = int(tcfg.get("max_candidates", DEFAULT_MAX_CANDIDATES))
    quantile = float(tcfg.get("label_quantile", DEFAULT_LABEL_QUANTILE))
    max_skills = int(tcfg.get("max_skills_per_repo", DEFAULT_MAX_SKILLS_PER_REPO))
    max_checks = int(tcfg.get("max_skill_checks", max(top_n * 4, top_n + 10)))
    every = max(1, int(tcfg.get("progress_every", DEFAULT_PROGRESS_EVERY)))

    # 1. candidates
    log("[trends] phase 1/3: collecting candidates")
    cands = collect_candidates(http_get, budget, sources_cfg, days=days, now=now_, log=log)
    ordered = sorted(
        cands.values(),
        key=lambda c: (c.newly_listed, c.hn_points, len(c.sources), c.stars_hint, c.repo),
        reverse=True,
    )
    if len(ordered) > max_candidates:
        log(f"[trends] {len(ordered)} candidates, keeping the first {max_candidates}")
        ordered = ordered[:max_candidates]
    log(f"[trends] {len(ordered)} unique candidate repo(s)")

    store = TrendStore(db_path)
    try:
        for c in ordered:
            for list_repo in sorted(c.lists):
                store.record_list_membership(list_repo, c.repo, now_)

        # 2. raw signals + snapshots (404 / moved repos are skipped, not fatal)
        log(f"[trends] phase 2/3: fetching signals for {len(ordered)} repo(s)")
        raws, skipped = src.fetch_signals_for(
            http_get, budget, [c.repo for c in ordered], now=now_, log=log, progress_every=every,
        )
        for repo, reason in skipped:
            log(f"[trends] skip {repo}: {reason}")
        for repo, raw in raws.items():
            store.record_snapshot(
                repo, raw["stars"], raw["forks"], raw.get("watchers") or 0, raw.get("open_issues") or 0,
                _iso_or_none(raw.get("pushed_at")), ts=now_,
            )
        if not raws:
            log("[trends] no repo signals fetched; nothing to score")
            return []

        # 3. signals
        sigs: dict[str, RepoSignals] = {}
        for repo, raw in raws.items():
            cand = cands.get(repo) or _Cand(repo)
            sigs[repo] = build_signals(repo, raw, store.snapshots(repo), cand, len(store.lists_for(repo)), now_)

        # 4. scores. Deliberately over the whole candidate pool, before SKILL.md discovery
        # (design §8.4: score, then only the top N enter the pipeline): discovery costs API calls
        # per repo, so it runs only while walking the ranking. Every candidate came from a
        # skills-specific source, so the pool is the comparison population for z-scores and
        # label cut-offs; repos without SKILL.md are never labeled, stored or returned.
        sig_list = list(sigs.values())
        hots = {r: hot_score(s) for r, s in sigs.items()}
        risings = rising_scores(sig_list)
        ratios = cohort_ratios(sig_list)
        hot_cut = _quantile(list(hots.values()), quantile)
        rising_cut = _quantile(list(risings.values()), quantile)
        hot_z = _zscores(hots)
        rank = sorted(sigs, key=lambda r: (hot_z[r] + risings.get(r, 0.0), r), reverse=True)

        # 5-7. keep SKILL.md repos, ingest, explain, store
        reg = None
        if ingest:
            from ..registry import SkillRegistry

            reg = SkillRegistry(db_path)
        results: list[TrendScore] = []
        checks = 0
        log(f"[trends] phase 3/3: checking SKILL.md in up to {min(max_checks, len(rank))} ranked repo(s), "
            f"keeping the top {top_n}")
        try:
            for repo in rank:
                if len(results) >= top_n or checks >= max_checks:
                    break
                if not budget.spend("core"):
                    log("[trends] core budget exhausted; stopping SKILL.md checks")
                    break
                checks += 1
                if checks % every == 0:
                    log(f"[trends] SKILL.md check {checks}/{min(max_checks, len(rank))}: "
                        f"{len(results)} SKILL.md repo(s) so far")
                if crawler is None:
                    from ..crawler import GitHubCrawler

                    crawler = GitHubCrawler(token=src.resolve_token() or None)
                cand = cands.get(repo) or _Cand(repo)
                try:
                    meta = crawler.fetch_repo_metadata(repo) or {}
                    domain = classify_domain(
                        " ".join([repo, cand.description, str(meta.get("description") or ""),
                                  " ".join(cand.topics), " ".join(meta.get("topics") or [])]),
                        sources_cfg,
                    )
                    keywords = list(((sources_cfg.get("domain_queries") or {}).get(domain) or {}).get("keywords") or [])
                    branch = meta.get("default_branch") or "main"
                    paths = crawler.discover_skills_in_repo(
                        repo, branch=branch, domain_keywords=keywords, max_skills=max_skills
                    )
                except Exception as exc:  # noqa: BLE001 - one bad repo never aborts the scan
                    log(f"[trends] skip {repo}: SKILL.md discovery failed ({exc})")
                    continue
                if not paths:
                    continue
                # domain can be refined with the skill paths themselves
                domain = classify_domain(
                    " ".join([repo, cand.description, str(meta.get("description") or ""),
                              " ".join(cand.topics), " ".join(paths)]),
                    sources_cfg,
                )
                raw = raws[repo]
                ingest_info: dict[str, Any] | None = None
                if reg is not None:
                    pushed = raw.get("pushed_at")
                    repo_info = {
                        "repo": repo,
                        "stars": raw["stars"],
                        "created_days_ago": sigs[repo].age_days,
                        "default_branch": branch,
                        "url": f"https://github.com/{repo}",
                        "days_since_update": max(0, (now_ - _aware(pushed)).days) if isinstance(pushed, datetime) else 30,
                        "license_spdx": meta.get("license_spdx") or "",
                    }
                    try:
                        ingest_info = ingest_repo_skills(
                            reg, crawler, repo_info, domain=domain, sources_cfg=sources_cfg,
                            db_path=db_path, max_skills=max_skills, domain_keywords=keywords,
                            skill_paths=paths, pins=pins, log=log,
                        )
                    except Exception as exc:  # noqa: BLE001
                        log(f"[trends] ingest failed for {repo}: {exc}")
                        ingest_info = {"error": str(exc)}

                s = sigs[repo]
                s.skill_last_commit_days = src.skill_paths_last_commit(http_get, budget, repo, paths, now=now_)
                score = label_and_explain(
                    s, hots[repo], risings.get(repo, 0.0), hot_cut, rising_cut,
                    suspicious_reason=suspicious(s, ratios), now=now_,
                )
                score.evidence.update(
                    sources=sorted(cand.sources),
                    skill_paths=list(paths),
                    domain=domain,
                    hn_url=cand.hn_url,
                    lists=sorted(lr for lr, _ in store.lists_for(repo)),
                    commits_4w_known=raw.get("commits_4w") is not None,
                    forks_truncated=bool(raw.get("forks_truncated")),
                    rank_score=round(hot_z[repo] + risings.get(repo, 0.0), 4),
                )
                if ingest_info is not None:
                    score.evidence["ingest"] = {
                        k: ingest_info.get(k) for k in ("ingested", "blocked", "skipped", "error") if k in ingest_info
                    }
                store.upsert_score(score)
                results.append(score)
        finally:
            if reg is not None:
                reg.close()
        log(f"[trends] {len(results)} SKILL.md repo(s) scored (checked {checks}, pool {len(sigs)})")
        return results
    finally:
        store.close()


# --------------------------------------------------------------------------- backtest


def _load_all_snapshots(db_path: str | Path) -> dict[str, list[Snapshot]]:
    store = TrendStore(db_path)
    try:
        repos = [r[0] for r in store.conn.execute("SELECT DISTINCT repo FROM trend_snapshots").fetchall()]
        return {r: store.snapshots(r) for r in repos}
    finally:
        store.close()


def _known_ages(db_path: str | Path) -> dict[str, int]:
    import json

    conn = sqlite3.connect(str(db_path))
    try:
        try:
            rows = conn.execute("SELECT repo, evidence_json FROM trend_scores").fetchall()
        except sqlite3.Error:
            return {}
    finally:
        conn.close()
    out: dict[str, int] = {}
    for repo, ev in rows:
        try:
            age = json.loads(ev).get("age_days")
        except (ValueError, AttributeError):
            continue
        if isinstance(age, (int, float)):
            out[repo] = int(age)
    return out


def backtest(db_path: str | Path, days: int = 14, k: int = BACKTEST_K) -> dict:
    """precision@k of the rising rank computed at ``latest - days`` vs the actual star
    gain over the following ``days``. Needs snapshots spanning at least ``days`` days."""
    snaps = _load_all_snapshots(db_path)
    all_ts = [s.ts for ss in snaps.values() for s in ss]
    if not all_ts:
        return {"status": "insufficient", "need_days": int(days), "have_days": 0.0, "required_days": int(days)}
    first, last = min(all_ts), max(all_ts)
    span = (last - first).total_seconds() / 86400.0
    if span < days:
        return {
            "status": "insufficient",
            "need_days": int(math.ceil(days - span - 1e-9)),
            "have_days": round(span, 2),
            "required_days": int(days),
        }
    t0 = last - timedelta(days=days)
    ages = _known_ages(db_path)
    past: list[RepoSignals] = []
    actual: dict[str, float] = {}
    for repo, ss in snaps.items():
        before = [s for s in ss if s.ts <= t0]
        if not before:
            continue
        gain = delta(ss, "stars", days, now=last)
        if gain is None:
            continue
        cur = before[-1]
        past.append(
            RepoSignals(
                repo=repo,
                age_days=max(0, ages.get(repo, UNKNOWN_AGE_DAYS + days) - days),
                stars=cur.stars,
                forks=cur.forks,
                stars_d7=delta(before, "stars", 7, now=t0),
                stars_d30=delta(before, "stars", 30, now=t0),
                stars_estimated=False,
                forks_d7=int(max(0.0, delta(before, "forks", 7, now=t0) or 0.0)),
                forks_d30=int(max(0.0, delta(before, "forks", 30, now=t0) or 0.0)),
                commits_4w=0,
                hn_points=0,
                lists_count=0,
                newly_listed=False,
            )
        )
        actual[repo] = gain
    if not past:
        return {"status": "insufficient", "need_days": int(days), "have_days": round(span, 2), "required_days": int(days)}
    rising = rising_scores(past)
    kk = min(k, len(past))
    predicted = sorted(rising, key=lambda r: (rising[r], r), reverse=True)[:kk]
    truth = sorted(actual, key=lambda r: (actual[r], r), reverse=True)[:kk]
    hits = len(set(predicted) & set(truth))
    return {
        "status": "ok",
        "days": int(days),
        "k": kk,
        "repos_evaluated": len(past),
        "precision_at_20": hits / kk if kk else 0.0,
        "hits": hits,
        "as_of": t0.isoformat(),
        "until": last.isoformat(),
        "predicted": predicted,
        "actual": truth,
    }


# --------------------------------------------------------------------------- schedule


def schedule_plist(python_exe: str, db_path: str | Path) -> str:
    """launchd plist (daily 09:00) running ``python -m auto_skills_fetcher.cli trends scan``."""
    log_path = str(Path(db_path).expanduser().parent / "trends-scan.log")
    doc = {
        "Label": PLIST_LABEL,
        "ProgramArguments": [
            str(python_exe), "-m", "auto_skills_fetcher.cli", "trends", "scan", "--db", str(db_path),
        ],
        "StartCalendarInterval": {"Hour": 9, "Minute": 0},
        "RunAtLoad": False,
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
    }
    return plistlib.dumps(doc, fmt=plistlib.FMT_XML, sort_keys=False).decode("utf-8")
