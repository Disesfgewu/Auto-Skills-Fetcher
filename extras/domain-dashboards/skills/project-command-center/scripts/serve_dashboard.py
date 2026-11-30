#!/usr/bin/env python3
"""Interactive PM Assistant & Live Visual Workforce Dashboard powered by agy, claude, or codex."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import webbrowser
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:
    print("Error: PyYAML is required (pip install PyYAML).", file=sys.stderr)
    raise SystemExit(2)

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPT_DIR.parent
DASHBOARD_HTML = SKILL_ROOT / "assets" / "dashboard.html"
# Layout: <repo>/extras/domain-dashboards/skills/project-command-center/scripts/serve_dashboard.py
EXTRAS_ROOT = SKILL_ROOT.parent.parent
REPO_ROOT = EXTRAS_ROOT.parent.parent


def _ensure_extras_on_path() -> None:
    """Make `auto_skills_fetcher_extras` importable when run without PYTHONPATH."""
    extras_src = EXTRAS_ROOT / "src"
    if extras_src.is_dir() and str(extras_src) not in sys.path:
        sys.path.insert(0, str(extras_src))


def _load_hubs_module():
    _ensure_extras_on_path()
    try:
        from auto_skills_fetcher_extras import assistant_hubs

        return assistant_hubs
    except ImportError:
        return None


def _load_github_pm_module():
    _ensure_extras_on_path()
    try:
        from auto_skills_fetcher_extras import github_pm

        return github_pm
    except ImportError:
        return None


def _load_academic_ops_module():
    _ensure_extras_on_path()
    try:
        from auto_skills_fetcher_extras import academic_ops

        return academic_ops
    except ImportError:
        return None


def _audit_script_path() -> Path:
    # audit_project_hub.py stays with the project-command-center skill in the main repo.
    local = SCRIPT_DIR / "audit_project_hub.py"
    if local.is_file():
        return local
    return REPO_ROOT / "skills" / "project-command-center" / "scripts" / "audit_project_hub.py"


def _load_audit_module():
    spec = importlib.util.spec_from_file_location("audit_project_hub", _audit_script_path())
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def detect_available_agents() -> dict[str, str | None]:
    """Detect installed local CLI binaries for agy, claude, and codex."""
    return {name: shutil.which(name) for name in ("agy", "claude", "codex")}


def _resolve_codex_model(preferred: str | None = None) -> str | None:
    if preferred:
        return preferred
    cache_path = Path.home() / ".codex" / "models_cache.json"
    if cache_path.is_file():
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            slugs = [
                str(m.get("slug") or m.get("id"))
                for m in data.get("models", [])
                if (m.get("slug") or m.get("id"))
            ]
            # Prefer regular selectable models over special internal/reserve slugs
            for slug in slugs:
                if slug not in {"codex-auto-review", "gpt-reserve"}:
                    return slug
            return slugs[0] if slugs else None
        except Exception:
            return None
    return None


DEFAULT_EFFORTS = ["low", "medium", "high", "xhigh", "max"]


def discover_available_models() -> dict[str, list[dict[str, Any]]]:
    """Discover all subscription models & supported reasoning effort levels for agy, claude, codex."""
    models: dict[str, list[dict[str, Any]]] = {
        "agy": [{"id": "", "label": "預設模型 (Default)", "efforts": list(DEFAULT_EFFORTS)}],
        "claude": [
            {"id": "", "label": "預設模型 (Default)", "efforts": list(DEFAULT_EFFORTS)},
            {"id": "opus", "label": "Claude Opus (最新)", "efforts": list(DEFAULT_EFFORTS)},
            {"id": "opus[1m]", "label": "Claude Opus [1M Context]", "efforts": list(DEFAULT_EFFORTS)},
            {"id": "sonnet", "label": "Claude Sonnet (最新)", "efforts": list(DEFAULT_EFFORTS)},
            {"id": "sonnet[1m]", "label": "Claude Sonnet [1M Context]", "efforts": list(DEFAULT_EFFORTS)},
            {"id": "haiku", "label": "Claude Haiku (快速)", "efforts": ["low", "medium", "high"]},
            {"id": "fable", "label": "Claude Fable (最新)", "efforts": list(DEFAULT_EFFORTS)},
        ],
        "codex": [],
    }

    # Include any custom default model configured in ~/.claude/settings.json
    claude_settings = Path.home() / ".claude" / "settings.json"
    if claude_settings.is_file():
        try:
            cs = json.loads(claude_settings.read_text(encoding="utf-8"))
            c_model = str(cs.get("model") or "").strip()
            if c_model and not any(m["id"] == c_model for m in models["claude"]):
                models["claude"].insert(
                    1, {"id": c_model, "label": f"{c_model} (設定檔)", "efforts": list(DEFAULT_EFFORTS)}
                )
        except Exception:
            pass

    # Query `agy models` for all subscription models available to this agy account
    if shutil.which("agy"):
        try:
            proc = subprocess.run(["agy", "models"], capture_output=True, text=True, timeout=8)
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    if "\t" in line:
                        mid, label = line.split("\t", 1)
                        mid, label = mid.strip(), label.strip()
                        if mid:
                            models["agy"].append(
                                {"id": mid, "label": label or mid, "efforts": list(DEFAULT_EFFORTS)}
                            )
        except (OSError, subprocess.TimeoutExpired):
            pass

    # Read ALL subscription models & per-model supported reasoning levels from ~/.codex/models_cache.json
    cache_path = Path.home() / ".codex" / "models_cache.json"
    if cache_path.is_file():
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            regular: list[dict[str, Any]] = []
            special: list[dict[str, Any]] = []
            for m in data.get("models", []):
                slug = str(m.get("slug") or m.get("id") or "").strip()
                if not slug:
                    continue
                display = str(m.get("display_name") or slug)
                raw_effs = m.get("supported_reasoning_levels") or []
                effs = [
                    str(e.get("effort") if isinstance(e, dict) else e)
                    for e in raw_effs
                    if (e.get("effort") if isinstance(e, dict) else e)
                ] or list(DEFAULT_EFFORTS)
                entry = {"id": slug, "label": f"{display} ({slug})" if display != slug else slug, "efforts": effs}
                if slug in {"codex-auto-review", "gpt-reserve"}:
                    special.append(entry)
                else:
                    regular.append(entry)
            models["codex"].extend(regular + special)
        except Exception:
            pass
    if not models["codex"]:
        models["codex"].append({"id": "", "label": "預設模型 (Default)", "efforts": list(DEFAULT_EFFORTS)})

    return models


DEFAULT_CHAT_TIMEOUT_SECONDS = max(0, int(os.environ.get("SKILLPACK_CHAT_TIMEOUT", "900") or "900"))


VALID_EXEC_MODES = ("safe", "local-exec", "yolo")


def build_agent_command(
    agent: str,
    prompt: str,
    *,
    continue_session: bool = False,
    model: str | None = None,
    effort: str | None = None,
    codex_model: str | None = None,
    add_dirs: list[Path] | None = None,
    timeout_seconds: int = DEFAULT_CHAT_TIMEOUT_SECONDS,
    exec_mode: str = "safe",
) -> list[str]:
    """Construct safe argv list (shell=False) for agy, claude, or codex with model, effort, add-dir & exec_mode."""
    chosen_model = (model or "").strip()
    chosen_effort = (effort or "").strip().lower()
    mode = exec_mode if exec_mode in VALID_EXEC_MODES else "safe"
    extra_dirs = [str(Path(d).expanduser().resolve()) for d in (add_dirs or [])]
    if agent == "agy":
        # Give high/xhigh/max reasoning models plenty of time (default 870s, 0s = wait until done)
        agy_timeout = "0s" if timeout_seconds <= 0 else f"{max(60, timeout_seconds - 30)}s"
        if mode in {"local-exec", "yolo"}:
            cmd = ["agy", "-p", prompt, "--dangerously-skip-permissions", "--print-timeout", agy_timeout]
        else:
            cmd = ["agy", "-p", prompt, "--mode", "accept-edits", "--print-timeout", agy_timeout]
        for d in extra_dirs:
            cmd.extend(["--add-dir", d])
        if chosen_model:
            cmd.extend(["--model", chosen_model])
        if chosen_effort:
            cmd.extend(["--effort", chosen_effort])
        if continue_session:
            cmd.append("--continue")
        return cmd
    if agent == "claude":
        if mode == "yolo":
            cmd = ["claude", "-p", prompt, "--dangerously-skip-permissions"]
        elif mode == "local-exec":
            cmd = [
                "claude",
                "-p",
                prompt,
                "--permission-mode",
                "acceptEdits",
                "--allowedTools",
                "Read,Edit,Write,Glob,Grep,WebSearch,WebFetch,Bash",
                "--disallowedTools",
                "Bash(git push*),Bash(gh pr create*),Bash(gh pr merge*),Bash(gh issue create*),Bash(gh issue edit*),Bash(gh issue close*)",
            ]
        else:
            cmd = [
                "claude",
                "-p",
                prompt,
                "--permission-mode",
                "acceptEdits",
                "--allowedTools",
                "Read,Edit,Write,Glob,Grep,WebSearch,WebFetch",
            ]
        for d in extra_dirs:
            cmd.extend(["--add-dir", d])
        if chosen_model:
            cmd.extend(["--model", chosen_model])
        if chosen_effort:
            cmd.extend(["--effort", chosen_effort])
        if continue_session:
            cmd.append("--continue")
        return cmd
    if agent == "codex":
        if mode == "yolo":
            cmd = ["codex", "--search", "exec", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox"]
        else:
            cmd = ["codex", "--search", "exec", "--skip-git-repo-check", "-s", "workspace-write"]
        for d in extra_dirs:
            cmd.extend(["--add-dir", d])
        c_model = chosen_model or _resolve_codex_model(codex_model)
        if c_model:
            cmd.extend(["-m", c_model])
        if chosen_effort:
            cmd.extend(["-c", f'model_reasoning_effort="{chosen_effort}"'])
        cmd.append(prompt)
        return cmd
    raise ValueError(f"Unsupported agent engine: {agent}")


def build_pm_prompt(
    user_message: str,
    hub_dir: Path,
    *,
    pack_name: str = "project-mgmt",
    project_root: Path | None = None,
    history: list[dict[str, str]] | None = None,
    include_history: bool = False,
    exec_mode: str = "safe",
) -> str:
    """Wrap user's request with live workspace snapshot so agy/claude/codex answers & edits smoothly."""
    live_state = build_state_payload(hub_dir, pack_name=pack_name)
    hubs = _load_hubs_module()
    if hubs is not None:
        return hubs.build_pack_assistant_prompt(
            pack_name,
            user_message,
            hub_dir,
            live_state,
            project_root=project_root,
            history=history,
            include_history=include_history,
            exec_mode=exec_mode,
        )
    compact_snapshot = {
        "project_name": live_state["project_name"],
        "audit": live_state["audit"],
        "team": live_state.get("team", []),
        "tasks": live_state.get("tasks", []),
    }
    lines = [
        "你是本專案的互動式「專案管理指揮中心助手」(請遵循 project-command-center skill)。",
        f"專案治理資料夾位於: {hub_dir.resolve()}",
        json.dumps(compact_snapshot, ensure_ascii=False),
        f"\n使用者指示：{user_message}",
    ]
    return "\n".join(lines)


