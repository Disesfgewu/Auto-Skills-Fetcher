"""Mutation testing over changed lines, run in a single clean worktree.

Python files are mutated with `ast` (one mutant per mutation site); `.ts`/`.js`
files are delegated to Stryker when `npx stryker` is available. A mutant is
"killed" when the selected tests fail *or* the run errors (crash, collection
or import error, timeout): either way the change was noticed.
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

from .config import VerifyConfig
from .runner import LOGS_DIR, _is_pytest, _pytest_k, _selected, parse_junit
from .snapshot import SnapshotError, clean_worktree, git_env, snapshot_commit

MAX_MUTANTS = 30

_CMP_SWAP: dict[type, type] = {
    ast.Lt: ast.LtE, ast.LtE: ast.Lt,
    ast.Gt: ast.GtE, ast.GtE: ast.Gt,
    ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
}
_CMP_SYM = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=", ast.Eq: "==", ast.NotEq: "!="}

_JS_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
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

            yield "number+1", f"{val!r} -> {val + 1!r}", apply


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


def generate_python_mutants(
    source: str, lines: set[int] | None, *, file: str = "", limit: int = MAX_MUTANTS
) -> list[tuple[Mutant, str]]:
    """Mutated sources for every mutation site whose node starts on a line in
    `lines` (all lines when None), in source order, at most `limit`."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    skip = _annotation_nodes(tree)
    nodes = list(ast.walk(tree))
    # A `return` directly at module level is impossible; inside a generator
    # `return None` is still valid, so every Return node is a candidate.
    candidates: list[tuple[int, int, int, str, str, Callable]] = []
    for idx, node in enumerate(nodes):
        lineno = getattr(node, "lineno", None)
        if lineno is None or id(node) in skip:
            continue
        if lines is not None and lineno not in lines:
            continue
        for op, desc, apply in _sites(node, ret_ok=True):
            candidates.append((lineno, getattr(node, "col_offset", 0), idx, op, desc, apply))
    candidates.sort(key=lambda c: (c[0], c[1], c[2]))

    out: list[tuple[Mutant, str]] = []
    original_dump = ast.dump(tree)
    for lineno, _col, idx, op, desc, apply in candidates:
        if len(out) >= limit:
            break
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
        out.append((Mutant(file, lineno, op, desc), code + "\n"))
    return out


