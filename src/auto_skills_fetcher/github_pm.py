"""Read-only GitHub PM sync + approval-gated write proposal queue.

HARD SECURITY / GOVERNANCE INVARIANT:
- Syncing from GitHub is strictly READ-ONLY (HTTP GET only).
- NO GitHub write (issue creation/update/comment) is EVER executed without explicit human approval.
- `git push` is NEVER executed automatically by this module.
"""

from __future__ import annotations

import gzip
import http.client
import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

GITHUB_API_BASE = "https://api.github.com"
ALLOWED_APPROVED_API_ACTIONS = {"create_issue", "update_issue", "comment_issue", "create_milestone", "local_command"}
ACTION_TYPE_ALIASES: dict[str, str] = {
    "create_issue": "create_issue",
    "issue_create": "create_issue",
    "issue_draft": "create_issue",
    "new_issue": "create_issue",
    "open_issue": "create_issue",
    "update_issue": "update_issue",
    "issue_update": "update_issue",
    "edit_issue": "update_issue",
    "issue_edit": "update_issue",
    "issue_assign": "update_issue",
    "assign_issue": "update_issue",
    "issue_set_milestone": "update_issue",
    "close_issue": "update_issue",
    "comment_issue": "comment_issue",
    "issue_comment": "comment_issue",
    "add_comment": "comment_issue",
    "create_milestone": "create_milestone",
    "milestone_create": "create_milestone",
    "new_milestone": "create_milestone",
    "local_command": "local_command",
    "local_git_command": "local_command",
    "shell_command": "local_command",
    "run_command": "local_command",
    "git_push": "git_push",
    "push": "git_push",
    "git-push": "git_push",
}
DEMO_MEMBER_IDS = {"alice", "bob", "carol"}


def is_demo_team(team_data: dict[str, Any]) -> bool:
    """Return True if team.yaml is empty or still holds the Alice/Bob/Carol demo placeholder."""
    if not isinstance(team_data, dict):
        return True
    if team_data.get("source") == "sample_demo":
        return True
    members = [m for m in (team_data.get("members") or []) if isinstance(m, dict) and m.get("id")]
    if not members:
        return True
    ids = {str(m["id"]).strip().lower() for m in members}
    return ids.issubset(DEMO_MEMBER_IDS)


def _format_collaborator_role(is_owner: bool, perms: dict[str, Any], role_name: str) -> str:
    if is_owner:
        return "Project Owner (Admin)"
    if perms.get("admin") or role_name == "admin":
        return "Maintainer (Admin)"
    if perms.get("maintain") or role_name == "maintain":
        return "Maintainer"
    if perms.get("push") or role_name == "write":
        return "Collaborator (Write)"
    if perms.get("triage") or role_name == "triage":
        return "Collaborator (Triage)"
    return "Contributor"


