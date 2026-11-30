"""Data locations for skillpack (registry, bundles.yaml, caches, backups).

Resolution order for the data home:
1. ``$SKILLPACK_HOME`` if set.
2. An existing legacy ``.skillpack/registry.sqlite`` in the current directory or the repo.
3. ``~/.skillpack``.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[2]
REPO_BUNDLES_CFG = PACKAGE_ROOT / "config" / "bundles.yaml"


def user_home() -> Path:
    """Current user's home, honoring ``$HOME`` at call time (tests point it at a temp dir)."""
    return Path(os.path.expanduser("~"))


def skillpack_home() -> Path:
    env = os.environ.get("SKILLPACK_HOME", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    for legacy in (Path.cwd() / ".skillpack", PACKAGE_ROOT / ".skillpack"):
        if (legacy / "registry.sqlite").is_file():
            return legacy.resolve()
    return (user_home() / ".skillpack").resolve()


def default_db() -> Path:
    return skillpack_home() / "registry.sqlite"


def default_bundles_cfg() -> Path:
    """bundles.yaml in the skillpack home, else the repo's ``config/bundles.yaml``."""
    home_cfg = skillpack_home() / "bundles.yaml"
    return home_cfg if home_cfg.is_file() else REPO_BUNDLES_CFG


def writable_bundles_cfg() -> Path:
    """bundles.yaml to write to: the home copy, seeded from the repo config on first write."""
    home_cfg = skillpack_home() / "bundles.yaml"
    if not home_cfg.is_file():
        home_cfg.parent.mkdir(parents=True, exist_ok=True)
        if REPO_BUNDLES_CFG.is_file():
            shutil.copy2(REPO_BUNDLES_CFG, home_cfg)
        else:
            home_cfg.write_text("version: 1\nbundles: {}\n", encoding="utf-8")
    return home_cfg


def backups_dir() -> Path:
    return skillpack_home() / "backups"