# ---------------------------------------------------------------- changed lines

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def _git_out(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=off", *args],
        cwd=root, env=git_env(), capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise SnapshotError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def changed_lines(root: Path, base: str = "HEAD") -> dict[str, set[int]]:
    """Lines added/modified relative to `base` (from `git diff -U0`), plus all
    lines of untracked, non-ignored files. Pure deletions add no lines."""
    root = Path(root).resolve()
    out: dict[str, set[int]] = {}
    current: str | None = None
    diff = _git_out(root, "diff", "-U0", "--no-color", "--no-ext-diff", "--no-renames", base, "--")
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = line[4:]
            current = path[2:] if path.startswith("b/") else None
            continue
        m = _HUNK_RE.match(line)
        if m and current:
            start = int(m.group(1))
            count = int(m.group(2)) if m.group(2) is not None else 1
            if count:
                out.setdefault(current, set()).update(range(start, start + count))

    untracked = _git_out(root, "ls-files", "-z", "--others", "--exclude-standard")
    for rel in filter(None, untracked.split("\0")):
        p = root / rel
        if not p.is_file():
            continue
        try:
            n = len(p.read_bytes().splitlines())
        except OSError:
            continue
        out.setdefault(rel, set()).update(range(1, n + 1))
    return {k: v for k, v in out.items() if v}


# ---------------------------------------------------------------- stryker


def parse_stryker_report(
    path: Path, files_lines: dict[str, set[int]]
) -> tuple[list[Mutant], list[Mutant]]:
    """(killed, survived) mutants from a Stryker `mutation.json`, restricted to
    the given files/lines. Ignored/pending mutants are left out."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    killed: list[Mutant] = []
    survived: list[Mutant] = []
    for fpath, info in (data.get("files") or {}).items():
        rel = fpath.replace("\\", "/")
        lines = files_lines.get(rel)
        if lines is None:
            continue
        for m in info.get("mutants") or []:
            line = ((m.get("location") or {}).get("start") or {}).get("line")
            if line not in lines:
                continue
            desc = m.get("mutatorName", "?")
            if m.get("replacement"):
                desc += f" -> {m['replacement']}"
            mutant = Mutant(rel, int(line), "stryker", desc)
            status = m.get("status")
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
    log.write(f"$ {' '.join(cmd)}\n  (cwd: {cwd})\n".encode())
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
        log.write(f"command not found: {exc}\n".encode())
        code = 127
    except subprocess.TimeoutExpired:
        log.write(f"timed out after {timeout}s\n".encode())
        code = 124
    except OSError as exc:
        log.write(f"cannot run command: {exc}\n".encode())
        code = 126
    log.write(f"[exit {code}]\n".encode())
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
        cases = parse_junit(junit)
    except ET.ParseError as exc:
        return f"unparseable JUnit report: {exc}", False
    if select:
        cases = [c for c in cases if _selected(c, select)]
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

    Returns `{score, total, killed, survived, unsupported, log_path,
    log_sha256, error}`. `error` is set (and nothing is scored) when the
    worktree cannot be built or the unmutated baseline does not pass.
    `score` is 1.0 when there is nothing to mutate.
    """
    root = Path(root).resolve()
    select = list(select or [])
    logs = root / LOGS_DIR
    logs.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    log_path = logs / f"{stamp}-mutation.log"

    total = killed = 0
    survived: list[str] = []
    unsupported: list[str] = []
    error: str | None = None

    py_files = {f: l for f, l in sorted(files_lines.items()) if f.endswith(".py")}
    js_files = {f: l for f, l in sorted(files_lines.items()) if f.endswith(_JS_EXTS)}
    unsupported.extend(
        f for f in sorted(files_lines) if f not in py_files and f not in js_files
    )

    with log_path.open("wb") as log:
        log.write(f"# verify mutation run files={sorted(files_lines)}\n".encode())
        try:
            snapshot = snapshot_commit(root)
        except (SnapshotError, OSError) as exc:
            snapshot, error = "", f"snapshot failed: {exc}"
        if error is None and not cfg.test_command:
            error = "no test_command configured"
        if error is None and (py_files or js_files):
            try:
                with clean_worktree(root, snapshot) as wt:
                    error, total, killed, survived = _mutate_in(
                        wt, cfg, py_files, js_files, select, log, timeout,
                        max_mutants, unsupported,
                    )
            except (SnapshotError, OSError) as exc:
                error = f"worktree failed: {exc}"
        if error:
            log.write(f"[verify error] {error}\n".encode())
            total = killed = 0
            survived = []
        log.write(f"# total={total} killed={killed} survived={len(survived)}\n".encode())

    return {
        "score": (killed / total) if total else (0.0 if error else 1.0),
        "total": total,
        "killed": killed,
        "survived": survived,
        "unsupported": unsupported,
        "log_path": str(log_path),
        "log_sha256": _sha256(log_path),
        "error": error,
    }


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
) -> tuple[str | None, int, int, list[str]]:
    total = killed = 0
    survived: list[str] = []

    if cfg.install_command:
        code = _run(cfg.install_command, wt, log, timeout)
        if code != 0:
            return f"install_command exited {code}", 0, 0, []
    _clear_pycache(wt)

    if py_files:
        started = time.monotonic()
        err, ok = _run_suite(wt, cfg, select, log, timeout)
        if err:
            return f"baseline run is broken: {err}", 0, 0, []
        if not ok:
            return "baseline tests fail before mutation", 0, 0, []
        # Mutants can loop forever (e.g. `i + 1` -> `i - 1`): bound each run.
        per_mutant = timeout if timeout is not None else (time.monotonic() - started) * 10 + 30

        for rel, lines in py_files.items():
            if total >= max_mutants:
                break
            path = wt / rel
            if not path.is_file():
                log.write(f"# skip {rel}: not in snapshot\n".encode())
                continue
            original = path.read_bytes()
            try:
                source = original.decode("utf-8")
            except UnicodeDecodeError:
                unsupported.append(rel)
                continue
            mutants = generate_python_mutants(
                source, lines, file=rel, limit=max_mutants - total
            )
            try:
                for mutant, code in mutants:
                    log.write(f"\n## mutant {mutant}\n".encode())
                    path.write_text(code, encoding="utf-8")
                    err, ok = _run_suite(wt, cfg, select, log, per_mutant)
                    total += 1
                    if err or not ok:
                        killed += 1
                        log.write(f"## killed ({err or 'tests failed'})\n".encode())
                    else:
                        survived.append(str(mutant))
                        log.write(b"## SURVIVED\n")
            finally:
                path.write_bytes(original)

    if js_files:
        if not _stryker_available(wt):
            unsupported.extend(js_files)
        else:
            code = _run(["npx", "--no-install", "stryker", "run"], wt, log, timeout)
            report = wt / "reports" / "mutation" / "mutation.json"
            if code != 0 and not report.is_file():
                unsupported.extend(js_files)
            else:
                try:
                    k, s = parse_stryker_report(report, js_files)
                except (OSError, ValueError) as exc:
                    log.write(f"stryker report unreadable: {exc}\n".encode())
                    unsupported.extend(js_files)
                else:
                    total += len(k) + len(s)
                    killed += len(k)
                    survived.extend(str(m) for m in s)

    return None, total, killed, survived
