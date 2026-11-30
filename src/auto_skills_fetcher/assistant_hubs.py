"""Pack-specific workspace hubs, audit evaluators, and interactive assistant prompts.

Supports all three domain packs:
- `project-mgmt` -> `project-hub/` (architecture, charter, objectives, tasks, team capacity, QA gate)
- `academic-research` -> `research-hub/` (proposal, milestones, papers/PRISMA, experiments, ethics gate)
- `exec-secretary-deck` -> `secretary-hub/` (briefing, schedule, action items, slide decks, approval comms)
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from pathlib import Path
from typing import Any

import yaml

DEFAULT_HUB_DIRNAME: dict[str, str] = {
    "project-mgmt": "project-hub",
    "academic-research": "research-hub",
    "exec-secretary-deck": "secretary-hub",
}


def default_hub_dirname(pack_name: str) -> str:
    return DEFAULT_HUB_DIRNAME.get(pack_name, "project-hub")


def default_local_hub_path(
    project_root: Path,
    pack_name: str,
    *,
    home_dir: Path | None = None,
) -> Path:
    """Store project hub state locally under ~/.skillpack/workspaces/<slug>/ (never polluting target repo)."""
    resolved = project_root.expanduser().resolve()
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", resolved.name).strip("-") or "workspace"
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:8]
    base = (home_dir or Path.home()) / ".skillpack" / "workspaces" / f"{slug}-{digest}"
    return base / default_hub_dirname(pack_name)


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def _write_yaml(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=120),
        encoding="utf-8",
    )


def _parse_date(val: Any) -> date | None:
    if not val:
        return None
    try:
        return date.fromisoformat(str(val)[:10])
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Sample Hub Initializers
# ---------------------------------------------------------------------------


def init_academic_hub(hub_dir: Path) -> None:
    hub_dir.mkdir(parents=True, exist_ok=True)
    if not (hub_dir / "PROPOSAL.md").exists():
        (hub_dir / "PROPOSAL.md").write_text(
            "# 研究計劃書與論文架構 (Research Proposal)\n\n"
            "## 研究問題與核心假說\n"
            "- 探討自動化技能檢索與安全硬閘門如何提升 AI Agent 在學術研究流程中的正確性與可重現性。\n\n"
            "## 研究方法流程圖\n"
            "```mermaid\n"
            "flowchart LR\n"
            "  A[\"文獻爬取 (arXiv / OpenAlex)\"] --> B[\"PRISMA 篩選與引文查核\"]\n"
            "  B --> C[\"對照實驗與基準測試\"]\n"
            "  C --> D[\"統計檢定與視覺化\"]\n"
            "  D --> E[\"學術倫理/抄襲查核與投稿\"]\n"
            "```\n",
            encoding="utf-8",
        )
    if not (hub_dir / "progress.yaml").exists():
        _write_yaml(
            hub_dir / "progress.yaml",
            {
                "version": 1,
                "project_name": "Academic Research Hub",
                "target_venue": "ACL / NeurIPS / IEEE",
                "milestones": [
                    {"id": "M-01", "stage": "literature", "title": "完成 PRISMA 系統性文獻爬取與篩選", "due_date": "2026-12-01", "status": "done", "completion_pct": 100, "notes": "已收集 42 篇核心論文"},
                    {"id": "M-02", "stage": "experiment", "title": "完成 Baseline 與主要模型對照實驗", "due_date": "2026-12-10", "status": "in_progress", "completion_pct": 60, "notes": "尚缺消融實驗 Ablation Study"},
                    {"id": "M-03", "stage": "ethics_review", "title": "完成原創性/抄襲查核、引文驗證與可重現性稽核", "due_date": "2026-12-16", "status": "todo", "completion_pct": 20, "notes": "需確認所有 DOI 與 BibTeX"},
                    {"id": "M-04", "stage": "writing", "title": "完成 IMRaD 論文初稿與圖表標準化", "due_date": "2026-12-22", "status": "todo", "completion_pct": 0, "notes": ""},
                ],
            },
        )
    if not (hub_dir / "papers.yaml").exists():
        _write_yaml(
            hub_dir / "papers.yaml",
            {
                "version": 1,
                "papers": [
                    {"id": "P-001", "title": "GitSkills: Large-Scale Empirical Study of Agent Skills", "authors": "Zhang et al.", "year": 2026, "source": "arXiv:2608.10906", "status": "included", "citation_verified": True, "key_finding": "提出分區爬取與技能品質評估框架"},
                    {"id": "P-002", "title": "PRISMA 2020 Explanation and Elaboration", "authors": "Page et al.", "year": 2021, "source": "DOI:10.1136/bmj.n160", "status": "included", "citation_verified": True, "key_finding": "系統性文獻回顧標準回報清單"},
                    {"id": "P-003", "title": "Automated Literature Screening with LLMs", "authors": "Lin et al.", "year": 2025, "source": "arXiv:2504.01922", "status": "screened", "citation_verified": False, "key_finding": "待查核 DOI 與實驗設定細節"},
                ],
            },
        )
    if not (hub_dir / "experiments.yaml").exists():
        _write_yaml(
            hub_dir / "experiments.yaml",
            {
                "version": 1,
                "experiments": [
                    {"id": "EXP-01", "name": "Baseline Keyword Retrieval", "method": "BM25 + Regex", "dataset": "SkillBench-v1", "primary_metric": "F1 = 0.71", "baseline_delta": "+0.00", "reproducible": True, "status": "done", "seed": 42},
                    {"id": "EXP-02", "name": "5-Dimension Hybrid Scorer", "method": "Multi-Dim + Security Gate", "dataset": "SkillBench-v1", "primary_metric": "F1 = 0.86", "baseline_delta": "+0.15", "reproducible": True, "status": "done", "seed": 42},
                    {"id": "EXP-03", "name": "Ablation without Security Hard-Gate", "method": "No SEC-Gate", "dataset": "Adversarial-100", "primary_metric": "Pending", "baseline_delta": "-", "reproducible": False, "status": "running", "seed": 42},
                ],
            },
        )
    if not (hub_dir / "ethics_audit.yaml").exists():
        _write_yaml(
            hub_dir / "ethics_audit.yaml",
            {
                "version": 1,
                "checks": [
                    {"id": "ETH-01", "category": "Citation Integrity", "item": "所有引用皆經 DOI / OpenAlex / arXiv 查核無幻覺引用", "status": "warning", "evidence": "P-003 尚未驗證 DOI"},
                    {"id": "ETH-02", "category": "Originality & Plagiarism", "item": "論文段落原創性與改寫相似度檢查", "status": "pending", "evidence": "待初稿完成後執行"},
                    {"id": "ETH-03", "category": "Data & Scraping Ethics", "item": "論文與資料集爬取遵守 API 條款與開放授權", "status": "passed", "evidence": "皆使用 GitHub / arXiv / OpenAlex 官方 API"},
                    {"id": "ETH-04", "category": "Reproducibility", "item": "隨機種子、環境依賴與實驗腳本皆已固定記錄", "status": "passed", "evidence": "Seed=42 記錄於 experiments.yaml"},
                ],
            },
        )


def init_secretary_hub(hub_dir: Path) -> None:
    hub_dir.mkdir(parents=True, exist_ok=True)
    if not (hub_dir / "BRIEFING.md").exists():
        (hub_dir / "BRIEFING.md").write_text(
            "# 主管每日簡報與決策備忘 (Executive Briefing)\n\n"
            "## 今日重點摘要\n"
            "- 下午季度進度簡報需完成最終版投影片視覺檢核（`DECK-01`）。\n"
            "- 有 1 封對外合作確認信件待主管審批後才可寄出（`COM-01`）。\n\n"
            "## 會議注意事項\n"
            "- 提醒確認下週跨部門里程碑與人力資源核准。\n",
            encoding="utf-8",
        )
    if not (hub_dir / "schedule.yaml").exists():
        _write_yaml(
            hub_dir / "schedule.yaml",
            {
                "version": 1,
                "project_name": "Executive Secretary & Deck Hub",
                "events": [
                    {"id": "EVT-01", "title": "Q4 專案進度與路線圖檢討會", "date": "2026-11-23", "time": "10:00-11:00", "attendees": ["CEO", "PM Lead", "Tech Lead"], "prep_status": "ready", "deck_linked": "DECK-01", "location": "會議室 A / Meet"},
                    {"id": "EVT-02", "title": "外部研究合作夥伴對齊會議", "date": "2026-11-24", "time": "14:30-15:30", "attendees": ["Partner PI", "Director"], "prep_status": "in_progress", "deck_linked": "DECK-02", "location": "Zoom"},
                ],
            },
        )
    if not (hub_dir / "action_items.yaml").exists():
        _write_yaml(
            hub_dir / "action_items.yaml",
            {
                "version": 1,
                "items": [
                    {"id": "ACT-01", "meeting": "週一主管例會", "task": "彙整各組本週交付清單並更新 Q4 董事會簡報數據", "owner": "Secretary", "due_date": "2026-11-23", "priority": "P0", "status": "in_progress"},
                    {"id": "ACT-02", "meeting": "週一主管例會", "task": "整理會議紀要與決議事項並分發與會人員", "owner": "Secretary", "due_date": "2026-11-22", "priority": "P1", "status": "done"},
                    {"id": "ACT-03", "meeting": "合作對齊會前準備", "task": "確認合作備忘錄重點並排定簽署時程", "owner": "Director", "due_date": "2026-11-25", "priority": "P1", "status": "todo"},
                ],
            },
        )
    if not (hub_dir / "decks.yaml").exists():
        _write_yaml(
            hub_dir / "decks.yaml",
            {
                "version": 1,
                "decks": [
                    {"id": "DECK-01", "title": "Q4 季度營運與研發進度簡報", "audience": "Executive / Board", "theme": "Executive Dark Slate", "slides_count": 14, "due_date": "2026-11-23", "status": "visual_qa", "file_path": "./decks/q4-review.pptx", "review_notes": "待確認第 8 頁圖表字體對比度"},
                    {"id": "DECK-02", "title": "研究合作提案簡報", "audience": "External Partners", "theme": "Clean Academic Light", "slides_count": 10, "due_date": "2026-11-24", "status": "drafting", "file_path": "./decks/partner-pitch.pptx", "review_notes": "尚待補齊里程碑甘特頁"},
                ],
            },
        )
    if not (hub_dir / "comms_drafts.yaml").exists():
        _write_yaml(
            hub_dir / "comms_drafts.yaml",
            {
                "version": 1,
                "drafts": [
                    {"id": "COM-01", "channel": "Email", "recipient": "partner-lead@example.org", "subject": "Re: 下週研究合作會議議程與簡報初稿確認", "status": "awaiting_approval", "summary": "確認 11/24 14:30 議程、附帶討論題綱，需主管核准後才寄出"},
                    {"id": "COM-02", "channel": "Internal Comms", "recipient": "#all-hands", "subject": "本週專案進度摘要與重要時程提醒", "status": "draft", "summary": "每週五團隊同步公告草稿"},
                ],
            },
        )


def init_secretary_project_hub(hub_dir: Path, project_root: Path) -> None:
    """Initialize a real secretary-hub/ without fake demo meetings or draft emails."""
    hub_dir.mkdir(parents=True, exist_ok=True)
    proj_name = project_root.expanduser().resolve().name
    if not (hub_dir / "BRIEFING.md").exists():
        (hub_dir / "BRIEFING.md").write_text(
            f"# {proj_name} — 主管每日簡報與決策備忘 (Executive Briefing)\n\n"
            "## 今日重點摘要\n"
            "- 請點擊左側快捷指令整理真實行程、待辦與簡報進度。\n",
            encoding="utf-8",
        )
    if not (hub_dir / "schedule.yaml").exists():
        _write_yaml(hub_dir / "schedule.yaml", {"version": 1, "project_name": proj_name, "events": []})
    if not (hub_dir / "action_items.yaml").exists():
        _write_yaml(hub_dir / "action_items.yaml", {"version": 1, "items": []})
    if not (hub_dir / "decks.yaml").exists():
        _write_yaml(hub_dir / "decks.yaml", {"version": 1, "decks": []})
    if not (hub_dir / "comms_drafts.yaml").exists():
        _write_yaml(hub_dir / "comms_drafts.yaml", {"version": 1, "drafts": []})


def init_hub_for_pack(pack_name: str, hub_dir: Path, *, pm_initializer: Any = None) -> None:
    if pack_name == "academic-research":
        init_academic_hub(hub_dir)
    elif pack_name == "exec-secretary-deck":
        init_secretary_hub(hub_dir)
    elif pm_initializer is not None:
        pm_initializer(hub_dir)


# ---------------------------------------------------------------------------
# State Builders & Audits for Academic and Secretary Hubs
# ---------------------------------------------------------------------------


def build_academic_state(
    hub_dir: Path,
    today: date | None = None,
    *,
    project_root: Path | None = None,
) -> dict[str, Any]:
    from .academic_ops import (
        RESEARCH_SKILL_LANES,
        RESEARCH_WORKFLOW_STAGES,
        build_autopilot_plan,
        compute_continuous_research_advisor,
        resolve_researcher_identity,
    )
    from .github_pm import load_github_pm_state

    today = today or date.today()
    prog = _read_yaml(hub_dir / "progress.yaml")
    papers_data = _read_yaml(hub_dir / "papers.yaml")
    exps_data = _read_yaml(hub_dir / "experiments.yaml")
    eth_data = _read_yaml(hub_dir / "ethics_audit.yaml")
    proposal_md = (hub_dir / "PROPOSAL.md").read_text(encoding="utf-8") if (hub_dir / "PROPOSAL.md").is_file() else ""
    verdict_md = (hub_dir / "FEASIBILITY_VERDICT.md").read_text(encoding="utf-8") if (hub_dir / "FEASIBILITY_VERDICT.md").is_file() else ""
    draft_paper_md = (hub_dir / "DRAFT_PAPER.md").read_text(encoding="utf-8") if (hub_dir / "DRAFT_PAPER.md").is_file() else ""

    researcher = prog.get("researcher") if isinstance(prog.get("researcher"), dict) else resolve_researcher_identity(project_root or hub_dir.resolve().parent)

    stage_lookup = {s["stage"]: s for s in RESEARCH_WORKFLOW_STAGES}
    milestones = []
    for m in prog.get("milestones", []):
        if not isinstance(m, dict):
            continue
        row = dict(m)
        meta = stage_lookup.get(str(row.get("stage") or ""))
        if meta:
            row.setdefault("skills", list(meta["skills"]))
            row.setdefault("exit_gate", meta["exit_gate"])
            row.setdefault("order", meta["order"])
            row.setdefault("lane", meta["lane"])
        row.setdefault("executor", "assistant")
        milestones.append(row)

    papers = papers_data.get("papers", [])
    experiments = exps_data.get("experiments", [])
    checks = eth_data.get("checks", [])
    gh_state = load_github_pm_state(hub_dir, project_root=project_root)

    red_issues: list[str] = []
    amber_issues: list[str] = []

    for m in milestones:
        due = _parse_date(m.get("due_date"))
        if due and m.get("status") != "done" and due < today:
            red_issues.append(f"[OVERDUE] 研究里程碑 {m.get('id')} ({m.get('title')}) 已逾期（原定 {due}）。")
    unverified_citations = [p for p in papers if p.get("status") in {"included", "screened"} and not p.get("citation_verified")]
    if unverified_citations:
        amber_issues.append(f"[CITATION] 有 {len(unverified_citations)} 篇文獻尚未完成 DOI/arXiv 引文查核：{', '.join(str(p.get('id')) for p in unverified_citations[:4])}。")
    for c in checks:
        st = c.get("status")
        if st == "failed":
            red_issues.append(f"[ETHICS-FAIL] {c.get('id')} ({c.get('category')}): {c.get('item')}")
        elif st == "warning":
            amber_issues.append(f"[ETHICS-WARN] {c.get('id')} ({c.get('category')}): {c.get('item')}")
    non_repro = [e for e in experiments if e.get("status") == "done" and not e.get("reproducible")]
    if non_repro:
        red_issues.append(f"[REPRO] 已完成實驗 {', '.join(str(e.get('id')) for e in non_repro)} 未標記為可重現。")

    rag = "RED" if red_issues else ("AMBER" if amber_issues else "GREEN")
    payload: dict[str, Any] = {
        "pack": "academic-research",
        "hub_path": str(hub_dir.resolve()),
        "project_name": prog.get("project_name") or (project_root.name if project_root else "Academic Research Hub"),
        "target_venue": prog.get("target_venue", ""),
        "researcher": researcher,
        "skill_lanes": RESEARCH_SKILL_LANES,
        "workflow_stages": RESEARCH_WORKFLOW_STAGES,
        "autopilot_plan": build_autopilot_plan(),
        "milestones": milestones,
        "papers": papers,
        "experiments": experiments,
        "ethics_checks": checks,
        "proposal_md": proposal_md,
        "verdict_md": verdict_md,
        "draft_paper_md": draft_paper_md,
        "github": gh_state,
        "audit": {
            "as_of": today.isoformat(),
            "rag_status": rag,
            "red_issues": red_issues,
            "amber_issues": amber_issues,
        },
    }
    payload["next_action"] = compute_continuous_research_advisor(payload)
    return payload


def build_secretary_state(hub_dir: Path, today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    sched = _read_yaml(hub_dir / "schedule.yaml")
    act = _read_yaml(hub_dir / "action_items.yaml")
    decks_data = _read_yaml(hub_dir / "decks.yaml")
    comms_data = _read_yaml(hub_dir / "comms_drafts.yaml")
    briefing_md = (hub_dir / "BRIEFING.md").read_text(encoding="utf-8") if (hub_dir / "BRIEFING.md").is_file() else ""

    events = sched.get("events", [])
    items = act.get("items", [])
    decks = decks_data.get("decks", [])
    drafts = comms_data.get("drafts", [])

    red_issues: list[str] = []
    amber_issues: list[str] = []

    for it in items:
        due = _parse_date(it.get("due_date"))
        if due and it.get("status") != "done" and due < today:
            red_issues.append(f"[OVERDUE] 會議待辦 {it.get('id')} ({it.get('task')}) 已逾期（截止 {due}）。")
    for dk in decks:
        due = _parse_date(dk.get("due_date"))
        if due and dk.get("status") != "ready" and (due - today).days <= 1:
            amber_issues.append(f"[DECK-DUE] 簡報 {dk.get('id')} ({dk.get('title')}) 將於 {due} 到期，目前狀態為 {dk.get('status')}。")
    awaiting = [d for d in drafts if d.get("status") == "awaiting_approval"]
    if awaiting:
        amber_issues.append(f"[APPROVAL] 有 {len(awaiting)} 份外寄/公告草稿等待主管確認核准：{', '.join(str(d.get('id')) for d in awaiting)}。")

    rag = "RED" if red_issues else ("AMBER" if amber_issues else "GREEN")
    return {
        "pack": "exec-secretary-deck",
        "hub_path": str(hub_dir.resolve()),
        "project_name": sched.get("project_name") or "Executive Secretary & Deck Hub",
        "events": events,
        "action_items": items,
        "decks": decks,
        "comms_drafts": drafts,
        "briefing_md": briefing_md,
        "audit": {
            "as_of": today.isoformat(),
            "rag_status": rag,
            "red_issues": red_issues,
            "amber_issues": amber_issues,
        },
    }


def apply_pack_item_patch(pack_name: str, hub_dir: Path, payload: dict[str, Any]) -> bool:
    """Apply lightweight interactive UI updates back to the pack's YAML files."""
    item_id = str(payload.get("id") or payload.get("task_id") or "")
    kind = str(payload.get("kind") or "")
    if not item_id:
        return False

    mapping: dict[tuple[str, str], tuple[str, str, set[str]]] = {
        ("academic-research", "milestone"): ("progress.yaml", "milestones", {"status", "completion_pct", "due_date", "notes", "executor", "lane", "skills"}),
        ("academic-research", "paper"): ("papers.yaml", "papers", {"status", "citation_verified", "key_finding"}),
        ("academic-research", "experiment"): ("experiments.yaml", "experiments", {"status", "reproducible", "primary_metric", "baseline_delta", "executor"}),
        ("academic-research", "ethics"): ("ethics_audit.yaml", "checks", {"status", "evidence"}),
        ("exec-secretary-deck", "action_item"): ("action_items.yaml", "items", {"status", "priority", "owner", "due_date"}),
        ("exec-secretary-deck", "deck"): ("decks.yaml", "decks", {"status", "review_notes", "due_date"}),
        ("exec-secretary-deck", "draft"): ("comms_drafts.yaml", "drafts", {"status"}),
        ("exec-secretary-deck", "event"): ("schedule.yaml", "events", {"prep_status"}),
    }
    spec = mapping.get((pack_name, kind))
    if not spec:
        return False
    fname, list_key, allowed = spec
    fpath = hub_dir / fname
    data = _read_yaml(fpath)
    rows = data.get(list_key, [])
    updated = False
    for row in rows:
        if isinstance(row, dict) and str(row.get("id")) == item_id:
            for k, v in payload.items():
                if k in allowed:
                    row[k] = v
            updated = True
            break
    if updated:
        _write_yaml(fpath, data)
    return updated


