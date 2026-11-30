"""Install / uninstall Skills-over-MCP bundles into agent CLIs (claude, codex, agy).

Each agent's own ``<cli> mcp add/remove`` command is used, so the agent manages its
own config file. Only servers named ``skillpack-<bundle>`` are ever touched.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable

SUPPORTED_MCP_AGENTS = ("claude", "codex", "agy")
SERVER_PREFIX = "skillpack-"
SRC_DIR = Path(__file__).resolve().parents[1]

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def server_name(bundle: str) -> str:
    return f"{SERVER_PREFIX}{bundle}"


def server_command(bundle: str, db: Path, packs_cfg: Path, bundles_cfg: Path) -> list[str]:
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
) -> dict[str, str]:
    """Remove (ignoring failure) then add ``skillpack-<bundle>`` in each agent."""
    name = server_name(bundle)
    cmd = server_command(bundle, db, packs_cfg, bundles_cfg)
    status: dict[str, str] = {}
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
) -> dict[str, str]:
    name = server_name(bundle)
    status: dict[str, str] = {}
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
