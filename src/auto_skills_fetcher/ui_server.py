"""Local console backend for ``skillpack ui`` (Starlette JSON API + built front end).

Security model:
- Binds to 127.0.0.1 by default. A one-time token is generated at start-up and passed
  to the browser only as ``?t=`` in the printed URL; every ``/api/*`` request must send it
  as ``X-Skillpack-Token`` or gets 401.
- Every write goes through ``.../plan`` (returns a diff and a single-use ``plan_id``) and
  then ``.../apply``. bundles.yaml writes carry the ETag seen at plan time; if the file
  changed in between, apply answers 409 instead of silently overwriting.
- Receipts are read-only: there is deliberately no endpoint that edits receipts or
  approves test changes. ``/api/logs`` only serves files under ``<project>/.verify/logs/``.
"""

from __future__ import annotations

import dataclasses
import difflib
import hashlib
import hmac
import importlib
import inspect
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import yaml
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from . import agent_mcp, paths
from .mcp_server import bundle_skill_names, resolve_bundle_skills
from .pack_manager import (
    build_semantic_diff,
    bundle_cache_dir,
    detect_trigger_collisions,
    load_yaml_config,
    resolve_pack_skills,
)
from .pinning import load_bundles_doc, save_bundles_doc

PACKAGE_DIR = Path(__file__).resolve().parent
WEB_DIST = PACKAGE_DIR / "web_dist"
SRC_DIR = PACKAGE_DIR.parent
TOKEN_HEADER = "X-Skillpack-Token"
PLAN_TTL_SECONDS = 15 * 60
INSPECTOR_TIMEOUT = 20.0
AGENT_LIST_TIMEOUT = 15.0
MAX_LOG_BYTES = 1_000_000
TREND_LABELS = {"hot", "rising", "new", "suspicious"}
BUNDLE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
FEATURE_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SERVER_RE = re.compile(r"(?<![A-Za-z0-9_-])skillpack-([A-Za-z0-9][A-Za-z0-9._-]*)")


class ApiError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _dump_yaml(doc: dict[str, Any]) -> str:
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=120)


def _unified(before: str, after: str, label: str) -> str:
    if before == after:
        return agent_mcp.NO_CHANGE
    return "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True), after.splitlines(keepends=True),
            fromfile=f"{label} (目前)", tofile=f"{label} (套用後)",
        )
    )


def _jsonable(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return _jsonable(dataclasses.asdict(obj))
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, Path):
        return str(obj)
    return obj


def _trend_scan_deps() -> tuple[Any, Any]:
    """Real HTTP + rate budget for a trend scan (patched in tests)."""
    from .trends.budget import Budget
    from .trends.sources import default_http_get, resolve_token

    token = resolve_token() or None
    http_get = default_http_get(token)
    return http_get, Budget.from_github(http_get, token)


# --------------------------------------------------------------------------- jobs


class Job:
    def __init__(self, kind: str) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind
        self.status = "queued"
        self.lines: deque[str] = deque(maxlen=200)
        self.started = time.time()

    def log(self, line: str) -> None:
        self.lines.append(line.rstrip("\n"))

    def as_json(self) -> dict[str, Any]:
        return {"job_id": self.id, "kind": self.kind, "status": self.status, "log_tail": "\n".join(self.lines)}


# --------------------------------------------------------------------------- the app state