def fetch_github_collaborators_readonly(
    target_repo: str,
    *,
    token: str = "",
) -> tuple[str, list[dict[str, Any]]]:
    """Read-only fetch of repository Owner + Collaborators (falls back to contributors/assignees if 403)."""
    owner_login = target_repo.split("/", 1)[0]
    try:
        repo_meta = _github_request("GET", f"/repos/{target_repo}", token=token)
        if isinstance(repo_meta, dict):
            owner_login = str((repo_meta.get("owner") or {}).get("login") or owner_login)
    except (urllib.error.HTTPError, urllib.error.URLError, OSError):
        pass

    raw_users: list[dict[str, Any]] = []
    try:
        res = _github_request("GET", f"/repos/{target_repo}/collaborators?per_page=100", token=token)
        if isinstance(res, list):
            raw_users = [u for u in res if isinstance(u, dict) and u.get("login")]
    except (urllib.error.HTTPError, urllib.error.URLError, OSError):
        # Caller may lack push access to view /collaborators; fall back to public assignees + contributors
        seen_fb: set[str] = set()
        for ep in (
            f"/repos/{target_repo}/assignees?per_page=100",
            f"/repos/{target_repo}/contributors?per_page=100",
        ):
            try:
                res = _github_request("GET", ep, token=token)
                if isinstance(res, list):
                    for u in res:
                        login = str(u.get("login") or "").strip() if isinstance(u, dict) else ""
                        if login and login.lower() not in seen_fb and not login.endswith("[bot]"):
                            seen_fb.add(login.lower())
                            raw_users.append(u)
            except (urllib.error.HTTPError, urllib.error.URLError, OSError):
                continue

    by_login: dict[str, dict[str, Any]] = {}
    for u in raw_users:
        login = str(u.get("login") or "").strip()
        if not login or login.endswith("[bot]"):
            continue
        perms = u.get("permissions") if isinstance(u.get("permissions"), dict) else {}
        role_name = str(u.get("role_name") or "").strip().lower()
        is_owner = login.lower() == owner_login.lower()
        by_login[login.lower()] = {
            "login": login,
            "is_owner": is_owner,
            "role": _format_collaborator_role(is_owner, perms, role_name),
            "permission": "owner" if is_owner else (role_name or ("admin" if perms.get("admin") else "write" if perms.get("push") else "read")),
            "html_url": str(u.get("html_url") or f"https://github.com/{login}"),
            "avatar_url": str(u.get("avatar_url") or ""),
        }

    # Always guarantee the repository owner is listed first
    if owner_login and owner_login.lower() not in by_login:
        by_login[owner_login.lower()] = {
            "login": owner_login,
            "is_owner": True,
            "role": "Project Owner (Admin)",
            "permission": "owner",
            "html_url": f"https://github.com/{owner_login}",
            "avatar_url": "",
        }

    rank = {"owner": 0, "admin": 1, "maintain": 2, "write": 3, "triage": 4, "read": 5}
    ordered = sorted(
        by_login.values(),
        key=lambda c: (0 if c["is_owner"] else 1, rank.get(c["permission"], 9), c["login"].lower()),
    )
    return owner_login, ordered


def discover_local_git_contributors(project_root: Path) -> list[dict[str, Any]]:
    """Offline fallback: extract real local git authors when GitHub API is unreachable."""
    names: list[str] = []
    seen: set[str] = set()
    for cmd in (["git", "config", "user.name"], ["git", "log", "-n", "200", "--format=%an"]):
        try:
            proc = subprocess.run(cmd, cwd=str(project_root), capture_output=True, text=True, timeout=5)
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    name = line.strip()
                    if name and name.lower() not in seen and "[bot]" not in name.lower():
                        seen.add(name.lower())
                        names.append(name)
        except OSError:
            continue
    return [
        {
            "login": n,
            "is_owner": (idx == 0),
            "role": "Project Owner" if idx == 0 else "Collaborator",
            "permission": "owner" if idx == 0 else "write",
            "html_url": "",
            "avatar_url": "",
        }
        for idx, n in enumerate(names[:25])
    ]


def sync_team_from_collaborators(
    hub_dir: Path,
    collaborators: list[dict[str, Any]],
    *,
    repo: str = "",
    replace_demo: bool = True,
) -> dict[str, Any]:
    """Hydrate project-hub/team.yaml with real Owner + Collaborators (never keeping Alice/Bob/Carol)."""
    team_path = hub_dir / "team.yaml"
    existing = _read_yaml(team_path)
    if not collaborators:
        return existing

    def _to_member(c: dict[str, Any]) -> dict[str, Any]:
        login = str(c.get("login") or "").strip()
        is_owner = bool(c.get("is_owner"))
        role = str(c.get("role") or ("Project Owner (Admin)" if is_owner else "Collaborator (Write)"))
        return {
            "id": login,
            "name": f"{login} (Owner)" if is_owner else login,
            "role": role,
            "is_owner": is_owner,
            "github_login": login,
            "permission": str(c.get("permission") or ("owner" if is_owner else "write")),
            "skills": [],
            "weekly_capacity_hours": 32,
        }

    if not existing or (replace_demo and is_demo_team(existing)):
        new_data: dict[str, Any] = {
            "version": 1,
            "source": "github_collaborators" if repo else "git_contributors",
            "repo": repo,
            "members": [_to_member(c) for c in collaborators if c.get("login")],
        }
        _write_yaml(team_path, new_data)
        return new_data

    # Preserve custom capacity/roles of existing real members, while merging any newly added collaborators
    members = [m for m in (existing.get("members") or []) if isinstance(m, dict) and m.get("id")]
    existing_keys = {
        str(m.get("github_login") or m.get("id") or "").strip().lower()
        for m in members
    }
    changed = False
    for c in collaborators:
        login = str(c.get("login") or "").strip()
        if not login:
            continue
        if login.lower() not in existing_keys:
            members.append(_to_member(c))
            existing_keys.add(login.lower())
            changed = True
        else:
            # Ensure owner flag stays accurate on existing member entry
            for m in members:
                if str(m.get("github_login") or m.get("id") or "").strip().lower() == login.lower():
                    if c.get("is_owner") and not m.get("is_owner"):
                        m["is_owner"] = True
                        changed = True
    if changed or (repo and not existing.get("repo")):
        existing["version"] = existing.get("version") or 1
        if repo:
            existing["repo"] = repo
        existing["members"] = members
        _write_yaml(team_path, existing)
    return existing


