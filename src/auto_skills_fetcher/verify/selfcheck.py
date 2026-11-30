"""Strict, deterministic self-check run by the verifier before a feature can
be green (spec §5.5 "嚴格自我檢查"). Nothing here trusts the agent's word:
every item is computed from git diffs, clean-worktree runs, or claim results
produced by the verifier itself.
"""
from __future__ import annotations

import ast
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import VerifyConfig, classify
from .runner import LOGS_DIR, _run_logged, _sha256, run_tests
from .snapshot import SnapshotError, clean_worktree, git_env, snapshot_commit
from .spec import Spec, features_for_path

ITEM_IDS = ("full_suite", "weakening", "untested_changes", "todo", "lint", "claims")

# Added lines that switch tests off or narrow the suite.
_WEAKENING_RE = re.compile(
    r"@unittest\.skip|unittest\.expectedFailure|\.skipTest\(|"
    r"\bpytest\.mark\.(?:skip|skipif|xfail)\b|\bpytest\.(?:skip|xfail)\(|"
    r"\b(?:it|test|describe|context)\.(?:skip|only|todo)\b|\.only\(|"
    r"\bx(?:it|test|describe)\(|\bt\.Skip(?:Now|f)?\(|#\[ignore\]"
)
# Added lines that comment out a test definition.
_COMMENTED_TEST_RE = re.compile(
    r"^\s*(?:#|//)\s*(?:async\s+def\s+test|def\s+test|(?:it|test|describe)\s*\(|func\s+Test|#\[test\])"
)
_ASSERT_RE = re.compile(r"\bassert|\bexpect\(")
_TODO_RE = re.compile(r"\bTODO\b|\bFIXME\b|\bNotImplementedError\b")
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_STUB_DECORATORS = {"abstractmethod", "overload", "abstractproperty"}


# ---------------------------------------------------------------- diff


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=root, env=git_env(), capture_output=True, text=True,
        errors="replace",
    )
    if proc.returncode != 0:
        raise SnapshotError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def _unquote(path: str) -> str:
    if path.startswith('"') and path.endswith('"'):
        path = path[1:-1].encode("latin-1", "backslashreplace").decode("unicode_escape")
        path = path.encode("latin-1", "replace").decode("utf-8", "replace")
    return path


def _strip_prefix(path: str) -> str | None:
    path = _unquote(path.strip())
    if path == "/dev/null":
        return None
    return path[2:] if path[:2] in ("a/", "b/") else path


def changed_files(root: Path, base: str = "HEAD") -> dict[str, dict[str, Any]]:
    """Working tree vs `base`: `{relpath: {"status", "added": [(lineno, text)],
    "removed": [text]}}`. Untracked, non-ignored files count as fully added."""
    root = Path(root).resolve()
    out: dict[str, dict[str, Any]] = {}
    diff = _git(root, "diff", "-U0", "--no-color", "--no-ext-diff", "--no-renames", base, "--")
    cur: dict[str, Any] | None = None
    old_path: str | None = None
    new_lineno = 0
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            cur, old_path = None, None
            continue
        if line.startswith("--- ") and cur is None:
            old_path = _strip_prefix(line[4:])
            continue
        if line.startswith("+++ ") and cur is None:
            new_path = _strip_prefix(line[4:])
            path = new_path or old_path
            if path is None:
                continue
            status = "deleted" if new_path is None else ("added" if old_path is None else "modified")
            cur = out.setdefault(path, {"status": status, "added": [], "removed": []})
            continue
        if cur is None:
            continue
        m = _HUNK_RE.match(line)
        if m:
            new_lineno = int(m.group(1))
            continue
        if line.startswith("+"):
            cur["added"].append((new_lineno, line[1:]))
            new_lineno += 1
        elif line.startswith("-"):
            cur["removed"].append(line[1:])

    untracked = _git(root, "ls-files", "-z", "-o", "--exclude-standard").split("\0")
    for rel in filter(None, untracked):
        path = root / rel
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            out[rel] = {"status": "added", "added": [], "removed": []}
            continue
        out[rel] = {
            "status": "added",
            "added": [(i, l) for i, l in enumerate(text.splitlines(), start=1)],
            "removed": [],
        }
    return out


