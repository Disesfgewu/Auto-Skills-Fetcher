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
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import paths

try:  # Python 3.11+
    import tomllib as _tomllib
except ImportError:  # pragma: no cover - Python 3.10: tomli (a dependency there)
    try:
        import tomli as _tomllib  # type: ignore[no-redef]
    except ImportError:  # no parser: TOML configs are never written (see _restore_toml)
        _tomllib = None  # type: ignore[assignment]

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

    An explicit bundles.yaml entry decides (``builtin: <key>``). A missing file, an empty / null
    document or ``bundles``, or a bundle not listed falls back to the builtin of the same name;
    an unreadable or structurally wrong file serves no builtin (the server reports the error).
    """
    doc: Any = None
    if bundles_cfg is not None:
        from .config_schema import load_yaml_file

        try:
            doc = load_yaml_file(Path(bundles_cfg).expanduser())
        except FileNotFoundError:
            doc = None
        except (OSError, ValueError):  # config_schema.ConfigReadError is a ValueError
            return None
    bundles = {} if doc is None else doc
    if isinstance(bundles, dict):
        bundles = {} if bundles.get("bundles") is None else bundles["bundles"]
    if not isinstance(bundles, dict):
        return None
    if bundle not in bundles:
        return BUILTIN_MODULES.get(bundle)
    entry = bundles[bundle]
    if not isinstance(entry, dict):
        return None
    key = entry.get("builtin")
    return BUILTIN_MODULES.get(str(key)) if key else None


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
    return (proc.stderr or "").strip() or (proc.stdout or "").strip() or f"exit code {proc.returncode}"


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


_TOML_WS = " \t"  # TOML whitespace; str.strip() would also eat U+0085, U+2028, VT, FF, ...
_BOM = "\ufeff"


def _lines(text: str) -> list[str]:
    """Split on newlines only (LF; a CRLF keeps its CR), keeping the line ends.

    TOML newlines are LF and CRLF. ``str.splitlines`` also splits on VT, FF, FS/GS/RS, U+0085,
    U+2028 and U+2029, which are legal inside TOML strings and comments: splitting there would
    turn string content into a "line" that may look like a header."""
    parts = text.split("\n")
    out = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        out.append(parts[-1])
    return out


def _read_text(path: Path) -> str:
    """UTF-8 text exactly as stored: no newline translation (``read_text`` turns CRLF and a
    lone CR into LF, which would rewrite the user's line ends and string contents)."""
    return path.read_bytes().decode("utf-8")


def _split_bom(text: str) -> tuple[str, str]:
    """(BOM or "", rest): TOML parsers reject a leading BOM, so it is set aside and kept."""
    return (_BOM, text[1:]) if text.startswith(_BOM) else ("", text)


_TOML_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
_TOML_BASIC_KEY = re.compile(r'"(?:[^"\\]|\\.)*"')
_TOML_LITERAL_KEY = re.compile(r"'[^']*'")
_TOML_ESCAPES = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}
_TOML_HEX = re.compile(r"[0-9A-Fa-f]+")


def _toml_basic_key(raw: str) -> str | None:
    """Decode a TOML 1.0 basic-string key (with its quotes); None if it has an escape TOML 1.0
    does not define (``\\x``, ``\\e``, short or invalid ``\\u``/``\\U``, surrogates)."""
    out: list[str] = []
    i, end = 1, len(raw) - 1
    while i < end:
        c = raw[i]
        if c != "\\":
            out.append(c)
            i += 1
            continue
        e = raw[i + 1]
        if e in _TOML_ESCAPES:
            out.append(_TOML_ESCAPES[e])
            i += 2
            continue
        if e not in "uU":
            return None
        n = 4 if e == "u" else 8
        digits = raw[i + 2:i + 2 + n]
        if len(digits) != n or not _TOML_HEX.fullmatch(digits):
            return None
        cp = int(digits, 16)
        if cp > 0x10FFFF or 0xD800 <= cp <= 0xDFFF:
            return None
        out.append(chr(cp))
        i += 2 + n
    return "".join(out)


