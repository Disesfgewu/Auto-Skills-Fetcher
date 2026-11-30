"""Install / uninstall Skills-over-MCP bundles into agent CLIs (claude, codex, agy, gemini).

Each agent's own ``<cli> mcp add/remove`` command is used, so the agent manages its
own config file. Only servers named ``skillpack-<bundle>`` are ever touched.

Before any install/uninstall the agents' MCP config files are copied to
``skillpack_home()/backups/<ts>/``; ``rollback(ts)`` restores only the ``skillpack-*``
entries from such a backup, leaving every other setting as it is now.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import paths

SUPPORTED_MCP_AGENTS = ("claude", "codex", "agy", "gemini")
MANAGED_BY_CLI = "由 agent CLI 管理"
NO_CHANGE = "（無變更）"
SERVER_PREFIX = "skillpack-"
SRC_DIR = Path(__file__).resolve().parents[1]

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def server_name(bundle: str) -> str:
    return f"{SERVER_PREFIX}{bundle}"


# Bundles served by a built-in module instead of `mcp_server` (bundles.yaml: `<name>: {builtin: <key>}`).
BUILTIN_MODULES = {"verify": "auto_skills_fetcher.verify.mcp_verify"}


def builtin_module(bundle: str, bundles_cfg: Path | None = None) -> str | None:
    """Module serving ``bundle`` if it is a builtin bundle, else None.

    An explicit bundles.yaml entry decides (``builtin: <key>``); a bundle missing from the
    file falls back to the builtin of the same name.
    """
    entry: Any = None
    if bundles_cfg is not None:
        try:
            import yaml

            doc = yaml.safe_load(Path(bundles_cfg).expanduser().read_text(encoding="utf-8")) or {}
            entry = (doc.get("bundles") or {}).get(bundle)
        except (OSError, ValueError, AttributeError):
            entry = None
    if isinstance(entry, dict):
        key = entry.get("builtin")
        return BUILTIN_MODULES.get(str(key)) if key else None
    return BUILTIN_MODULES.get(bundle)


def server_command(bundle: str, db: Path, packs_cfg: Path, bundles_cfg: Path) -> list[str]:
    module = builtin_module(bundle, bundles_cfg)
    if module:
        # Builtin servers use their working directory (the agent's project) as root.
        return [sys.executable, "-m", module]
    return [
        sys.executable,
        "-m",
        "auto_skills_fetcher.mcp_server",
        "--bundle",
        bundle,
        "--db",
        str(Path(db).expanduser().resolve()),
        "--packs-config",
        str(Path(packs_cfg).expanduser().resolve()),
        "--bundles-config",
        str(Path(bundles_cfg).expanduser().resolve()),
    ]


def server_env() -> dict[str, str]:
    """Env passed to the server so the package imports even without `pip install -e .`."""
    return {"PYTHONPATH": str(SRC_DIR)}


def _check_agent(agent: str) -> None:
    if agent not in SUPPORTED_MCP_AGENTS:
        raise ValueError(f"Unsupported agent '{agent}'. Choose from: {', '.join(SUPPORTED_MCP_AGENTS)}")


def build_add_command(
    agent: str, name: str, cmd: list[str], scope: str, env: dict[str, str] | None = None
) -> list[str]:
    _check_agent(agent)
    env_pairs = [f"{k}={v}" for k, v in (env or {}).items()]
    if agent == "gemini":
        # `gemini mcp add [-e K=V]... -s <scope> <name> <cmd> [args...]` (yargs; -e may be an array
        # option, so a scalar option follows it before <name>; `--` keeps dash args positional).
        out = ["gemini", "mcp", "add"]
        for pair in env_pairs:
            out += ["-e", pair]
        out += ["-s", scope, name, "--", *cmd]
        return out
    if agent == "claude":
        # `-e` is variadic in claude's CLI, so it must come before another option, not before <name>.
        out = ["claude", "mcp", "add"]
        for pair in env_pairs:
            out += ["-e", pair]
        out += ["--scope", scope, name, "--", *cmd]
        return out
    # codex and agy have no scope flag (always user/global config); flags must precede <name>.
    out = [agent, "mcp", "add"]
    for pair in env_pairs:
        out += ["--env", pair]
    out += [name, "--", *cmd]
    return out


def build_remove_command(agent: str, name: str, scope: str) -> list[str]:
    _check_agent(agent)
    if agent == "claude":
        return ["claude", "mcp", "remove", "--scope", scope, name]
    if agent == "gemini":
        return ["gemini", "mcp", "remove", "-s", scope, name]
    return [agent, "mcp", "remove", name]


def expand_agents(agent: str) -> list[str]:
    if agent == "all":
        return list(SUPPORTED_MCP_AGENTS)
    _check_agent(agent)
    return [agent]


def _run(runner: Runner, cmd: list[str]) -> "subprocess.CompletedProcess[str]":
    return runner(cmd, capture_output=True, text=True, check=False)


def _err(proc: "subprocess.CompletedProcess[str]") -> str:
    return ((proc.stderr or "") or (proc.stdout or "")).strip() or f"exit code {proc.returncode}"


def install(
    bundle: str,
    agents: list[str],
    scope: str,
    runner: Runner = subprocess.run,
    *,
    db: Path,
    packs_cfg: Path,
    bundles_cfg: Path,
    backup_info: dict[str, str] | None = None,
) -> dict[str, str]:
    """Back up agent configs, then remove (ignoring failure) and add ``skillpack-<bundle>``."""
    name = server_name(bundle)
    cmd = server_command(bundle, db, packs_cfg, bundles_cfg)
    status = _backup_or_fail(agents, scope, backup_info)
    if status:
        return status
    for agent in agents:
        _check_agent(agent)
        if shutil.which(agent) is None:
            status[agent] = f"skipped: '{agent}' CLI not found on PATH"
            continue
        try:
            _run(runner, build_remove_command(agent, name, scope))  # idempotent re-install
            proc = _run(runner, build_add_command(agent, name, cmd, scope, env=server_env()))
        except OSError as exc:
            status[agent] = f"failed: {exc}"
            continue
        status[agent] = "installed" if proc.returncode == 0 else f"failed: {_err(proc)}"
    return status


def uninstall(
    bundle: str,
    agents: list[str],
    scope: str,
    runner: Runner = subprocess.run,
    *,
    backup_info: dict[str, str] | None = None,
) -> dict[str, str]:
    name = server_name(bundle)
    status = _backup_or_fail(agents, scope, backup_info)
    if status:
        return status
    for agent in agents:
        _check_agent(agent)
        if shutil.which(agent) is None:
            status[agent] = f"skipped: '{agent}' CLI not found on PATH"
            continue
        try:
            proc = _run(runner, build_remove_command(agent, name, scope))
        except OSError as exc:
            status[agent] = f"failed: {exc}"
            continue
        status[agent] = "removed" if proc.returncode == 0 else f"failed: {_err(proc)}"
    return status


# --------------------------------------------------------------------------- config files


@dataclass(frozen=True)
class ConfigFile:
    agent: str
    path: Path
    kind: str  # "json" (mcpServers object) | "toml" (codex [mcp_servers.<name>] tables)


def config_file(agent: str, scope: str = "user", home: Path | None = None) -> ConfigFile:
    """Where each agent's CLI stores the MCP server we add (confirmed against local installs)."""
    _check_agent(agent)
    home = Path(home) if home is not None else paths.user_home()
    if agent == "claude":
        # `claude mcp add --scope user` -> top-level mcpServers in ~/.claude.json; project -> ./.mcp.json
        path = Path.cwd() / ".mcp.json" if scope == "project" else home / ".claude.json"
        return ConfigFile(agent, path, "json")
    if agent == "codex":
        return ConfigFile(agent, home / ".codex" / "config.toml", "toml")
    if agent == "agy":
        return ConfigFile(agent, home / ".gemini" / "config" / "mcp_config.json", "json")
    path = Path.cwd() / ".gemini" / "settings.json" if scope == "project" else home / ".gemini" / "settings.json"
    return ConfigFile(agent, path, "json")


