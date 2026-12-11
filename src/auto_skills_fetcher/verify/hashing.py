"""Deterministic content hashes over project files."""
from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
from typing import Any, Iterable

from .boundary import path_bytes
from .config import VerifyConfig, classify, to_posix
from .spec import Spec, features_for_path, legacy_target

CONFIG_FILE = ".verify/config.yaml"


def _norm(rel: str) -> str:
    rel = to_posix(rel)  # never rewrite a POSIX backslash (AC-124)
    return rel[2:] if rel.startswith("./") else rel


def _hash_listing(root: Path, relpaths: list[str]) -> str:
    """SHA-256 over sorted `path\\0sha256(content)\\n`; missing files are skipped."""
    h = hashlib.sha256()
    for rel in sorted({_norm(r) for r in relpaths}):
        p = root / rel
        try:
            content = p.read_bytes()
        except FileNotFoundError:
            continue  # truly missing: not part of the hash
        # Any other OSError (permission, a directory where a file is listed,
        # a file as a parent component) propagates: never hash an unreadable
        # or misshapen path as if it were absent.
        digest = hashlib.sha256(content).hexdigest()
        h.update(path_bytes(rel) + f"\0{digest}\n".encode())
    return h.hexdigest()


def _git_files(root: Path) -> list[str]:
    from .snapshot import git_run

    try:
        code, listed, _err = git_run(root, "ls-files", "-z", "-co", "--exclude-standard")
        # Tracked but deleted from the working tree (unstaged) is NOT a file of
        # the version under test (the working-tree snapshot): subtract it (AC-124).
        code_d, gone, _err_d = git_run(root, "ls-files", "-z", "-d")
        if code != 0 or code_d != 0:
            raise subprocess.CalledProcessError(code or code_d, "git ls-files")
        deleted = set(gone.split("\0"))
        return [f for f in listed.split("\0") if f and f not in deleted]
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


# ---------------------------------------------------------------- per-feature


def _git_env() -> dict[str, str]:
    from .snapshot import git_env

    return git_env()


def _classname_files(cls: str, fileset: set[str]) -> list[str]:
    """Files a classname may name: the classname itself when it is a path
    (jest/vitest), else -- at the longest prefix that matches anything -- the
    file that prefix names (`tests.test_x.Class` -> `tests/test_x.py`) plus
    every file it is a path suffix of (short classnames such as
    `test_x.Class` when the test dir is not a package): a classname is
    relative to an unknown root, so `test_x` may be `test_x.py` or
    `tests/test_x.py` and both are candidates."""
    if not cls:
        return []
    if _norm(cls) in fileset:
        return [_norm(cls)]
    parts = cls.split(".")
    for i in range(len(parts), 0, -1):
        stem = "/".join(parts[:i]) + ".py"
        hits = sorted(x for x in fileset if x == stem or x.endswith("/" + stem))
        if hits:
            return hits
    return []


def resolve_case_file(case: Any, fileset: set[str] | None) -> str | None:
    """THE file a test case lives in, among the files of the checked version
    (AC-136): its `file` when that file exists there, else the one file its
    classname names; None when unresolvable or ambiguous. Without a listing
    (`fileset` None) only a reported `file` is trusted."""
    file, cls, _name = case_identity(case)
    if file is not None:
        f = _norm(file)
        return f if fileset is None or f in fileset else None
    if fileset is None:
        return None
    hits = _classname_files(cls, fileset)
    return hits[0] if len(hits) == 1 else None


def case_files(case: Any, fileset: set[str]) -> list[str]:
    """Every file the feature hash covers for a case: the resolved file
    (`resolve_case_file`), or -- when it cannot be resolved -- every
    candidate, so an ambiguous case only makes the hash stale sooner (the
    status still reports it as a gap). Sorted."""
    one = resolve_case_file(case, fileset)
    if one is not None:
        return [one]
    file, cls, _name = case_identity(case)
    out = set(_classname_files(cls, fileset))
    if file is not None and _norm(file) in fileset:
        out.add(_norm(file))
    return sorted(out)


def case_identity(c: Any) -> tuple[str | None, str, str]:
    """`(file, classname, name)` of a Case or a receipt case dict: the one
    shared identity of a test case (AC-134). `file` is None when unknown."""
    def get(key: str) -> Any:
        return c.get(key) if isinstance(c, dict) else getattr(c, key, None)

    f = get("file")
    return (f if isinstance(f, str) else None, str(get("classname") or ""), str(get("name") or ""))