def _toml_header_key(line: str) -> tuple[bool, list[str]] | None:
    """Parse a ``[a."b".'c']`` / ``[[a.b]]`` header line into (is_array, key parts), else None.

    Honors quoted keys (which may contain ``.``, ``[`` or ``]``) and a trailing comment; any
    other line (values, continuation lines of multi-line arrays) is not a header."""
    text = line.rstrip("\r\n").strip(_TOML_WS)
    is_array = text.startswith("[[")
    if not text.startswith("["):
        return None
    i = 2 if is_array else 1
    parts: list[str] = []
    while True:
        while i < len(text) and text[i] in _TOML_WS:
            i += 1
        for rx in (_TOML_BARE_KEY, _TOML_BASIC_KEY, _TOML_LITERAL_KEY):
            m = rx.match(text, i)
            if m:
                break
        else:
            return None
        raw = m.group(0)
        if raw[0] == '"':
            key = _toml_basic_key(raw)
            if key is None:
                return None
            parts.append(key)
        else:
            parts.append(raw.strip("'"))
        i = m.end()
        while i < len(text) and text[i] in _TOML_WS:
            i += 1
        if text.startswith(".", i):
            i += 1
            continue
        close = "]]" if is_array else "]"
        if not text.startswith(close, i):
            return None
        tail = text[i + len(close):].strip(_TOML_WS)
        if tail and not tail.startswith("#"):
            return None
        return is_array, parts


def _toml_scan_line(line: str, ml: str | None, depth: int) -> tuple[str | None, int]:
    """Advance the lexical state (open multi-line string delimiter, bracket depth) over a
    non-header line: skips strings and comments, counts ``[``/``{`` nesting of values."""
    i, n = 0, len(line)
    while i < n:
        if ml is not None:
            c = line[i]
            if ml == '"""' and c == "\\":
                i += 2
                continue
            if line.startswith(ml, i):
                # A closing delimiter may be preceded by up to two quotes of the content.
                j = i
                while j < n and line[j] in ml:  # ml is three identical quotes
                    j += 1
                i, ml = j, None
                continue
            i += 1
            continue
        c = line[i]
        if c == "#":
            break
        if line.startswith('"""', i) or line.startswith("'''", i):
            ml, i = line[i:i + 3], i + 3
            continue
        if c in "\"'":
            i += 1
            while i < n and line[i] != c:
                i += 2 if c == '"' and line[i] == "\\" else 1
            i += 1
            continue
        if c in "[{":
            depth += 1
        elif c in "]}":
            depth = max(depth - 1, 0)
        i += 1
    return ml, depth


def _toml_split(text: str, match: Callable[[str], bool]) -> tuple[str, str]:
    """Split TOML text into (rest, removed) where removed holds ``[mcp_servers.<n>...]`` tables for
    which ``match(n)`` is true. Text-level so the user's formatting and comments are preserved.

    A line is a header only outside multi-line strings and outside multi-line arrays / inline
    tables, so header-looking text inside values never splits a table. A ``[`` line there that is
    not a header it can decode raises ValueError: guessing could move the user's table. Comment
    lines that end a removed table belong to whatever follows (we never write comments), so they
    stay in rest."""
    kept: list[str] = []
    removed: list[str] = []
    pending: list[str] = []  # blank / comment lines at the end of a removed table so far
    in_removed = False
    ml: str | None = None
    depth = 0

    def flush() -> None:
        first = next((i for i, ln in enumerate(pending) if ln.lstrip(_TOML_WS).startswith("#")), len(pending))
        removed.extend(pending[:first])
        kept.extend(pending[first:])
        pending.clear()

    for line in _lines(text):
        top = ml is None and depth == 0
        header = _toml_header_key(line) if top else None
        if header is None and top and line.lstrip(_TOML_WS).startswith("["):
            raise ValueError(f"無法解析 TOML 表頭 {line.strip()}；為避免刪除使用者內容，未變更檔案")
        if header is not None:
            # Every header (table or array of tables) ends the previous table.
            flush()
            key = header[1]
            in_removed = len(key) > 1 and key[0] == "mcp_servers" and match(key[1])
            (removed if in_removed else kept).append(line)
            continue
        ml, depth = _toml_scan_line(line, ml, depth)
        if not in_removed:
            kept.append(line)
        elif top and (line.strip(_TOML_WS + "\r\n") == "" or line.lstrip(_TOML_WS).startswith("#")):
            pending.append(line)
        else:
            removed.extend(pending)
            pending.clear()
            removed.append(line)
    flush()
    return "".join(kept), "".join(removed)