def _collect_workspace_overview(project_root: Path | None, *, max_entries: int = 100) -> dict[str, Any]:
    """Read-only lightweight tree + README preview so headless agents don't need shell commands."""
    if not project_root or not project_root.is_dir():
        return {}
    ignored = {
        ".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache",
        ".mypy_cache", ".agents", ".claude", ".skillpack", "dist", "build", ".next",
    }
    paths: list[str] = []
    for root, dirs, files in __import__("os").walk(project_root):
        rel_root = Path(root).relative_to(project_root)
        depth = 0 if rel_root == Path(".") else len(rel_root.parts)
        dirs[:] = sorted(d for d in dirs if d not in ignored and not d.startswith("."))
        if depth >= 2:
            dirs[:] = []
        for f in sorted(files):
            if f.startswith(".") and f not in {".env.example"}:
                continue
            rel = str(rel_root / f) if rel_root != Path(".") else f
            paths.append(rel)
            if len(paths) >= max_entries:
                break
        if len(paths) >= max_entries:
            break

    readme_preview = ""
    for candidate in ("README.md", "readme.md", "README.zh-TW.md"):
        p = project_root / candidate
        if p.is_file():
            try:
                readme_preview = p.read_text(encoding="utf-8", errors="replace")[:1500]
            except OSError:
                readme_preview = ""
            break

    return {
        "project_root": str(project_root.resolve()),
        "files_sample": paths,
        "readme_preview": readme_preview,
    }


