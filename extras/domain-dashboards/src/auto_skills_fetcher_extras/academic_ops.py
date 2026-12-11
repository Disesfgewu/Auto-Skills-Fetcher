"""Continuous, process-driven academic research workflow & skill-routed operations.

Supports:
- Canonical 6-stage scientific workflow (S1..S6) mapped 1:1 to installed `academic-research` skills.
- Real-project bootstrapping (GitHub Owner + Collaborators, local .bib / arXiv / DOI citation scan, NO fake demo data).
- Strictly READ-ONLY academic API helpers: arXiv Atom API, OpenAlex API, Crossref DOI verification.
- Deterministic continuous-research advisor recommending the next stage, required skills, and collaborator delegation.
"""

from __future__ import annotations

import gzip
import http.client
import json
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import yaml

# Personal researcher + AI assistant skill-based division of labor (NO external collaborators)
RESEARCH_SKILL_LANES: list[dict[str, Any]] = [
    {
        "id": "lane:framing",
        "label": "選題與假說助手",
        "stage": "framing",
        "skills": ["vibe-research-workflow", "idea-evaluator", "hypothesis-generation"],
    },
    {
        "id": "lane:literature",
        "label": "文獻爬取與引文助手",
        "stage": "literature",
        "skills": ["paper-lookup", "paper-download", "literature-review", "citation-management", "web-scraping-ethics-guide"],
    },
    {
        "id": "lane:design",
        "label": "實驗設計與對照助手",
        "stage": "design",
        "skills": ["experimental-design", "baseline-runner"],
    },
    {
        "id": "lane:experiment",
        "label": "實驗追蹤與統計視覺化助手",
        "stage": "experiment",
        "skills": ["ml-experiment-tracker", "statistical-analysis", "scientific-visualization"],
    },
    {
        "id": "lane:ethics_review",
        "label": "倫理原創性與模擬審稿助手",
        "stage": "ethics_review",
        "skills": ["plagiarism-detection-guide", "scientific-critical-thinking", "peer-review"],
    },
    {
        "id": "lane:writing",
        "label": "論文撰寫與審稿回覆助手",
        "stage": "writing",
        "skills": ["academic-paper", "rebuttal-guidance", "pdf", "docx", "xlsx"],
    },
]

# Canonical 6-stage scientific process mapped to exact installed skills in config/packs.yaml
RESEARCH_WORKFLOW_STAGES: list[dict[str, Any]] = [
    {
        "id": "M-S1",
        "stage": "framing",
        "order": 1,
        "lane": "lane:framing",
        "title": "S1 問題定義、題目評估與研究假說",
        "skills": ["vibe-research-workflow", "idea-evaluator", "hypothesis-generation"],
        "exit_gate": "PROPOSAL.md 明確界定研究問題 (RQ)、核心假說、評估指標與研究範疇",
    },
    {
        "id": "M-S2",
        "stage": "literature",
        "order": 2,
        "lane": "lane:literature",
        "title": "S2 系統性文獻爬取、PRISMA 篩選與引文查核",
        "skills": ["paper-lookup", "paper-download", "literature-review", "citation-management", "web-scraping-ethics-guide"],
        "exit_gate": "完成關鍵文獻爬取與篩選，且所有收錄論文皆經 DOI / arXiv / OpenAlex 驗證無幻覺引文",
    },
    {
        "id": "M-S3",
        "stage": "design",
        "order": 3,
        "lane": "lane:design",
        "title": "S3 方法設計、實驗規劃與 Baseline 對照",
        "skills": ["experimental-design", "baseline-runner"],
        "exit_gate": "確定實驗控制變因、Baseline 對照組、資料集切分、消融設計與固定隨機種子",
    },
    {
        "id": "M-S4",
        "stage": "experiment",
        "order": 4,
        "lane": "lane:experiment",
        "title": "S4 實驗執行、基準測試與統計視覺化",
        "skills": ["ml-experiment-tracker", "statistical-analysis", "scientific-visualization"],
        "exit_gate": "所有主要與消融實驗完成記錄、通過顯著性統計檢定且標記可重現 (reproducible=true)",
    },
    {
        "id": "M-S5",
        "stage": "ethics_review",
        "order": 5,
        "lane": "lane:ethics_review",
        "title": "S5 學術倫理、原創性稽核與模擬同儕審稿",
        "skills": ["plagiarism-detection-guide", "scientific-critical-thinking", "peer-review"],
        "exit_gate": "通過引文查核、原創性/抄襲檢查、資料合規審查與模擬 Peer Review 意見修正",
    },
    {
        "id": "M-S6",
        "stage": "writing",
        "order": 6,
        "lane": "lane:writing",
        "title": "S6 論文撰寫、圖表定稿與審稿回覆",
        "skills": ["academic-paper", "rebuttal-guidance", "pdf", "docx", "xlsx"],
        "exit_gate": "完成 IMRaD 稿件、圖表與格式檢核，並備妥 Rebuttal / 發表材料",
    },
]