def _toml_load(text: str, what: str) -> dict[str, Any]:
    """Parse TOML or raise ValueError (never write a config the agent can't read)."""
    try:
        return _tomllib.loads(text)
    except _tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{what} is not valid TOML ({exc}); left unchanged") from exc


def _toml_parts(doc: dict[str, Any]) -> tuple[str, str]:
    """(everything except our servers, our servers) of a parsed config, canonicalized so table
    order and nan compare equal."""
    others = dict(doc)
    ours: dict[str, Any] = {}
    servers = others.get("mcp_servers")
    if isinstance(servers, dict):
        ours = {k: v for k, v in servers.items() if _is_ours(k)}
        kept = {k: v for k, v in servers.items() if not _is_ours(k)}
        if kept:
            others["mcp_servers"] = kept
        else:
            del others["mcp_servers"]

    def canon(value: Any) -> str:
        return json.dumps(value, sort_keys=True, default=repr)

    return canon(others), canon(ours)


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_key(key: str) -> str:
    """A TOML key: bare when it can be, else a quoted basic string (a bundle named ``a.b`` must
    not become the nested table ``skillpack-a`` / ``b``)."""
    return key if _TOML_BARE_KEY.fullmatch(key) else _toml_str(key)


def _toml_block(name: str, cmd: list[str], env: dict[str, str]) -> str:
    name = _toml_key(name)
    lines = [
        f"[mcp_servers.{name}]",
        f"command = {_toml_str(cmd[0])}",
        "args = [" + ", ".join(_toml_str(a) for a in cmd[1:]) + "]",
    ]
    if env:
        lines += ["", f"[mcp_servers.{name}.env]"] + [f"{_toml_key(k)} = {_toml_str(v)}" for k, v in env.items()]
    return "\n".join(lines) + "\n"


def _toml_append(text: str, block: str, nl: str = "\n") -> str:
    """``text`` + a blank line + ``block``; ``nl`` is the newline written between them."""
    if not text.strip():
        return block
    return text.rstrip("\r\n" if nl == "\r\n" else "\n") + nl + nl + block


def _newline_style(text: str) -> str:
    """CRLF when most of the file's line ends are CRLF, else LF."""
    crlf = text.count("\r\n")
    return "\r\n" if crlf and crlf * 2 > text.count("\n") else "\n"


def _json_fragment(servers: dict[str, Any]) -> str:
    return json.dumps(servers, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _read_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))  # tolerate a BOM
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data


def _json_servers(data: dict[str, Any], path: Path | str) -> dict[str, Any]:
    """``mcpServers`` of a JSON config (absent / null -> {}); ValueError if it is not an object."""
    servers = data.get("mcpServers")
    if servers is None:
        return {}
    if not isinstance(servers, dict):
        raise ValueError(f"{path}: mcpServers is not a JSON object")
    return dict(servers)