def build_pack_assistant_prompt(
    pack_name: str,
    user_message: str,
    hub_dir: Path,
    live_state: dict[str, Any],
    *,
    project_root: Path | None = None,
    history: list[dict[str, str]] | None = None,
    include_history: bool = False,
    exec_mode: str = "safe",
) -> str:
    """Build domain-tailored prompt embedding live workspace snapshot for agy/claude/codex."""
    if pack_name == "academic-research":
        researcher_name = str((live_state.get("researcher") or {}).get("name") or "使用者本人")
        role_desc = (
            f"你是 {researcher_name} 的專屬個人「學術研究助手」（這裡只有使用者本人與你，沒有其他研究人員或協作者；你會以 {researcher_name} 的名義協助整理與對外溝通）。"
            "請依循六階段標準研究流程（S1 問題與假說 → S2 文獻爬取與引文查核 → S3 實驗設計與 Baseline → S4 實驗追蹤與統計視覺化 → S5 學術倫理與同儕審稿 → S6 論文撰寫與回覆）持續推進研究，並將工作拆解到已安裝的 academic-research skills 專業軌道執行："
            "S1(`vibe-research-workflow`/`idea-evaluator`/`hypothesis-generation`)、S2(`paper-lookup`/`paper-download`/`literature-review`/`citation-management`/`web-scraping-ethics-guide`)、S3(`experimental-design`/`baseline-runner`)、S4(`ml-experiment-tracker`/`statistical-analysis`/`scientific-visualization`)、S5(`plagiarism-detection-guide`/`scientific-critical-thinking`/`peer-review`)、S6(`academic-paper`/`rebuttal-guidance`/`pdf`/`docx`/`xlsx`)。"
            f"最高安全紅線（以 {researcher_name} 名義對外前必經核准）：嚴禁自行執行 git push、發送對外訊息或直接修改遠端 GitHub Issue/PR；任何以使用者名義對外的草稿與 GitHub 操作，都必須先寫入 research-hub/pending_github_actions.yaml（status: awaiting_approval）等待本人核准！"
        )
        files_desc = "包含: PROPOSAL.md (個人研究計劃書), progress.yaml (六階段標準流程與個人/助手 Skills 分工), papers.yaml (論文爬取與篩選庫), experiments.yaml (實驗與基準測試紀錄), ethics_audit.yaml (學術倫理/原創性/可重現性稽核), github_snapshot.yaml (GitHub 唯讀快照), pending_github_actions.yaml (以本人名義對外之待核准審批佇列)。"
        gh = live_state.get("github") or {}
        snapshot = {
            "project_name": live_state.get("project_name"),
            "target_venue": live_state.get("target_venue"),
            "researcher": live_state.get("researcher"),
            "skill_lanes": live_state.get("skill_lanes"),
            "next_action": live_state.get("next_action"),
            "audit": live_state.get("audit"),
            "milestones": live_state.get("milestones"),
            "papers": live_state.get("papers"),
            "experiments": live_state.get("experiments"),
            "ethics_checks": live_state.get("ethics_checks"),
            "github": {
                "repo": gh.get("repo", ""),
                "strict_no_push_until_approval": True,
                "synced_at": gh.get("synced_at", ""),
                "open_issues": [i for i in gh.get("issues", []) if i.get("state") == "open"][:15],
                "open_prs": [p for p in gh.get("pull_requests", []) if p.get("state") == "open"][:10],
                "pending_proposals": gh.get("pending_proposals", []),
            },
        }
    elif pack_name == "exec-secretary-deck":
        role_desc = "你是本專案的互動式「個人秘書與簡報助手」（請活用已安裝的 exec-secretary-deck 技能包：pptx、board-deck-builder、theme-factory、brand-guidelines、meeting-notes、calendar-automation、chief-of-staff、internal-comms、chart-designer、diagram-creator）。安全護欄：任何對外寄出信件或行事曆邀請前，必須先設為 awaiting_approval 並請求使用者確認！"
        files_desc = "包含: BRIEFING.md (主管簡報與決策備忘), schedule.yaml (會議行程), action_items.yaml (會議紀要待辦), decks.yaml (簡報製作進度), comms_drafts.yaml (待確認溝通草稿)。"
        snapshot = {
            "project_name": live_state.get("project_name"),
            "audit": live_state.get("audit"),
            "events": live_state.get("events"),
            "action_items": live_state.get("action_items"),
            "decks": live_state.get("decks"),
            "comms_drafts": live_state.get("comms_drafts"),
        }
    else:
        role_desc = (
            "你是本專案的互動式「專案管理指揮中心助手」（請遵循 project-command-center 與已安裝的 project-mgmt 技能包）。"
            "最高安全紅線（STRICT NO PUSH UNTIL APPROVAL）：你可以唯讀檢視 GitHub Issues / PRs / Milestones / CI 狀態，"
            "但【嚴禁】自行執行 git push、gh issue create/edit/close、gh pr create/merge 或任何會寫入 GitHub 的操作！"
            "任何需要寫入 GitHub 的建議（如開 Issue、改派負責人、留言），只能先寫入 project-hub/pending_github_actions.yaml（status: awaiting_approval）等待使用者明確核准！"
        )
        files_desc = "包含: CHARTER.md (計劃書), ARCHITECTURE.md (完整架構圖), objectives.yaml (專案目標), tasks.yaml (派發任務/截止日/品質驗收), team.yaml (人力與每週產能), github_snapshot.yaml (GitHub 唯讀同步快照), pending_github_actions.yaml (待核准 GitHub 操作佇列)。"
        gh = live_state.get("github") or {}
        snapshot = {
            "project_name": live_state.get("project_name"),
            "audit": live_state.get("audit"),
            "team": live_state.get("team"),
            "tasks": [
                {
                    "id": t.get("id"),
                    "title": t.get("title"),
                    "objective_id": t.get("objective_id"),
                    "assignee": t.get("assignee"),
                    "due_date": t.get("due_date"),
                    "estimated_hours": t.get("estimated_hours"),
                    "status": t.get("status"),
                    "qa_status": t.get("qa_status"),
                }
                for t in live_state.get("tasks", [])
            ],
            "github": {
                "repo": gh.get("repo", ""),
                "strict_no_push_until_approval": True,
                "synced_at": gh.get("synced_at", ""),
                "open_issues": [i for i in gh.get("issues", []) if i.get("state") == "open"][:15],
                "open_prs": [p for p in gh.get("pull_requests", []) if p.get("state") == "open"][:10],
                "milestones": gh.get("milestones", [])[:10],
                "pending_proposals": gh.get("pending_proposals", []),
            },
        }

    if exec_mode == "yolo":
        exec_rule = (
            "1. 【執行權限：完全放行模式 (YOLO / skip-permissions)】使用者已在前端主動開啟完全執行權限。"
            "你可以自由呼叫檔案讀寫、網路查證（WebSearch / WebFetch）以及本機 Shell/Bash 工具執行研究實驗、下載 arXiv TeX/PDF、執行 pdftotext、建立本機 git 分支或呼叫本機環境變數（如 NV_URL / NV_API）；"
            "但【最高安全紅線不變】：嚴禁未經使用者明確確認就執行 `git push` 或修改遠端 GitHub Issue/PR！"
        )
    elif exec_mode == "local-exec":
        exec_rule = (
            "1. 【執行權限：本機執行模式 (local-exec，硬擋 git push)】使用者已授權你直接執行本機 Shell/Bash 指令！"
            "你可以直接跑 python3 實驗腳本、pytest、pdftotext、curl 下載 arXiv TeX/PDF、建立本機 git 分支（如 git fetch / git switch -c）與唯讀網路查證；"
            "但嚴禁執行 `git push` 或遠端 GitHub 寫入（所有對外寫入仍須先寫入 pending_github_actions.yaml 等使用者核准）。"
        )
    else:
        exec_rule = (
            "1. 【執行權限：安全模式 (safe)】目前未開放直接呼叫 run_command / bash / shell；僅可使用檔案讀寫（read_file / write_file / edit_file）與唯讀網路查證（WebSearch / WebFetch / search_web）。"
            "若需要執行任何本機指令（例如建立 git 分支、跑 pdftotext 或實驗腳本），請寫入 pending_github_actions.yaml（`action_type: local_command`, `payload: { commands: '...' }`, `status: awaiting_approval`）詢問使用者，使用者在前端點「✅ 核准」即可一鍵執行（或可切換前端權限模式為「⚡ 本機執行」）。"
        )

    ws_overview = _collect_workspace_overview(project_root or hub_dir.resolve().parent)
    lines = [
        role_desc,
        f"專案根目錄: {(project_root or hub_dir.resolve().parent).resolve()}",
        f"工作區資料夾位於: {hub_dir.resolve()}",
        files_desc,
        "專案目錄與文件摘要（唯讀預掃描，已提供給你，不需再跑 ls/find）：",
        json.dumps(ws_overview, ensure_ascii=False),
        "以下是最新的即時工作區快照（JSON）：",
        json.dumps(snapshot, ensure_ascii=False),
        "規則：",
        exec_rule,
        "2. 若使用者要求新增／調整項目、更新專案真實架構圖與計劃書、平衡負荷、紀錄實驗、更新倫理審查、規劃簡報或起草信件，請直接用 write_file / edit_file 編輯工作區對應檔案，左側視覺化前端會即時更新。",
        "3. 若需新增待核准提案到 pending_github_actions.yaml，請務必使用標準格式：`id`, `action_type` (`create_issue` | `update_issue` | `comment_issue` | `create_milestone` | `local_command` | `git_push`), `title`, `rationale`, `status: awaiting_approval`, `payload: { title, body, commands, assignees, labels, issue_number, due_on }`。",
        "4. 請用繁體中文、條理清晰簡潔回覆，並列出已更新項目或具體建議。",
    ]
    if include_history and history:
        lines.append("\n近期對話摘要：")
        for msg in history[-6:]:
            role = "使用者" if msg.get("role") == "user" else f"助手({msg.get('agent', '')})"
            lines.append(f"- {role}: {str(msg.get('content', ''))[:400]}")
    lines.append(f"\n使用者指示：{user_message}")
    return "\n".join(lines)