def _expected_entry(agent: str, cmd: list[str], env: dict[str, str]) -> dict[str, Any]:
    entry: dict[str, Any] = {"command": cmd[0], "args": cmd[1:], "env": dict(env)}
    if agent == "claude":
        entry = {"type": "stdio", **entry}
    if agent == "agy":
        entry["disabled"] = False
    return entry


_TOML_HEADER = re.compile(r"^\s*\[\s*([^\[\]]+?)\s*\]\s*(#.*)?$")
_TOML_SERVER = re.compile(r'^mcp_servers\.(?:"([^"]+)"|([A-Za-z0-9_-]+))(?:\..*)?$')


def _toml_split(text: str, match: Callable[[str], bool]) -> tuple[str, str]:
    """Split TOML text into (rest, removed) where removed holds ``[mcp_servers.<n>...]`` tables for
    which ``match(n)`` is true. Text-level so the user's formatting and comments are preserved."""
    kept: list[str] = []
    removed: list[str] = []
    in_removed = False
    for line in text.splitlines(keepends=True):
        header = _TOML_HEADER.match(line)
        if header and not line.lstrip().startswith("[["):
            server = _TOML_SERVER.match(header.group(1))
            in_removed = bool(server and match(server.group(1) or server.group(2)))
        (removed if in_removed else kept).append(line)
    return "".join(kept), "".join(removed)


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_block(name: str, cmd: list[str], env: dict[str, str]) -> str:
    lines = [
        f"[mcp_servers.{name}]",
        f"command = {_toml_str(cmd[0])}",
        "args = [" + ", ".join(_toml_str(a) for a in cmd[1:]) + "]",
    ]
    if env:
        lines += ["", f"[mcp_servers.{name}.env]"] + [f"{k} = {_toml_str(v)}" for k, v in env.items()]
    return "\n".join(lines) + "\n"