def _diff(before: str, after: str, label: str) -> str:
    if before == after:
        return NO_CHANGE
    return "".join(
        difflib.unified_diff(
            _lines(before), _lines(after),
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
                before = _read_text(cfg.path)
                bom, body = _split_bom(before)
                rest, existing = _toml_split(body, lambda n: n == name)
                block = _toml_block(name, cmd, env)
                # Re-installing an identical entry changes nothing (even if user tables follow it);
                # line ends do not count (an entry saved with CRLF is the same entry).
                if existing.replace("\r\n", "\n").strip() == block.strip():
                    after = before
                else:
                    nl = _newline_style(body)
                    after = bom + _toml_append(rest, block.replace("\n", nl), nl)
            else:
                servers = _json_servers(_read_json(cfg.path), cfg.path)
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
    try:
        for agent in agents:
            cfg = config_file(agent, scope, home)
            if not _exists(cfg.path):
                manifest["absent"][agent] = {"source": str(cfg.path), "kind": cfg.kind}
                continue
            rel = f"{agent}/{cfg.path.name}"
            (dest / agent).mkdir(exist_ok=True)  # dest exists; an agent may be listed twice
            shutil.copy2(cfg.path, dest / rel)
            manifest["files"][agent] = {"source": str(cfg.path), "backup": rel, "kind": cfg.kind}
        text = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
        (dest / "manifest.json").write_text(text, encoding="utf-8")
    except BaseException:
        # A failed backup leaves no partial directory behind (it would hold config copies).
        shutil.rmtree(dest, ignore_errors=True)
        raise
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
        if mf.is_file():  # implies d is a directory
            try:
                data = json.loads(mf.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or not isinstance(data.get("files", {}), dict):
                continue  # valid JSON but not a manifest
            out.append({"ts": d.name, "agents": sorted(data.get("files", {})), "created_at": data.get("created_at")})
    return out


def _atomic_write(path: Path, text: str) -> None:
    # Write through a symlink (e.g. ~/.claude.json linked into a dotfiles repo) instead of
    # replacing the link with a regular file.
    #
    # The temp file is created 0600 in the same directory (mkstemp), so the config's content is
    # never world-readable, even transiently; it gets the original file's mode just before the
    # replace (a new config stays 0600). On any failure (write, fsync, chmod, replace, or an
    # interrupt) the temp file is removed and the original is untouched; a failing cleanup
    # never masks the original error.
    path = Path(os.path.realpath(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8")  # bytes: no newline translation on any platform
    try:
        mode: int | None = stat.S_IMODE(os.stat(path).st_mode)
    except FileNotFoundError:
        mode = None
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".skillpack-tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp, mode)  # keep e.g. 0600 on ~/.claude.json
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _exists(path: Path) -> bool:
    """Whether a config exists. Unlike ``is_file()`` (which says False for any problem), only a
    missing file is absent: a directory counts as existing (reading it then fails loudly), and a
    stat error such as PermissionError is raised."""
    try:
        os.stat(path)
    except FileNotFoundError:  # only "no such file" is absent; any other OSError is an error
        return False
    return True


def _is_ours(name: str) -> bool:
    return name.startswith(SERVER_PREFIX)


def _restore_json(current_path: Path, backup_servers: dict[str, Any]) -> None:
    data = _read_json(current_path) if _exists(current_path) else {}
    servers = {k: v for k, v in _json_servers(data, current_path).items() if not _is_ours(k)}
    servers.update({k: v for k, v in backup_servers.items() if _is_ours(k)})
    data["mcpServers"] = servers
    _atomic_write(current_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _restore_toml(current_path: Path, backup_text: str) -> None:
    if _tomllib is None:
        raise ValueError(
            f"找不到 TOML 解析器（需要 Python 3.11 以上或安裝 tomli），無法驗證還原結果；未變更 {current_path}"
        )
    bom, current = _split_bom(_read_text(current_path) if _exists(current_path) else "")
    backup_text = _split_bom(backup_text)[1]
    rest, _ = _toml_split(current, _is_ours)
    _, ours = _toml_split(backup_text, _is_ours)
    restored = _toml_append(rest, ours) if ours else rest
    got_others, got_ours = _toml_parts(_toml_load(restored, f"restored {current_path}"))
    want_others, _ = _toml_parts(_toml_load(current, str(current_path)))
    _, want_ours = _toml_parts(_toml_load(backup_text, "backup"))
    if got_others != want_others or got_ours != want_ours:
        raise ValueError(
            f"還原結果與預期不符（skillpack 項目可能以行內表格或點分鍵寫成）；未變更 {current_path}"
        )
    _atomic_write(current_path, bom + restored)


def _read_manifest(path: Path) -> dict[str, Any]:
    """A backup manifest, validated: ValueError (never a TypeError / KeyError) if it is corrupt.
    ``backup`` must be a plain relative path inside the backup directory."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"backup manifest {path} is not valid JSON ({exc})") from exc
    except OSError as exc:  # e.g. a directory or no permission (missing: checked by the caller)
        raise ValueError(f"backup manifest {path} cannot be read ({exc.strerror or exc})") from exc
    bad = f"backup manifest {path} is corrupt"
    if not isinstance(data, dict):
        raise ValueError(bad)
    out: dict[str, Any] = {}
    for section, needs_backup in (("files", True), ("absent", False)):
        entries = data.get(section, {})
        if not isinstance(entries, dict):
            raise ValueError(f"{bad}: '{section}' is not an object")
        for agent, info in entries.items():
            ok = (
                isinstance(info, dict)
                and isinstance(info.get("source"), str) and info["source"] != ""
                and info.get("kind", "json") in ("json", "toml")  # older manifests: no kind = json
            )
            if ok and needs_backup:
                rel = info.get("backup")
                ok = (
                    isinstance(rel, str) and rel != "" and not Path(rel).is_absolute()
                    and ".." not in Path(rel).parts
                )
            if not ok:
                raise ValueError(f"{bad}: entry '{agent}' in '{section}'")
        out[section] = entries
    return out


def rollback(ts: str) -> dict[str, str]:
    """Restore ``skillpack-*`` MCP entries of each agent config to the state saved in backup ``ts``.

    Other servers and settings are left as they are now. Agents whose config did not exist at
    backup time get their ``skillpack-*`` entries removed.
    """
    if not ts or Path(ts).name != ts or ts in {".", ".."}:
        raise ValueError(f"Invalid backup id '{ts}'")
    dest = paths.backups_dir() / ts
    manifest_path = dest / "manifest.json"
    try:
        found = _exists(manifest_path)
    except OSError as exc:
        raise ValueError(f"backup manifest {manifest_path} cannot be read ({exc.strerror or exc})") from exc
    if not found:
        raise FileNotFoundError(f"Backup '{ts}' not found under {paths.backups_dir()}")
    manifest = _read_manifest(manifest_path)
    status: dict[str, str] = {}
    for agent, info in manifest["files"].items():
        current = Path(info["source"])
        backup_file = dest / info["backup"]
        try:
            if info.get("kind") == "toml":
                _restore_toml(current, _read_text(backup_file))
            else:
                _restore_json(current, _json_servers(_read_json(backup_file), backup_file))
        except (OSError, ValueError) as exc:
            status[agent] = f"failed: {exc}"
            continue
        status[agent] = "restored"
    for agent, info in manifest["absent"].items():
        current = Path(info["source"])
        try:
            if not _exists(current):
                status[agent] = "unchanged (no config before or now)"
                continue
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
    themselves (anything at the destination the lockfile does not manage) are never overwritten; folders/lockfile about to be
    replaced are first copied to ``<backup_dir>/claude-native/``. Names that are unsafe as a
    directory name or would resolve outside the skills root are skipped (``skipped_unsafe``).
    """
    from .pack_manager import PackManager

    target = native_skills_dir(scope, home)
    mgr = PackManager(target)
    # Anything already at the destination that our lockfile does not manage is the user's,
    # whatever its name (hidden, or a case variant on a case-insensitive file system).
    managed = set(mgr.read_lock().get("skills", {}))
    payloads = []
    skipped: list[str] = []
    unsafe: list[str] = []
    for s in skills:
        try:
            dest = mgr.skill_dir(s.name)  # name check + containment in the skills root
        except ValueError as exc:
            unsafe.append(str(exc))
            continue
        if os.path.lexists(dest) and s.name not in managed:
            skipped.append(s.name)
            continue
        id_parts = s.skill_id.split(":", 1)  # "<repo>:<path>"; the path may itself contain ':'
        payloads.append({
            "name": s.name,
            "description": s.description,
            "raw_content": s.raw_content,
            "bundle_dir": str(s.files_dir),
            "repo": id_parts[0],
            "path": id_parts[-1],
        })
    native_backup = Path(backup_dir) / "claude-native"
    to_backup = [mgr.skill_dir(p["name"]) for p in payloads if mgr.skill_dir(p["name"]).is_dir()]
    if payloads and mgr.lock_path.is_file():  # the lockfile changes only when something is assembled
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
        "skipped_unsafe": unsafe,  # names refused by safe_skill_dirname / containment (with reason)
        "backup": str(native_backup) if to_backup else "",
    }
