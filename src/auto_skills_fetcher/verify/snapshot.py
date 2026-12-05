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

from .config import safe_text, SHORT_TEXT

WORKTREES_DIR = ".verify/worktrees"

# Keep every parsed diff independent of the user's Git configuration.
_GIT_DIFF_CONFIG = (
    "-c", "diff.suppressBlankEmpty=false",
    "-c", "diff.interHunkContext=0",
    "-c", "diff.noprefix=false",
    "-c", "diff.mnemonicPrefix=false",
    "-c", "diff.relative=false",
    "-c", "diff.context=3",
    "-c", "diff.algorithm=myers",
    "-c", "diff.indentHeuristic=true",
    "-c", "diff.renames=false",
    "-c", "diff.orderFile=",
    "-c", "diff.external=",
    "-c", "diff.srcPrefix=a/",
    "-c", "diff.dstPrefix=b/",
    "-c", "diff.ignoreSubmodules=none",
    "-c", "diff.submodule=short",
    "-c", "diff.wsErrorHighlight=none",
    "-c", "diff.colorMoved=false",
    "-c", "color.diff=false",
    "-c", "color.ui=false",
    "-c", "core.quotePath=true",
    "-c", "log.showSignature=false",
    "-c", "log.decorate=false",
    "-c", "log.mailmap=false",
    "-c", "log.follow=false",
    "-c", "log.diffMerges=separate",
)
_GIT_PATCH_OPTIONS = ("--no-ext-diff", "--no-color", "--no-textconv", "-O", os.devnull)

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


def git_run_bytes(root: Path, *args: str, env: dict[str, str] | None = None,
                  input: bytes | None = None) -> tuple[int, bytes, str]:
    """THE git runner of verify/ (AC-125): (exit code, raw stdout bytes, stderr
    text). Output is never read in text mode, so no newline translation can
    turn a CR inside a file name into LF. OSError when git cannot run."""
    command = next((a for a in args if a in {"diff", "log", "show"}), None)
    parsed_patch = command == "diff" or (command in {"log", "show"} and "-p" in args)
    if parsed_patch:
        at = args.index(command) + 1
        args = (*args[:at], *_GIT_PATCH_OPTIONS, *args[at:])
    run_env = dict(env if env is not None else git_env())
    if command in {"diff", "log", "show"}:
        run_env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    proc = subprocess.run(["git", *(_GIT_DIFF_CONFIG if parsed_patch else ()), *args], cwd=root,
                          env=run_env, capture_output=True, input=input)
    return proc.returncode, proc.stdout, proc.stderr.decode("utf-8", "replace")


def git_run(root: Path, *args: str, env: dict[str, str] | None = None,
            input: bytes | None = None) -> tuple[int, str, str]:
    """`git_run_bytes` with stdout decoded as UTF-8 + surrogateescape: names
    that are not UTF-8 round-trip exactly (os.fsencode gives the original
    bytes back), nothing is dropped or replaced (AC-125)."""
    code, out, err = git_run_bytes(root, *args, env=env, input=input)
    return code, out.decode("utf-8", "surrogateescape"), err


def _git(root: Path, *args: str, env: dict[str, str] | None = None) -> str:
    code, out, err = git_run(root, *args, env=env)
    if code != 0:
        raise SnapshotError(f"git {' '.join(args)} failed: {err.strip()}")
    return out


def _git_bytes(root: Path, *args: str) -> bytes:
    code, out, err = git_run_bytes(root, "--literal-pathspecs", *args)
    if code != 0:
        raise OSError(f"git {' '.join(args)} failed: {err.strip()}")
    return out


def _entry_at(root: Path, rel: str, rev: str) -> tuple[str | None, str | None]:
    """(`"blob"` | `"tree"` | `"commit"` | None, sha) of `rel` in the index
    (`rev=""`) or a tree-ish; None when nothing is at that path."""
    rel = rel.strip("/")
    if rev == "":
        listing = _git_bytes(root, "ls-files", "-s", "-z", "--", rel)
    else:
        listing = _git_bytes(root, "ls-tree", "-z", rev, "--", rel)
    found_below = False
    for rec in filter(None, listing.split(b"\0")):
        meta, raw = rec.split(b"\t", 1)
        path = raw.decode("utf-8", "surrogateescape")
        fields = meta.split()
        if path == rel:
            if rev == "":
                return ("commit" if fields[0] == b"160000" else "blob"), fields[1].decode()
            return fields[1].decode(), fields[2].decode()
        if path.startswith(rel + "/"):
            found_below = True
    return ("tree", None) if found_below else (None, None)


def _check_parents(root: Path, rel: str, rev: str) -> None:
    """Mirror the working tree: a file where a parent directory is expected
    is NotADirectoryError, not "missing"."""
    parts = rel.strip("/").split("/")
    for n in range(1, len(parts)):
        parent = "/".join(parts[:n])
        kind, _ = _entry_at(root, parent, rev)
        if kind is None:
            return  # truly absent from here down
        if kind != "tree":
            raise NotADirectoryError(f"{safe_text(parent)} is not a directory in {'the index' if rev == '' else rev}")