def _toml_append(text: str, block: str) -> str:
    if not text.strip():
        return block
    return text.rstrip("\n") + "\n\n" + block


def _json_fragment(servers: dict[str, Any]) -> str:
    return json.dumps(servers, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _read_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data


def _diff(before: str, after: str, label: str) -> str:
    if before == after:
        return NO_CHANGE
    return "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True), after.splitlines(keepends=True),
            fromfile=f"{label} (before)", tofile=f"{label} (after)",
        )
    )


def plan_install(
    bundle: str,
    agents: list[str],
    scope: str = "user",
    *,
    db: Path,
    packs_cfg: Path,
    bundles_cfg: Path,
    home: Path | None = None,
) -> dict[str, dict[str, str]]:
    """Preview what ``install`` would change: ``{agent: {"path", "before", "after", "diff"}}``.

    claude/agy/gemini show only the ``mcpServers`` fragment (``~/.claude.json`` holds much more);
    codex shows ``config.toml``. Unreadable or missing configs report ``MANAGED_BY_CLI``.
    """
    name = server_name(bundle)
    cmd = server_command(bundle, db, packs_cfg, bundles_cfg)
    env = server_env()
    plan: dict[str, dict[str, str]] = {}
    for agent in agents:
        cfg = config_file(agent, scope, home)
        entry = {"path": str(cfg.path), "before": "", "after": "", "diff": MANAGED_BY_CLI}
        try:
            if cfg.kind == "toml":
                before = cfg.path.read_text(encoding="utf-8")
                rest, _ = _toml_split(before, lambda n: n == name)
                after = _toml_append(rest, _toml_block(name, cmd, env))
            else:
                servers = dict(_read_json(cfg.path).get("mcpServers") or {})
                before = _json_fragment(servers)
                servers[name] = _expected_entry(agent, cmd, env)
                after = _json_fragment(servers)
        except (OSError, ValueError):
            plan[agent] = entry
            continue
        entry.update(before=before, after=after, diff=_diff(before, after, str(cfg.path)))
        plan[agent] = entry
    return plan


# --------------------------------------------------------------------------- backup / rollback


def backup_configs(agents: list[str], scope: str = "user", home: Path | None = None) -> Path:
    """Copy each agent's MCP config into ``skillpack_home()/backups/<ts>/``; returns that dir."""
    root = paths.backups_dir()
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    dest = root / ts
    n = 1
    while dest.exists():
        dest = root / f"{ts}-{n}"
        n += 1
    dest.mkdir(parents=True)
    manifest: dict[str, Any] = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "scope": scope,
        "files": {},
        "absent": {},
    }
    for agent in agents:
        cfg = config_file(agent, scope, home)
        if not cfg.path.is_file():
            manifest["absent"][agent] = {"source": str(cfg.path), "kind": cfg.kind}
            continue
        rel = f"{agent}/{cfg.path.name}"
        (dest / agent).mkdir(parents=True, exist_ok=True)
        shutil.copy2(cfg.path, dest / rel)
        manifest["files"][agent] = {"source": str(cfg.path), "backup": rel, "kind": cfg.kind}
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return dest


def _backup_or_fail(agents: list[str], scope: str, backup_info: dict[str, str] | None) -> dict[str, str]:
    """Run the mandatory backup. Returns {} on success, else a failed status for every agent."""
    for agent in agents:
        _check_agent(agent)
    try:
        dest = backup_configs(agents, scope)
    except OSError as exc:
        return {agent: f"failed: backup failed, nothing changed ({exc})" for agent in agents}
    if backup_info is not None:
        backup_info.update(ts=dest.name, dir=str(dest))
    return {}


def list_backups() -> list[dict[str, Any]]:
    root = paths.backups_dir()
    out: list[dict[str, Any]] = []
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        mf = d / "manifest.json"
        if d.is_dir() and mf.is_file():
            try:
                data = json.loads(mf.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            out.append({"ts": d.name, "agents": sorted(data.get("files", {})), "created_at": data.get("created_at")})
    return out


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".skillpack-tmp")
    tmp.write_text(text, encoding="utf-8")
    if path.exists():
        shutil.copymode(path, tmp)  # keep e.g. 0600 on ~/.claude.json
    os.replace(tmp, path)


