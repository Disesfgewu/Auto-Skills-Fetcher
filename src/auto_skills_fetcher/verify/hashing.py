"""Deterministic content hashes over project files."""
from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

from .config import VerifyConfig, classify


def _norm(rel: str) -> str:
    rel = rel.replace("\\", "/")
    return rel[2:] if rel.startswith("./") else rel


def _hash_listing(root: Path, relpaths: list[str]) -> str:
    """SHA-256 over sorted `path\\0sha256(content)\\n`; missing files are skipped."""
    h = hashlib.sha256()
    for rel in sorted({_norm(r) for r in relpaths}):
        p = root / rel
        if not p.is_file():
            continue
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        h.update(f"{rel}\0{digest}\n".encode("utf-8"))
    return h.hexdigest()


def _git_files(root: Path) -> list[str]:
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z", "-co", "--exclude-standard"],
            cwd=root, capture_output=True, check=True,
        )
        return [f for f in proc.stdout.decode("utf-8", "surrogateescape").split("\0") if f]
    except (OSError, subprocess.CalledProcessError):
        # Not a git repo (or git missing): walk the tree, skipping .git.
        out: list[str] = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d != ".git"]
            for name in filenames:
                out.append(Path(dirpath, name).relative_to(root).as_posix())
        return out


def tree_hash(root: Path, cfg: VerifyConfig, files: list[str] | None = None) -> str:
    """Hash of all non-ignored files (default: `git ls-files -co --exclude-standard`)."""
    root = Path(root)
    if files is None:
        files = _git_files(root)
    return _hash_listing(root, [f for f in files if classify(_norm(f), cfg) != "ignored"])


def files_hash(root: Path, relpaths: list[str]) -> str:
    """Same algorithm as `tree_hash`, restricted to exactly `relpaths`."""
    return _hash_listing(Path(root), list(relpaths))