class Console:
    def __init__(
        self,
        *,
        db: Path,
        packs_cfg: Path,
        sources_cfg: Path | None,
        bundles_cfg: Path | None,
        runner: Callable[..., Any] = subprocess.run,
        which: Callable[[str], str | None] = shutil.which,
    ) -> None:
        self.db = Path(db)
        self.packs_cfg = Path(packs_cfg)
        self.sources_cfg = Path(sources_cfg) if sources_cfg else None
        self.bundles_override = Path(bundles_cfg) if bundles_cfg else None
        self.runner = runner
        self.which = which
        self.plans: dict[str, dict[str, Any]] = {}
        self.jobs: dict[str, Job] = {}
        self.write_lock = threading.Lock()
        self.plan_lock = threading.Lock()

    # ------------------------------------------------------------------ config helpers

    def bundles_read_path(self) -> Path:
        return self.bundles_override or paths.default_bundles_cfg()

    def bundles_write_path(self) -> Path:
        return self.bundles_override or paths.writable_bundles_cfg()

    def bundles_etag(self) -> str:
        p = self.bundles_read_path()
        data = p.read_bytes() if p.is_file() else b""
        return '"' + hashlib.sha256(data).hexdigest()[:20] + '"'

    def load_packs(self) -> dict[str, Any]:
        try:
            return load_yaml_config(self.packs_cfg)
        except (OSError, yaml.YAMLError):
            return {}

    def load_bundles(self) -> dict[str, Any]:
        try:
            return load_bundles_doc(self.bundles_read_path())
        except (OSError, yaml.YAMLError) as exc:
            raise ApiError(500, f"無法讀取 bundles.yaml：{exc}") from exc

    def _ro(self) -> sqlite3.Connection | None:
        if not self.db.is_file():
            return None
        con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        return con

    @staticmethod
    def _has_table(con: sqlite3.Connection, table: str) -> bool:
        return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None

    # ------------------------------------------------------------------ plans

    def new_plan(self, kind: str, data: dict[str, Any]) -> str:
        now = time.time()
        with self.plan_lock:
            for pid in [k for k, v in self.plans.items() if now - v["created"] > PLAN_TTL_SECONDS]:
                del self.plans[pid]
            pid = uuid.uuid4().hex
            self.plans[pid] = {"kind": kind, "created": now, "data": data}
        return pid

    def take_plan(self, plan_id: Any, kind: str) -> dict[str, Any]:
        with self.plan_lock:
            pid = str(plan_id or "")
            plan = self.plans.get(pid)
            if plan is not None and time.time() - plan["created"] > PLAN_TTL_SECONDS:
                del self.plans[pid]  # expired: purge on access
                plan = None
            if plan is None or plan["kind"] != kind:
                raise ApiError(404, "plan 不存在或已過期，請重新預覽")
            del self.plans[pid]
        return plan["data"]

    # ------------------------------------------------------------------ catalog

    @staticmethod
    def _catalog_item(row: sqlite3.Row) -> dict[str, Any]:
        keys = row.keys()
        return {
            "skill_id": row["skill_id"],
            "name": row["name"],
            "description": row["description"],
            "domain": row["domain"],
            "repo": row["repo"],
            "url": row["url"],
            "score_total": row["score_total"],
            "scores": {
                "popularity": row["score_pop"],
                "freshness": row["score_fresh"],
                "structure": row["score_struct"],
                "domain": row["score_domain"],
                "trust": row["score_trust"],
            },
            "security_passed": bool(row["security_passed"]),
            "tree_hash": (row["tree_hash"] or None) if "tree_hash" in keys else None,
            "estimated_tokens": row["estimated_tokens"] or 0,
        }

    def catalog(self, q: str, domain: str, min_score: float | None, security: str) -> list[dict[str, Any]]:
        con = self._ro()
        if con is None:
            return []
        try:
            if not self._has_table(con, "skills"):
                return []
            clauses, params = [], []
            if domain:
                clauses.append("domain = ?")
                params.append(domain)
            if min_score is not None:
                clauses.append("score_total >= ?")
                params.append(min_score)
            if security == "passed":
                clauses.append("security_passed = 1")
            elif security == "failed":
                clauses.append("security_passed = 0")
            if q:
                clauses.append("(name LIKE ? OR description LIKE ? OR repo LIKE ?)")
                params += [f"%{q}%"] * 3
            where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = con.execute(f"SELECT * FROM skills{where} ORDER BY score_total DESC, name", params).fetchall()
            return [self._catalog_item(r) for r in rows]
        finally:
            con.close()

    def skill_detail(self, skill_id: str) -> dict[str, Any]:
        from .security import scan_skill_security

        con = self._ro()
        if con is None:
            raise ApiError(404, f"找不到 skill：{skill_id}")
        try:
            row = con.execute("SELECT * FROM skills WHERE skill_id = ?", (skill_id,)).fetchone() \
                if self._has_table(con, "skills") else None
        finally:
            con.close()
        if row is None:
            raise ApiError(404, f"找不到 skill：{skill_id}")
        item = self._catalog_item(row)
        files_dir = bundle_cache_dir(self.db, skill_id)
        files: list[str] = []
        scripts: dict[str, str] = {}
        if files_dir.is_dir():
            for f in sorted(files_dir.rglob("*")):
                if not f.is_file():
                    continue
                rel = f.relative_to(files_dir).as_posix()
                files.append(rel)
                if f.stat().st_size <= 65_536 and (rel.startswith("scripts/") or f.suffix in {".sh", ".py", ".js", ".ts", ".ps1"}):
                    try:
                        scripts[rel] = f.read_text(encoding="utf-8")
                    except (UnicodeDecodeError, OSError):
                        pass
        report = scan_skill_security(row["raw_content"] or "", extra_scripts=scripts or None)
        item.update(
            raw_content=row["raw_content"] or "",
            files=files,
            security_findings=[dataclasses.asdict(f) for f in report.findings],
        )
        return item

    # ------------------------------------------------------------------ jobs

    def start_job(self, kind: str, target: Callable[[Job], None]) -> Job:
        job = Job(kind)
        self.jobs[job.id] = job

        def run() -> None:
            job.status = "running"
            try:
                target(job)
                if job.status == "running":
                    job.status = "done"
            except Exception as exc:  # noqa: BLE001 - surfaced in the job log
                job.log(f"錯誤：{type(exc).__name__}: {exc}")
                job.status = "failed"

        threading.Thread(target=run, name=f"skillpack-job-{kind}", daemon=True).start()
        return job

    def cli_job(self, command: list[str]) -> Callable[[Job], None]:
        def target(job: Job) -> None:
            argv = [sys.executable, "-m", "auto_skills_fetcher.cli", "--db", str(self.db),
                    "--packs-config", str(self.packs_cfg)]
            if self.sources_cfg:
                argv += ["--sources-config", str(self.sources_cfg)]
            argv += command
            env = dict(os.environ)
            env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(SRC_DIR), env.get("PYTHONPATH", "")]))
            env["PYTHONUNBUFFERED"] = "1"
            job.log("$ skillpack " + " ".join(command))
            proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
            assert proc.stdout is not None
            for line in proc.stdout:
                job.log(line)
            rc = proc.wait()
            job.log(f"（結束代碼 {rc}）")
            job.status = "done" if rc == 0 else "failed"

        return target

    # ------------------------------------------------------------------ bundles

    def _pending_by_name(self) -> dict[str, list[dict[str, Any]]]:
        con = self._ro()
        if con is None:
            return {}
        try:
            if not self._has_table(con, "pending_updates"):
                return {}
            out: dict[str, list[dict[str, Any]]] = {}
            for r in con.execute("SELECT * FROM pending_updates ORDER BY fetched_at").fetchall():
                out.setdefault(r["skill_name"], []).append(dict(r))
            return out
        finally:
            con.close()

    def _tokens_by_id(self, ids: list[str]) -> dict[str, int]:
        con = self._ro()
        if con is None or not ids:
            if con is not None:
                con.close()
            return {}
        try:
            marks = ",".join("?" * len(ids))
            return {r["skill_id"]: int(r["estimated_tokens"] or 0) for r in con.execute(
                f"SELECT skill_id, estimated_tokens FROM skills WHERE skill_id IN ({marks})", ids)}
        finally:
            con.close()

    def _resolve(self, bundle: dict[str, Any], packs: dict[str, Any]) -> list[Any]:
        if not self.db.is_file():
            return []
        try:
            return resolve_bundle_skills(bundle, packs, self.db)
        except (sqlite3.Error, KeyError, ValueError, OSError):
            return []

    @staticmethod
    def _names(bundle: dict[str, Any], packs: dict[str, Any]) -> list[str]:
        try:
            return bundle_skill_names(bundle, packs)
        except (KeyError, ValueError):
            return [str(s) for s in bundle.get("skills") or [] if s]

    def bundles(self) -> tuple[list[dict[str, Any]], str]:
        with self.write_lock:
            etag = self.bundles_etag()
            doc = self.load_bundles()
        packs = self.load_packs()
        pending = self._pending_by_name()
        out = []
        for name, bundle in doc["bundles"].items():
            if not isinstance(bundle, dict):
                continue
            pins = {str(k): str(v) for k, v in (bundle.get("pins") or {}).items() if v}
            served = {s.name: s for s in self._resolve(bundle, packs)}
            tokens = self._tokens_by_id([s.skill_id for s in served.values()])
            skills = []
            for sname in self._names(bundle, packs):
                s = served.get(sname)
                pend: Any = None
                if sname in pins and pending.get(sname):
                    pend = pending[sname][-1]["tree_hash"]
                elif s is not None and s.pending_update:
                    pend = s.tree_hash if s.tree_hash and s.tree_hash != pins.get(sname) else True
                skills.append({
                    "name": sname,
                    "pinned": sname in pins,
                    "tree_hash": pins.get(sname) or (s.tree_hash if s is not None else None) or None,
                    "pending_update": pend,
                })
            collisions = detect_trigger_collisions([(s.name, s.description) for s in served.values()])
            out.append({
                "name": name,
                "description": str(bundle.get("description") or ""),
                "from_pack": bundle.get("from_pack") or None,
                # Builtin bundles are served by a module (tools only, no skills) and are not editable.
                "builtin": str(bundle.get("builtin")) if bundle.get("builtin") else None,
                "skills": skills,
                "token_estimate": sum(tokens.values()),
                "collisions": [dataclasses.asdict(c) for c in collisions],
            })
        return out, etag

    def _edit_bundle(self, doc: dict[str, Any], name: str, skills: list[str], description: str) -> None:
        packs = self.load_packs()
        bundles = doc["bundles"]
        existing = bundles.get(name)
        if existing is None:
            new: dict[str, Any] = {"skills": skills}
            if description:
                new["description"] = description
            bundles[name] = new
            return
        b = dict(existing)
        pack = b.get("from_pack")
        pack_names: list[str] = []
        if pack:
            try:
                pack_names = [i["name"] for i in resolve_pack_skills(packs, pack)]
            except (KeyError, ValueError):
                pack_names = []
        if pack and pack_names and set(pack_names) <= set(skills):
            extras = [s for s in skills if s not in pack_names]
            if extras:
                b["skills"] = extras
            else:
                b.pop("skills", None)
        else:
            b.pop("from_pack", None)
            b["skills"] = skills
        if description:
            b["description"] = description
        else:
            b.pop("description", None)
        if b.get("pins"):
            pins = {k: v for k, v in b["pins"].items() if k in skills}
            if pins:
                b["pins"] = pins
            else:
                b.pop("pins")
        bundles[name] = b

    def _suspicious(self, bundle: dict[str, Any], names: list[str]) -> list[dict[str, str]]:
        """Skills (by name) whose served registry row comes from a repo the trend radar labeled
        ``suspicious``. The served row is decided by resolving the edited ``bundle`` exactly as
        the MCP server does (pins first, otherwise the highest-scoring row that passed the scan)."""
        con = self._ro()
        if con is None:
            return []
        try:
            # The radar can create the database before any sync, so `skills` may be missing.
            if not names or not self._has_table(con, "trend_scores") or not self._has_table(con, "skills"):
                return []
            wanted = set(names)
            out = []
            for served in resolve_bundle_skills(bundle, self.load_packs(), self.db):
                if served.name not in wanted:
                    continue
                row = con.execute("SELECT repo FROM skills WHERE skill_id = ?", (served.skill_id,)).fetchone()
                trend = con.execute("SELECT labels_json, reason FROM trend_scores WHERE repo = ?",
                                    (row["repo"],)).fetchone()
                try:
                    labels = json.loads(trend["labels_json"]) if trend is not None else []
                except ValueError:
                    labels = []
                if "suspicious" in labels:
                    out.append({"skill": served.name, "repo": row["repo"], "reason": trend["reason"]})
            return out
        finally:
            con.close()

    def bundle_plan(self, body: dict[str, Any]) -> dict[str, Any]:
        name = str(body.get("name") or "").strip()
        if not BUNDLE_NAME_RE.match(name):
            raise ApiError(400, f"bundle 名稱不合法：「{name}」（只能用英數字、-、_、.）")
        raw_skills = body.get("skills")
        if not isinstance(raw_skills, list) or not all(isinstance(s, str) and s.strip() for s in raw_skills):
            raise ApiError(400, "skills 必須是 skill 名稱的陣列")
        skills = list(dict.fromkeys(s.strip() for s in raw_skills))
        if not skills:
            raise ApiError(400, "bundle 至少需要一個 skill")
        description = str(body.get("description") or "")
        etag = str(body.get("etag") or "")
        with self.write_lock:
            if etag != self.bundles_etag():
                raise ApiError(409, "bundles.yaml 已被其他分頁或程序修改，請重新載入")
            path = self.bundles_read_path()
            before = path.read_text(encoding="utf-8") if path.is_file() else ""
            doc = self.load_bundles()
            existing = doc["bundles"].get(name)
            if isinstance(existing, dict) and existing.get("builtin"):
                raise ApiError(400, f"「{name}」是內建 bundle（由模組提供工具，不含 skill），無法編輯")
            current = set(self._names(existing, self.load_packs())) if isinstance(existing, dict) else set()
            self._edit_bundle(doc, name, skills, description)
            after = _dump_yaml(doc)
        # Skills newly added from a repo the trend radar flagged need an explicit acknowledgement.
        suspicious = self._suspicious(doc["bundles"][name], [s for s in skills if s not in current])
        if suspicious and body.get("acknowledge_suspicious") is not True:
            lines = [f"⚠️ 此 repo 被標為可疑：{s['reason']}（{s['repo']} 的 {s['skill']}）" for s in suspicious]
            raise ApiError(400, "\n".join(lines) + "\n請明確勾選確認後再預覽。")
        pid = self.new_plan("bundle", {"name": name, "skills": skills, "description": description, "etag": etag})
        return {"plan_id": pid, "diff": _unified(before, after, "bundles.yaml"), "suspicious": suspicious}

    def bundle_apply(self, body: dict[str, Any]) -> dict[str, Any]:
        plan = self.take_plan(body.get("plan_id"), "bundle")
        with self.write_lock:
            if plan["etag"] != self.bundles_etag():
                raise ApiError(409, "bundles.yaml 已被其他分頁或程序修改，請重新載入後再試")
            doc = self.load_bundles()
            self._edit_bundle(doc, plan["name"], plan["skills"], plan["description"])
            save_bundles_doc(self.bundles_write_path(), doc)
            etag = self.bundles_etag()
        return {"ok": True, "name": plan["name"], "etag": etag}

    # ------------------------------------------------------------------ agents

    def _installed_from_cli(self, agent: str, cli: str) -> tuple[list[str], str | None]:
        try:
            proc = self.runner([cli, "mcp", "list"], capture_output=True, text=True, check=False,
                               timeout=AGENT_LIST_TIMEOUT)
            text = f"{proc.stdout or ''}\n{proc.stderr or ''}"
            names = [m.rstrip(":.,") for m in SERVER_RE.findall(text)]
            return list(dict.fromkeys(n for n in names if n)), None
        except (OSError, subprocess.SubprocessError) as exc:
            # Fall back to reading the config file directly.
            try:
                cfg = agent_mcp.config_file(agent)
                if cfg.kind == "toml":
                    _, ours = agent_mcp._toml_split(cfg.path.read_text(encoding="utf-8"), agent_mcp._is_ours)
                    names = SERVER_RE.findall(ours)
                else:
                    names = [k[len(agent_mcp.SERVER_PREFIX):] for k in
                             (agent_mcp._read_json(cfg.path).get("mcpServers") or {}) if agent_mcp._is_ours(k)]
                return list(dict.fromkeys(names)), f"`{agent} mcp list` 失敗（{exc}），改讀設定檔"
            except (OSError, ValueError):
                return [], f"`{agent} mcp list` 失敗：{exc}"

    def agents(self) -> list[dict[str, Any]]:
        def one(agent: str) -> dict[str, Any]:
            cli = self.which(agent)
            info: dict[str, Any] = {"agent": agent, "detected": cli is not None, "cli_path": cli, "installed_bundles": []}
            if cli:
                names, err = self._installed_from_cli(agent, cli)
                info["installed_bundles"] = names
                if err:
                    info["error"] = err
            return info

        with ThreadPoolExecutor(max_workers=len(agent_mcp.SUPPORTED_MCP_AGENTS)) as pool:
            return list(pool.map(one, agent_mcp.SUPPORTED_MCP_AGENTS))

    @staticmethod
    def _uninstall_diff(agent: str, name: str, scope: str) -> str:
        cfg = agent_mcp.config_file(agent, scope)
        try:
            if cfg.kind == "toml":
                before = cfg.path.read_text(encoding="utf-8")
                after, _ = agent_mcp._toml_split(before, lambda n: n == name)
            else:
                servers = dict(agent_mcp._read_json(cfg.path).get("mcpServers") or {})
                before = agent_mcp._json_fragment(servers)
                servers.pop(name, None)
                after = agent_mcp._json_fragment(servers)
        except (OSError, ValueError):
            return f"設定檔：{cfg.path}\n{agent_mcp.MANAGED_BY_CLI}"
        return f"設定檔：{cfg.path}\n{_unified(before, after, str(cfg.path))}"

    @staticmethod
    def _rollback_target(agents: list[str]) -> dict[str, Any] | None:
        root = paths.backups_dir()
        if not root.is_dir():
            return None
        for d in sorted(root.iterdir(), reverse=True):
            mf = d / "manifest.json"
            if not (d.is_dir() and mf.is_file()):
                continue
            try:
                manifest = json.loads(mf.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            covered = set(manifest.get("files", {})) | set(manifest.get("absent", {}))
            if covered & set(agents):
                return {"ts": d.name, "dir": d, "manifest": manifest}
        return None

    @staticmethod
    def _rollback_diff(backup_dir: Path, agent: str, info: dict[str, Any], absent: bool) -> str:
        current = Path(info["source"])
        try:
            if info.get("kind") == "toml":
                cur = current.read_text(encoding="utf-8") if current.is_file() else ""
                _, before = agent_mcp._toml_split(cur, agent_mcp._is_ours)
                after = ""
                if not absent:
                    _, after = agent_mcp._toml_split((backup_dir / info["backup"]).read_text(encoding="utf-8"),
                                                     agent_mcp._is_ours)
            else:
                cur_servers = agent_mcp._read_json(current).get("mcpServers") if current.is_file() else {}
                before = agent_mcp._json_fragment({k: v for k, v in (cur_servers or {}).items() if agent_mcp._is_ours(k)})
                bk: dict[str, Any] = {}
                if not absent:
                    bk = dict(agent_mcp._read_json(backup_dir / info["backup"]).get("mcpServers") or {})
                after = agent_mcp._json_fragment({k: v for k, v in bk.items() if agent_mcp._is_ours(k)})
        except (OSError, ValueError) as exc:
            return f"設定檔：{current}\n無法預覽：{exc}"
        return f"設定檔：{current}（只還原 skillpack-* 項目）\n{_unified(before, after, str(current))}"

    def agent_plan(self, body: dict[str, Any]) -> dict[str, Any]:
        action = str(body.get("action") or "")
        if action not in {"install", "uninstall", "rollback"}:
            raise ApiError(400, "action 必須是 install、uninstall 或 rollback")
        agents = body.get("agents") or []
        if not isinstance(agents, list) or not agents:
            raise ApiError(400, "請至少選擇一個 agent")
        bad = [a for a in agents if a not in agent_mcp.SUPPORTED_MCP_AGENTS]
        if bad:
            raise ApiError(400, f"不支援的 agent：{', '.join(map(str, bad))}")
        agents = list(dict.fromkeys(agents))
        scope = str(body.get("scope") or "user")
        if scope not in {"user", "project"}:
            raise ApiError(400, "scope 必須是 user 或 project")
        bundle = str(body.get("bundle") or "")
        native = bool(body.get("native"))
        if action != "rollback" and not BUNDLE_NAME_RE.match(bundle):
            raise ApiError(400, "請選擇 bundle")
        diffs: dict[str, str] = {}
        data: dict[str, Any] = {"action": action, "agents": agents, "scope": scope, "bundle": bundle, "native": native}
        missing = {a for a in agents if self.which(a) is None}

        if action == "install":
            doc = self.load_bundles()
            if bundle not in doc["bundles"]:
                raise ApiError(404, f"找不到 bundle：{bundle}")
            bundles_cfg = self.bundles_read_path()
            data["bundles_cfg"] = str(bundles_cfg)
            plan = agent_mcp.plan_install(bundle, agents, scope, db=self.db, packs_cfg=self.packs_cfg,
                                          bundles_cfg=bundles_cfg)
            for agent in agents:
                entry = plan[agent]
                head = f"未偵測到 {agent} CLI，套用時會略過。\n" if agent in missing else ""
                diffs[agent] = f"{head}設定檔：{entry['path']}\n{entry['diff']}"
            if native and "claude" in agents:
                skills = self._resolve(doc["bundles"][bundle], self.load_packs())
                target = agent_mcp.native_skills_dir(scope)
                lines = [f"複製到 {target}："] + [f"+ {s.name}/SKILL.md" for s in skills]
                diffs["claude (native)"] = "\n".join(lines) if skills else "（bundle 目前沒有可提供的 skill）"
        elif action == "uninstall":
            name = agent_mcp.server_name(bundle)
            for agent in agents:
                head = f"未偵測到 {agent} CLI，套用時會略過。\n" if agent in missing else ""
                diffs[agent] = head + self._uninstall_diff(agent, name, scope)
        else:
            target = self._rollback_target(agents)
            if target is None:
                raise ApiError(404, "找不到可還原的備份")
            data["ts"] = target["ts"]
            manifest = target["manifest"]
            others = sorted((set(manifest.get("files", {})) | set(manifest.get("absent", {}))) - set(agents))
            for agent, info in manifest.get("files", {}).items():
                diffs[agent] = self._rollback_diff(target["dir"], agent, info, absent=False)
            for agent, info in manifest.get("absent", {}).items():
                diffs[agent] = self._rollback_diff(target["dir"], agent, info, absent=True)
            note = f"還原備份 {target['ts']}（{manifest.get('created_at', '')}）的所有 skillpack-* 項目"
            if others:
                note += f"；同一份備份中的 {', '.join(others)} 也會一併還原"
            diffs["說明"] = note + "。"
        if action != "rollback":
            diffs["備份"] = "套用前會先把各 agent 設定檔備份到 " + str(paths.backups_dir())
        return {"plan_id": self.new_plan("agents", data), "diffs": diffs}

    def agent_apply(self, body: dict[str, Any]) -> dict[str, Any]:
        plan = self.take_plan(body.get("plan_id"), "agents")
        action, agents, scope, bundle = plan["action"], plan["agents"], plan["scope"], plan["bundle"]
        info: dict[str, str] = {}
        if action == "install":
            status = agent_mcp.install(bundle, agents, scope, self.runner, db=self.db, packs_cfg=self.packs_cfg,
                                       bundles_cfg=Path(plan["bundles_cfg"]), backup_info=info)
            result: dict[str, Any] = {"status": status, "backup": info.get("ts")}
            if plan["native"] and "claude" in agents and info.get("dir"):
                doc = self.load_bundles()
                skills = self._resolve(doc["bundles"].get(bundle) or {}, self.load_packs())
                result["native"] = agent_mcp.install_native_claude(bundle, skills, Path(info["dir"]), scope)
            return result
        if action == "uninstall":
            status = agent_mcp.uninstall(bundle, agents, scope, self.runner, backup_info=info)
            return {"status": status, "backup": info.get("ts")}
        try:
            return {"status": agent_mcp.rollback(plan["ts"]), "backup": plan["ts"]}
        except (ValueError, FileNotFoundError) as exc:
            raise ApiError(404, str(exc)) from exc

    # ------------------------------------------------------------------ inspector

    def _server_params(self, bundle: str):
        from mcp.client.stdio import StdioServerParameters

        doc = self.load_bundles()
        if bundle not in doc["bundles"]:
            raise ApiError(404, f"找不到 bundle：{bundle}")
        if not self.db.is_file():
            raise ApiError(400, "registry 不存在，請先執行同步")
        cmd = agent_mcp.server_command(bundle, self.db, self.packs_cfg, self.bundles_read_path())
        return StdioServerParameters(command=cmd[0], args=cmd[1:], env=agent_mcp.server_env())

    async def _with_session(self, bundle: str, fn: Callable[[Any], Any]) -> Any:
        import anyio
        from mcp.client import ClientSession
        from mcp.client.stdio import stdio_client

        params = await run_in_threadpool(self._server_params, bundle)
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as errlog:
            try:
                with anyio.fail_after(INSPECTOR_TIMEOUT):
                    async with stdio_client(params, errlog=errlog) as (read, write):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            return await fn(session)
            except TimeoutError as exc:
                raise ApiError(504, f"MCP server 在 {INSPECTOR_TIMEOUT:.0f} 秒內沒有回應") from exc
            except ApiError:
                raise
            except Exception as exc:  # noqa: BLE001 - report server stderr to the UI
                errlog.seek(0)
                tail = errlog.read()[-2000:].strip()
                msg = f"無法啟動或連線 MCP server：{type(exc).__name__}: {exc}"
                raise ApiError(502, msg + (f"\n{tail}" if tail else "")) from exc

    async def inspect(self, bundle: str) -> dict[str, Any]:
        async def fn(session: Any) -> dict[str, Any]:
            tools = await session.list_tools()
            resources = await session.list_resources()
            templates = await session.list_resource_templates()
            dump = lambda m: m.model_dump(mode="json", by_alias=True, exclude_none=True)  # noqa: E731
            res = [dump(r) for r in resources.resources]
            for t in templates.resource_templates:
                d = dump(t)
                d["uri"] = d.pop("uriTemplate", d.get("uri", ""))
                res.append(d)
            return {"tools": [dump(t) for t in tools.tools], "resources": res}

        return await self._with_session(bundle, fn)

    async def inspect_call(self, bundle: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        # Builtin bundles (e.g. verify) expose tools that write into the server's working directory
        # (specs, claims, test runs); the Inspector only offers read-only calls, so refuse them.
        if agent_mcp.builtin_module(bundle, self.bundles_read_path()):
            raise ApiError(400, f"「{bundle}」是內建 bundle，它的工具會寫入專案；Inspector 只能列出，不能試呼叫")

        async def fn(session: Any) -> dict[str, Any]:
            result = await session.call_tool(tool, args)
            return {"result": result.model_dump(mode="json", by_alias=True, exclude_none=True)}

        return await self._with_session(bundle, fn)

    # ------------------------------------------------------------------ receipts

    @staticmethod
    def projects() -> list[tuple[str, Path]]:
        pf = paths.skillpack_home() / "projects.json"
        if not pf.is_file():
            return []
        try:
            data = json.loads(pf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if isinstance(data, dict) and isinstance(data.get("projects"), (list, dict)):
            data = data["projects"]
        raw: list[tuple[str | None, str]] = []
        if isinstance(data, dict):
            for k, v in data.items():
                p = v.get("path") if isinstance(v, dict) else v
                if isinstance(p, str):
                    raw.append((str(k), p))
        elif isinstance(data, list):
            for v in data:
                if isinstance(v, str):
                    raw.append((None, v))
                elif isinstance(v, dict) and isinstance(v.get("path") or v.get("root"), str):
                    raw.append((v.get("name") or v.get("project"), v.get("path") or v.get("root")))
        out: list[tuple[str, Path]] = []
        seen: set[str] = set()
        for name, p in raw:
            path = Path(p).expanduser()
            base = name or path.name or str(path)
            unique, n = base, 2
            while unique in seen:
                unique, n = f"{base}-{n}", n + 1
            seen.add(unique)
            out.append((unique, path))
        return out

    def _project(self, name: str) -> Path:
        for pname, path in self.projects():
            if pname == name:
                return path
        raise ApiError(404, f"找不到專案：{name}")

    @staticmethod
    def _engine():
        try:
            return importlib.import_module(f"{__package__}.verify.engine")
        except ImportError:
            return None

    def _statuses(self, root: Path) -> list[dict[str, Any]]:
        engine = self._engine()
        if engine is not None and hasattr(engine, "status"):
            return [_jsonable(s) for s in engine.status(root)]
        from .verify import config, hashing, receipts, spec

        cfg = config.load_config(root)
        current = hashing.tree_hash(root, cfg)
        threshold = float(getattr(cfg, "mutation_threshold", 0.8) or 0.8)
        return [_jsonable(receipts.compute_status(root, s, current, threshold)) for s in spec.load_specs(root)]

    def receipts(self) -> list[dict[str, Any]]:
        out = []
        for name, path in self.projects():
            item: dict[str, Any] = {"project": name, "path": str(path), "exists": path.is_dir(), "features": []}
            if item["exists"]:
                try:
                    item["features"] = self._statuses(path)
                except Exception as exc:  # noqa: BLE001 - one broken project must not hide the rest
                    item["error"] = f"{type(exc).__name__}: {exc}"
            out.append(item)
        return out

    def receipt(self, project: str, feature: str) -> dict[str, Any]:
        from .verify import receipts

        root = self._project(project)
        if not root.is_dir():
            raise ApiError(404, f"找不到專案資料夾：{root}")
        if not FEATURE_RE.match(feature):
            raise ApiError(400, f"feature 名稱不合法：{feature}")
        status = next((s for s in self._statuses(root) if s.get("feature") == feature), None)
        try:
            entries = receipts.read_entries(root, feature)
        except ValueError as exc:
            entries = []
            if status is not None:
                status.setdefault("gaps", []).append(f"收據無法解析：{exc}")
        if status is None and not entries:
            raise ApiError(404, f"找不到 feature：{project}/{feature}")
        if status is None:
            status = {"feature": feature, "acs": {}, "green": False, "gaps": ["specs/ 中沒有這個 feature"],
                      "tree_hash": None, "mutation_score": None, "review": "missing"}
        return {"entries": entries, "status": status}

    def log(self, project: str, rel: str) -> str:
        root = self._project(project)
        if not root.is_dir():
            raise ApiError(404, f"找不到專案資料夾：{root}")
        if not rel or "\0" in rel:
            raise ApiError(400, "缺少 path")
        p = Path(rel)
        if p.is_absolute() or ".." in p.parts:
            raise ApiError(400, "路徑不在 .verify/logs/ 之下")
        logs = (root / ".verify" / "logs").resolve()
        if not logs.is_relative_to(root.resolve()):
            # .verify or .verify/logs is a symlink to somewhere outside the project.
            raise ApiError(400, "路徑不在 .verify/logs/ 之下")
        parts = p.parts
        if parts[:2] == (".verify", "logs"):
            p = Path(*parts[2:]) if len(parts) > 2 else Path()
        target = (logs / p).resolve()
        if not target.is_relative_to(logs) or target == logs:
            raise ApiError(400, "路徑不在 .verify/logs/ 之下")
        if not target.is_file():
            raise ApiError(404, f"找不到 log：{rel}")
        with target.open("rb") as fh:
            size = target.stat().st_size
            if size > MAX_LOG_BYTES:
                fh.seek(size - MAX_LOG_BYTES)
            data = fh.read()
        text = data.decode("utf-8", errors="replace")
        return ("…（只顯示最後 1 MB）\n" + text) if size > MAX_LOG_BYTES else text

    def recheck(self, project: str, feature: str, sample: Any) -> Any:
        root = self._project(project)
        if not root.is_dir():
            raise ApiError(404, f"找不到專案資料夾：{root}")
        if not FEATURE_RE.match(feature):
            raise ApiError(400, f"feature 名稱不合法：{feature}")
        engine = self._engine()
        if engine is None or not hasattr(engine, "check"):
            raise ApiError(503, "驗證引擎（verify.engine）尚未提供，無法重新驗證")
        n = 3 if sample is True else (int(sample) if isinstance(sample, int) and not isinstance(sample, bool) and sample > 0 else None)
        return _jsonable(engine.check(root, feature, n))

    # ------------------------------------------------------------------ updates

    def _skill_rows(self, ids: list[str]) -> dict[str, sqlite3.Row]:
        con = self._ro()
        if con is None or not ids:
            if con is not None:
                con.close()
            return {}
        try:
            marks = ",".join("?" * len(ids))
            return {r["skill_id"]: r for r in con.execute(f"SELECT * FROM skills WHERE skill_id IN ({marks})", ids)}
        finally:
            con.close()

    def updates(self) -> list[dict[str, Any]]:
        if not self.db.is_file():
            return []
        doc = self.load_bundles()
        packs = self.load_packs()
        pending = self._pending_by_name()
        items: list[dict[str, Any]] = []
        all_pending = [p for rows in pending.values() for p in rows]
        rows = self._skill_rows([p["skill_id"] for p in all_pending])
        for bname, bundle in doc["bundles"].items():
            if not isinstance(bundle, dict):
                continue
            pins = {str(k): str(v) for k, v in (bundle.get("pins") or {}).items() if v}
            for sname, pin in pins.items():
                for p in pending.get(sname, []):
                    cur = rows.get(p["skill_id"])
                    old = cur["raw_content"] if cur is not None else ""
                    d = build_semantic_diff(sname, old or "", p["raw_content"] or "")
                    items.append({
                        "skill": sname, "bundle": bname, "kind": "upstream",
                        "summary": f"上游有新版本（{d.summary}）", "current_hash": pin,
                        "new_hash": p["tree_hash"], "source": p["skill_id"], "diff": d.unified_diff or agent_mcp.NO_CHANGE,
                    })
            if pins:
                for s in self._resolve(bundle, packs):
                    pin = pins.get(s.name)
                    if pin and s.tree_hash and s.tree_hash != pin and not pending.get(s.name):
                        items.append({
                            "skill": s.name, "bundle": bname, "kind": "upstream",
                            "summary": "固定的版本已不在 registry；MCP 目前提供較新的版本",
                            "current_hash": pin, "new_hash": s.tree_hash, "source": s.skill_id,
                            "diff": "（找不到固定版本的內容，無法產生 diff）",
                        })
        items += self._candidate_updates(doc, packs)
        return items

    def _candidate_updates(self, doc: dict[str, Any], packs: dict[str, Any]) -> list[dict[str, Any]]:
        """Champion-challenger results of `check-updates` (offline, from the local registry)."""
        from .matcher import recommend_replacements
        from .registry import SkillRegistry

        sources: dict[str, Any] = {}
        if self.sources_cfg and self.sources_cfg.is_file():
            try:
                sources = load_yaml_config(self.sources_cfg)
            except (OSError, yaml.YAMLError):
                sources = {}
        try:
            reg = SkillRegistry(self.db)
        except sqlite3.Error:
            return []
        try:
            recs = recommend_replacements(reg.list_skills(champions_only=True), reg.list_skills(candidates_only=True),
                                          config=sources)
        except Exception:  # noqa: BLE001 - recommendations are best-effort
            recs = []
        finally:
            reg.close()
        recs = [r for r in recs if r.kind == "replace" and r.champion_name]
        if not recs:
            return []
        rows = self._skill_rows([r.challenger_id for r in recs] + [r.champion_id for r in recs if r.champion_id])
        out = []
        for bname, bundle in doc["bundles"].items():
            if not isinstance(bundle, dict):
                continue
            names = self._names(bundle, packs)
            for r in recs:
                if r.champion_name not in names or r.challenger_name in names:
                    continue
                champ = rows.get(r.champion_id or "")
                chal = rows.get(r.challenger_id)
                d = build_semantic_diff(r.champion_name, champ["raw_content"] if champ else "",
                                        chal["raw_content"] if chal else "")
                out.append({
                    "skill": r.champion_name, "bundle": bname, "kind": "candidate",
                    "challenger": r.challenger_name,
                    "summary": (f"找到分數更高的候選 skill：{r.challenger_name}"
                                f"（{r.challenger_score:.1f} > {(r.champion_score or 0):.1f}）"),
                    "current_hash": (champ["tree_hash"] if champ is not None and "tree_hash" in champ.keys() else None) or None,
                    "new_hash": (chal["tree_hash"] if chal is not None and "tree_hash" in chal.keys() else None) or r.challenger_id,
                    "source": r.challenger_repo, "diff": d.unified_diff or agent_mcp.NO_CHANGE,
                })
        return out

    def update_plan(self, body: dict[str, Any]) -> dict[str, Any]:
        skill, bundle, new_hash = body.get("skill"), body.get("bundle"), body.get("new_hash")
        if not skill:
            raise ApiError(400, "缺少 skill")
        with self.write_lock:
            etag = self.bundles_etag()
        match = [u for u in self.updates() if u["skill"] == skill and (bundle is None or u["bundle"] == bundle)
                 and (not new_hash or u["new_hash"] == new_hash)]
        if not match:
            raise ApiError(404, f"找不到「{skill}」的待採用更新（可能已被處理），請重新整理")
        item = match[0]
        if item["bundle"] is None:
            raise ApiError(400, "這個更新不屬於任何 bundle，無法採用")
        diff: Any = item["diff"]
        if item["kind"] == "candidate":
            diff = {f"bundles.yaml（{item['bundle']}）": f"- {item['skill']}\n+ {item['challenger']}",
                    "SKILL.md": item["diff"]}
        pid = self.new_plan("update", {"item": item, "etag": etag})
        return {"plan_id": pid, "diff": diff}

    def update_apply(self, body: dict[str, Any]) -> dict[str, Any]:
        from .pinning import approve_skill

        plan = self.take_plan(body.get("plan_id"), "update")
        item = plan["item"]
        with self.write_lock:
            if plan["etag"] != self.bundles_etag():
                raise ApiError(409, "bundles.yaml 已被其他分頁或程序修改，請重新載入後再試")
            if item["kind"] == "candidate":
                doc = self.load_bundles()
                bundle = doc["bundles"].get(item["bundle"])
                if not isinstance(bundle, dict):
                    raise ApiError(404, f"找不到 bundle：{item['bundle']}")
                names = [item["challenger"] if n == item["skill"] else n for n in self._names(bundle, self.load_packs())]
                self._edit_bundle(doc, item["bundle"], list(dict.fromkeys(names)), str(bundle.get("description") or ""))
                save_bundles_doc(self.bundles_write_path(), doc)
                return {"ok": True, "replaced": item["skill"], "with": item["challenger"]}
            try:
                new_pin = approve_skill(self.bundles_write_path(), item["bundle"], item["skill"],
                                        self.load_packs(), self.db)
            except KeyError as exc:
                raise ApiError(404, str(exc).strip("'\"")) from exc
            return {"ok": True, "skill": item["skill"], "tree_hash": new_pin}

    # ------------------------------------------------------------------ trends

    def trends(self, label: str | None, limit: int) -> list[dict[str, Any]]:
        if not self.db.is_file():
            return []
        from .trends.store import TrendStore

        store = TrendStore(self.db)
        try:
            return [_jsonable(s) for s in store.top(label, limit)]
        finally:
            store.close()

    def trends_scan_job(self, radar: Any, top_n: int) -> Callable[[Job], None]:
        def target(job: Job) -> None:
            job.log(f"趨勢雷達掃描開始（top_n={top_n}）")
            http_get, budget = _trend_scan_deps()
            sources: dict[str, Any] = {}
            if self.sources_cfg and self.sources_cfg.is_file():
                sources = load_yaml_config(self.sources_cfg)
            extra: dict[str, Any] = {}
            try:
                accepted = inspect.signature(radar.scan).parameters
            except (TypeError, ValueError):
                accepted = {}
            if "log" in accepted:
                extra["log"] = job.log
            if "pins" in accepted:
                from .pinning import load_pinned_hashes

                extra["pins"] = load_pinned_hashes(self.bundles_read_path())
            results = radar.scan(self.db, sources, http_get=http_get, budget=budget, top_n=top_n, **extra) or []
            job.log(f"完成：{len(results)} 個 repo 已評分")
            for s in list(results)[:20]:
                labels = ",".join(getattr(s, "labels", []) or [])
                job.log(f"- {getattr(s, 'repo', s)} [{labels}] {getattr(s, 'reason', '')}")

        return target


# --------------------------------------------------------------------------- HTTP layer


async def _body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ApiError(400, f"JSON 格式錯誤：{exc}") from exc
    if not isinstance(data, dict):
        raise ApiError(400, "請求內容必須是 JSON 物件")
    return data


def create_app(
    *,
    token: str,
    db: Path | str | None = None,
    packs_cfg: Path | str | None = None,
    sources_cfg: Path | str | None = None,
    bundles_cfg: Path | str | None = None,
    runner: Callable[..., Any] = subprocess.run,
    which: Callable[[str], str | None] = shutil.which,
    web_dist: Path = WEB_DIST,
) -> Starlette:
    if not token:
        raise ValueError("token is required")
    repo_root = PACKAGE_DIR.parents[1]
    console = Console(
        db=Path(db) if db else paths.default_db(),
        packs_cfg=Path(packs_cfg) if packs_cfg else repo_root / "config" / "packs.yaml",
        sources_cfg=Path(sources_cfg) if sources_cfg else repo_root / "config" / "sources.yaml",
        bundles_cfg=Path(bundles_cfg) if bundles_cfg else None,
        runner=runner,
        which=which,
    )
    T = run_in_threadpool

    async def catalog(request: Request) -> Response:
        qp = request.query_params
        try:
            min_score = float(qp["min_score"]) if qp.get("min_score") else None
        except ValueError as exc:
            raise ApiError(400, "min_score 必須是數字") from exc
        return JSONResponse(await T(console.catalog, qp.get("q", "").strip(), qp.get("domain", ""),
                                    min_score, qp.get("security", "")))

    async def skill(request: Request) -> Response:
        return JSONResponse(await T(console.skill_detail, request.path_params["skill_id"]))

    async def sync(request: Request) -> Response:
        body = await _body(request)
        cmd = ["sync"] + (["--pack", str(body["pack"])] if body.get("pack") else [])
        return JSONResponse({"job_id": console.start_job("sync", console.cli_job(cmd)).id})

    async def discover(request: Request) -> Response:
        body = await _body(request)
        cmd = ["discover"] + (["--domain", str(body["domain"])] if body.get("domain") else [])
        return JSONResponse({"job_id": console.start_job("discover", console.cli_job(cmd)).id})

    async def job(request: Request) -> Response:
        j = console.jobs.get(request.path_params["job_id"])
        if j is None:
            raise ApiError(404, "找不到這個工作")
        return JSONResponse(j.as_json())

    async def bundles(request: Request) -> Response:
        data, etag = await T(console.bundles)
        return JSONResponse(data, headers={"ETag": etag, "Cache-Control": "no-store"})

    async def bundle_plan(request: Request) -> Response:
        return JSONResponse(await T(console.bundle_plan, await _body(request)))

    async def bundle_apply(request: Request) -> Response:
        return JSONResponse(await T(console.bundle_apply, await _body(request)))

    async def agents(request: Request) -> Response:
        return JSONResponse(await T(console.agents))

    async def agent_plan(request: Request) -> Response:
        return JSONResponse(await T(console.agent_plan, await _body(request)))

    async def agent_apply(request: Request) -> Response:
        return JSONResponse(await T(console.agent_apply, await _body(request)))

    async def inspector(request: Request) -> Response:
        return JSONResponse(await console.inspect(request.path_params["bundle"]))

    async def inspector_call(request: Request) -> Response:
        body = await _body(request)
        tool = body.get("tool")
        args = body.get("args") or {}
        if not isinstance(tool, str) or not tool or not isinstance(args, dict):
            raise ApiError(400, "需要 {tool: string, args: object}")
        return JSONResponse(await console.inspect_call(request.path_params["bundle"], tool, args))

    async def receipts_list(request: Request) -> Response:
        return JSONResponse(await T(console.receipts))

    async def receipt(request: Request) -> Response:
        pp = request.path_params
        return JSONResponse(await T(console.receipt, pp["project"], pp["feature"]))

    async def recheck(request: Request) -> Response:
        body = await _body(request)
        pp = request.path_params
        return JSONResponse(await T(console.recheck, pp["project"], pp["feature"], body.get("sample")))

    async def logs(request: Request) -> Response:
        qp = request.query_params
        return JSONResponse(await T(console.log, qp.get("project", ""), qp.get("path", "")))

    async def updates(request: Request) -> Response:
        return JSONResponse(await T(console.updates))

    async def update_plan(request: Request) -> Response:
        return JSONResponse(await T(console.update_plan, await _body(request)))

    async def update_apply(request: Request) -> Response:
        return JSONResponse(await T(console.update_apply, await _body(request)))

    async def trends(request: Request) -> Response:
        qp = request.query_params
        label = qp.get("label") or None
        if label is not None and label not in TREND_LABELS:
            raise ApiError(400, f"label 必須是 {', '.join(sorted(TREND_LABELS))} 之一")
        try:
            limit = max(1, min(200, int(qp.get("limit") or 20)))
        except ValueError as exc:
            raise ApiError(400, "limit 必須是整數") from exc
        return JSONResponse(await T(console.trends, label, limit))

    async def trends_scan(request: Request) -> Response:
        body = await _body(request)
        try:
            top_n = max(1, min(200, int(body.get("top_n") or 40)))
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "top_n 必須是整數") from exc
        try:
            radar = importlib.import_module(f"{__package__}.trends.radar")
        except Exception as exc:  # noqa: BLE001 - module may still be under construction
            raise ApiError(503, f"趨勢雷達模組（trends.radar）尚未就緒：{exc}") from exc
        if not hasattr(radar, "scan"):
            raise ApiError(503, "趨勢雷達模組（trends.radar）尚未提供 scan()")
        return JSONResponse({"job_id": console.start_job("trends-scan", console.trends_scan_job(radar, top_n)).id})

    async def api_not_found(request: Request) -> Response:
        raise ApiError(404, f"沒有這個 API：{request.method} {request.url.path}")

    dist = Path(web_dist).resolve()

    async def static(request: Request) -> Response:
        rel = request.path_params.get("path", "")
        if rel == "api" or rel.startswith("api/"):
            raise ApiError(404, f"沒有這個 API：{request.url.path}")
        headers = {"Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"}
        if rel:
            candidate = (dist / rel).resolve()
            if candidate.is_relative_to(dist) and candidate.is_file():
                return FileResponse(candidate, headers=headers)
        index = dist / "index.html"
        if index.is_file():
            return FileResponse(index, headers={**headers, "Cache-Control": "no-store"})
        return HTMLResponse(
            "<!doctype html><meta charset=utf-8><title>skillpack</title>"
            "<p>前端尚未建置：請在 web/ 執行 <code>npm run build</code>。API 仍可使用。</p>",
            headers=headers,
        )

    routes = [
        Route("/api/catalog", catalog, methods=["GET"]),
        Route("/api/skills/{skill_id:path}", skill, methods=["GET"]),
        Route("/api/sync", sync, methods=["POST"]),
        Route("/api/discover", discover, methods=["POST"]),
        Route("/api/jobs/{job_id}", job, methods=["GET"]),
        Route("/api/bundles", bundles, methods=["GET"]),
        Route("/api/bundles/plan", bundle_plan, methods=["POST"]),
        Route("/api/bundles/apply", bundle_apply, methods=["POST"]),
        Route("/api/agents", agents, methods=["GET"]),
        Route("/api/agents/plan", agent_plan, methods=["POST"]),
        Route("/api/agents/apply", agent_apply, methods=["POST"]),
        Route("/api/inspector/{bundle}", inspector, methods=["GET"]),
        Route("/api/inspector/{bundle}/call", inspector_call, methods=["POST"]),
        Route("/api/receipts", receipts_list, methods=["GET"]),
        Route("/api/receipts/{project}/{feature}", receipt, methods=["GET"]),
        Route("/api/receipts/{project}/{feature}/recheck", recheck, methods=["POST"]),
        Route("/api/logs", logs, methods=["GET"]),
        Route("/api/updates", updates, methods=["GET"]),
        Route("/api/updates/plan", update_plan, methods=["POST"]),
        Route("/api/updates/apply", update_apply, methods=["POST"]),
        Route("/api/trends", trends, methods=["GET"]),
        Route("/api/trends/scan", trends_scan, methods=["POST"]),
        Route("/api/{rest:path}", api_not_found),
        Route("/{path:path}", static, methods=["GET", "HEAD"]),
    ]

    async def require_token(request: Request, call_next):
        if request.url.path == "/api" or request.url.path.startswith("/api/"):
            sent = request.headers.get(TOKEN_HEADER, "")
            if not hmac.compare_digest(sent.encode(), token.encode()):
                return JSONResponse({"detail": "缺少或無效的 X-Skillpack-Token"}, status_code=401)
        return await call_next(request)

    async def on_api_error(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, ApiError)
        return JSONResponse({"detail": exc.detail}, status_code=exc.status)

    async def on_error(request: Request, exc: Exception) -> Response:
        return JSONResponse({"detail": f"{type(exc).__name__}: {exc}"}, status_code=500)

    app = Starlette(
        routes=routes,
        middleware=[Middleware(BaseHTTPMiddleware, dispatch=require_token)],
        exception_handlers={ApiError: on_api_error, Exception: on_error},
    )
    app.state.console = console
    return app


def serve(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    db: Path | str | None = None,
    packs_cfg: Path | str | None = None,
    sources_cfg: Path | str | None = None,
) -> int:
    import uvicorn

    token = secrets.token_urlsafe(24)
    app = create_app(token=token, db=db, packs_cfg=packs_cfg, sources_cfg=sources_cfg)
    shown_host = "127.0.0.1" if host in {"0.0.0.0", "", "::"} else host
    if ":" in shown_host:
        shown_host = f"[{shown_host}]"  # IPv6 literal in a URL
    url = f"http://{shown_host}:{port}/?t={token}"
    if host not in {"127.0.0.1", "localhost", "::1"}:
        print(f"警告：控制台綁定在 {host}，區網中的其他裝置也能連線（仍需 token）。", file=sys.stderr)
    print(f"skillpack 控制台：{url}", flush=True)
    print("按 Ctrl+C 停止。", flush=True)
    if open_browser:
        import webbrowser

        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    uvicorn.run(app, host=host, port=port, log_level="warning")
    return 0