def bootstrap_team_from_project(
    hub_dir: Path,
    project_root: Path,
    *,
    token: str | None = None,
    replace_demo: bool = True,
) -> list[dict[str, Any]]:
    """Populate team.yaml from real GitHub Owner + Collaborators (or local git contributors if offline)."""
    repo = detect_git_remote_repo(project_root) or ""
    collaborators: list[dict[str, Any]] = []
    if repo:
        tok = resolve_github_token(token)
        try:
            _, collaborators = fetch_github_collaborators_readonly(repo, token=tok)
        except Exception:
            collaborators = []
    if not collaborators:
        collaborators = discover_local_git_contributors(project_root)
    if collaborators:
        sync_team_from_collaborators(hub_dir, collaborators, repo=repo, replace_demo=replace_demo)
    return collaborators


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


def parse_github_repo_from_url(remote_url: str) -> str | None:
    """Extract 'owner/repo' from HTTPS or SSH GitHub remote URL."""
    url = remote_url.strip()
    m = re.search(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?$", url)
    return m.group(1) if m else None


def detect_git_remote_repo(project_root: Path) -> str | None:
    """Detect GitHub 'owner/repo' from local git origin remote (read-only)."""
    git_cfg = project_root / ".git" / "config"
    if git_cfg.is_file():
        text = git_cfg.read_text(encoding="utf-8", errors="ignore")
        for line in text.splitlines():
            if "github.com" in line and "url" in line:
                repo = parse_github_repo_from_url(line.split("=", 1)[-1])
                if repo:
                    return repo
    try:
        proc = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(project_root),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return parse_github_repo_from_url(proc.stdout.strip())
    except OSError:
        return None
    return None


def resolve_github_token(explicit_token: str | None = None) -> str:
    if explicit_token:
        return explicit_token
    env_tok = os.environ.get("GITHUB_TOKEN", "").strip()
    if env_tok:
        return env_tok
    try:
        proc = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=5)
        if proc.returncode == 0:
            return proc.stdout.strip()
    except OSError:
        pass
    return ""


def _github_request(
    method: str,
    endpoint: str,
    *,
    token: str = "",
    body: dict[str, Any] | None = None,
    timeout: int = 25,
) -> Any:
    url = f"{GITHUB_API_BASE}{endpoint}"
    headers = {
        "Accept": "application/vnd.github+json",
        "Accept-Encoding": "gzip",
        "User-Agent": "auto-skills-fetcher-pm/0.1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data: bytes | None = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")

    last_exc: Exception | None = None
    attempts = 2 if method.upper() == "GET" else 1
    for _ in range(attempts):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_bytes = resp.read()
                if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                    raw_bytes = gzip.decompress(raw_bytes)
                raw = raw_bytes.decode("utf-8")
                return json.loads(raw) if raw else {}
        except (http.client.IncompleteRead, http.client.RemoteDisconnected) as exc:
            last_exc = exc
            continue
    assert last_exc is not None
    raise last_exc