def resolve_researcher_identity(project_root: Path) -> dict[str, Any]:
    """Resolve ONLY the personal researcher's own identity (git user.name / email); no other collaborators."""
    name = ""
    email = ""
    for key in ("user.name", "user.email"):
        try:
            proc = subprocess.run(
                ["git", "config", key],
                cwd=str(project_root) if project_root.is_dir() else None,
                capture_output=True,
                text=True,
                timeout=3,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                if key == "user.name":
                    name = proc.stdout.strip()
                else:
                    email = proc.stdout.strip()
        except OSError:
            pass
    return {
        "name": name or "Researcher (Me)",
        "email": email,
        "mode": "personal_assistant",
        "acts_on_behalf_of_user": True,
        "require_approval_for_external": True,
    }

DEMO_PAPER_TITLES = {
    "GitSkills: Large-Scale Empirical Study of Agent Skills",
    "Automated Literature Screening with LLMs",
}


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


def _http_get_bytes(url: str, *, accept: str = "application/json", timeout: int = 18) -> bytes:
    headers = {
        "Accept": accept,
        "Accept-Encoding": "gzip",
        "User-Agent": "auto-skills-fetcher-academic/0.1.0 (mailto:research-bot@localhost)",
    }
    last_exc: Exception | None = None
    for _ in range(2):
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                return raw
        except (http.client.IncompleteRead, http.client.RemoteDisconnected) as exc:
            last_exc = exc
            continue
    assert last_exc is not None
    raise last_exc


def _next_paper_id(papers: list[dict[str, Any]]) -> str:
    max_num = 0
    for p in papers:
        m = re.match(r"^P-(\d+)$", str(p.get("id") or ""))
        if m:
            max_num = max(max_num, int(m.group(1)))
    return f"P-{max_num + 1:03d}"


def _parse_bibtex_entries(text: str) -> list[dict[str, Any]]:
    """Lightweight deterministic parser for standard .bib entries."""
    entries: list[dict[str, Any]] = []
    for match in re.finditer(r"@(\w+)\s*\{\s*([^,\s]+)\s*,([\s\S]*?)\n\s*\}", text):
        entry_type, cite_key, body = match.group(1).lower(), match.group(2).strip(), match.group(3)
        if entry_type in {"comment", "preamble", "string"}:
            continue
        fields: dict[str, str] = {}
        for fm in re.finditer(r"(\w+)\s*=\s*(?:\{([^{}]*(?:\{[^{}]*\}[^{}]*)*)\}|\"([^\"]*)\"|(\d+))", body):
            k = fm.group(1).lower()
            v = (fm.group(2) or fm.group(3) or fm.group(4) or "").strip()
            fields[k] = re.sub(r"\s+", " ", v.replace("{", "").replace("}", ""))
        title = fields.get("title", "").strip()
        if not title:
            continue
        doi = fields.get("doi", "").strip()
        eprint = fields.get("eprint", "").strip()
        source = f"DOI:{doi}" if doi else (f"arXiv:{eprint}" if eprint else f"BibTeX:{cite_key}")
        year_raw = fields.get("year", "")
        year = int(year_raw) if year_raw.isdigit() else 0
        entries.append(
            {
                "title": title,
                "authors": fields.get("author", "Unknown")[:120],
                "year": year,
                "source": source,
                "cite_key": cite_key,
            }
        )
    return entries


def scan_project_citations(project_root: Path, hub_dir: Path, *, max_files: int = 80) -> dict[str, Any]:
    """Read-only scan of local .bib, .md, and .tex files in project_root to populate papers.yaml."""
    papers_path = hub_dir / "papers.yaml"
    data = _read_yaml(papers_path) or {"version": 1, "papers": []}
    papers: list[dict[str, Any]] = [p for p in (data.get("papers") or []) if isinstance(p, dict)]

    existing_sources = {str(p.get("source") or "").strip().lower() for p in papers if p.get("source")}
    existing_titles = {str(p.get("title") or "").strip().lower() for p in papers if p.get("title")}

    ignored = {
        ".git", "node_modules", ".venv", "venv", "__pycache__", ".agents", ".claude",
        ".skillpack", "dist", "build", ".next",
    }
    added = 0
    scanned_files = 0

    if project_root.is_dir():
        for root, dirs, files in __import__("os").walk(project_root):
            dirs[:] = sorted(d for d in dirs if d not in ignored and not d.startswith("."))
            for fname in sorted(files):
                ext = Path(fname).suffix.lower()
                if ext not in {".bib", ".md", ".tex"}:
                    continue
                if scanned_files >= max_files:
                    break
                fpath = Path(root) / fname
                try:
                    content = fpath.read_text(encoding="utf-8", errors="ignore")[:200_000]
                except OSError:
                    continue
                scanned_files += 1
                rel = str(fpath.relative_to(project_root))

                if ext == ".bib":
                    for entry in _parse_bibtex_entries(content):
                        src_l = entry["source"].lower()
                        ttl_l = entry["title"].lower()
                        if src_l in existing_sources or ttl_l in existing_titles:
                            continue
                        papers.append(
                            {
                                "id": _next_paper_id(papers),
                                "title": entry["title"],
                                "authors": entry["authors"],
                                "year": entry["year"] or "",
                                "source": entry["source"],
                                "status": "included",
                                "citation_verified": False,
                                "key_finding": f"自動掃描自 {rel} ({entry['cite_key']})",
                            }
                        )
                        existing_sources.add(src_l)
                        existing_titles.add(ttl_l)
                        added += 1
                else:
                    # Extract arXiv IDs and DOIs from project Markdown / LaTeX research docs
                    for am in re.finditer(r"\barXiv[:\s/]+(\d{4}\.\d{4,5}(?:v\d+)?)\b", content, re.I):
                        aid = am.group(1)
                        src = f"arXiv:{aid}"
                        if src.lower() not in existing_sources:
                            papers.append(
                                {
                                    "id": _next_paper_id(papers),
                                    "title": f"arXiv:{aid}（待線上補齊標題與摘要）",
                                    "authors": "待查核",
                                    "year": int("20" + aid[:2]) if aid[:2].isdigit() else "",
                                    "source": src,
                                    "status": "screened",
                                    "citation_verified": False,
                                    "key_finding": f"引用於 {rel}",
                                }
                            )
                            existing_sources.add(src.lower())
                            added += 1
                    for dm in re.finditer(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)", content):
                        doi = dm.group(1).rstrip(".,);:]")
                        src = f"DOI:{doi}"
                        if src.lower() not in existing_sources:
                            papers.append(
                                {
                                    "id": _next_paper_id(papers),
                                    "title": f"DOI:{doi}（待線上補齊標題）",
                                    "authors": "待查核",
                                    "year": "",
                                    "source": src,
                                    "status": "screened",
                                    "citation_verified": False,
                                    "key_finding": f"引用於 {rel}",
                                }
                            )
                            existing_sources.add(src.lower())
                            added += 1
            if scanned_files >= max_files:
                break

    data["version"] = data.get("version") or 1
    data["papers"] = papers
    _write_yaml(papers_path, data)
    return {"scanned_files": scanned_files, "added": added, "total_papers": len(papers)}


def crawl_papers_readonly(
    query: str,
    hub_dir: Path,
    *,
    max_results: int = 6,
) -> dict[str, Any]:
    """Read-only literature crawl via official arXiv Atom API + OpenAlex Works API."""
    q = query.strip()
    if not q:
        raise ValueError("請輸入檢索關鍵字（例如: predictive maintenance digital twin LLM）。")

    papers_path = hub_dir / "papers.yaml"
    data = _read_yaml(papers_path) or {"version": 1, "papers": []}
    papers: list[dict[str, Any]] = [p for p in (data.get("papers") or []) if isinstance(p, dict)]
    existing_sources = {str(p.get("source") or "").strip().lower() for p in papers}
    existing_titles = {str(p.get("title") or "").strip().lower() for p in papers}

    fetched: list[dict[str, Any]] = []
    half = max(2, max_results // 2)

    # 1. OpenAlex official REST API (peer-reviewed + preprints with DOI & citation counts)
    try:
        oa_url = (
            "https://api.openalex.org/works?"
            + urllib.parse.urlencode({"search": q, "per-page": str(half), "sort": "relevance_score:desc"})
        )
        oa_raw = json.loads(_http_get_bytes(oa_url).decode("utf-8"))
        for w in oa_raw.get("results") or []:
            title = str(w.get("display_name") or "").strip()
            if not title:
                continue
            doi_raw = str(w.get("doi") or "").replace("https://doi.org/", "").strip()
            oa_id = str(w.get("id") or "").rsplit("/", 1)[-1]
            source = f"DOI:{doi_raw}" if doi_raw else f"OpenAlex:{oa_id}"
            auths = [
                str((a.get("author") or {}).get("display_name") or "")
                for a in (w.get("authorships") or [])[:3]
                if isinstance(a, dict)
            ]
            auth_str = ", ".join(x for x in auths if x) + (" et al." if len(w.get("authorships") or []) > 3 else "")
            cited = int(w.get("cited_by_count") or 0)
            venue = str(((w.get("primary_location") or {}).get("source") or {}).get("display_name") or "")
            fetched.append(
                {
                    "title": title,
                    "authors": auth_str or "Unknown",
                    "year": int(w.get("publication_year") or 0) or "",
                    "source": source,
                    "url": w.get("doi") or w.get("id") or "",
                    "key_finding": f"{venue + ' · ' if venue else ''}被引用 {cited} 次（OpenAlex 唯讀爬取）",
                }
            )
    except Exception:
        pass

    # 2. arXiv official Atom API
    try:
        ax_url = (
            "https://export.arxiv.org/api/query?"
            + urllib.parse.urlencode({"search_query": f"all:{q}", "start": "0", "max_results": str(half)})
        )
        xml_bytes = _http_get_bytes(ax_url, accept="application/atom+xml")
        root = ET.fromstring(xml_bytes)
        ns = {"a": "http://www.w3.org/2005/Atom"}
        for entry in root.findall("a:entry", ns):
            title = re.sub(r"\s+", " ", (entry.findtext("a:title", "", ns) or "")).strip()
            id_url = (entry.findtext("a:id", "", ns) or "").strip()
            aid = id_url.rsplit("/abs/", 1)[-1] if "/abs/" in id_url else id_url
            published = (entry.findtext("a:published", "", ns) or "")[:4]
            authors = [a.findtext("a:name", "", ns) or "" for a in entry.findall("a:author", ns)]
            auth_str = ", ".join(authors[:3]) + (" et al." if len(authors) > 3 else "")
            summary = re.sub(r"\s+", " ", (entry.findtext("a:summary", "", ns) or "")).strip()[:160]
            if title and aid:
                fetched.append(
                    {
                        "title": title,
                        "authors": auth_str or "Unknown",
                        "year": int(published) if published.isdigit() else "",
                        "source": f"arXiv:{aid}",
                        "url": id_url,
                        "key_finding": summary,
                    }
                )
    except Exception:
        pass

    added = 0
    for item in fetched:
        src_l = item["source"].lower()
        ttl_l = item["title"].lower()
        if src_l in existing_sources or ttl_l in existing_titles:
            continue
        papers.append(
            {
                "id": _next_paper_id(papers),
                "title": item["title"],
                "authors": item["authors"],
                "year": item["year"],
                "source": item["source"],
                "url": item.get("url", ""),
                "status": "crawled",
                "citation_verified": True,
                "key_finding": item["key_finding"],
            }
        )
        existing_sources.add(src_l)
        existing_titles.add(ttl_l)
        added += 1

    data["version"] = data.get("version") or 1
    data["papers"] = papers
    _write_yaml(papers_path, data)
    return {"query": q, "fetched": len(fetched), "added": added, "total_papers": len(papers)}


def verify_citations_readonly(hub_dir: Path, *, max_check: int = 200) -> dict[str, Any]:
    """Fast batch read-only verification of DOI / arXiv citations via arXiv, OpenAlex, and Crossref APIs."""
    papers_path = hub_dir / "papers.yaml"
    data = _read_yaml(papers_path) or {"version": 1, "papers": []}
    papers: list[dict[str, Any]] = [p for p in (data.get("papers") or []) if isinstance(p, dict)]

    # Collect entries needing metadata verification (including bare arXiv/DOI entries even if locally flagged)
    arxiv_targets: list[tuple[dict[str, Any], str]] = []
    doi_targets: list[tuple[dict[str, Any], str]] = []
    for p in papers:
        if len(arxiv_targets) + len(doi_targets) >= max_check:
            break
        needs_meta = (
            not p.get("verified_metadata")
            and (
                not p.get("citation_verified")
                or not p.get("title")
                or "待線上補齊" in str(p.get("title"))
                or str(p.get("authors") or "") in {"", "待查核"}
            )
        )
        if not needs_meta:
            continue
        src = str(p.get("source") or "").strip()
        if src.lower().startswith("arxiv:"):
            aid = src.split(":", 1)[1].strip()
            if aid:
                arxiv_targets.append((p, aid))
        elif src.lower().startswith("doi:"):
            doi = src.split(":", 1)[1].strip()
            if doi:
                doi_targets.append((p, doi))

    checked = len(arxiv_targets) + len(doi_targets)
    verified_now = 0
    failed = 0

    def _strip_ver(aid: str) -> str:
        return re.sub(r"v\d+$", "", aid.strip().lower())

    # 1. Batch arXiv Atom lookup (chunks of 25 -> resolves 50 papers in 2 HTTP requests!)
    ns = {"a": "http://www.w3.org/2005/Atom"}
    for i in range(0, len(arxiv_targets), 25):
        chunk = arxiv_targets[i : i + 25]
        id_list = ",".join(aid for _, aid in chunk)
        found_by_base: dict[str, dict[str, Any]] = {}
        try:
            xml_bytes = _http_get_bytes(
                f"https://export.arxiv.org/api/query?id_list={urllib.parse.quote(id_list, safe=',')}&max_results={len(chunk)}",
                accept="application/atom+xml",
                timeout=25,
            )
            root = ET.fromstring(xml_bytes)
            for entry in root.findall("a:entry", ns):
                id_url = (entry.findtext("a:id", "", ns) or "").strip()
                title = re.sub(r"\s+", " ", (entry.findtext("a:title", "", ns) or "")).strip()
                if not title or title.lower() == "error" or "/abs/" not in id_url:
                    continue
                resolved_id = id_url.rsplit("/abs/", 1)[-1]
                authors = [a.findtext("a:name", "", ns) or "" for a in entry.findall("a:author", ns)]
                published = (entry.findtext("a:published", "", ns) or "")[:4]
                found_by_base[_strip_ver(resolved_id)] = {
                    "title": title,
                    "authors": ", ".join(authors[:3]) + (" et al." if len(authors) > 3 else ""),
                    "year": int(published) if published.isdigit() else "",
                    "url": id_url,
                }
        except Exception:
            pass

        for p, aid in chunk:
            hit = found_by_base.get(_strip_ver(aid))
            if hit:
                if not p.get("title") or "待線上補齊" in str(p.get("title")):
                    p["title"] = hit["title"]
                if not p.get("authors") or str(p.get("authors")) == "待查核":
                    p["authors"] = hit["authors"] or "Unknown"
                if hit["year"] and not p.get("year"):
                    p["year"] = hit["year"]
                p["citation_verified"] = True
                p["verified_metadata"] = True
                p["metadata_status"] = "verified"
                p["url"] = hit["url"]
                verified_now += 1
            else:
                p["verified_metadata"] = False
                p["metadata_status"] = "unresolvable"
                failed += 1

    # 2. Batch OpenAlex DOI lookup (chunks of 25), with Crossref fallback for any misses
    for i in range(0, len(doi_targets), 25):
        chunk = doi_targets[i : i + 25]
        doi_filter = "|".join(f"https://doi.org/{d}" for _, d in chunk)
        oa_by_doi: dict[str, dict[str, Any]] = {}
        try:
            oa_url = (
                "https://api.openalex.org/works?"
                + urllib.parse.urlencode({"filter": f"doi:{doi_filter}", "per-page": str(len(chunk))})
            )
            oa_raw = json.loads(_http_get_bytes(oa_url, timeout=25).decode("utf-8"))
            for w in oa_raw.get("results") or []:
                d_norm = str(w.get("doi") or "").replace("https://doi.org/", "").strip().lower()
                if not d_norm:
                    continue
                auths = [
                    str((a.get("author") or {}).get("display_name") or "")
                    for a in (w.get("authorships") or [])[:3]
                    if isinstance(a, dict)
                ]
                oa_by_doi[d_norm] = {
                    "title": str(w.get("display_name") or "").strip(),
                    "authors": ", ".join(x for x in auths if x) + (" et al." if len(w.get("authorships") or []) > 3 else ""),
                    "year": int(w.get("publication_year") or 0) or "",
                    "url": f"https://doi.org/{d_norm}",
                }
        except Exception:
            pass

        for p, doi in chunk:
            hit = oa_by_doi.get(doi.lower())
            if not hit:
                try:
                    cr = json.loads(
                        _http_get_bytes(f"https://api.crossref.org/works/{urllib.parse.quote(doi, safe='/')}", timeout=15).decode("utf-8")
                    )
                    msg = cr.get("message") or {}
                    titles = msg.get("title") or []
                    auths = [
                        f"{a.get('given', '')} {a.get('family', '')}".strip()
                        for a in (msg.get("author") or [])[:3]
                        if isinstance(a, dict)
                    ]
                    year_parts = ((msg.get("published") or {}).get("date-parts") or [[]])[0]
                    if titles:
                        hit = {
                            "title": str(titles[0]).strip(),
                            "authors": ", ".join(auths) + (" et al." if len(msg.get("author") or []) > 3 else ""),
                            "year": int(year_parts[0]) if year_parts else "",
                            "url": f"https://doi.org/{doi}",
                        }
                except Exception:
                    hit = None

            if hit and hit.get("title"):
                if not p.get("title") or "待線上補齊" in str(p.get("title")):
                    p["title"] = hit["title"]
                if not p.get("authors") or str(p.get("authors")) == "待查核":
                    p["authors"] = hit["authors"] or "Unknown"
                if hit["year"] and not p.get("year"):
                    p["year"] = hit["year"]
                p["citation_verified"] = True
                p["verified_metadata"] = True
                p["metadata_status"] = "verified"
                p["url"] = hit["url"]
                verified_now += 1
            else:
                p["verified_metadata"] = False
                p["metadata_status"] = "unresolvable"
                failed += 1

    data["papers"] = papers
    _write_yaml(papers_path, data)

    # Sync ETH-01 Citation Integrity gate automatically
    eth_path = hub_dir / "ethics_audit.yaml"
    eth = _read_yaml(eth_path)
    if eth and isinstance(eth.get("checks"), list):
        unverified = [p.get("id") for p in papers if p.get("status") in {"included", "screened"} and not p.get("citation_verified")]
        unresolvable = [p.get("id") for p in papers if p.get("metadata_status") == "unresolvable"]
        for chk in eth["checks"]:
            if isinstance(chk, dict) and str(chk.get("id")) == "ETH-01":
                if papers and not unverified and not unresolvable:
                    chk["status"] = "passed"
                    chk["evidence"] = f"共 {len(papers)} 篇文獻全數通過 DOI / arXiv / OpenAlex 批次查核"
                else:
                    chk["status"] = "warning"
                    parts = []
                    if unverified:
                        parts.append(f"{len(unverified)} 篇待查核 ({', '.join(str(x) for x in unverified[:4])})")
                    if unresolvable:
                        parts.append(f"{len(unresolvable)} 篇查無紀錄/unresolvable ({', '.join(str(x) for x in unresolvable[:4])})")
                    chk["evidence"] = "；".join(parts)
        _write_yaml(eth_path, eth)

    return {"checked": checked, "verified_now": verified_now, "failed": failed}


def init_academic_project_hub(hub_dir: Path, project_root: Path) -> None:
    """Initialize a personal 1-on-1 academic research workspace (only Researcher + AI Assistant via Skills)."""
    hub_dir.mkdir(parents=True, exist_ok=True)
    proj_name = project_root.expanduser().resolve().name

    # 1. Personal researcher identity only (no external team/collaborators)
    researcher = resolve_researcher_identity(project_root)

    # 2. Clean real PROPOSAL.md with canonical 6-stage continuous research flow
    if not (hub_dir / "PROPOSAL.md").exists():
        (hub_dir / "PROPOSAL.md").write_text(
            f"# {proj_name} — 個人研究計劃書與標準流程 (Research Proposal)\n\n"
            f"> 研究者本人：**{researcher['name']}** ｜ 協作模式：個人研究助手（以本人名義對外，所有對外操作必先經本人核准）\n\n"
            "## 研究問題與目標\n"
            f"- 針對 `{proj_name}` 建立由本人主導、助手依六階段流程與 Skills 分工持續推進的個人研究工作流。\n"
            "- 點擊左側「⚡ 依 Skills 推進下一步」讓助手依專案實際文件補齊研究問題 (RQ)、假說與評估指標。\n\n"
            "## 六階段標準研究流程（助手 Skills 分工軌道）\n"
            "```mermaid\n"
            "flowchart LR\n"
            "  S1[\"S1 問題與假說<br/>idea-evaluator / hypothesis\"] --> S2[\"S2 文獻與引文<br/>paper-lookup / literature-review\"]\n"
            "  S2 --> S3[\"S3 實驗設計<br/>experimental-design / baseline-runner\"]\n"
            "  S3 --> S4[\"S4 實驗與統計<br/>ml-experiment-tracker / statistical-analysis\"]\n"
            "  S4 --> S5[\"S5 倫理與審稿<br/>plagiarism-guide / peer-review\"]\n"
            "  S5 --> S6[\"S6 論文與回覆<br/>academic-paper / rebuttal-guidance\"]\n"
            "```\n",
            encoding="utf-8",
        )

    # 3. 6-stage continuous research pipeline in progress.yaml (executor: assistant | me | review_needed)
    if not (hub_dir / "progress.yaml").exists():
        _write_yaml(
            hub_dir / "progress.yaml",
            {
                "version": 1,
                "project_name": proj_name,
                "target_venue": "待指定目標期刊 / 會議",
                "researcher": researcher,
                "milestones": [
                    {
                        "id": st["id"],
                        "stage": st["stage"],
                        "order": st["order"],
                        "lane": st["lane"],
                        "title": st["title"],
                        "executor": "assistant",
                        "skills": list(st["skills"]),
                        "exit_gate": st["exit_gate"],
                        "due_date": "",
                        "status": "in_progress" if st["order"] == 1 else "todo",
                        "completion_pct": 0,
                        "notes": "",
                    }
                    for st in RESEARCH_WORKFLOW_STAGES
                ],
            },
        )

    # 4. Real local citations scan -> papers.yaml
    if not (hub_dir / "papers.yaml").exists():
        _write_yaml(hub_dir / "papers.yaml", {"version": 1, "papers": []})
        scan_project_citations(project_root, hub_dir)

    # 5. Clean experiments ledger (no fake SkillBench-v1 rows)
    if not (hub_dir / "experiments.yaml").exists():
        _write_yaml(hub_dir / "experiments.yaml", {"version": 1, "experiments": []})

    # 6. Standard ethics & reproducibility gates (all pending until genuinely verified)
    if not (hub_dir / "ethics_audit.yaml").exists():
        _write_yaml(
            hub_dir / "ethics_audit.yaml",
            {
                "version": 1,
                "checks": [
                    {
                        "id": "ETH-01",
                        "category": "Citation Integrity",
                        "item": "所有引用皆經 DOI / OpenAlex / arXiv 查核無幻覺引用",
                        "skills": ["citation-management", "paper-lookup"],
                        "status": "pending",
                        "evidence": "尚未執行線上引文查核",
                    },
                    {
                        "id": "ETH-02",
                        "category": "Originality & Plagiarism",
                        "item": "論文段落原創性、改寫與抄襲風險檢核",
                        "skills": ["plagiarism-detection-guide"],
                        "status": "pending",
                        "evidence": "待稿件撰寫階段執行",
                    },
                    {
                        "id": "ETH-03",
                        "category": "Data & Scraping Ethics",
                        "item": "論文爬取與資料取得遵守官方 API 條款與開放授權",
                        "skills": ["web-scraping-ethics-guide"],
                        "status": "pending",
                        "evidence": "僅使用 arXiv / OpenAlex / Crossref / GitHub 官方唯讀 API",
                    },
                    {
                        "id": "ETH-04",
                        "category": "Reproducibility & Peer Review",
                        "item": "隨機種子、環境依賴、統計顯著性與模擬審稿意見皆已記錄",
                        "skills": ["ml-experiment-tracker", "scientific-critical-thinking", "peer-review"],
                        "status": "pending",
                        "evidence": "待實驗完成後驗證",
                    },
                ],
            },
        )


def compute_continuous_research_advisor(state: dict[str, Any]) -> dict[str, Any]:
    """Determine the current active stage, blockers, and exact skill-routed next step for continuous research."""
    milestones = [m for m in (state.get("milestones") or []) if isinstance(m, dict)]
    papers = [p for p in (state.get("papers") or []) if isinstance(p, dict)]
    experiments = [e for e in (state.get("experiments") or []) if isinstance(e, dict)]
    checks = [c for c in (state.get("ethics_checks") or []) if isinstance(c, dict)]

    # Build normalized stage metadata lookup
    stage_meta = {s["stage"]: s for s in RESEARCH_WORKFLOW_STAGES}
    active = None
    for m in milestones:
        if m.get("status") != "done":
            active = m
            break
    if active is None and milestones:
        active = milestones[-1]

    if active is None:
        meta = RESEARCH_WORKFLOW_STAGES[0]
        return {
            "active_stage_id": meta["id"],
            "active_stage": meta["stage"],
            "title": meta["title"],
            "skills": list(meta["skills"]),
            "assignee": "",
            "blockers": ["尚未建立研究里程碑"],
            "recommended_prompt": f"請套用 {', '.join(meta['skills'])} 技能，依據本專案真實文件建立完整研究計劃書 (PROPOSAL.md) 與 6 階段進度里程碑 (progress.yaml)。",
        }

    st_key = str(active.get("stage") or "framing")
    meta = stage_meta.get(st_key, RESEARCH_WORKFLOW_STAGES[0])
    skills = list(active.get("skills") or meta["skills"])
    executor = str(active.get("executor") or "assistant")
    researcher_name = str((state.get("researcher") or {}).get("name") or "本人")
    blockers: list[str] = []

    unverified = [p for p in papers if p.get("status") in {"included", "screened"} and not p.get("citation_verified")]
    if unverified:
        blockers.append(f"{len(unverified)} 篇文獻尚未完成 DOI/arXiv 查核")
    non_repro = [e for e in experiments if e.get("status") == "done" and not e.get("reproducible")]
    if non_repro:
        blockers.append(f"{len(non_repro)} 組已完成實驗未標記可重現")
    failed_eth = [c for c in checks if c.get("status") == "failed"]
    if failed_eth:
        blockers.append(f"{len(failed_eth)} 項學術倫理閘門未通過")
    if executor == "review_needed":
        blockers.append(f"此階段產出等待 {researcher_name} 審核確認")

    skill_str = "、".join(skills)
    mode_hint = (
        f"（目前分工：由助手依 Skills 執行並草擬以 {researcher_name} 名義對外之內容，對外前先待審批）"
        if executor != "me"
        else f"（目前由 {researcher_name} 本人主導，請助手整理背景資料、檢核清單與草稿協助決策）"
    )
    prompt = (
        f"請依照標準研究流程推進目前階段【{active.get('title') or meta['title']}】{mode_hint}。"
        f"請明確套用已安裝技能：{skill_str}，"
        f"檢核階段退出閘門「{active.get('exit_gate') or meta['exit_gate']}」，"
        f"閱讀本專案真實文件後，直接更新 research-hub/ 對應檔案（PROPOSAL.md / progress.yaml / papers.yaml / experiments.yaml / ethics_audit.yaml），"
        f"並列出下一輪由你透過各 Skill 持續推進的動作與需要我本人拍板的決策點；任何以我名義對外的 GitHub 操作只能先寫入 pending_github_actions.yaml 等我核准。"
    )
    return {
        "active_stage_id": str(active.get("id") or meta["id"]),
        "active_stage": st_key,
        "title": str(active.get("title") or meta["title"]),
        "skills": skills,
        "executor": executor,
        "exit_gate": str(active.get("exit_gate") or meta["exit_gate"]),
        "blockers": blockers,
        "recommended_prompt": prompt,
    }


def build_autopilot_plan() -> list[dict[str, Any]]:
    """Return deterministic S1..S6 end-to-end research autopilot stage templates (evidence-bounded, zero fabrication)."""
    honesty_rule = (
        "【嚴格科學誠實守則】所有引用文獻必經實際檢索查證（絕不捏造論文）；所有實驗數據必來自實際執行結果（絕不編造數字，"
        "若結果為負向或無效請誠實報告）；嚴禁 git push 或未經核准修改遠端 GitHub。"
    )
    templates: dict[str, str] = {
        "framing": (
            "【全流程試跑 S1／問題定義與可行性門檻】請套用 `idea-evaluator`、`hypothesis-generation`、`vibe-research-workflow`："
            "盤點本專案與指定方向，提出清晰的研究問題 (RQ)、可證偽假說、對立解釋（rival explanations）以及明確的「有料／沒料（Go/No-Go）」數值門檻，"
            "寫入 research-hub/PROPOSAL.md 並更新 progress.yaml（M-S1 標記進度）。"
        ),
        "literature": (
            "【全流程試跑 S2／文獻與資料搜集】請套用 `paper-lookup`、`paper-download`、`literature-review`、`citation-management`："
            "透過線上搜尋與（若已開啟本機執行）下載核心論文 PDF/TeX 進行實質內容比對，補齊最相關的前人研究與新穎性缺口分析，"
            "將已查證文獻寫入 research-hub/papers.yaml 並更新 progress.yaml（M-S2）。"
        ),
        "design": (
            "【全流程試跑 S3／決定性前導實驗設計】請套用 `experimental-design`、`baseline-runner`："
            "設計一個最快能驗證核心假說「有沒有料」的最小決定性前導實驗（含對照組 Baseline、消融或反證世界、固定隨機種子與評估指標），"
            "將可執行的實驗腳本寫入 research-hub/pilot/（不污染專案主線）並登記於 research-hub/experiments.yaml，更新 progress.yaml（M-S3）。"
        ),
        "experiment": (
            "【全流程試跑 S4／實跑實驗、統計檢定與圖表】請套用 `ml-experiment-tracker`、`statistical-analysis`、`scientific-visualization`："
            "實際執行 S3 建立的前導實驗與 Baseline 腳本，取得真實原始輸出與統計指標（含信賴區間或顯著性檢定、必要時產出圖表存於 research-hub/pilot/），"
            "將真實數據與 reproducible 狀態寫回 research-hub/experiments.yaml，更新 progress.yaml（M-S4）。"
            "若目前環境缺少 API 金鑰或權限無法執行，請明確標註未執行原因並提供一鍵可跑指令，切勿捏造任何結果！"
        ),
        "ethics_review": (
            "【全流程試跑 S5／有沒有料總體檢與模擬審稿】請套用 `scientific-critical-thinking`、`peer-review`、`plagiarism-detection-guide`："
            "嚴格審查 S1–S4 的文獻新穎性、實驗證據強度、混淆變因、學術倫理與引文真實性，"
            "撰寫 research-hub/FEASIBILITY_VERDICT.md（明確給出 **GO / PIVOT / KILL「有沒有料」結論**、致命傷清單與改進處方），"
            "同步更新 ethics_audit.yaml 與 progress.yaml（M-S5）。"
        ),
        "writing": (
            "【全流程試跑 S6／撰寫證據受限論文初稿】請套用 `academic-paper`、`rebuttal-guidance`："
            "僅根據已查證文獻（papers.yaml）與 S4 真實觀察到的實驗結果（experiments.yaml）及 S5 審查結論，"
            "撰寫一份結構完整的 IMRaD 論文／技術報告初稿存於 research-hub/DRAFT_PAPER.md（包含 Abstract、Introduction、Related Work、Method、Pilot Results、Limitations & Threats to Validity），"
            "凡屬前導規模或尚未完成驗證處皆須誠實標註，並更新 progress.yaml（M-S6）。"
        ),
    }
    plan: list[dict[str, Any]] = []
    for st in RESEARCH_WORKFLOW_STAGES:
        key = st["stage"]
        plan.append(
            {
                "id": st["id"],
                "stage": key,
                "order": st["order"],
                "title": st["title"],
                "skills": list(st["skills"]),
                "prompt": f"{templates[key]} {honesty_rule}",
            }
        )
    return plan