def _module_of(path: str) -> str:
    p = path.rsplit(".", 1)[0] if "." in Path(path).name else path
    return to_posix(p).replace("/", ".")


def base_name(name: str) -> str:
    """Test name without pytest parametrization (`test_x[1-2]` -> `test_x`)."""
    return name.split("[", 1)[0]


def target_class_part(path: str, case: Any, fileset: set[str] | None) -> str | None:
    """The class part of `case`'s classname when the case resolves to exactly
    `path` (`resolve_case_file`; "" for a module-level test), else None
    (AC-134/135/136). Unresolvable, ambiguous or another file -- including a
    missing target -- is never in the target."""
    file, cls, _name = case_identity(case)
    if resolve_case_file(case, fileset) != _norm(path):
        return None
    parts = _module_of(path).split(".")
    for s in (".".join(parts[i:]) for i in range(len(parts))):  # longest first
        if cls == s:
            return ""
        if cls.startswith(s + "."):
            return cls[len(s) + 1:]
    return cls if file is not None else None  # a reporter's own classname: the class


def case_in_target(t: Any, case: Any, fileset: set[str] | None) -> bool:
    """Whether `case` is a test a legacy target (`file`, `file::test`,
    `file::Class::test`) names -- by the shared identity (AC-135)."""
    part = target_class_part(t.path, case, fileset)
    if part is None:
        return False
    if t.cls is None and t.name is not None:
        if part != "":
            return False  # `file::test`: the module-level function only
    elif t.cls is not None and part != t.cls:
        return False
    return t.name is None or base_name(case_identity(case)[2]) == t.name


def case_file(case: dict, fileset: set[str]) -> str | None:
    """The one repo file a JUnit case lives in, or None when there is no
    candidate or several (`case_files`)."""
    hits = case_files(case, fileset)
    return hits[0] if len(hits) == 1 else None


def receipt_cases(
    root: Path, feature: str, green_cases: list[dict] | None = None, rev: str | None = None,
) -> list[dict]:
    """Cases of the feature's latest green (or `green_cases`, the green about
    to be recorded) plus every red entry's cases, from the receipts in the
    working tree (`rev=None`), the index (`rev=""`) or a tree-ish. Unreadable
    or malformed receipts contribute no cases (their status is `tampered`)."""
    cases = verified_receipt_cases(root, feature, green_cases, rev)
    return [] if cases is None else cases


def verified_receipt_cases(
    root: Path, feature: str, green_cases: list[dict] | None = None, rev: str | None = None,
) -> list[dict] | None:
    """`receipt_cases`, but None when the receipts cannot be read or their
    chain is broken/malformed -- so a caller can fail closed (AC-133)."""
    from .receipts import read_verified_entries

    try:
        entries = read_verified_entries(root, feature, rev)
    except (ValueError, OSError, RecursionError):
        return None
    out: list[dict] = []
    latest_green: list[dict] = []
    for e in entries:
        data = e.get("data") or {}
        if e.get("kind") == "red":
            out += [c for c in data.get("cases") or [] if isinstance(c, dict)]
        elif e.get("kind") == "green":
            latest_green = [c for c in data.get("cases") or [] if isinstance(c, dict)]
    out += green_cases if green_cases is not None else latest_green
    return out


def feature_files(cfg: VerifyConfig, spec: Spec, files: Iterable[str], cases: Iterable[Any] = ()) -> list[str]:
    """Files whose content a feature's receipts depend on: non-ignored files
    matching `spec.paths`, the test files holding its recorded cases (and
    named by its legacy ACs), and `.verify/config.yaml`."""
    fileset = {_norm(f) for f in files}
    out = {f for f in fileset if spec.paths and classify(f, cfg) != "ignored" and features_for_path([spec], f)}
    for ac in spec.acs:
        t = legacy_target(ac)
        if t is not None and _norm(t.path) in fileset:
            out.add(_norm(t.path))
    for c in cases:
        d = c if isinstance(c, dict) else {"classname": getattr(c, "classname", ""), "file": getattr(c, "file", None)}
        # Ambiguous cases hash every candidate: over-inclusion only makes the
        # receipt stale sooner, never lets a test edit go unnoticed.
        out.update(case_files(d, fileset))
    out.add(CONFIG_FILE)
    return sorted(out)


