"""Snapshot the working tree into a dangling commit and check it out cleanly.

`snapshot_commit` never touches the user's index, HEAD or working tree: it
builds the tree in a throwaway index (`GIT_INDEX_FILE`), so untracked files
that are not ignored are included (unlike `git stash create`).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

WORKTREES_DIR = ".verify/worktrees"

# Runtime output of the verifier itself never belongs in a snapshot.
_EXCLUDES = (".verify/logs", ".verify/worktrees", ".verify/junit.xml")

# Variables that would redirect git away from `root` (e.g. inside git hooks).
_GIT_REDIRECT_VARS = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR",
)


class SnapshotError(RuntimeError):
    pass


def git_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_REDIRECT_VARS}
    env.update(extra)
    return env


def _git(root: Path, *args: str, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=root, env=env or git_env(),
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise SnapshotError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def _has_head(root: Path) -> bool:
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "-q", "HEAD^{commit}"],
        cwd=root, env=git_env(), capture_output=True, text=True,
    )
    return proc.returncode == 0


def snapshot_commit(root: Path) -> str:
    """Commit (dangling, parent HEAD) whose tree equals the current working tree,
    including untracked-but-not-ignored files."""
    root = Path(root).resolve()
    has_head = _has_head(root)
    with tempfile.TemporaryDirectory(prefix="verify-index-") as tmp:
        env = git_env(
            GIT_INDEX_FILE=str(Path(tmp) / "index"),
            GIT_AUTHOR_NAME="auto-skills-verify",
            GIT_AUTHOR_EMAIL="verify@localhost",
            GIT_COMMITTER_NAME="auto-skills-verify",
            GIT_COMMITTER_EMAIL="verify@localhost",
        )
        if has_head:
            _git(root, "read-tree", "HEAD", env=env)
        else:
            _git(root, "read-tree", "--empty", env=env)
        # Exclude pathspecs that are themselves gitignored make `git add` fail,
        # so add everything first and then drop runtime paths from the temp index.
        _git(root, "add", "-A", "--", ".", env=env)
        _git(root, "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", *_EXCLUDES, env=env)
        tree = _git(root, "write-tree", env=env).strip()
        parent = ["-p", "HEAD"] if has_head else []
        return _git(
            root, "commit-tree", tree, *parent, "-m", "verify snapshot", env=env
        ).strip()


def _prune(root: Path) -> None:
    subprocess.run(
        ["git", "worktree", "prune"], cwd=root, env=git_env(), capture_output=True
    )


@contextmanager
def clean_worktree(root: Path, commit: str) -> Iterator[Path]:
    """Detached worktree of `commit` at `<root>/.verify/worktrees/<sha8>`;
    always removed (and pruned) on exit."""
    root = Path(root).resolve()
    base = root / WORKTREES_DIR
    base.mkdir(parents=True, exist_ok=True)
    _prune(root)
    path = base / commit[:8]
    n = 1
    while path.exists():
        path = base / f"{commit[:8]}-{n}"
        n += 1
    _git(root, "worktree", "add", "--detach", "-f", str(path), commit)
    try:
        yield path
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(path)],
            cwd=root, env=git_env(), capture_output=True,
        )
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        _prune(root)
