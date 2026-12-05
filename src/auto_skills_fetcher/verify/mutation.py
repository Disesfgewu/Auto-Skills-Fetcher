"""Mutation testing over changed lines, run in a single clean worktree.

Python files are mutated with `ast` (one mutant per mutation site); `.ts`/`.js`
files are delegated to Stryker when `npx stryker` is available. A mutant is
"killed" when the selected tests fail *or* the run errors (crash, collection
or import error, timeout): either way the change was noticed.

Site selection: only code inside function bodies is mutated (module/class
level constants and imports are not behaviour under test), keyword arguments
of `print(...)` / logging calls (`flush=`, `file=`, `stacklevel=`) are
skipped, and when there are more sites than the budget the chosen ones are
spread evenly over the file. A line carrying `# verify: no-mutate` documents
an equivalent mutant: its sites are excluded and listed, never scored.

Tests run per mutant: the selected (AC) tests plus every test file that
imports the mutated module.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

from .config import classify, EXC_TEXT, safe_repr, safe_text, source_lines, to_posix, VerifyConfig
from .runner import LOGS_DIR, _is_pytest, _pytest_k, parse_junit, selected_outcome
from .snapshot import SnapshotError, clean_worktree, git_env, snapshot_commit

MAX_MUTANTS = 30

_CMP_SWAP: dict[type, type] = {
    ast.Lt: ast.LtE, ast.LtE: ast.Lt,
    ast.Gt: ast.GtE, ast.GtE: ast.Gt,
    ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
}
_CMP_SYM = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=", ast.Eq: "==", ast.NotEq: "!="}

_JS_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_PRAGMA_RE = re.compile(r"#\s*verify:\s*no-mutate\b")
_LOG_METHODS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}
_STRYKER_KILLED = {"Killed", "Timeout", "RuntimeError", "CompileError"}
_STRYKER_SURVIVED = {"Survived", "NoCoverage"}


@dataclass(frozen=True)
class Mutant:
    file: str
    lineno: int
    op: str
    description: str

    def __str__(self) -> str:
        return f"{self.file}:{self.lineno} [{self.op}] {self.description}"


# ---------------------------------------------------------------- generation

# A site is (op, description, apply) where apply mutates the node in place.
_Site = tuple[str, str, Callable[[ast.AST], None]]


def _sites(node: ast.AST, ret_ok: bool) -> Iterator[_Site]:
    if isinstance(node, ast.Compare):
        for i, cmp_op in enumerate(node.ops):
            new = _CMP_SWAP.get(type(cmp_op))
            if new is None:
                continue

            def apply(n: ast.AST, i: int = i, new: type = new) -> None:
                n.ops[i] = new()  # type: ignore[attr-defined]

            yield "compare", f"{_CMP_SYM[type(cmp_op)]} -> {_CMP_SYM[new]}", apply
    elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)):
        to_sub = isinstance(node.op, ast.Add)

        def apply(n: ast.AST, to_sub: bool = to_sub) -> None:
            n.op = ast.Sub() if to_sub else ast.Add()  # type: ignore[attr-defined]

        yield "binop", "+ -> -" if to_sub else "- -> +", apply
    elif isinstance(node, ast.BoolOp):
        to_or = isinstance(node.op, ast.And)

        def apply(n: ast.AST, to_or: bool = to_or) -> None:
            n.op = ast.Or() if to_or else ast.And()  # type: ignore[attr-defined]

        yield "boolop", "and -> or" if to_or else "or -> and", apply
    elif isinstance(node, ast.Return) and ret_ok:
        v = node.value
        if v is not None and not (isinstance(v, ast.Constant) and v.value is None):

            def apply(n: ast.AST) -> None:
                n.value = ast.Constant(None)  # type: ignore[attr-defined]

            yield "return-none", "return X -> return None", apply
    elif isinstance(node, ast.Constant):
        val = node.value
        if isinstance(val, bool):

            def apply(n: ast.AST, val: bool = val) -> None:
                n.value = not val  # type: ignore[attr-defined]

            yield "bool-const", f"{val} -> {not val}", apply
        elif isinstance(val, (int, float)):

            def apply(n: ast.AST, val: float = val) -> None:
                n.value = val + 1  # type: ignore[attr-defined]

            yield "number+1", f"{safe_repr(val)} -> {safe_repr(val + 1)}", apply


def _annotation_nodes(tree: ast.AST) -> set[int]:
    """ids of nodes inside type annotations (mutating them is meaningless)."""
    out: set[int] = set()
    for n in ast.walk(tree):
        anns = []
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            anns.append(n.returns)
            a = n.args
            for arg in [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]:
                if arg is not None:
                    anns.append(arg.annotation)
        elif isinstance(n, ast.AnnAssign):
            anns.append(n.annotation)
        for ann in anns:
            if ann is not None:
                out.update(id(x) for x in ast.walk(ann))
    return out


def _function_body_nodes(tree: ast.AST) -> set[int]:
    """ids of nodes inside function bodies (not decorators, defaults or
    module/class-level statements)."""
    out: set[int] = set()

    def add(node: ast.AST) -> None:
        # A class defined inside a function: its body is class-level
        # (attributes are skipped); its methods are found by the outer walk.
        if isinstance(node, ast.ClassDef):
            return
        out.add(id(node))
        for child in ast.iter_child_nodes(node):
            add(child)

    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for stmt in n.body:
                add(stmt)
    return out


def _is_log_call(call: ast.Call) -> bool:
    f = call.func
    if isinstance(f, ast.Name):
        return f.id == "print"
    return isinstance(f, ast.Attribute) and f.attr in _LOG_METHODS


def _log_kwarg_nodes(tree: ast.AST) -> set[int]:
    """ids of nodes inside keyword arguments of print/logging calls."""
    out: set[int] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and _is_log_call(n):
            for kw in n.keywords:
                out.update(id(x) for x in ast.walk(kw.value))
    return out


def _pragma_lines(source: str) -> set[int]:
    return {i for i, line in enumerate(source_lines(source), start=1) if _PRAGMA_RE.search(line)}


def _spread_order(n: int, k: int) -> list[int]:
    """Indices 0..n-1: first `k` evenly spaced over the range, then the rest
    in order (fallbacks when a chosen site yields no valid mutant)."""
    if n <= 0:
        return []
    k = max(0, min(k, n))
    first = sorted({(i * n) // k for i in range(k)}) if k else []
    chosen = set(first)
    return first + [i for i in range(n) if i not in chosen]


def spread(items: list, k: int) -> list:
    """`k` items evenly spaced over `items` (order kept)."""
    if k >= len(items):
        return list(items)
    return [items[i] for i in sorted(_spread_order(len(items), k)[:k])]


def generate_python_mutants(
    source: str,
    lines: set[int] | None,
    *,
    file: str = "",
    limit: int = MAX_MUTANTS,
    excluded: list[Mutant] | None = None,
) -> list[tuple[Mutant, str]]:
    """Mutated sources for mutation sites inside function bodies whose node
    starts on a line in `lines` (all lines when None), at most `limit`,
    spread evenly over the file and returned in source order. Sites on a
    `# verify: no-mutate` line are appended to `excluded` instead."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    skip = _annotation_nodes(tree) | _log_kwarg_nodes(tree)
    inside = _function_body_nodes(tree)
    pragma = _pragma_lines(source)
    nodes = list(ast.walk(tree))
    candidates: list[tuple[int, int, int, str, str, Callable]] = []
    for idx, node in enumerate(nodes):
        lineno = getattr(node, "lineno", None)
        if lineno is None or id(node) in skip or id(node) not in inside:
            continue
        if lines is not None and lineno not in lines:
            continue
        end = getattr(node, "end_lineno", None) or lineno
        for op, desc, apply in _sites(node, ret_ok=True):
            if pragma and any(ln in pragma for ln in range(lineno, end + 1)):
                if excluded is not None:
                    excluded.append(Mutant(file, lineno, op, desc))
                continue
            candidates.append((lineno, getattr(node, "col_offset", 0), idx, op, desc, apply))
    candidates.sort(key=lambda c: (c[0], c[1], c[2]))

    picked: list[tuple[int, tuple[Mutant, str]]] = []
    original_dump = ast.dump(tree)
    for ci in _spread_order(len(candidates), limit):
        if len(picked) >= limit:
            break
        lineno, _col, idx, op, desc, apply = candidates[ci]
        mutated = copy.deepcopy(tree)
        target = list(ast.walk(mutated))[idx]
        apply(target)
        if ast.dump(mutated) == original_dump:
            continue
        try:
            code = ast.unparse(ast.fix_missing_locations(mutated))
            compile(code, file or "<mutant>", "exec")
        except (SyntaxError, ValueError):
            continue
        picked.append((ci, (Mutant(file, lineno, op, desc), code + "\n")))
    return [m for _ci, m in sorted(picked, key=lambda t: t[0])]