class AssistantSession:
    """Thread-safe interactive chat session backed by local agy / claude / codex CLI."""

    def __init__(
        self,
        hub_dir: Path,
        project_root: Path,
        *,
        pack_name: str = "project-mgmt",
        default_agent: str = "agy",
        default_model: str | None = None,
        default_effort: str | None = None,
        default_exec_mode: str = "safe",
        codex_model: str | None = None,
    ) -> None:
        self.hub_dir = hub_dir.resolve()
        self.project_root = project_root.resolve()
        self.pack_name = pack_name
        self.exec_mode = default_exec_mode if default_exec_mode in VALID_EXEC_MODES else "safe"
        self.available = detect_available_agents()
        self.available_models = discover_available_models()
        if default_agent in self.available and self.available[default_agent]:
            self.active_agent = default_agent
        else:
            self.active_agent = next((k for k, v in self.available.items() if v), default_agent)
        self.codex_model = codex_model
        default_codex = codex_model or _resolve_codex_model() or ""
        self.models_by_agent: dict[str, str] = {
            "agy": "",
            "claude": "",
            "codex": default_codex,
        }
        self.efforts_by_agent: dict[str, str] = {
            "agy": "",
            "claude": "",
            "codex": "medium",
        }
        if default_model:
            self.models_by_agent[self.active_agent] = default_model
        if default_effort:
            self.efforts_by_agent[self.active_agent] = default_effort.strip().lower()
        self.messages: list[dict[str, Any]] = []
        self.turn_count_by_agent: dict[str, int] = {"agy": 0, "claude": 0, "codex": 0}
        self.busy = False
        self._lock = threading.Lock()

    def refresh_models(self) -> dict[str, list[dict[str, Any]]]:
        self.available_models = discover_available_models()
        return self.available_models

    def reset(self) -> None:
        with self._lock:
            self.messages.clear()
            self.turn_count_by_agent = {"agy": 0, "claude": 0, "codex": 0}

    def snapshot(self) -> dict[str, Any]:
        return {
            "active_agent": self.active_agent,
            "active_model": self.models_by_agent.get(self.active_agent, ""),
            "active_effort": self.efforts_by_agent.get(self.active_agent, ""),
            "exec_mode": self.exec_mode,
            "models_by_agent": dict(self.models_by_agent),
            "efforts_by_agent": dict(self.efforts_by_agent),
            "available_models": self.available_models,
            "available_agents": {k: bool(v) for k, v in self.available.items()},
            "busy": self.busy,
            "messages": list(self.messages),
        }

    def send_message(
        self,
        user_text: str,
        *,
        agent: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        exec_mode: str | None = None,
    ) -> dict[str, Any]:
        chosen = agent or self.active_agent
        if chosen not in {"agy", "claude", "codex"}:
            return {"ok": False, "error": f"不支援的助手引擎: {chosen}"}
        if not self.available.get(chosen):
            return {"ok": False, "error": f"本機未偵測到 `{chosen}` CLI，請切換其他已安裝的引擎。"}

        with self._lock:
            if self.busy:
                return {"ok": False, "error": "助手正在處理上一筆請求，請稍候完成。"}
            self.busy = True
            self.active_agent = chosen
            if model is not None:
                self.models_by_agent[chosen] = model.strip()
            if effort is not None:
                self.efforts_by_agent[chosen] = effort.strip().lower()
            if exec_mode is not None and exec_mode in VALID_EXEC_MODES:
                self.exec_mode = exec_mode
            chosen_model = self.models_by_agent.get(chosen, "")
            chosen_effort = self.efforts_by_agent.get(chosen, "")
            chosen_exec_mode = self.exec_mode
            now = datetime.now(timezone.utc).isoformat()
            self.messages.append(
                {
                    "role": "user",
                    "content": user_text,
                    "agent": chosen,
                    "model": chosen_model,
                    "effort": chosen_effort,
                    "exec_mode": chosen_exec_mode,
                    "ts": now,
                }
            )
            has_prior = self.turn_count_by_agent.get(chosen, 0) > 0
            prompt = build_pm_prompt(
                user_text,
                self.hub_dir,
                pack_name=self.pack_name,
                project_root=self.project_root,
                history=self.messages[:-1],
                include_history=(chosen == "codex" or not has_prior),
                exec_mode=chosen_exec_mode,
            )
            extra_dirs = [self.hub_dir] if not str(self.hub_dir).startswith(str(self.project_root)) else []
            cmd = build_agent_command(
                chosen,
                prompt,
                continue_session=(has_prior and chosen in {"agy", "claude"}),
                model=chosen_model,
                effort=chosen_effort,
                codex_model=self.codex_model,
                add_dirs=extra_dirs,
                exec_mode=chosen_exec_mode,
            )

        timeout_sec = DEFAULT_CHAT_TIMEOUT_SECONDS

        def _invoke(argv: list[str]) -> tuple[bool, str]:
            proc = subprocess.run(
                argv,
                cwd=str(self.project_root),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=(timeout_sec if timeout_sec > 0 else None),
                env=dict(os.environ),
            )
            stdout = (proc.stdout or "").strip()
            stderr = (proc.stderr or "").strip()
            text = stdout if stdout else (stderr or f"({chosen} 已完成執行，無額外文字輸出)")
            if proc.returncode != 0 and stdout:
                text = f"{stdout}\n\n[exit={proc.returncode}] {stderr}".strip()
            return proc.returncode == 0, text

        try:
            ok, reply = _invoke(cmd)
            # If agy headless mode hit a denied shell command permission, retry once file-tools-only
            if chosen == "agy" and 'required the "command" permission' in reply:
                retry_prompt = (
                    prompt
                    + "\n\n【重試提醒】上一次呼叫了 shell command 工具被系統攔截。"
                    "本次請絕對不要呼叫任何 command/shell 工具，僅憑上方已提供的目錄樹與 read_file / write_file / edit_file 完成回覆與檔案更新。"
                )
                retry_cmd = build_agent_command(
                    "agy",
                    retry_prompt,
                    continue_session=False,
                    model=chosen_model,
                    effort=chosen_effort,
                    add_dirs=extra_dirs,
                    timeout_seconds=timeout_sec,
                )
                ok, reply = _invoke(retry_cmd)
        except subprocess.TimeoutExpired:
            reply = f"執行逾時（{chosen} 超過 {timeout_sec} 秒未完成），可調降 effort 或設定環境變數 SKILLPACK_CHAT_TIMEOUT=0 取消上限後重試。"
            ok = False
        except OSError as exc:
            reply = f"無法啟動 `{chosen}` CLI: {exc}"
            ok = False
        finally:
            with self._lock:
                self.busy = False

        reply_msg = {
            "role": "assistant",
            "content": reply,
            "agent": chosen,
            "model": chosen_model,
            "effort": chosen_effort,
            "ok": ok,
            "ts": datetime.now(timezone.utc).isoformat(),
        }
        with self._lock:
            self.messages.append(reply_msg)
            if ok:
                self.turn_count_by_agent[chosen] = self.turn_count_by_agent.get(chosen, 0) + 1
        return {
            "ok": ok,
            "message": reply_msg,
            "state": build_state_payload(self.hub_dir, pack_name=self.pack_name, session=self),
        }