def read_bytes_at(root: Path, rel: str, rev: str | None = None) -> bytes | None:
    """Content of `rel` in the working tree (`rev=None`), the index
    (`rev=""`, the staged blob) or a tree-ish. None only when the path truly
    does not exist there; the same structure rules hold for every version:
    a directory (tree/submodule) at `rel` is IsADirectoryError, a file as a
    parent component is NotADirectoryError, and any other failure
    (permission, unreadable git object, bad revision) raises OSError -- so
    callers never mistake an unreadable or misshapen path for a missing one."""
    root = Path(root)
    if rev is None:
        try:
            return (root / rel).read_bytes()
        except FileNotFoundError:
            return None
    kind, sha = _entry_at(root, rel, rev)
    if kind == "blob":
        return _git_bytes(root, "cat-file", "blob", sha or "")
    if kind is not None:
        raise IsADirectoryError(f"{safe_text(rel)} is a {safe_text(kind)}, not a file, in {'the index' if rev == '' else rev}")
    _check_parents(root, rel, rev)
    return None


def read_text_at(root: Path, rel: str, rev: str | None = None) -> str | None:
    """`read_bytes_at` decoded as UTF-8 (UnicodeDecodeError is a ValueError)."""
    data = read_bytes_at(root, rel, rev)
    return None if data is None else data.decode("utf-8")


def _dir_at(root: Path, rel_dir: str, rev: str) -> bool:
    """Whether `rel_dir` is a directory in the index/tree-ish; False when it
    is truly absent; NotADirectoryError when it (or a parent) is a file."""
    kind, _ = _entry_at(root, rel_dir, rev)
    if kind == "tree":
        return True
    if kind is not None:
        raise NotADirectoryError(f"{safe_text(rel_dir)} is a {safe_text(kind)}, not a directory, in {'the index' if rev == '' else rev}")
    _check_parents(root, rel_dir, rev)
    return False


def list_files_at(root: Path, rel_dir: str, rev: str) -> list[str]:
    """Repo-relative paths of the files directly inside `rel_dir` in the index
    (`rev=""`) or a tree-ish: [] only when `rel_dir` is absent; a file at
    `rel_dir` raises NotADirectoryError; git failures raise OSError."""
    if not _dir_at(root, rel_dir, rev):
        return []
    prefix = rel_dir.rstrip("/") + "/"
    if rev == "":
        listing = _git_bytes(root, "ls-files", "-z", "--", prefix)
    else:
        listing = _git_bytes(root, "ls-tree", "-r", "-z", "--name-only", rev, "--", prefix)
    out = []
    for raw in filter(None, listing.split(b"\0")):
        path = raw.decode("utf-8", "surrogateescape")
        if path.startswith(prefix) and "/" not in path[len(prefix):]:
            out.append(path)
    return sorted(out)


def index_commit(root: Path) -> str:
    """Dangling commit (parent HEAD when there is one) whose tree is exactly
    the index -- what `git commit` would record. Never changes the index."""
    root = Path(root).resolve()
    tree = _git(root, "write-tree").strip()
    parent = ["-p", "HEAD"] if _has_head(root) else []
    env = git_env(GIT_AUTHOR_NAME="auto-skills-verify", GIT_AUTHOR_EMAIL="verify@localhost",
                  GIT_COMMITTER_NAME="auto-skills-verify", GIT_COMMITTER_EMAIL="verify@localhost")
    return _git(root, "commit-tree", tree, *parent, "-m", "verify index snapshot", env=env).strip()


def has_files_under(root: Path, rel_dir: str, rev: str) -> bool:
    """Whether the index (`rev=""`) or a tree-ish holds any file below
    `rel_dir`; raises OSError when git cannot tell."""
    return _dir_at(root, rel_dir, rev)  # a file at `rel_dir` raises NotADirectoryError


def rev_exists(root: Path, rev: str) -> bool:
    """The ONE probe for "does this revision exist" (AC-122): True when git
    resolves it, False only when git says it is definitely absent (exit 1,
    nothing on stderr -- e.g. HEAD before the first commit, HEAD~1 of the
    first commit). Any other result (permission error, corrupt repository,
    git missing) raises OSError: a read failure is never "absent"."""
    try:
        code, _out, err = git_run(root, "rev-parse", "--verify", "-q", rev)
    except OSError as exc:
        raise OSError(f"git rev-parse {rev} could not run: {safe_text(exc, SHORT_TEXT)}") from None
    if code == 0:
        return True
    if code == 1 and not err.strip():
        return False
    detail = " ".join(err.split())[:200]
    raise OSError(f"git rev-parse {rev} failed (exit {code}): {detail}")


def _has_head(root: Path) -> bool:
    return rev_exists(root, "HEAD^{commit}")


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
    git_run(root, "worktree", "prune")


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
        git_run(root, "worktree", "remove", "--force", str(path))
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        _prune(root)
