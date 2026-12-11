"""Shared per-repo skill ingestion: discover -> fetch -> security scan -> parse -> score -> store.

Extracted from the per-repo loop of ``cli._cmd_discover`` so the trend radar (and later the
CLI) can reuse it. Skills pinned in bundles.yaml are never overwritten (see ``pinning``).
"""

from __future__ import annotations

import http.client
from pathlib import Path
from typing import Any, Callable, Mapping

from . import paths
from .models import SkillRecord
from .parser import parse_skill_md
from .pinning import load_pinned_hashes, store_skill
from .registry import SkillRegistry
from .scorer import evaluate_skill
from .security import scan_skill_security

DEFAULT_DOMAIN = "base"


def extract_script_texts(extra_files: Mapping[str, bytes]) -> dict[str, str]:
    scripts: dict[str, str] = {}
    for rel, raw in extra_files.items():
        if len(raw) > 65_536:
            continue
        if rel.startswith("scripts/") or rel.endswith((".sh", ".py", ".js", ".ts", ".ps1")):
            try:
                scripts[rel] = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
    return scripts


def _norm_keyword(k: Any) -> str:
    return str(k).strip().strip('"').strip("'").lower()


def classify_domain(text: str, sources_cfg: Mapping[str, Any] | None, default: str = DEFAULT_DOMAIN) -> str:
    """Pick the ``domain_queries`` domain whose keywords best match ``text``.

    ``topics`` are deliberately ignored: they hold generic discovery topics such as
    ``agent-skills`` that match almost every candidate repo.

    A keyword counts when it appears in the text either as written or with spaces
    replaced by ``-`` (path style). Ties go to the domain listed first; no hit -> ``default``.
    """
    hay = (text or "").lower()
    best, best_hits = default, 0
    for dom, cfg in ((sources_cfg or {}).get("domain_queries") or {}).items():
        if not isinstance(cfg, Mapping):
            continue
        hits = 0
        for kw in cfg.get("keywords") or []:
            k = _norm_keyword(kw)
            if k and (k in hay or k.replace(" ", "-") in hay):
                hits += 1
        if hits > best_hits:
            best, best_hits = str(dom), hits
    return best


def ingest_repo_skills(
    reg: SkillRegistry,
    crawler: Any,
    repo_info: dict,
    *,
    domain: str,
    sources_cfg: dict,
    db_path: str | Path,
    max_skills: int,
    domain_keywords: list[str],
    skill_paths: list[str] | None = None,
    pins: Mapping[str, set[str]] | None = None,
    log: Callable[[str], None] = print,
) -> dict:
    """Ingest the SKILL.md skills of one repo into the registry.

    ``repo_info`` keys: ``repo``, ``stars``, ``created_days_ago``, ``default_branch``, ``url``,
    ``days_since_update``, ``license_spdx`` (``velocity_per_day`` optional, for logging).
    ``skill_paths`` skips discovery when the caller already ran ``discover_skills_in_repo``.
    Returns counts plus one result dict per attempted skill.
    """
    repo = repo_info["repo"]
    stars = int(repo_info.get("stars") or 0)
    age = repo_info.get("created_days_ago")
    branch = repo_info.get("default_branch") or "main"
    if pins is None:
        pins = load_pinned_hashes(paths.default_bundles_cfg())

    growth_90d = reg.record_repo_snapshot(repo, stars, created_days_ago=age)
    if skill_paths is None:
        skill_paths = crawler.discover_skills_in_repo(
            repo, branch=branch, domain_keywords=domain_keywords, max_skills=max_skills
        )
    else:
        skill_paths = list(skill_paths)[:max_skills]

    result: dict[str, Any] = {
        "repo": repo,
        "domain": domain,
        "growth_90d": growth_90d,
        "skill_paths": list(skill_paths),
        "ingested": 0,
        "blocked": 0,
        "skipped": 0,
        "skills": [],
    }
    if not skill_paths:
        return result

    vel = repo_info.get("velocity_per_day")
    vel_txt = f", velocity={vel}/day" if vel is not None else ""
    log(
        f"  Repo {repo} (stars={stars}, age={age}d{vel_txt}, "
        f"est_90d_growth={growth_90d}) -> {len(skill_paths)} SKILL.md candidate(s)"
    )
    for spath in skill_paths:
        entry: dict[str, Any] = {"path": spath, "skill_id": f"{repo}:{spath}"}
        result["skills"].append(entry)
        try:
            raw_md, sha, extra_files = crawler.fetch_skill_bundle(repo, spath, ref=branch, max_files=20)
        except (OSError, http.client.HTTPException) as exc:  # URLError/HTTPError/timeouts/resets/truncated reads
            entry["status"] = "fetch_error"
            entry["error"] = str(exc)
            result["skipped"] += 1
            continue
        if not raw_md:
            entry["status"] = "fetch_error"
            result["skipped"] += 1
            continue
        has_scripts = any(p.startswith("scripts/") for p in extra_files)
        has_refs = any(
            p.startswith("references/") or p.lower().endswith("reference.md") for p in extra_files
        )
        sec = scan_skill_security(
            raw_md, extra_scripts=extract_script_texts(extra_files), raw_assets=extra_files
        )
        try:
            doc = parse_skill_md(raw_md, has_scripts=has_scripts, has_references=has_refs)
        except ValueError as exc:
            entry["status"] = "parse_error"
            entry["error"] = str(exc)
            result["skipped"] += 1
            continue

        rec = SkillRecord(
            skill_id=entry["skill_id"],
            name=doc.name,
            description=doc.description,
            domain=domain,
            repo=repo,
            path=spath,
            url=f"{repo_info.get('url') or f'https://github.com/{repo}'}/blob/{branch}/{spath}",
            commit_sha=sha or "trending",
            content_hash=doc.content_hash,
            raw_content=raw_md,
            stars=stars,
            stars_90d_growth=growth_90d,
            days_since_update=int(repo_info.get("days_since_update") or 0),
            license_spdx=str(repo_info.get("license_spdx") or ""),
            has_scripts=has_scripts,
            has_references=has_refs,
            estimated_tokens=doc.estimated_tokens,
            security_passed=sec.passed,
            is_champion=False,
        )
        rec.score = evaluate_skill(rec, doc, config=sources_cfg)
        outcome = store_skill(reg, db_path, rec, extra_files if sec.passed else None, pins=pins)
        if outcome == "pending":
            log(
                f"  [PINNED] {rec.name}: new version staged as pending; "
                f"run 'skillpack bundle approve <bundle> {rec.name}' to adopt it."
            )
        elif outcome == "kept-pinned":
            log(f"  [PINNED] {rec.name}: new version failed the security scan; pinned version kept.")
        entry.update(name=doc.name, score=rec.score.total, outcome=outcome, assets=len(extra_files))
        if sec.passed:
            entry["status"] = "safe"
            result["ingested"] += 1
            log(f"    [SAFE]    {doc.name} (score={rec.score.total}, assets={len(extra_files)})")
        else:
            entry["status"] = "blocked"
            rules = sorted({f.rule_id for f in sec.findings})
            entry["rules"] = rules
            result["blocked"] += 1
            log(f"    [BLOCKED] {doc.name} — quarantined by security gate ({', '.join(rules)})")
            for f in sec.findings[:3]:
                log(f"              {f.severity.upper()} {f.rule_id}: {f.evidence}")
    return result