def init_project_hub(hub_dir: Path, project_root: Path) -> None:
    """Initialize a real project-hub/ bootstrapped from the target repo (Owner + Collaborators, NO Alice/Bob/Carol)."""
    hub_dir.mkdir(parents=True, exist_ok=True)
    proj_name = project_root.expanduser().resolve().name
    if not (hub_dir / "CHARTER.md").exists():
        (hub_dir / "CHARTER.md").write_text(
            f"# {proj_name} — 專案計劃書 (Project Charter)\n\n"
            "## 專案目標\n"
            f"- 針對 `{proj_name}` 建立治理基準（方向、時程、人力負荷與產出品質）。\n"
            "- 請點擊左側「🔍 健檢進度與方向」讓助手自動盤點本專案文件並補齊真實計畫內容。\n",
            encoding="utf-8",
        )
    if not (hub_dir / "ARCHITECTURE.md").exists():
        (hub_dir / "ARCHITECTURE.md").write_text(
            f"# {proj_name} — 專案架構圖 (Architecture)\n\n"
            "> 尚未從專案文件抽取系統架構圖，請讓左側助手依實際原始碼與文件產生 Mermaid 架構圖。\n",
            encoding="utf-8",
        )
    if not (hub_dir / "objectives.yaml").exists():
        (hub_dir / "objectives.yaml").write_text(
            yaml.safe_dump({"version": 1, "project_name": proj_name, "objectives": []}, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
    if not (hub_dir / "tasks.yaml").exists():
        (hub_dir / "tasks.yaml").write_text(
            yaml.safe_dump({"version": 1, "tasks": []}, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )

    # Hydrate real Owner + Collaborators from GitHub (or local git contributors if offline)
    gh = _load_github_pm_module()
    if gh is not None:
        try:
            gh.bootstrap_team_from_project(hub_dir, project_root, replace_demo=True)
        except Exception:
            pass
    if not (hub_dir / "team.yaml").exists():
        (hub_dir / "team.yaml").write_text(
            yaml.safe_dump({"version": 1, "source": "project_init", "members": []}, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )


def init_sample_hub(hub_dir: Path) -> None:
    """Create a starter project-hub/ workspace if missing so the assistant can run immediately."""
    hub_dir.mkdir(parents=True, exist_ok=True)
    if not (hub_dir / "CHARTER.md").exists():
        (hub_dir / "CHARTER.md").write_text(
            "# 專案計劃書 (Project Charter)\n\n"
            "## 專案目標\n"
            "- 建立可追蹤架構、任務時程、人力負荷與產出品質的專案管理工作流。\n\n"
            "## 範疇 (In-Scope)\n"
            "- 核心後端 API 與資料庫\n"
            "- 前端儀表板與品質驗收測試\n",
            encoding="utf-8",
        )
    if not (hub_dir / "ARCHITECTURE.md").exists():
        (hub_dir / "ARCHITECTURE.md").write_text(
            "# 專案完整架構圖 (Architecture)\n\n"
            "```mermaid\n"
            "flowchart LR\n"
            "  UI[\"PM Dashboard UI (OBJ-02)\"] --> API[\"Core API Gateway (OBJ-01)\"]\n"
            "  API --> DB[\"Registry Database (OBJ-01)\"]\n"
            "  API --> QA[\"Automated QA Gate (OBJ-02)\"]\n"
            "```\n",
            encoding="utf-8",
        )
    if not (hub_dir / "team.yaml").exists():
        (hub_dir / "team.yaml").write_text(
            yaml.safe_dump(
                {
                    "version": 1,
                    "source": "sample_demo",
                    "members": [
                        {"id": "alice", "name": "Alice (Tech Lead)", "role": "Architecture & Backend", "skills": ["backend", "architecture"], "weekly_capacity_hours": 32},
                        {"id": "bob", "name": "Bob (Engineer)", "role": "API & Testing", "skills": ["python", "qa"], "weekly_capacity_hours": 35},
                        {"id": "carol", "name": "Carol (Frontend)", "role": "UI & Visualization", "skills": ["frontend", "ux"], "weekly_capacity_hours": 30},
                    ],
                },
                sort_keys=False,
                allow_unicode=True,
            ),
            encoding="utf-8",
        )
    if not (hub_dir / "objectives.yaml").exists():
        (hub_dir / "objectives.yaml").write_text(
            yaml.safe_dump(
                {
                    "version": 1,
                    "project_name": "Project Command Center Demo",
                    "objectives": [
                        {
                            "id": "OBJ-01",
                            "title": "完成核心後端架構與資料庫 API",
                            "target_date": "2026-12-10",
                            "owner": "alice",
                            "architecture_modules": ["Core API Gateway", "Registry Database"],
                            "success_criteria": ["所有 API 整合測試通過"],
                        },
                        {
                            "id": "OBJ-02",
                            "title": "完成視覺化儀表板與品質硬閘門",
                            "target_date": "2026-12-18",
                            "owner": "carol",
                            "architecture_modules": ["PM Dashboard UI", "Automated QA Gate"],
                            "success_criteria": ["人力負荷與任務對齊視覺化上線"],
                        },
                    ],
                },
                sort_keys=False,
                allow_unicode=True,
            ),
            encoding="utf-8",
        )
    if not (hub_dir / "tasks.yaml").exists():
        (hub_dir / "tasks.yaml").write_text(
            yaml.safe_dump(
                {
                    "version": 1,
                    "tasks": [
                        {
                            "id": "T-001",
                            "title": "建立資料庫 Schema 與索引",
                            "objective_id": "OBJ-01",
                            "architecture_module": "Registry Database",
                            "assignee": "alice",
                            "due_date": "2026-11-30",
                            "estimated_hours": 12,
                            "depends_on": [],
                            "status": "done",
                            "qa_status": "passed",
                            "evidence": ["unittest 12/12 passed"],
                            "acceptance_criteria": [{"criterion": "Schema 完整支援查詢索引", "passed": True}],
                        },
                        {
                            "id": "T-002",
                            "title": "實作核心 REST API 端點",
                            "objective_id": "OBJ-01",
                            "architecture_module": "Core API Gateway",
                            "assignee": "bob",
                            "due_date": "2026-12-06",
                            "estimated_hours": 18,
                            "depends_on": ["T-001"],
                            "status": "in_progress",
                            "qa_status": "pending",
                            "evidence": [],
                            "acceptance_criteria": [{"criterion": "端點規格與架構圖一致", "passed": False}],
                        },
                        {
                            "id": "T-003",
                            "title": "建立人力分配與甘特圖視覺化頁面",
                            "objective_id": "OBJ-02",
                            "architecture_module": "PM Dashboard UI",
                            "assignee": "carol",
                            "due_date": "2026-12-12",
                            "estimated_hours": 20,
                            "depends_on": ["T-002"],
                            "status": "in_progress",
                            "qa_status": "pending",
                            "evidence": [],
                            "acceptance_criteria": [{"criterion": "可即時顯示超載警示與改派負責人", "passed": False}],
                        },
                    ],
                },
                sort_keys=False,
                allow_unicode=True,
            ),
            encoding="utf-8",
        )


def build_state_payload(
    hub_dir: Path,
    *,
    pack_name: str = "project-mgmt",
    session: AssistantSession | None = None,
) -> dict[str, Any]:
    assistant_snap = (
        session.snapshot()
        if session
        else {"active_agent": "agy", "available_agents": {}, "busy": False, "messages": []}
    )
    hubs = _load_hubs_module()
    if hubs is not None and pack_name == "academic-research":
        st = hubs.build_academic_state(hub_dir, project_root=session.project_root if session else None)
        st["assistant"] = assistant_snap
        return st
    if hubs is not None and pack_name == "exec-secretary-deck":
        st = hubs.build_secretary_state(hub_dir)
        st["assistant"] = assistant_snap
        return st

    audit_mod = _load_audit_module()
    audit = audit_mod.audit_project_hub(hub_dir)

    def _read_yaml(name: str) -> dict[str, Any]:
        p = hub_dir / name
        if not p.is_file():
            return {}
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}

    obj_data = _read_yaml("objectives.yaml")
    task_data = _read_yaml("tasks.yaml")
    team_data = _read_yaml("team.yaml")

    charter_md = (hub_dir / "CHARTER.md").read_text(encoding="utf-8") if (hub_dir / "CHARTER.md").is_file() else ""
    arch_md = (hub_dir / "ARCHITECTURE.md").read_text(encoding="utf-8") if (hub_dir / "ARCHITECTURE.md").is_file() else ""

    gh_mod = _load_github_pm_module()
    gh_state = (
        gh_mod.load_github_pm_state(hub_dir, project_root=session.project_root if session else None)
        if gh_mod is not None
        else {"repo": "", "strict_no_push_until_approval": True, "issues": [], "pull_requests": [], "milestones": [], "ci_runs": [], "pending_proposals": []}
    )

    return {
        "pack": "project-mgmt",
        "hub_path": str(hub_dir.resolve()),
        "project_name": obj_data.get("project_name") or hub_dir.resolve().parent.name,
        "objectives": obj_data.get("objectives", []),
        "tasks": task_data.get("tasks", []),
        "team": team_data.get("members", []),
        "charter_md": charter_md,
        "architecture_md": arch_md,
        "github": gh_state,
        "audit": audit,
        "assistant": assistant_snap,
    }


def apply_task_patch(hub_dir: Path, payload: dict[str, Any]) -> bool:
    task_id = str(payload.get("task_id") or "")
    tasks_path = hub_dir / "tasks.yaml"
    if not task_id or not tasks_path.is_file():
        return False
    data = yaml.safe_load(tasks_path.read_text(encoding="utf-8")) or {}
    tasks = data.get("tasks", [])
    updated = False
    allowed_fields = {"assignee", "status", "due_date", "qa_status", "estimated_hours"}
    for t in tasks:
        if isinstance(t, dict) and str(t.get("id")) == task_id:
            for k, v in payload.items():
                if k in allowed_fields:
                    t[k] = v
            updated = True
            break
    if updated:
        tasks_path.write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=120),
            encoding="utf-8",
        )
    return updated


def create_server(
    hub_dir: Path,
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    pack_name: str = "project-mgmt",
    project_root: Path | None = None,
    default_agent: str = "agy",
    default_model: str | None = None,
    default_effort: str | None = None,
    default_exec_mode: str = "safe",
    codex_model: str | None = None,
) -> ThreadingHTTPServer:
    html_bytes = DASHBOARD_HTML.read_bytes()
    root_dir = (project_root or hub_dir.resolve().parent).resolve()
    session = AssistantSession(
        hub_dir,
        root_dir,
        pack_name=pack_name,
        default_agent=default_agent,
        default_model=default_model,
        default_effort=default_effort,
        default_exec_mode=default_exec_mode,
        codex_model=codex_model,
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any] | None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(min(length, 131_072))
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
                return body if isinstance(body, dict) else {}
            except json.JSONDecodeError:
                return None

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in {"/", "/index.html"}:
                try:
                    live_html = DASHBOARD_HTML.read_bytes()
                except OSError:
                    live_html = html_bytes
                self._send(HTTPStatus.OK, "text/html; charset=utf-8", live_html)
                return
            if path == "/api/state":
                payload = json.dumps(
                    build_state_payload(session.hub_dir, pack_name=session.pack_name, session=session),
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send(HTTPStatus.OK, "application/json; charset=utf-8", payload)
                return
            self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not Found")

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            body = self._read_json()
            if body is None:
                self._send(HTTPStatus.BAD_REQUEST, "application/json", b'{"error":"invalid json"}')
                return

            if path == "/api/models/refresh":
                refreshed = session.refresh_models()
                self._send(
                    HTTPStatus.OK,
                    "application/json; charset=utf-8",
                    json.dumps({"ok": True, "available_models": refreshed}, ensure_ascii=False).encode("utf-8"),
                )
                return

            if path == "/api/tasks/update":
                ok = apply_task_patch(session.hub_dir, body)
                status = HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND
                self._send(status, "application/json", json.dumps({"ok": ok}).encode("utf-8"))
                return

            if path == "/api/items/update":
                hubs = _load_hubs_module()
                ok = hubs.apply_pack_item_patch(session.pack_name, session.hub_dir, body) if hubs else False
                status = HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND
                self._send(status, "application/json", json.dumps({"ok": ok}).encode("utf-8"))
                return

            if path == "/api/chat":
                message = str(body.get("message") or "").strip()
                agent = body.get("agent")
                model = body.get("model")
                effort = body.get("effort")
                exec_mode = body.get("exec_mode")
                if not message:
                    self._send(HTTPStatus.BAD_REQUEST, "application/json", b'{"ok":false,"error":"empty message"}')
                    return
                res = session.send_message(
                    message,
                    agent=str(agent) if agent else None,
                    model=str(model) if model is not None else None,
                    effort=str(effort) if effort is not None else None,
                    exec_mode=str(exec_mode) if exec_mode else None,
                )
                self._send(
                    HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST,
                    "application/json; charset=utf-8",
                    json.dumps(res, ensure_ascii=False).encode("utf-8"),
                )
                return

            if path == "/api/chat/reset":
                session.reset()
                self._send(HTTPStatus.OK, "application/json", b'{"ok":true}')
                return

            if path == "/api/academic/scan-local":
                acad = _load_academic_ops_module()
                if acad is None:
                    self._send(HTTPStatus.INTERNAL_SERVER_ERROR, "application/json", b'{"ok":false,"error":"academic_ops unavailable"}')
                    return
                try:
                    res = acad.scan_project_citations(session.project_root, session.hub_dir)
                    self._send(HTTPStatus.OK, "application/json; charset=utf-8", json.dumps({"ok": True, **res}, ensure_ascii=False).encode("utf-8"))
                except Exception as exc:
                    self._send(HTTPStatus.BAD_REQUEST, "application/json; charset=utf-8", json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode("utf-8"))
                return

            if path == "/api/academic/crawl":
                acad = _load_academic_ops_module()
                if acad is None:
                    self._send(HTTPStatus.INTERNAL_SERVER_ERROR, "application/json", b'{"ok":false,"error":"academic_ops unavailable"}')
                    return
                try:
                    query = str(body.get("query") or "").strip()
                    max_results = int(body.get("max_results") or 6)
                    res = acad.crawl_papers_readonly(query, session.hub_dir, max_results=max_results)
                    self._send(HTTPStatus.OK, "application/json; charset=utf-8", json.dumps({"ok": True, **res}, ensure_ascii=False).encode("utf-8"))
                except Exception as exc:
                    self._send(HTTPStatus.BAD_REQUEST, "application/json; charset=utf-8", json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode("utf-8"))
                return

            if path == "/api/academic/verify-citations":
                acad = _load_academic_ops_module()
                if acad is None:
                    self._send(HTTPStatus.INTERNAL_SERVER_ERROR, "application/json", b'{"ok":false,"error":"academic_ops unavailable"}')
                    return
                try:
                    res = acad.verify_citations_readonly(session.hub_dir)
                    self._send(HTTPStatus.OK, "application/json; charset=utf-8", json.dumps({"ok": True, **res}, ensure_ascii=False).encode("utf-8"))
                except Exception as exc:
                    self._send(HTTPStatus.BAD_REQUEST, "application/json; charset=utf-8", json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode("utf-8"))
                return

            if path == "/api/github/sync":
                gh_mod = _load_github_pm_module()
                if gh_mod is None:
                    self._send(HTTPStatus.INTERNAL_SERVER_ERROR, "application/json", b'{"ok":false,"error":"github_pm unavailable"}')
                    return
                try:
                    snap = gh_mod.sync_github_readonly(
                        session.hub_dir,
                        repo=str(body.get("repo") or "").strip() or None,
                        project_root=root_dir,
                        sync_team=(session.pack_name == "project-mgmt"),
                    )
                    self._send(
                        HTTPStatus.OK,
                        "application/json; charset=utf-8",
                        json.dumps({"ok": True, "snapshot": snap}, ensure_ascii=False).encode("utf-8"),
                    )
                except Exception as exc:
                    self._send(
                        HTTPStatus.BAD_REQUEST,
                        "application/json; charset=utf-8",
                        json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode("utf-8"),
                    )
                return

            if path == "/api/github/approve":
                gh_mod = _load_github_pm_module()
                if gh_mod is None:
                    self._send(HTTPStatus.INTERNAL_SERVER_ERROR, "application/json", b'{"ok":false,"error":"github_pm unavailable"}')
                    return
                pid = str(body.get("proposal_id") or "")
                explicit = bool(body.get("explicit_approval") is True)
                try:
                    res = gh_mod.execute_approved_proposal(
                        session.hub_dir,
                        pid,
                        explicit_approval=explicit,
                        project_root=root_dir,
                    )
                    self._send(
                        HTTPStatus.OK,
                        "application/json; charset=utf-8",
                        json.dumps(res, ensure_ascii=False).encode("utf-8"),
                    )
                except Exception as exc:
                    self._send(
                        HTTPStatus.FORBIDDEN if isinstance(exc, PermissionError) else HTTPStatus.BAD_REQUEST,
                        "application/json; charset=utf-8",
                        json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode("utf-8"),
                    )
                return

            if path == "/api/github/reject":
                gh_mod = _load_github_pm_module()
                ok = gh_mod.reject_github_proposal(session.hub_dir, str(body.get("proposal_id") or "")) if gh_mod else False
                self._send(HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, "application/json", json.dumps({"ok": ok}).encode("utf-8"))
                return

            self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not Found")

    return ThreadingHTTPServer((host, port), Handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Serve the interactive multi-pack Assistant & live visual dashboard."
    )
    parser.add_argument(
        "--pack",
        choices=["project-mgmt", "academic-research", "exec-secretary-deck"],
        default="project-mgmt",
        help="Assistant pack mode (project-mgmt, academic-research, or exec-secretary-deck).",
    )
    parser.add_argument("--hub", help="Path to hub directory (default depends on --pack).")
    parser.add_argument("--project-root", default=".", help="Workspace root where agy/claude/codex runs.")
    parser.add_argument(
        "--agent",
        choices=["agy", "claude", "codex"],
        default="agy",
        help="Default interactive AI assistant engine (agy, claude, or codex).",
    )
    parser.add_argument("--model", help="Default model for the selected engine (agy/claude/codex).")
    parser.add_argument("--effort", help="Default reasoning effort (low|medium|high|xhigh|max|ultra).")
    parser.add_argument(
        "--exec-mode",
        choices=["safe", "local-exec", "yolo"],
        default="safe",
        help="Execution permission mode: safe (files+web), local-exec (shell allowed, git push blocked), yolo (skip permissions).",
    )
    parser.add_argument("--codex-model", help="Optional model override for codex exec.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765).")
    parser.add_argument("--open", action="store_true", help="Open browser automatically on startup.")
    parser.add_argument("--init-sample", action="store_true", help="Initialize starter hub files if missing.")
    args = parser.parse_args(argv)

    hubs = _load_hubs_module()
    default_dir = hubs.default_hub_dirname(args.pack) if hubs else "project-hub"
    hub_dir = Path(args.hub) if args.hub else (Path(args.project_root) / default_dir)
    if args.init_sample:
        if hubs:
            hubs.init_hub_for_pack(args.pack, hub_dir, pm_initializer=init_sample_hub)
        else:
            init_sample_hub(hub_dir)

    server = create_server(
        hub_dir,
        host=args.host,
        port=args.port,
        pack_name=args.pack,
        project_root=Path(args.project_root),
        default_agent=args.agent,
        default_model=args.model,
        default_effort=args.effort,
        default_exec_mode=args.exec_mode,
        codex_model=args.codex_model,
    )
    actual_port = server.server_address[1]
    url = f"http://{args.host}:{actual_port}"
    print(f"Interactive Assistant [{args.pack}] ({args.agent}) + Visual Board running at {url}")
    print(f"  Project root: {Path(args.project_root).resolve()}")
    print(f"  Workspace hub: {hub_dir.resolve()}")
    print("Press Ctrl+C to stop.")
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nAssistant stopped.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
