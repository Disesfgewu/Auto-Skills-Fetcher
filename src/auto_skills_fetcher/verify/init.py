"""`skillpack verify init`: set a git project up for verification.

Creates `.verify/config.yaml` (detected settings), `.verify/.gitignore`,
`specs/` (+ `specs/legacy.md` importing existing tests as legacy ACs),
installs the gates, and registers the project in
`skillpack_home()/projects.json`. A non-git directory is refused before
anything is written (exit code 2).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from .. import paths
from . import gates
from .config import classify, load_config
from .hashing import _git_files
from .snapshot import git_env

VERIFY_GITIGNORE = "logs/\nworktrees/\njunit.xml\nstate.json\n"
_TEST_FILE_RE = re.compile(
    r"(^test_.*\.py$|.*_test\.py$|.*_test\.go$|.*\.(test|spec)\.[cm]?[jt]sx?$)"
)


class InitError(RuntimeError):
    def __init__(self, message: str, exit_code: int = 2) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def git_toplevel(path: Path) -> Path | None:
    try:
        cp = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=path, env=git_env(),
                            capture_output=True, text=True)
    except OSError:
        return None
    if cp.returncode != 0 or not cp.stdout.strip():
        return None
    return Path(cp.stdout.strip()).resolve()


def _config_yaml(root: Path) -> str:
    cfg = asdict(load_config(root))
    doc: dict[str, Any] = {
        "test_command": cfg["test_command"],
        "junit_path": cfg["junit_path"],
        "install_command": cfg["install_command"],
        "test_globs": cfg["test_globs"],
        "impl_globs": cfg["impl_globs"],
        "ignore": cfg["ignore"],
        "lint_commands": cfg["lint_commands"],
        "mutation": {"threshold": cfg["mutation_threshold"]},
        "codex": {"model": cfg["codex_model"]},
    }
    head = "# skillpack verify 設定（自動偵測，可自行修改；此檔列在 CODEOWNERS 中）\n"
    if not cfg["test_command"]:
        head += "# 警告：沒有偵測到測試指令，請填寫 test_command 與 junit_path\n"
    return head + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)


def legacy_test_files(root: Path) -> list[str]:
    cfg = load_config(root)
    return sorted(
        f for f in _git_files(root)
        if classify(f, cfg) == "test" and _TEST_FILE_RE.match(Path(f).name)
    )


def _legacy_spec(files: list[str]) -> str:
    lines = [
        "---",
        "feature: legacy",
        "paths: []",
        "---",
        "# legacy",
        "",
        "既有測試匯入為 legacy AC：不要求紅燈紀錄，改以突變測試證明測試有效。",
        "需要時把對應的實作路徑填進 `paths`。",
        "",
    ]
    lines += [f"- [AC-legacy-{i}] `{f}` 既有測試全數通過 (legacy)" for i, f in enumerate(files, start=1)]
    return "\n".join(lines) + "\n"


def register_project(root: Path) -> Path:
    reg = paths.skillpack_home() / "projects.json"
    data: dict[str, Any] = {"projects": []}
    try:
        loaded = json.loads(reg.read_text(encoding="utf-8"))
        if isinstance(loaded, dict) and isinstance(loaded.get("projects"), list):
            data = loaded
    except (OSError, ValueError):
        pass
    path = str(Path(root).resolve())
    if not any(isinstance(p, dict) and p.get("path") == path for p in data["projects"]):
        data["projects"].append({
            "name": Path(path).name,
            "path": path,
            "added_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        })
    reg.parent.mkdir(parents=True, exist_ok=True)
    tmp = reg.with_name("projects.json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, reg)
    return reg


def init(root: Path, agents: list[str] | tuple[str, ...] = ("claude",)) -> dict:
    root = Path(root).resolve()
    top = git_toplevel(root) if root.is_dir() else None
    if top is None:
        raise InitError(f"{root} 不是 git repo；請先 git init（verify 需要 git 快照與 worktree）")
    root = top
    created: list[str] = []
    vdir = root / ".verify"
    vdir.mkdir(exist_ok=True)
    cfg_file = vdir / "config.yaml"
    if not cfg_file.exists():
        cfg_file.write_text(_config_yaml(root), encoding="utf-8")
        created.append(str(cfg_file.relative_to(root)))
    gi = vdir / ".gitignore"
    have = gi.read_text(encoding="utf-8").splitlines() if gi.is_file() else []
    missing = [ln for ln in VERIFY_GITIGNORE.splitlines() if ln not in have]
    if missing:
        gi.write_text("\n".join([*have, *missing]).strip("\n") + "\n", encoding="utf-8")
        created.append(str(gi.relative_to(root)))
    (vdir / "receipts").mkdir(exist_ok=True)
    specs = root / "specs"
    specs.mkdir(exist_ok=True)
    legacy = specs / "legacy.md"
    tests = legacy_test_files(root)
    if tests and not legacy.exists():
        legacy.write_text(_legacy_spec(tests), encoding="utf-8")
        created.append(str(legacy.relative_to(root)))
    installed = gates.install(root, agents)
    reg = register_project(root)
    return {"root": str(root), "created": created, "legacy_tests": tests, "installed": installed,
            "registry": str(reg)}