# ---------------------------------------------------------------- importers


def _imported_modules(tree: ast.AST, test_dir: tuple[str, ...]) -> tuple[set[tuple[str, ...]], set[tuple[str, ...]]]:
    """Every module an import statement loads, fully resolved:
    (absolute dotted names, repo paths of relative imports). A relative
    import is resolved against the test file's own directory and its level
    (`from ..a import b` in x/y/t.py -> x/a and x/a/b); one that climbs above
    the repository root resolves to nothing. `from m import n` yields m and
    m.n (n may be a submodule). Aliases do not matter (AC-131)."""
    absolute: set[tuple[str, ...]] = set()
    relative: set[tuple[str, ...]] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            absolute.update(tuple(a.name.split(".")) for a in n.names)
        elif isinstance(n, ast.ImportFrom):
            xs = tuple(n.module.split(".")) if n.module else ()
            if n.level:
                up = n.level - 1
                if up > len(test_dir):
                    continue  # above the repository root
                base = test_dir[: len(test_dir) - up] + xs
                bucket = relative
            else:
                base = xs
                bucket = absolute
            if base:
                bucket.add(base)
            bucket.update(base + (a.name,) for a in n.names if a.name != "*")
    return absolute, relative


def importing_tests(root: Path, cfg: VerifyConfig, rel: str, files: list[str] | None = None) -> list[str]:
    """Python test files with an import that resolves to exactly the module at
    `rel` (AC-131). Relative imports are resolved against the test file's
    directory and level, so they match only the module at that repo path.
    Absolute imports cannot be resolved statically -- the import root
    (sys.path entry: repo root, src/, a package directory) is a runtime
    choice -- so an absolute name matches when it equals the module's dotted
    path from any directory on its way: `src.pkg.calc`, `pkg.calc` or `calc`
    for src/pkg/calc.py, never `other.calc`. A package's `__init__.py` is the
    module of the package itself (`import pkg`, `from pkg import x`)."""
    from .hashing import _git_files

    root = Path(root)
    target = Path(rel).with_suffix("").parts
    if target and target[-1] == "__init__":
        target = target[:-1]
    names = {target[i:] for i in range(len(target))}  # every possible import root
    out: list[str] = []
    for f in sorted(_git_files(root) if files is None else files):
        if not f.endswith(".py") or f == rel or classify(f, cfg) != "test":
            continue
        try:
            tree = ast.parse((root / f).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
            continue
        absolute, relative = _imported_modules(tree, Path(f).parent.parts)
        if target and (target in relative or absolute & names):
            out.append(f)
    return out


# ---------------------------------------------------------------- changed lines



def _git_out(root: Path, *args: str) -> str:
    from .snapshot import git_run

    code, out, err = git_run(root, *args)  # no newline translation (AC-125)
    if code != 0:
        raise SnapshotError(f"git {' '.join(args)} failed: {err.strip()}")
    return out


def changed_lines(root: Path, base: str = "HEAD") -> dict[str, set[int]]:
    """Lines added/modified relative to `base` (from `git diff -U0`), plus all
    lines of untracked, non-ignored files. Pure deletions add no lines."""
    from .selfcheck import diff_files

    root = Path(root).resolve()
    out: dict[str, set[int]] = {}
    for path, info in diff_files(root, base).items():  # exact names, per-file hunks (AC-137)
        lines = {n for n, _text in info["added"]}
        if lines:
            out.setdefault(path, set()).update(lines)

    untracked = _git_out(root, "ls-files", "-z", "--others", "--exclude-standard")
    for rel in filter(None, untracked.split("\0")):
        if rel.endswith("/"):
            continue  # an untracked nested repository, not a file
        try:
            n = len((root / rel).read_bytes().splitlines())
        except FileNotFoundError:
            continue  # deleted since listing; any other OSError propagates
        out.setdefault(rel, set()).update(range(1, n + 1))
    return {k: v for k, v in out.items() if v}


# ---------------------------------------------------------------- stryker


def parse_stryker_report(
    path: Path, files_lines: dict[str, set[int]]
) -> tuple[list[Mutant], list[Mutant]]:
    """(killed, survived) mutants from a Stryker `mutation.json`, restricted to
    the given files/lines. Ignored/pending mutants are left out."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except RecursionError:
        raise ValueError("Stryker report is nested too deeply") from None
    killed: list[Mutant] = []
    survived: list[Mutant] = []
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        raise ValueError("Stryker report has no `files` object")
    for fpath, info in files.items():
        if not isinstance(fpath, str):  # pragma: no cover - JSON keys are strings
            raise ValueError("Stryker report: non-string file name")
        rel = to_posix(fpath)
        # The whole report is validated -- every file entry and every mutant,
        # targets or not -- before anything is counted.
        lines = files_lines.get(rel)
        mutants = info.get("mutants") if isinstance(info, dict) else None
        if not isinstance(mutants, list):
            raise ValueError(f"Stryker report: {safe_text(rel)} has no `mutants` list")
        for m in mutants:
            if not isinstance(m, dict):
                raise ValueError(f"Stryker report: malformed mutant in {safe_text(rel)}")
            loc = m.get("location")
            start = loc.get("start") if isinstance(loc, dict) else None
            line = start.get("line") if isinstance(start, dict) else None
            if isinstance(line, bool) or not isinstance(line, int):
                raise ValueError(f"Stryker report: mutant in {safe_text(rel)} has no integer line")
            # mutation-testing-report-schema: mutatorName, status and
            # location.start.{line,column} are required; `replacement` is
            # optional (may be absent) but, when present, a string. Missing or
            # null required fields are malformed, never defaulted.
            status = m.get("status")
            name = m.get("mutatorName")
            if not isinstance(status, str):
                raise ValueError(f"Stryker report: mutant in {safe_text(rel)} has no string status")
            if not isinstance(name, str):
                raise ValueError(f"Stryker report: mutant in {safe_text(rel)} has no string mutatorName")
            if "replacement" in m and not isinstance(m["replacement"], str):
                raise ValueError(f"Stryker report: mutant in {safe_text(rel)} has a non-string replacement")
            replacement = m.get("replacement")
            col = start.get("column")
            if isinstance(col, bool) or not isinstance(col, int):
                raise ValueError(f"Stryker report: mutant in {safe_text(rel)} has no integer column")
            if lines is None or line not in lines:
                continue
            desc = name + (f" -> {replacement}" if replacement else "")
            mutant = Mutant(rel, line, "stryker", desc)
            if status in _STRYKER_KILLED:
                killed.append(mutant)
            elif status in _STRYKER_SURVIVED:
                survived.append(mutant)
    return killed, survived


def _stryker_available(cwd: Path) -> bool:
    if shutil.which("npx") is None:
        return False
    try:
        return subprocess.run(
            ["npx", "--no-install", "stryker", "--version"], cwd=cwd,
            capture_output=True, stdin=subprocess.DEVNULL, timeout=60,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


# ---------------------------------------------------------------- running


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run(cmd: list[str], cwd: Path, log, timeout: float | None) -> int:
    log.write(f"$ {' '.join(cmd)}\n  (cwd: {cwd})\n".encode("utf-8", "surrogateescape"))
    log.flush()
    # No bytecode: a same-size mutant written within the same second could
    # otherwise be shadowed by a stale .pyc of the original.
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    try:
        code = subprocess.run(
            cmd, cwd=cwd, stdout=log, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, timeout=timeout, env=env,
        ).returncode
    except FileNotFoundError as exc:
        log.write(f"command not found: {exc}\n".encode("utf-8", "surrogateescape"))
        code = 127
    except subprocess.TimeoutExpired:
        log.write(f"timed out after {timeout}s\n".encode("utf-8", "surrogateescape"))
        code = 124
    except OSError as exc:
        log.write(f"cannot run command: {exc}\n".encode("utf-8", "surrogateescape"))
        code = 126
    log.write(f"[exit {code}]\n".encode("utf-8", "surrogateescape"))
    log.flush()
    return code


def _run_suite(
    wt: Path, cfg: VerifyConfig, select: list[str], log, timeout: float | None
) -> tuple[str | None, bool]:
    """Run the tests in `wt`. Returns (error, all_selected_passed)."""
    junit = Path(cfg.junit_path)
    junit = junit if junit.is_absolute() else wt / junit
    junit.parent.mkdir(parents=True, exist_ok=True)
    junit.unlink(missing_ok=True)
    cmd = list(cfg.test_command)
    if select and _is_pytest(cmd):
        cmd += ["-k", _pytest_k(select)]
    code = _run(cmd, wt, log, timeout)
    if code not in (0, 1):
        return f"test command exited {code}", False
    if not junit.is_file():
        return f"no JUnit report at {cfg.junit_path}", False
    try:
        cases = parse_junit(junit, wt)
    except ET.ParseError as exc:
        return f"unparseable JUnit report: {safe_text(exc, EXC_TEXT)}", False
    cases, code = selected_outcome(cases, select, code)
    if not cases:
        return "no test cases were reported", False
    passed = code == 0 and not any(c.status in ("failed", "error") for c in cases)
    return None, passed


def _clear_pycache(wt: Path) -> None:
    for d in wt.rglob("__pycache__"):
        shutil.rmtree(d, ignore_errors=True)


def run_mutation(
    root: Path,
    cfg: VerifyConfig,
    files_lines: dict[str, set[int]],
    select: list[str],
    *,
    timeout: float | None = None,
    max_mutants: int = MAX_MUTANTS,
) -> dict:
    """Apply each mutant in one clean worktree and run the (selected) tests.

    Returns `{score, total, killed, survived, excluded, unsupported, log_path,
    log_sha256, error}` (`excluded`: `# verify: no-mutate` sites, unscored). `error` is set (and nothing is scored) when the
    worktree cannot be built or the unmutated baseline does not pass.
    `score` is None (with `error` set) whenever no mutant was evaluated --
    nothing to mutate, every site excluded, or every file unsupported: zero
    evaluated mutants never counts as a perfect score.
    """
    root = Path(root).resolve()
    select = list(select or [])
    logs = root / LOGS_DIR
    logs.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    log_path = logs / f"{stamp}-mutation.log"

    total = killed = 0
    survived: list[str] = []
    excluded: list[str] = []
    unsupported: list[str] = []
    error: str | None = None

    py_files = {f: l for f, l in sorted(files_lines.items()) if f.endswith(".py")}
    js_files = {f: l for f, l in sorted(files_lines.items()) if f.endswith(_JS_EXTS)}
    unsupported.extend(
        f for f in sorted(files_lines) if f not in py_files and f not in js_files
    )
    # Per file: the AC selection plus every test file importing the module
    # (an empty selection already means the whole suite).
    file_select: dict[str, list[str]] = {}
    for rel in py_files:
        terms = list(select)
        if select:
            terms += [Path(t).stem for t in importing_tests(root, cfg, rel)]
        file_select[rel] = list(dict.fromkeys(terms))

    with log_path.open("wb") as log:
        log.write(f"# verify mutation run files={sorted(files_lines)}\n".encode("utf-8", "surrogateescape"))
        try:
            snapshot = snapshot_commit(root)
        except (SnapshotError, OSError) as exc:
            snapshot, error = "", f"snapshot failed: {exc}"
        if error is None and not cfg.test_command:
            error = "no test_command configured"
        if error is None and not (py_files or js_files):
            error = ("no mutants evaluated: no supported (Python/JS) target files"
                     + (f"; unsupported: {', '.join(unsupported)}" if unsupported else ""))
        if error is None:
            try:
                with clean_worktree(root, snapshot) as wt:
                    error, total, killed, survived = _mutate_in(
                        wt, cfg, py_files, js_files, select, log, timeout,
                        max_mutants, unsupported, file_select=file_select, excluded=excluded,
                    )
            except (SnapshotError, OSError) as exc:
                error = f"worktree failed: {exc}"
        if error is None and total == 0:
            error = ("no mutants evaluated (nothing mutable on the target lines, all sites excluded, "
                     "or every file unsupported/out of budget)")
        if error:
            log.write(f"[verify error] {error}\n".encode("utf-8", "surrogateescape"))
            total = killed = 0
            survived = []
        log.write(f"# total={total} killed={killed} survived={len(survived)}\n".encode("utf-8", "surrogateescape"))

    return {
        "score": None if error or not total else killed / total,
        "total": total,
        "killed": killed,
        "survived": survived,
        "excluded": excluded,
        "unsupported": unsupported,
        "log_path": str(log_path),
        "log_sha256": _sha256(log_path),
        "error": error,
    }


def _language(path: str) -> str:
    return "javascript" if path.endswith(_JS_EXTS) else "python"


def _share_budget(available: dict[str, int], budget: int) -> dict[str, int]:
    """Split `budget` mutants deterministically: round-robin across LANGUAGES
    first (so every language with evaluable mutants gets a slot whenever the
    budget is at least the number of languages), then round-robin across the
    files of each language; a file or language with fewer mutants than its
    share leaves the rest to the others. With fewer slots than languages,
    languages are served in name order ("javascript" before "python")."""
    quota = {f: 0 for f in available}
    langs: dict[str, list[str]] = {}
    for f in sorted(available):
        langs.setdefault(_language(f), []).append(f)
    cursor = {lang: 0 for lang in langs}
    budget = max(budget, 0)
    while budget > 0:
        progressed = False
        for lang in sorted(langs):
            if budget <= 0:
                break
            files = langs[lang]
            for k in range(len(files)):
                f = files[(cursor[lang] + k) % len(files)]
                if quota[f] < available[f]:
                    quota[f] += 1
                    budget -= 1
                    cursor[lang] = (cursor[lang] + k + 1) % len(files)
                    progressed = True
                    break
        if not progressed:
            break
    return quota


def _mutate_in(
    wt: Path,
    cfg: VerifyConfig,
    py_files: dict[str, set[int]],
    js_files: dict[str, set[int]],
    select: list[str],
    log,
    timeout: float | None,
    max_mutants: int,
    unsupported: list[str],
    *,
    file_select: dict[str, list[str]] | None = None,
    excluded: list[str] | None = None,
) -> tuple[str | None, int, int, list[str]]:
    total = killed = 0
    survived: list[str] = []

    if cfg.install_command:
        code = _run(cfg.install_command, wt, log, timeout)
        if code != 0:
            return f"install_command exited {code}", 0, 0, []
    _clear_pycache(wt)

    file_select = file_select or {}

    def sel(rel: str) -> list[str]:
        return file_select.get(rel, select)

    # Baseline first, for every language: a suite that is broken or red
    # before mutation proves nothing about the mutants.
    started = time.monotonic()
    baseline_select: list[str] = []
    if select:
        for rel in py_files:
            baseline_select += sel(rel)
        baseline_select = list(dict.fromkeys(baseline_select or select))
    err, ok = _run_suite(wt, cfg, baseline_select, log, timeout)
    if err:
        return f"baseline run is broken: {err}", 0, 0, []
    if not ok:
        return "baseline tests fail before mutation", 0, 0, []
    # Mutants can loop forever (e.g. `i + 1` -> `i - 1`): bound each run.
    per_mutant = timeout if timeout is not None else (time.monotonic() - started) * 10 + 30

    # JavaScript/TypeScript: Stryker runs (and scores) its own mutants; we only
    # count a budgeted, deterministic subset of its results below.
    js_results: dict[str, list[tuple[Mutant, bool]]] = {}
    if js_files:
        if not _stryker_available(wt):
            unsupported.extend(js_files)
        else:
            report = wt / "reports" / "mutation" / "mutation.json"
            # Only a report written by THIS run counts: a stale one (e.g. committed
            # and carried into the snapshot) is removed first, and a failed run
            # never yields a score, whatever report exists (AC-103).
            report.unlink(missing_ok=True)
            code = _run(["npx", "--no-install", "stryker", "run"], wt, log, timeout)
            if code != 0:
                return f"stryker run failed (exit {code})", 0, 0, []
            try:
                k, s = parse_stryker_report(report, js_files)
            except FileNotFoundError:
                return f"stryker run failed (exit {code}) and wrote no report", 0, 0, []
            except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
                return f"stryker report unreadable (exit {code}): {safe_text(exc, EXC_TEXT)}", 0, 0, []
            for m, was_killed in [(m, True) for m in k] + [(m, False) for m in s]:
                js_results.setdefault(m.file, []).append((m, was_killed))
            for rel in js_results:
                js_results[rel].sort(key=lambda r: (r[0].lineno, r[0].description, not r[1]))

    per_file: dict[str, tuple[bytes, list[tuple[Mutant, str]]]] = {}
    for rel, lines in py_files.items():
        path = wt / rel
        try:
            original = path.read_bytes()
        except FileNotFoundError:
            log.write(f"# skip {rel}: not in snapshot\n".encode("utf-8", "surrogateescape"))
            continue
        try:
            source = original.decode("utf-8")
        except UnicodeDecodeError:
            unsupported.append(rel)
            continue
        skipped: list[Mutant] = []
        per_file[rel] = (original, generate_python_mutants(source, lines, file=rel, limit=max_mutants,
                                                           excluded=skipped))
        if excluded is not None:
            excluded.extend(str(m) for m in skipped)

    # One budget across every file of every language.
    available = {rel: len(ms) for rel, (_o, ms) in per_file.items()}
    available.update({rel: len(rs) for rel, rs in js_results.items()})
    quota = _share_budget(dict(sorted(available.items())), max_mutants)

    for rel, (original, all_mutants) in per_file.items():
        path = wt / rel
        mutants = spread(all_mutants, quota.get(rel, 0))
        if not mutants:
            continue
        try:
            for mutant, code in mutants:
                log.write(f"\n## mutant {mutant}\n".encode("utf-8", "surrogateescape"))
                path.write_text(code, encoding="utf-8")
                err, ok = _run_suite(wt, cfg, sel(rel), log, per_mutant)
                total += 1
                if err or not ok:
                    killed += 1
                    log.write(f"## killed ({err or 'tests failed'})\n".encode("utf-8", "surrogateescape"))
                else:
                    survived.append(str(mutant))
                    log.write(b"## SURVIVED\n")
        finally:
            path.write_bytes(original)

    for rel, results in sorted(js_results.items()):
        for mutant, was_killed in spread(results, quota.get(rel, 0)):
            total += 1
            log.write(f"\n## mutant {mutant} ({'killed' if was_killed else 'SURVIVED'} by stryker)\n".encode("utf-8", "surrogateescape"))
            if was_killed:
                killed += 1
            else:
                survived.append(str(mutant))

    return None, total, killed, survived