# ---------------------------------------------------------------- items


def _item(item_id: str, ok: bool, detail: str, **extra: Any) -> dict:
    return {"id": item_id, "ok": ok, "detail": detail, **extra}


def _check_full_suite(root: Path, cfg: VerifyConfig) -> dict:
    res = run_tests(root, cfg, clean=True)
    extra = {"log_path": str(res.log_path), "log_sha256": res.log_sha256, "snapshot": res.snapshot}
    if res.error:
        return _item("full_suite", False, f"suite broken: {res.error}", **extra)
    bad = [f"{c.classname}.{c.name}={c.status}" for c in res.cases if c.status in ("failed", "error")]
    if res.exit_code != 0 or bad:
        shown = ", ".join(bad[:20]) or "(no failing case reported)"
        return _item("full_suite", False, f"exit {res.exit_code}; failing: {shown}", **extra)
    skipped = sum(1 for c in res.cases if c.status == "skipped")
    detail = f"{len(res.cases)} case(s) passed in clean worktree"
    if skipped:
        detail += f" ({skipped} skipped)"
    return _item("full_suite", True, detail, **extra)


def _check_weakening(cfg: VerifyConfig, diff: dict) -> dict:
    findings: list[str] = []
    for path, info in sorted(diff.items()):
        if classify(path, cfg) != "test":
            continue
        for lineno, text in info["added"]:
            if _WEAKENING_RE.search(text):
                findings.append(f"{path}:{lineno}: added skip/xfail/only: {text.strip()}")
            elif _COMMENTED_TEST_RE.search(text):
                findings.append(f"{path}:{lineno}: commented-out test: {text.strip()}")
        removed = sum(1 for t in info["removed"] if _ASSERT_RE.search(t))
        added = sum(1 for _, t in info["added"] if _ASSERT_RE.search(t))
        if removed > added:
            findings.append(
                f"{path}: {removed - added} assert/expect( line(s) deleted "
                f"(removed {removed}, added {added})"
            )
    if findings:
        return _item("weakening", False, "\n".join(findings))
    return _item("weakening", True, "no test weakening in diff")


def _check_untested(cfg: VerifyConfig, specs: list[Spec], diff: dict) -> dict:
    untested = [
        path for path, info in sorted(diff.items())
        if info["status"] != "deleted"
        and classify(path, cfg) == "impl"
        and not features_for_path(specs, path)
    ]
    if untested:
        return _item(
            "untested_changes", False,
            "changed impl files not covered by any spec paths: " + ", ".join(untested),
            files=untested,
        )
    return _item("untested_changes", True, "every changed impl file belongs to a spec")


