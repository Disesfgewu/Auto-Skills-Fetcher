"""Skill version pinning by whole-tree hash (SKILL.md + bundled references/scripts).

A bundle in bundles.yaml may carry ``pins: {skill_name: tree_hash}``. A sync never
overwrites a pinned version; the newer content is staged in ``pending_updates`` (and
``bundles-pending/`` for its files) until ``approve_skill`` adopts it.
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from typing import Any, Iterable, Mapping

from .config_schema import load_yaml_file, validate_bundles_config
from .models import SkillRecord
from .pack_manager import bundle_cache_dir, save_skill_bundle, save_yaml_config
from .registry import SkillRegistry

SKIP_PARTS = {"__pycache__"}
SKIP_SUFFIXES = {".pyc", ".pyo"}


def _hash_entries(entries: Iterable[tuple[str, bytes]]) -> str:
    h = hashlib.sha256()
    for rel, data in sorted(entries, key=lambda e: e[0]):
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(str(len(data)).encode("ascii"))
        h.update(b"\0")
        h.update(data)
    return h.hexdigest()


def _clean_rel(rel: str) -> str | None:
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts or SKIP_PARTS & set(p.parts) or p.suffix in SKIP_SUFFIXES:
        return None
    return p.as_posix()


def tree_hash_from_files(raw_content: str, files: Mapping[str, bytes]) -> str:
    """Hash of SKILL.md plus bundle files given as ``{relative_path: bytes}``."""
    entries = [("SKILL.md", raw_content.encode("utf-8"))]
    for rel, data in files.items():
        clean = _clean_rel(rel)
        if clean is not None and clean != "SKILL.md":
            entries.append((clean, bytes(data)))
    return _hash_entries(entries)


def read_tree_files(files_dir: Path) -> dict[str, bytes]:
    files_dir = Path(files_dir)
    if not files_dir.is_dir():
        return {}
    return {
        f.relative_to(files_dir).as_posix(): f.read_bytes()
        for f in files_dir.rglob("*")
        if f.is_file()
    }


def skill_tree_hash(raw_content: str, files_dir: Path) -> str:
    """SKILL.md plus every file in the skill's bundle cache, sorted by path, sha256."""
    return tree_hash_from_files(raw_content, read_tree_files(files_dir))


def pending_cache_dir(db_path: str | Path, skill_id: str) -> Path:
    live = bundle_cache_dir(db_path, skill_id)
    return live.parent.parent / "bundles-pending" / live.name


# ---------------------------------------------------------------------------- bundles.yaml


def load_bundles_doc(path: str | Path) -> dict[str, Any]:
    """The whole bundles.yaml document, schema-validated (ValueError on any wrong type). A wrong
    structure is never coerced to an empty one: callers save the document back. Only a missing
    file is the empty default (the first save creates it); a path that exists but cannot be read
    (a directory, no permission, bad YAML) is a ConfigReadError."""
    path = Path(path)
    try:
        data = load_yaml_file(path)
    except FileNotFoundError:
        return {"version": 1, "bundles": {}}
    if data is None:
        data = {}
    try:
        validate_bundles_config(data)
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    data.setdefault("version", 1)
    if data.get("bundles") is None:
        data["bundles"] = {}
    return data


def save_bundles_doc(path: str | Path, doc: dict[str, Any]) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    save_yaml_config(path, doc)


def pinned_hashes(bundles: Mapping[str, Any]) -> dict[str, set[str]]:
    """``{skill_name: {pinned tree hashes across all bundles}}``."""
    out: dict[str, set[str]] = {}
    for bundle in bundles.values():
        if not isinstance(bundle, dict):
            continue
        for name, h in (bundle.get("pins") or {}).items():
            if h:
                out.setdefault(str(name), set()).add(str(h))
    return out


def load_pinned_hashes(bundles_path: str | Path) -> dict[str, set[str]]:
    try:
        return pinned_hashes(load_bundles_doc(bundles_path)["bundles"])
    except (OSError, ValueError):  # best effort: a broken file pins nothing (ConfigReadError is a ValueError)
        return {}


def create_bundle(
    bundles_path: str | Path,
    name: str,
    *,
    skills: list[str] | None = None,
    from_pack: str | None = None,
    description: str = "",
) -> dict[str, Any]:
    if not name or "/" in name or name.strip() != name:
        raise ValueError(f"Invalid bundle name '{name}'")
    if not skills and not from_pack:
        raise ValueError("A bundle needs --skills or --from-pack")
    doc = load_bundles_doc(bundles_path)
    if name in doc["bundles"]:
        raise ValueError(f"Bundle '{name}' already exists")
    bundle: dict[str, Any] = {}
    if from_pack:
        bundle["from_pack"] = from_pack
    if skills:
        bundle["skills"] = list(dict.fromkeys(skills))
    if description:
        bundle["description"] = description
    doc["bundles"][name] = bundle
    save_bundles_doc(bundles_path, doc)
    return bundle


def delete_bundle(bundles_path: str | Path, name: str) -> None:
    doc = load_bundles_doc(bundles_path)
    if name not in doc["bundles"]:
        raise KeyError(f"Unknown bundle '{name}'")
    del doc["bundles"][name]
    save_bundles_doc(bundles_path, doc)


# ---------------------------------------------------------------------------- registry writes