def _is_ours(name: str) -> bool:
    return name.startswith(SERVER_PREFIX)


def _restore_json(current_path: Path, backup_servers: dict[str, Any]) -> None:
    data = _read_json(current_path) if current_path.is_file() else {}
    servers = {k: v for k, v in dict(data.get("mcpServers") or {}).items() if not _is_ours(k)}
    servers.update({k: v for k, v in backup_servers.items() if _is_ours(k)})
    data["mcpServers"] = servers
    _atomic_write(current_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _restore_toml(current_path: Path, backup_text: str) -> None:
    current = current_path.read_text(encoding="utf-8") if current_path.is_file() else ""
    rest, _ = _toml_split(current, _is_ours)
    _, ours = _toml_split(backup_text, _is_ours)
    _atomic_write(current_path, _toml_append(rest, ours) if ours else rest)


def rollback(ts: str) -> dict[str, str]:
    """Restore ``skillpack-*`` MCP entries of each agent config to the state saved in backup ``ts``.

    Other servers and settings are left as they are now. Agents whose config did not exist at
    backup time get their ``skillpack-*`` entries removed.
    """
    if not ts or Path(ts).name != ts or ts in {".", ".."}:
        raise ValueError(f"Invalid backup id '{ts}'")
    dest = paths.backups_dir() / ts
    manifest_path = dest / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Backup '{ts}' not found under {paths.backups_dir()}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    status: dict[str, str] = {}
    for agent, info in manifest.get("files", {}).items():
        current = Path(info["source"])
        backup_file = dest / info["backup"]
        try:
            if info.get("kind") == "toml":
                _restore_toml(current, backup_file.read_text(encoding="utf-8"))
            else:
                _restore_json(current, dict(_read_json(backup_file).get("mcpServers") or {}))
        except (OSError, ValueError) as exc:
            status[agent] = f"failed: {exc}"
            continue
        status[agent] = "restored"
    for agent, info in manifest.get("absent", {}).items():
        current = Path(info["source"])
        if not current.is_file():
            status[agent] = "unchanged (no config before or now)"
            continue
        try:
            if info.get("kind") == "toml":
                _restore_toml(current, "")
            else:
                _restore_json(current, {})
        except (OSError, ValueError) as exc:
            status[agent] = f"failed: {exc}"
            continue
        status[agent] = "restored (removed skillpack entries)"
    return status


# --------------------------------------------------------------------------- claude native skills


def native_skills_dir(scope: str = "user", home: Path | None = None) -> Path:
    if scope == "project":
        return Path.cwd() / ".claude" / "skills"
    return (Path(home) if home is not None else paths.user_home()) / ".claude" / "skills"


def install_native_claude(
    bundle: str,
    skills: list[Any],
    backup_dir: Path,
    scope: str = "user",
    home: Path | None = None,
) -> dict[str, Any]:
    """Copy bundle skills (``mcp_server.BundleSkill``) into Claude's native skills dir.

    Uses ``PackManager.assemble`` (lockfile-managed). Skill folders the user created
    themselves are never overwritten; folders/lockfile about to be replaced are first
    copied to ``<backup_dir>/claude-native/``.
    """
    from .pack_manager import PackManager

    target = native_skills_dir(scope, home)
    mgr = PackManager(target)
    unmanaged = set(mgr.list_unmanaged_skills())
    payloads = []
    skipped: list[str] = []
    for s in skills:
        if s.name in unmanaged:
            skipped.append(s.name)
            continue
        payloads.append({
            "name": s.name,
            "description": s.description,
            "raw_content": s.raw_content,
            "bundle_dir": str(s.files_dir),
            "repo": s.skill_id.split(":", 1)[0],
            "path": s.skill_id.split(":", 1)[-1],
        })
    native_backup = Path(backup_dir) / "claude-native"
    to_backup = [target / p["name"] for p in payloads if (target / p["name"]).is_dir()]
    if mgr.lock_path.is_file():
        to_backup.append(mgr.lock_path)
    for src in to_backup:
        native_backup.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, native_backup / src.name)
        else:
            shutil.copy2(src, native_backup / src.name)
    if payloads:
        mgr.assemble(f"bundle:{bundle}", payloads)
    return {
        "target": str(target),
        "installed": [p["name"] for p in payloads],
        "skipped_unmanaged": skipped,
        "backup": str(native_backup) if to_backup else "",
    }