def selects_feature(
    root: Path, cfg: VerifyConfig, spec: Spec, rel: str, revs: tuple[str | None, ...],
    cache: dict | None = None,
) -> bool:
    """Whether a change to `rel` can change `spec`'s feature hash: the exact
    inverse of `feature_files`, evaluated with the receipt cases of every
    version in `revs` (the gated one and the old one, so deleting, renaming
    or editing receipts cannot hide a file). Unreadable or broken receipts at
    any of them select the feature (fail closed). Since `feature_files` over
    the single file `rel` is a superset test of membership in the full set,
    every file the hash covers selects the feature (AC-133)."""
    from .snapshot import rev_exists

    cache = {} if cache is None else cache
    for rev in revs:
        if rev and not rev_exists(Path(root), f"{rev}^{{tree}}"):
            continue  # no such revision (HEAD before the first commit)
        key = (spec.feature, rev)
        if key not in cache:
            cache[key] = verified_receipt_cases(root, spec.feature, None, rev)
        cases = cache[key]
        if cases is None or _norm(rel) in feature_files(cfg, spec, [rel], cases):
            return True
    return False


def feature_hash(
    root: Path,
    cfg: VerifyConfig,
    spec: Spec,
    base_files: list[str] | None = None,
    *,
    green_cases: list[dict] | None = None,
) -> str:
    """Per-feature tree hash (recorded as `tree_hash` in receipts): the files of
    `feature_files` hashed from the working tree. An edit outside the feature
    does not stale its receipts."""
    root = Path(root)
    files = _git_files(root) if base_files is None else base_files
    cases = receipt_cases(root, spec.feature, green_cases)
    return files_hash(root, feature_files(cfg, spec, files, cases))


def git_listing(root: Path, treeish: str | None) -> dict[str, str]:
    """`{path: blob sha}` from the index (`treeish=None`) or a tree-ish."""
    root = Path(root)

    from .snapshot import git_run

    def git(*args: str) -> str:
        code, out, err = git_run(root, *args)  # bytes, no newline translation (AC-125)
        if code != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {err.strip()}")
        return out

    out: dict[str, str] = {}
    if treeish is None:
        for rec in filter(None, git("ls-files", "-s", "-z").split("\0")):
            meta, path = rec.split("\t", 1)
            mode, sha, _stage = meta.split()
            if mode != "160000":
                out[path] = sha
    else:
        for rec in filter(None, git("ls-tree", "-r", "-z", treeish).split("\0")):
            meta, path = rec.split("\t", 1)
            _mode, typ, sha = meta.split()
            if typ == "blob":
                out[path] = sha
    return out


def git_blobs_hash(root: Path, entries: list[tuple[str, str]]) -> str:
    """Same algorithm as `files_hash`, reading `(path, blob sha)` from git."""
    entries = sorted(set(entries))
    h = hashlib.sha256()
    if not entries:
        return h.hexdigest()
    from .snapshot import git_run_bytes

    code, buf, err = git_run_bytes(Path(root), "cat-file", "--batch",
                                   input="".join(f"{s}\n" for _, s in entries).encode())
    if code != 0:
        raise RuntimeError(f"git cat-file failed: {err}")
    pos = 0
    for path, _sha in entries:
        nl = buf.index(b"\n", pos)
        header = buf[pos:nl].split()
        size = int(header[2])
        content = buf[nl + 1: nl + 1 + size]
        pos = nl + 1 + size + 1
        h.update(path_bytes(path) + f"\0{hashlib.sha256(content).hexdigest()}\n".encode())
    return h.hexdigest()


def feature_hash_git(
    root: Path,
    cfg: VerifyConfig,
    spec: Spec,
    treeish: str | None,
    *,
    green_cases: list[dict] | None = None,
    receipts_rev: str | None = None,
) -> str:
    """`feature_hash` over git content: the index (`treeish=None`, what is
    about to be committed) or a tree-ish (HEAD in CI, a snapshot commit).
    `receipts_rev` picks the receipts whose cases name the test files (None =
    working tree, "" = index, else a tree-ish): gates pass the version they
    gate, so an unstaged receipt edit cannot change what is hashed."""
    listing = git_listing(root, treeish)
    cases = receipt_cases(root, spec.feature, green_cases, receipts_rev)
    wanted = feature_files(cfg, spec, listing, cases)
    return git_blobs_hash(root, [(p, listing[p]) for p in wanted if p in listing])