def _write_tree(dest: Path, files: Mapping[str, bytes]) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    for rel, data in files.items():
        clean = _clean_rel(rel)
        if clean is None:
            continue
        target = dest / clean
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def _current_tree_hash(reg: SkillRegistry, db_path: str | Path, skill_id: str) -> str | None:
    row = reg.conn.execute(
        "SELECT raw_content, tree_hash FROM skills WHERE skill_id = ?", (skill_id,)
    ).fetchone()
    if row is None:
        return None
    if row["tree_hash"]:
        return str(row["tree_hash"])
    computed = skill_tree_hash(row["raw_content"] or "", bundle_cache_dir(db_path, skill_id))
    reg.set_tree_hash(skill_id, computed)  # backfill legacy rows
    return computed


def store_skill(
    reg: SkillRegistry,
    db_path: str | Path,
    rec: SkillRecord,
    extra_files: Mapping[str, bytes] | None,
    *,
    pins: Mapping[str, set[str]] | None = None,
) -> str:
    """Upsert a fetched skill unless that would overwrite a pinned version.

    ``extra_files=None`` means "leave the bundle cache untouched". Returns ``"stored"``,
    ``"pending"`` (staged for approval) or ``"kept-pinned"`` (new version failed security).
    """
    live_dir = bundle_cache_dir(db_path, rec.skill_id)
    files = dict(extra_files) if extra_files is not None else read_tree_files(live_dir)
    new_hash = tree_hash_from_files(rec.raw_content, files)
    current = _current_tree_hash(reg, db_path, rec.skill_id)
    protected = (pins or {}).get(rec.name, set())
    if current is not None and current in protected and new_hash != current:
        if not rec.security_passed:
            return "kept-pinned"
        _write_tree(pending_cache_dir(db_path, rec.skill_id), files)
        reg.stage_pending_update(rec.name, rec.skill_id, new_hash, rec.raw_content)
        return "pending"
    reg.upsert_skill(rec, tree_hash=new_hash)
    if extra_files is not None:
        save_skill_bundle(live_dir, dict(extra_files))
    reg.discard_pending_update(rec.skill_id)
    pending = pending_cache_dir(db_path, rec.skill_id)
    if pending.exists():
        shutil.rmtree(pending)
    return "stored"


def backfill_tree_hashes(reg: SkillRegistry, db_path: str | Path) -> int:
    rows = reg.conn.execute("SELECT skill_id FROM skills WHERE tree_hash IS NULL OR tree_hash = ''").fetchall()
    for row in rows:
        _current_tree_hash(reg, db_path, row["skill_id"])
    return len(rows)


# ---------------------------------------------------------------------------- pin / approve


def _resolve(bundle: dict, packs_cfg: dict, db_path: str | Path):
    from .mcp_server import resolve_bundle_skills

    return resolve_bundle_skills(bundle, packs_cfg, Path(db_path))


def pin_bundle(
    bundles_path: str | Path, bundle_name: str, packs_cfg: dict, db_path: str | Path
) -> dict[str, str]:
    """Write the tree hash of every currently served skill into the bundle's ``pins``."""
    doc = load_bundles_doc(bundles_path)
    if bundle_name not in doc["bundles"]:
        raise KeyError(f"Unknown bundle '{bundle_name}'")
    reg = SkillRegistry(db_path)
    try:
        backfill_tree_hashes(reg, db_path)
    finally:
        reg.close()
    bundle = doc["bundles"][bundle_name]
    skills = _resolve(bundle, packs_cfg, db_path)
    pins = {s.name: s.tree_hash for s in skills if s.tree_hash}
    bundle["pins"] = pins
    save_bundles_doc(bundles_path, doc)
    return pins


def approve_skill(
    bundles_path: str | Path, bundle_name: str, skill_name: str, packs_cfg: dict, db_path: str | Path
) -> str:
    """Adopt the newest version of ``skill_name`` (pending update, if any) and re-pin it."""
    doc = load_bundles_doc(bundles_path)
    if bundle_name not in doc["bundles"]:
        raise KeyError(f"Unknown bundle '{bundle_name}'")
    bundle = doc["bundles"][bundle_name]
    reg = SkillRegistry(db_path)
    try:
        for pending in reg.list_pending_updates(skill_name):
            sid = pending["skill_id"]
            src = pending_cache_dir(db_path, sid)
            live = bundle_cache_dir(db_path, sid)
            if not reg.promote_pending_update(sid):
                continue
            if src.is_dir():
                if live.exists():
                    shutil.rmtree(live)
                live.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(live))
            row = reg.conn.execute("SELECT raw_content FROM skills WHERE skill_id = ?", (sid,)).fetchone()
            if row is not None:
                reg.set_tree_hash(sid, skill_tree_hash(row["raw_content"] or "", live))
        backfill_tree_hashes(reg, db_path)
    finally:
        reg.close()
    unpinned = {k: v for k, v in bundle.items() if k != "pins"}
    served = next((s for s in _resolve(unpinned, packs_cfg, db_path) if s.name == skill_name), None)
    if served is None or not served.tree_hash:
        raise KeyError(f"Skill '{skill_name}' is not served by bundle '{bundle_name}'")
    pins = dict(bundle.get("pins") or {})
    pins[skill_name] = served.tree_hash
    bundle["pins"] = pins
    save_bundles_doc(bundles_path, doc)
    return served.tree_hash