def _is_docstring(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _is_stub_stmt(node: ast.stmt) -> bool:
    return isinstance(node, ast.Pass) or (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and node.value.value is Ellipsis
    )


def _decorator_names(fn: ast.AST) -> set[str]:
    names = set()
    for d in getattr(fn, "decorator_list", []):
        target = d.func if isinstance(d, ast.Call) else d
        if isinstance(target, ast.Attribute):
            names.add(target.attr)
        elif isinstance(target, ast.Name):
            names.add(target.id)
    return names


def _empty_functions(source: str) -> list[tuple[str, int, int]]:
    """(name, first_line, last_line) of functions whose body is only
    `pass`/`...` (an optional docstring aside). Abstract/overload stubs and
    Protocol members are legitimate and skipped."""
    tree = ast.parse(source)
    out: list[tuple[str, int, int]] = []
    protocol_bodies: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            bases = {getattr(b, "id", getattr(b, "attr", "")) for b in node.bases}
            if "Protocol" in bases:
                protocol_bodies.update(id(s) for s in node.body)
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if id(node) in protocol_bodies or _decorator_names(node) & _STUB_DECORATORS:
            continue
        body = list(node.body)
        if body and _is_docstring(body[0]):
            body = body[1:]
        if body and all(_is_stub_stmt(s) for s in body):
            first = min([node.lineno] + [d.lineno for d in node.decorator_list])
            out.append((node.name, first, node.end_lineno or node.lineno))
    return out


def _check_todo(root: Path, cfg: VerifyConfig, diff: dict) -> dict:
    findings: list[str] = []
    for path, info in sorted(diff.items()):
        if info["status"] == "deleted" or classify(path, cfg) == "ignored":
            continue
        for lineno, text in info["added"]:
            if _TODO_RE.search(text):
                findings.append(f"{path}:{lineno}: {text.strip()}")
        if not path.endswith(".py") or not info["added"]:
            continue
        added_lines = {n for n, _ in info["added"]}
        try:
            source = (root / path).read_text(encoding="utf-8")
            stubs = _empty_functions(source)
        except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
            continue  # unparsable files are the full suite's problem
        for name, first, last in stubs:
            if any(first <= n <= last for n in added_lines):
                findings.append(f"{path}:{first}: empty function body: {name}()")
    if findings:
        return _item("todo", False, "\n".join(findings))
    return _item("todo", True, "no TODO/FIXME/NotImplementedError/empty bodies added")


def _check_lint(root: Path, cfg: VerifyConfig) -> dict:
    if not cfg.lint_commands:
        return _item("lint", True, "no lint_commands configured")
    logs = root / LOGS_DIR
    logs.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    log_path = logs / f"{stamp}-lint.log"
    failures: list[str] = []
    with log_path.open("wb") as log:
        try:
            sha = snapshot_commit(root)
            with clean_worktree(root, sha) as wt:
                for cmd in cfg.lint_commands:
                    code = _run_logged(list(cmd), wt, log, None)
                    if code != 0:
                        failures.append(f"`{' '.join(cmd)}` exited {code}")
        except (SnapshotError, OSError) as exc:
            failures.append(f"clean worktree failed: {exc}")
    extra = {"log_path": str(log_path), "log_sha256": _sha256(log_path)}
    if failures:
        return _item("lint", False, "; ".join(failures), **extra)
    return _item("lint", True, f"{len(cfg.lint_commands)} lint command(s) exited 0", **extra)


def _check_claims(claim_results: list[dict] | None) -> dict:
    if not claim_results:
        return _item("claims", True, "no claims recorded")
    bad = [
        f"{r.get('ac_id', '?')}/{r.get('kind', '?')}: {r.get('detail', 'not ok')}"
        for r in claim_results
        if r.get("ok") is not True
    ]
    if bad:
        return _item("claims", False, "claims not reproduced: " + "; ".join(bad))
    return _item("claims", True, f"{len(claim_results)} claim(s) reproduced ok")


# ---------------------------------------------------------------- entry


def selfcheck(
    root: Path,
    cfg: VerifyConfig,
    specs: list[Spec],
    base: str = "HEAD",
    claim_results: list[dict] | None = None,
) -> dict:
    """Run every self-check item; `ok` only when all items pass.

    `claim_results` are the verifier-produced claim records (each with `ok`)
    of the feature(s) being checked; the caller reads them from receipts.
    """
    root = Path(root).resolve()
    items: list[dict] = [_check_full_suite(root, cfg)]
    try:
        diff = changed_files(root, base)
    except (SnapshotError, OSError) as exc:
        why = f"cannot diff against {base}: {exc}"
        items += [_item(i, False, why) for i in ("weakening", "untested_changes", "todo")]
    else:
        items.append(_check_weakening(cfg, diff))
        items.append(_check_untested(cfg, specs, diff))
        items.append(_check_todo(root, cfg, diff))
    items.append(_check_lint(root, cfg))
    items.append(_check_claims(claim_results))
    return {"ok": all(i["ok"] for i in items), "items": items}
