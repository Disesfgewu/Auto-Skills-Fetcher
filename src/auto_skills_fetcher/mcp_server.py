"""Skills-over-MCP stdio server.

Exposes registry skills of a bundle (see config/bundles.yaml) as MCP tools and
resources. stdout is reserved for the MCP protocol; all logs go to stderr.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .pack_manager import bundle_cache_dir, resolve_pack_skills
from .paths import default_bundles_cfg, default_db

PACKAGE_ROOT = Path(__file__).resolve().parents[2]
MAX_FILE_BYTES = 512_000


def _default_path(rel_path: str) -> Path:
    local = Path(rel_path)
    if local.exists():
        return local.resolve()
    return PACKAGE_ROOT / rel_path


def _log(msg: str) -> None:
    print(f"[skillpack-mcp] {msg}", file=sys.stderr, flush=True)


@dataclass
class BundleSkill:
    name: str
    description: str
    skill_id: str
    raw_content: str
    files_dir: Path
    tree_hash: str = ""
    pending_update: bool = False


def load_yaml(path: Path) -> dict[str, Any]:
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


# Bundles implemented by a builtin module (see agent_mcp.BUILTIN_MODULES); they serve no
# registry skills, so skill resolution ignores them.
BUILTIN_BUNDLES: dict[str, dict] = {
    "verify": {"builtin": "verify", "description": "TDD+SDD verifier tools (specs, claims, red/green, review)"},
}


def is_builtin(bundle: Any) -> bool:
    return isinstance(bundle, dict) and bool(bundle.get("builtin"))


def load_bundles(path: Path) -> dict[str, dict]:
    bundles = dict(load_yaml(Path(path)).get("bundles") or {})
    for name, entry in BUILTIN_BUNDLES.items():
        bundles.setdefault(name, dict(entry))
    return bundles


def bundle_skill_names(bundle: dict, packs_cfg: dict) -> list[str]:
    """Skill names of a bundle: ``from_pack`` skills, then explicit ``skills`` entries."""
    names: list[str] = []
    if is_builtin(bundle):
        return names
    pack_name = bundle.get("from_pack")
    if pack_name:
        names += [item["name"] for item in resolve_pack_skills(packs_cfg, pack_name)]
    for entry in bundle.get("skills") or []:
        if isinstance(entry, dict):
            entry = entry.get("name") or entry.get("id")
        if entry:
            names.append(str(entry))
    return list(dict.fromkeys(names))


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def resolve_bundle_skills(bundle: dict, packs_cfg: dict, db_path: Path) -> list[BundleSkill]:
    """Resolve the skills a bundle serves.

    Pinned skill (``bundle.pins[name]``): serve the registry row whose tree hash matches;
    if only a different version exists, serve it with a warning and ``pending_update``.
    Unpinned skill: highest-scoring row that passed the security scan.
    """
    from .pinning import skill_tree_hash

    if is_builtin(bundle):
        return []
    pins = {str(k): str(v) for k, v in (bundle.get("pins") or {}).items() if v}
    out: list[BundleSkill] = []
    con = sqlite3.connect(f"file:{Path(db_path)}?mode=ro", uri=True)
    try:
        has_tree = "tree_hash" in _columns(con, "skills")
        pending_names: set[str] = set()
        if _columns(con, "pending_updates"):
            pending_names = {
                r[0] for r in con.execute("SELECT DISTINCT skill_name FROM pending_updates").fetchall()
            }
        tree_col = "tree_hash" if has_tree else "''"
        for name in bundle_skill_names(bundle, packs_cfg):
            rows = con.execute(
                f"SELECT skill_id, name, description, raw_content, {tree_col} FROM skills"
                " WHERE name = ? AND security_passed = 1 ORDER BY score_total DESC",
                (name,),
            ).fetchall()
            if not rows:
                _log(f"warning: skill '{name}' not in registry or failed security scan; skipped")
                continue
            candidates = []
            for sid, sname, desc, raw, tree in rows:
                files_dir = bundle_cache_dir(db_path, sid)
                tree = tree or skill_tree_hash(raw or "", files_dir)
                candidates.append(BundleSkill(
                    name=sname, description=desc or "", skill_id=sid, raw_content=raw or "",
                    files_dir=files_dir, tree_hash=tree,
                ))
            pin = pins.get(name)
            chosen = candidates[0]
            if pin:
                match = next((c for c in candidates if c.tree_hash == pin), None)
                if match is not None:
                    chosen = match
                    chosen.pending_update = name in pending_names
                else:
                    _log(
                        f"warning: skill '{name}' is pinned to {pin[:12]} but the registry only has"
                        f" {chosen.tree_hash[:12]}; serving it until `skillpack bundle approve`"
                    )
                    chosen.pending_update = True
            out.append(chosen)
    finally:
        con.close()
    return out


def _find(skills: list[BundleSkill], name: str) -> BundleSkill | None:
    return next((s for s in skills if s.name == name), None)


def list_skills_impl(skills: list[BundleSkill]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for s in skills:
        item: dict[str, Any] = {"name": s.name, "description": s.description}
        if s.pending_update:
            item["pending_update"] = True
        out.append(item)
    return out


def load_skill_impl(skills: list[BundleSkill], name: str) -> str:
    skill = _find(skills, name)
    if skill is None:
        return f"Error: skill '{name}' not found in this bundle"
    return skill.raw_content


def read_skill_file_impl(skills: list[BundleSkill], name: str, path: str) -> str:
    skill = _find(skills, name)
    if skill is None:
        return f"Error: skill '{name}' not found in this bundle"
    rel = Path(path)
    if not path or rel.is_absolute() or ".." in rel.parts:
        return "Error: path must be relative to the skill bundle and must not contain '..'"
    base = skill.files_dir.resolve()
    target = (base / rel).resolve()
    if not target.is_relative_to(base) or target == base:
        return "Error: path escapes the skill bundle"
    if not target.is_file():
        return f"Error: file '{path}' not found for skill '{name}'"
    data = target.read_bytes()
    if len(data) > MAX_FILE_BYTES:
        return f"Error: file '{path}' too large ({len(data)} bytes)"
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return f"Error: file '{path}' is not UTF-8 text"


def build_server(bundle_name: str, skills: list[BundleSkill]):
    from mcp.server.mcpserver import MCPServer

    server = MCPServer(
        name=f"skillpack-{bundle_name}",
        instructions=(
            "Agent skills bundle. Call list_skills to discover skills, load_skill(name) to read"
            " a skill's SKILL.md, and read_skill_file(name, path) for its references/scripts."
            " Scripts are read-only; they are never executed by this server."
        ),
    )

    @server.tool(description="List skills in this bundle (name and description).")
    def list_skills() -> list[dict[str, Any]]:
        return list_skills_impl(skills)

    @server.tool(description="Return the full SKILL.md content of a skill.")
    def load_skill(name: str) -> str:
        return load_skill_impl(skills, name)

    @server.tool(description="Read a bundled text file (e.g. references/x.md) of a skill. Relative paths only.")
    def read_skill_file(name: str, path: str) -> str:
        return read_skill_file_impl(skills, name, path)

    @server.resource("skill://{name}/SKILL.md", mime_type="text/markdown",
                     description="SKILL.md of a skill in this bundle")
    def skill_md(name: str) -> str:
        return load_skill_impl(skills, name)

    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="skillpack-mcp", description="Serve a skill bundle over MCP stdio.")
    parser.add_argument("--bundle", required=True)
    parser.add_argument("--db", type=Path, default=default_db())
    parser.add_argument("--packs-config", type=Path, default=_default_path("config/packs.yaml"))
    parser.add_argument("--bundles-config", type=Path, default=default_bundles_cfg())
    args = parser.parse_args(argv)

    try:
        bundles = load_bundles(args.bundles_config)
    except OSError as exc:
        _log(f"error: cannot read bundles config {args.bundles_config}: {exc}")
        return 2
    if args.bundle not in bundles:
        _log(f"error: unknown bundle '{args.bundle}'. Available bundles: {', '.join(sorted(bundles)) or '(none)'}")
        return 2
    if is_builtin(bundles[args.bundle]):
        from .agent_mcp import builtin_module

        module = builtin_module(args.bundle, args.bundles_config)
        if module != "auto_skills_fetcher.verify.mcp_verify":
            _log(f"error: unknown builtin for bundle '{args.bundle}'")
            return 2
        from .verify.mcp_verify import main as verify_main

        return int(verify_main([]))
    if not Path(args.db).exists():
        _log(f"error: registry not found at {args.db}; run `skillpack sync` first")
        return 2
    try:
        packs_cfg = load_yaml(args.packs_config)
        skills = resolve_bundle_skills(bundles[args.bundle], packs_cfg, args.db)
    except (OSError, KeyError, ValueError, sqlite3.Error) as exc:
        _log(f"error: cannot resolve bundle '{args.bundle}': {exc}")
        return 2
    _log(f"serving bundle '{args.bundle}' with {len(skills)} skills over stdio")
    build_server(args.bundle, skills).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