def ensure_github_hub_files(hub_dir: Path, *, repo: str | None = None) -> dict[str, Any]:
    """Ensure github.yaml (strict no-push policy) and pending_github_actions.yaml exist."""
    cfg_path = hub_dir / "github.yaml"
    cfg = _read_yaml(cfg_path)
    if not cfg:
        cfg = {
            "version": 1,
            "repo": repo or "",
            "read_only_sync": True,
            "strict_no_push_until_approval": True,
            "allow_auto_git_push": False,
        }
        _write_yaml(cfg_path, cfg)
    elif repo and not cfg.get("repo"):
        cfg["repo"] = repo
        _write_yaml(cfg_path, cfg)

    queue_path = hub_dir / "pending_github_actions.yaml"
    if not queue_path.is_file():
        _write_yaml(queue_path, {"version": 1, "strict_no_push_until_approval": True, "proposals": []})
    return cfg


def sync_github_readonly(
    hub_dir: Path,
    *,
    repo: str | None = None,
    project_root: Path | None = None,
    token: str | None = None,
    sync_team: bool = True,
) -> dict[str, Any]:
    """Strictly READ-ONLY sync of GitHub milestones, issues, PRs, and CI runs into github_snapshot.yaml."""
    cfg = ensure_github_hub_files(hub_dir, repo=repo)
    target_repo = (
        repo
        or str(cfg.get("repo") or "").strip()
        or detect_git_remote_repo(project_root or hub_dir.resolve().parent)
        or ""
    )
    if not target_repo:
        raise ValueError("No GitHub repository configured or detected. Pass --repo owner/name or set project-hub/github.yaml.")

    if cfg.get("repo") != target_repo:
        cfg["repo"] = target_repo
        _write_yaml(hub_dir / "github.yaml", cfg)

    tok = resolve_github_token(token)
    repo_owner, collaborators = fetch_github_collaborators_readonly(target_repo, token=tok)
    raw_milestones = _github_request("GET", f"/repos/{target_repo}/milestones?state=all&per_page=30", token=tok)
    raw_issues = _github_request("GET", f"/repos/{target_repo}/issues?state=all&per_page=50", token=tok)
    raw_prs = _github_request("GET", f"/repos/{target_repo}/pulls?state=all&per_page=30", token=tok)
    try:
        raw_runs = _github_request("GET", f"/repos/{target_repo}/actions/runs?per_page=10", token=tok)
        runs_list = raw_runs.get("workflow_runs", []) if isinstance(raw_runs, dict) else []
    except urllib.error.HTTPError:
        runs_list = []

    if sync_team and collaborators:
        sync_team_from_collaborators(hub_dir, collaborators, repo=target_repo, replace_demo=True)

    milestones = [
        {
            "number": m.get("number"),
            "title": m.get("title", ""),
            "state": m.get("state", "open"),
            "due_on": (m.get("due_on") or "")[:10],
            "open_issues": int(m.get("open_issues") or 0),
            "closed_issues": int(m.get("closed_issues") or 0),
            "url": m.get("html_url", ""),
        }
        for m in (raw_milestones if isinstance(raw_milestones, list) else [])
    ]

    # GitHub /issues includes PRs; filter them out cleanly
    issues = [
        {
            "number": i.get("number"),
            "title": i.get("title", ""),
            "state": i.get("state", "open"),
            "assignees": [a.get("login", "") for a in (i.get("assignees") or [])],
            "labels": [lb.get("name", "") for lb in (i.get("labels") or [])],
            "milestone": (i.get("milestone") or {}).get("title", ""),
            "updated_at": (i.get("updated_at") or "")[:10],
            "url": i.get("html_url", ""),
        }
        for i in (raw_issues if isinstance(raw_issues, list) else [])
        if "pull_request" not in i
    ]

    prs = [
        {
            "number": p.get("number"),
            "title": p.get("title", ""),
            "state": "merged" if p.get("merged_at") else p.get("state", "open"),
            "draft": bool(p.get("draft")),
            "author": (p.get("user") or {}).get("login", ""),
            "head_branch": (p.get("head") or {}).get("ref", ""),
            "base_branch": (p.get("base") or {}).get("ref", ""),
            "updated_at": (p.get("updated_at") or "")[:10],
            "url": p.get("html_url", ""),
        }
        for p in (raw_prs if isinstance(raw_prs, list) else [])
    ]

    ci_runs = [
        {
            "id": r.get("id"),
            "name": r.get("name", ""),
            "branch": r.get("head_branch", ""),
            "status": r.get("status", ""),
            "conclusion": r.get("conclusion") or "in_progress",
            "url": r.get("html_url", ""),
        }
        for r in runs_list[:8]
    ]

    snapshot = {
        "version": 1,
        "repo": target_repo,
        "owner": repo_owner,
        "synced_at": datetime.now(timezone.utc).isoformat(),
        "read_only": True,
        "collaborators": collaborators,
        "milestones": milestones,
        "issues": issues,
        "pull_requests": prs,
        "ci_runs": ci_runs,
    }
    _write_yaml(hub_dir / "github_snapshot.yaml", snapshot)
    return snapshot


def load_github_pm_state(hub_dir: Path, *, project_root: Path | None = None) -> dict[str, Any]:
    """Read local GitHub config, cached read-only snapshot, and pending approval queue."""
    detected = detect_git_remote_repo(project_root or hub_dir.resolve().parent)
    cfg = _read_yaml(hub_dir / "github.yaml")
    snap = _read_yaml(hub_dir / "github_snapshot.yaml")
    queue = _read_yaml(hub_dir / "pending_github_actions.yaml")

    repo = str(cfg.get("repo") or snap.get("repo") or detected or "")
    return {
        "repo": repo,
        "owner": snap.get("owner", repo.split("/", 1)[0] if "/" in repo else ""),
        "strict_no_push_until_approval": True,
        "allow_auto_git_push": False,
        "synced_at": snap.get("synced_at", ""),
        "collaborators": snap.get("collaborators", []),
        "milestones": snap.get("milestones", []),
        "issues": snap.get("issues", []),
        "pull_requests": snap.get("pull_requests", []),
        "ci_runs": snap.get("ci_runs", []),
        "pending_proposals": queue.get("proposals", []),
    }


def queue_github_proposal(
    hub_dir: Path,
    *,
    action_type: str,
    title: str,
    payload: dict[str, Any],
    rationale: str = "",
) -> dict[str, Any]:
    """Stage a proposed GitHub write action into pending_github_actions.yaml (NEVER pushes automatically)."""
    ensure_github_hub_files(hub_dir)
    qpath = hub_dir / "pending_github_actions.yaml"
    data = _read_yaml(qpath)
    proposals = data.setdefault("proposals", [])
    prop_id = f"GH-{len(proposals) + 1:03d}"
    entry = {
        "id": prop_id,
        "action_type": action_type,  # create_issue | update_issue | comment_issue | git_push (manual-only)
        "title": title,
        "payload": payload,
        "rationale": rationale,
        "status": "awaiting_approval",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    proposals.append(entry)
    _write_yaml(qpath, data)
    return entry


def reject_github_proposal(hub_dir: Path, proposal_id: str) -> bool:
    qpath = hub_dir / "pending_github_actions.yaml"
    data = _read_yaml(qpath)
    for p in data.get("proposals", []):
        if isinstance(p, dict) and str(p.get("id")) == proposal_id:
            p["status"] = "rejected"
            p["reviewed_at"] = datetime.now(timezone.utc).isoformat()
            _write_yaml(qpath, data)
            return True
    return False


def normalize_proposal_action(target: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Normalize canonical & LLM-authored proposal fields (action_type/type, top-level body, issue targets)."""
    raw_type = str(target.get("action_type") or target.get("type") or "").strip().lower()
    action_type = ACTION_TYPE_ALIASES.get(raw_type, raw_type)

    raw_payload = target.get("payload")
    payload: dict[str, Any] = dict(raw_payload) if isinstance(raw_payload, dict) else {}

    # Lift common top-level fields if not already inside payload
    for key in (
        "title",
        "body",
        "description",
        "assignees",
        "assignee",
        "labels",
        "milestone",
        "due_on",
        "state",
        "issue_number",
        "issue_numbers",
        "commands",
        "command",
    ):
        if key not in payload and target.get(key) is not None:
            payload[key] = target[key]

    if "assignee" in payload and "assignees" not in payload:
        a = str(payload.get("assignee") or "").strip()
        if a:
            payload["assignees"] = [a]

    if raw_type == "close_issue" and "state" not in payload:
        payload["state"] = "closed"

    # Parse `target: "issue 111"` or `target: "issues 101, 102, 103"` if issue_number(s) omitted
    tgt_str = str(target.get("target") or "").strip()
    if tgt_str and "issue_number" not in payload and "issue_numbers" not in payload:
        if re.search(r"\bissues?\b", tgt_str, re.I) or re.fullmatch(r"#?\d+(?:\s*,\s*#?\d+)*", tgt_str):
            nums = [int(n) for n in re.findall(r"\d+", tgt_str)]
            if len(nums) == 1:
                payload["issue_number"] = nums[0]
            elif len(nums) > 1:
                payload["issue_numbers"] = nums

    return action_type, payload


def _has_unresolved_placeholder(obj: Any) -> str | None:
    if isinstance(obj, str):
        m = re.search(r"<[^>\n]{2,40}>", obj)
        if m and any(ch in m.group(0) for ch in ("待", "指定", "填入", "TBD", "TODO", "帳號")):
            return m.group(0)
        return None
    if isinstance(obj, dict):
        for v in obj.values():
            hit = _has_unresolved_placeholder(v)
            if hit:
                return hit
    elif isinstance(obj, list):
        for v in obj:
            hit = _has_unresolved_placeholder(v)
            if hit:
                return hit
    return None


def execute_approved_proposal(
    hub_dir: Path,
    proposal_id: str,
    *,
    explicit_approval: bool = False,
    token: str | None = None,
    project_root: Path | None = None,
) -> dict[str, Any]:
    """Execute a queued GitHub or approved local command action ONLY when explicit_approval=True. Never executes git push."""
    if not explicit_approval:
        raise PermissionError("STRICT GUARDRAIL: Action blocked — explicit user approval is required.")

    qpath = hub_dir / "pending_github_actions.yaml"
    data = _read_yaml(qpath)
    cfg = _read_yaml(hub_dir / "github.yaml")
    snap = _read_yaml(hub_dir / "github_snapshot.yaml")

    target = None
    for p in data.get("proposals", []):
        if isinstance(p, dict) and str(p.get("id")) == proposal_id:
            target = p
            break
    if target is None:
        raise KeyError(f"Proposal '{proposal_id}' not found.")
    if target.get("status") != "awaiting_approval":
        raise ValueError(f"Proposal '{proposal_id}' is not awaiting approval (status={target.get('status')}).")

    action_type, payload = normalize_proposal_action(target)
    # Absolute prohibition on automated git push
    if action_type == "git_push":
        target["status"] = "approved_manual_only"
        target["reviewed_at"] = datetime.now(timezone.utc).isoformat()
        _write_yaml(qpath, data)
        return {
            "ok": True,
            "executed": False,
            "message": "已核准為手動項目：系統嚴禁自動執行 git push，請由你在終端機親自確認並推送。",
        }

    if action_type not in ALLOWED_APPROVED_API_ACTIONS:
        raise ValueError(
            f"Unsupported or disallowed GitHub action_type: '{action_type}'. "
            f"Allowed: {', '.join(sorted(ALLOWED_APPROVED_API_ACTIONS))}."
        )

    placeholder = _has_unresolved_placeholder(payload)
    if placeholder:
        raise ValueError(f"提案內含尚未填入的佔位符 '{placeholder}'，請先填妥實際值後再核准執行。")

    # Execute approved local shell/git command (still strictly blocking `git push`!)
    if action_type == "local_command":
        cmd_raw = payload.get("commands") or payload.get("command") or ""
        if isinstance(cmd_raw, list):
            cmd_text = "\n".join(str(x) for x in cmd_raw if str(x).strip())
        else:
            cmd_text = str(cmd_raw).strip()
        if not cmd_text:
            raise ValueError("local_command 提案缺少 commands 內容。")
        if re.search(r"\bgit\s+push\b", cmd_text, re.I):
            target["status"] = "approved_manual_only"
            target["reviewed_at"] = datetime.now(timezone.utc).isoformat()
            _write_yaml(qpath, data)
            return {
                "ok": True,
                "executed": False,
                "message": "偵測到指令包含 `git push`：系統嚴禁自動推送，請由你在終端機親自執行。",
            }
        run_cwd = str((project_root or hub_dir.resolve().parent).resolve())
        proc = subprocess.run(
            ["/bin/zsh", "-lc", cmd_text],
            cwd=run_cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=300,
        )
        out = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
        target["status"] = "executed" if proc.returncode == 0 else "failed"
        target["reviewed_at"] = datetime.now(timezone.utc).isoformat()
        target["exit_code"] = proc.returncode
        target["command_output"] = out[:4000]
        _write_yaml(qpath, data)
        return {
            "ok": proc.returncode == 0,
            "executed": proc.returncode == 0,
            "exit_code": proc.returncode,
            "output": out[:4000],
            "error": out[:1000] if proc.returncode != 0 else "",
        }

    # Resolve target repo from proposal -> github.yaml -> github_snapshot.yaml -> proposal.target
    tgt_field = str(target.get("target") or "").strip()
    tgt_repo_guess = tgt_field if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", tgt_field) else ""
    repo = str(target.get("repo") or cfg.get("repo") or snap.get("repo") or tgt_repo_guess).strip()
    if not repo:
        raise ValueError("No GitHub repository configured in github.yaml or proposal.repo.")

    tok = resolve_github_token(token)
    if not tok:
        raise PermissionError("GITHUB_TOKEN (or `gh auth login`) is required to execute approved GitHub actions.")

    if action_type == "create_issue":
        res = _github_request(
            "POST",
            f"/repos/{repo}/issues",
            token=tok,
            body={
                "title": payload.get("title") or target.get("title") or "Untitled Issue",
                "body": payload.get("body", ""),
                "assignees": payload.get("assignees", []),
                "labels": payload.get("labels", []),
            },
        )
    elif action_type == "create_milestone":
        due_raw = str(payload.get("due_on") or "").strip()
        due_iso = f"{due_raw}T23:59:59Z" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", due_raw) else due_raw
        ms_body: dict[str, Any] = {
            "title": payload.get("title") or target.get("title") or "Milestone",
            "description": payload.get("description") or payload.get("body") or "",
        }
        if due_iso:
            ms_body["due_on"] = due_iso
        res = _github_request("POST", f"/repos/{repo}/milestones", token=tok, body=ms_body)
    elif action_type == "update_issue":
        nums: list[int] = []
        if payload.get("issue_numbers"):
            nums = [int(n) for n in payload["issue_numbers"]]
        elif payload.get("issue_number") is not None:
            nums = [int(payload["issue_number"])]
        if not nums:
            raise ValueError("update_issue requires payload.issue_number (or issue_numbers).")

        patch_body = {k: v for k, v in payload.items() if k in {"title", "body", "state", "assignees", "labels", "milestone"}}
        # Resolve milestone title string to numeric milestone ID if needed
        if isinstance(patch_body.get("milestone"), str) and not patch_body["milestone"].isdigit():
            ms_title = patch_body["milestone"].strip()
            ms_list = _github_request("GET", f"/repos/{repo}/milestones?state=all&per_page=50", token=tok)
            matched = next(
                (m.get("number") for m in (ms_list if isinstance(ms_list, list) else []) if str(m.get("title", "")).strip() == ms_title),
                None,
            )
            if matched is None:
                raise ValueError(f"GitHub Milestone '{ms_title}' 尚未建立，請先核准建立 Milestone。")
            patch_body["milestone"] = int(matched)
        elif isinstance(patch_body.get("milestone"), str) and patch_body["milestone"].isdigit():
            patch_body["milestone"] = int(patch_body["milestone"])

        last_res: dict[str, Any] = {}
        for num in nums:
            last_res = _github_request("PATCH", f"/repos/{repo}/issues/{num}", token=tok, body=patch_body)
        res = last_res
    elif action_type == "comment_issue":
        num = int(payload["issue_number"])
        res = _github_request(
            "POST",
            f"/repos/{repo}/issues/{num}/comments",
            token=tok,
            body={"body": payload.get("body", "")},
        )
    else:
        raise ValueError(f"Unsupported action_type: {action_type}")

    target["status"] = "executed"
    target["reviewed_at"] = datetime.now(timezone.utc).isoformat()
    target["result_url"] = res.get("html_url", "") if isinstance(res, dict) else ""
    _write_yaml(qpath, data)
    return {"ok": True, "executed": True, "result_url": target["result_url"]}
