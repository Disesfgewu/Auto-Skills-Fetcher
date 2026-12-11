"""Strict, deterministic self-check run by the verifier before a feature can
be green (spec §5.5 "嚴格自我檢查"). Nothing here trusts the agent's word:
every item is computed from git diffs, clean-worktree runs, or claim results
produced by the verifier itself.
"""
from __future__ import annotations

import ast
import difflib
import os
import re
import subprocess
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import classify, EXC_TEXT, git_lines, safe_text, SHORT_TEXT, source_lines, VerifyConfig
from .boundary import SELFCHECK_DETAIL, bound_limit
from .runner import LOGS_DIR, _run_logged, _sha256, run_tests
from .snapshot import SnapshotError, clean_worktree, git_env, snapshot_commit
from .spec import Spec, features_for_path

ITEM_IDS = ("full_suite", "weakening", "untested_changes", "todo", "lint", "claims")

# Added lines that switch tests off or narrow the suite.
_WEAKENING_RE = re.compile(
    r"@\s*unittest\s*\.\s*skip\b|\bunittest\s*\.\s*expectedFailure\b|\.\s*skipTest\s*\(|"
    r"\bpytest\s*\.\s*mark\s*\.\s*(?:skip|skipif|xfail)\b|"
    r"\bpytest\s*\.\s*(?:skip|xfail|importorskip|exit)\s*\(|"
    r"\b(?:it|test|describe|context)\s*\.\s*(?:skip|only|todo)\b|\.\s*only\s*\(|"
    r"\bx(?:it|test|describe)\s*\(|\bt\s*\.\s*Skip(?:Now|f)?\s*\(|#\[ignore\]"
)
# Added lines that comment out a test definition.
_COMMENTED_TEST_RE = re.compile(
    r"^\s*(?:#|//)\s*(?:async\s+def\s+test|def\s+test|(?:it|test|describe)\s*\(|func\s+Test|#\[test\])"
)
_ASSERT_RE = re.compile(r"\bassert|\bexpect\(")
_TODO_RE = re.compile(r"\bTODO\b|\bFIXME\b|\bNotImplementedError\b")
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_PATCH_HEADERS = ("diff --git ", "index ", "old mode ", "new mode ",
                  "new file mode ", "deleted file mode ", "similarity index ",
                  "dissimilarity index ", "rename from ", "rename to ",
                  "copy from ", "copy to ", "Binary files ", "--- ", "+++ ")
_NO_NEWLINE = "\\ No newline at end of file"
_STUB_DECORATORS = {"abstractmethod", "overload", "abstractproperty"}


# ---------------------------------------------------------------- diff


def _git(root: Path, *args: str) -> str:
    from .snapshot import git_run

    code, out, err = git_run(root, *args)  # bytes, no newline translation (AC-125)
    if code != 0:
        raise SnapshotError(f"git {' '.join(args)} failed: {err.strip()}")
    return out


_STATUS = {"A": "added", "D": "deleted"}


def diff_status(root: Path, *diff_args: str) -> dict[str, str]:
    """The COMPLETE set of changed paths for `git diff <diff_args>`, from
    `--name-status -z` (renames split into delete + add): empty files,
    binary files and mode-only changes have no text hunk but are listed here
    (AC-123). Paths come raw from git (no quoting, nothing rewritten)."""
    out: dict[str, str] = {}
    raw = _git(root, "diff", "--name-status", "-z", "--no-renames", "--no-ext-diff", *diff_args)
    parts = raw.split("\0")
    i = 0
    while i + 1 < len(parts):
        code, path = parts[i], parts[i + 1]
        i += 2
        if not code or not path:
            continue
        out[path] = _STATUS.get(code[0], "modified")
    return out


def _hunks(patch: str) -> dict[str, list]:
    """Added and removed coordinates of one unified diff file.

    Keep `removed` as text for assertion counting; `removed_lines` carries
    the corresponding old-file coordinates. Patch headers never supply names.
    """
    added: list[tuple[int, str]] = []
    removed: list[str] = []
    removed_lines: list[tuple[int, str]] = []
    old, new, old_end, new_end = 0, 0, 0, 0
    in_hunk = False
    completed = False
    started = False
    last_body = False
    file_header = False
    old_header = False
    new_header = False
    for line in git_lines(patch):
        m = _HUNK_RE.match(line)
        if m:
            if in_hunk:
                raise ValueError("diff hunk ended before its header counts were consumed")
            old, new = int(m.group(1)), int(m.group(3))
            old_end = old + (int(m.group(2)) if m.group(2) is not None else 1)
            new_end = new + (int(m.group(4)) if m.group(4) is not None else 1)
            in_hunk = old != old_end or new != new_end
            completed = not in_hunk
            started = True
            last_body = False
            continue
        elif line == _NO_NEWLINE and started and last_body:
            last_body = False
            continue
        elif line.startswith("@@"):
            raise ValueError("invalid diff hunk header")
        elif not in_hunk:
            if completed:
                raise ValueError("diff hunk contains lines beyond its header counts")
            if not line.startswith(_PATCH_HEADERS):
                raise ValueError("invalid diff file header")
            if line.startswith("diff --git "):
                if file_header:
                    raise ValueError("second file in single-file diff")
                file_header = True
            elif line.startswith("--- "):
                if old_header or new_header:
                    raise ValueError("duplicate old-file header")
                old_header = True
            elif line.startswith("+++ "):
                if new_header or not old_header:
                    raise ValueError("unexpected new-file header")
                new_header = True
            continue
        elif line.startswith("\\"):
            raise ValueError("invalid no-newline marker in diff hunk")
        elif not line or line.startswith(" "):
            old += 1
            new += 1
            last_body = True
        elif line.startswith("+"):
            added.append((new, line[1:]))
            new += 1
            last_body = True
        elif line.startswith("-"):
            removed.append(line[1:])
            removed_lines.append((old, line[1:]))
            old += 1
            last_body = True
        else:
            raise ValueError("invalid line in diff hunk")
        if old > old_end or new > new_end:
            raise ValueError("diff hunk exceeds its header counts")
        if old == old_end and new == new_end:
            in_hunk = False
            completed = True
    if in_hunk:
        raise ValueError("diff hunk ended before its header counts were consumed")
    return {"added": added, "removed": removed, "removed_lines": removed_lines}


_MAX_DIFF_BLOB = 16 * 1024 * 1024


def _raw_git(root: Path, *args: str) -> bytes:
    from .snapshot import git_run_bytes

    code, out, err = git_run_bytes(root, *args)
    if code:
        raise SnapshotError(f"git {' '.join(args)} failed: {err.strip()}")
    return out


def _version_bytes(root: Path, version: str | None, path: str) -> bytes:
    """Read a blob without git's diff, conversion, attribute or filter layer."""
    if version is None:
        target = root / path
        try:
            if target.is_symlink():
                return os.fsencode(os.readlink(target))
            return target.read_bytes()
        except FileNotFoundError:
            return b""
    if version == "":
        listing = _raw_git(root, "ls-files", "-s", "-z", "--", ":(literal)" + path)
    else:
        listing = _raw_git(root, "ls-tree", "-z", version, "--", ":(literal)" + path)
    for record in listing.split(b"\0"):
        if not record:
            continue
        head, name = record.split(b"\t", 1)
        if name.decode("utf-8", "surrogateescape") != path:
            continue
        fields = head.split()
        if version == "" and fields[2] != b"0":
            raise SnapshotError(f"unmerged index entry: {safe_text(path)}")
        if version != "" and fields[1] != b"blob":
            raise SnapshotError(f"not a blob: {safe_text(path)}")
        oid = fields[1 if version == "" else 2].decode("ascii")
        return _raw_git(root, "cat-file", "blob", oid)
    return b""


def _line_evidence(old: bytes, new: bytes) -> dict[str, Any]:
    """Compare decoded source lines; line terminators do not count as text."""
    if len(old) > _MAX_DIFF_BLOB or len(new) > _MAX_DIFF_BLOB:
        return {"added": [], "removed": [], "removed_lines": [], "undecodable": True}
    try:
        old_lines = source_lines(old.decode("utf-8-sig"))
        new_lines = source_lines(new.decode("utf-8-sig"))
    except UnicodeDecodeError:
        return {"added": [], "removed": [], "removed_lines": [], "undecodable": True}
    added: list[tuple[int, str]] = []
    removed: list[str] = []
    removed_lines: list[tuple[int, str]] = []
    for tag, i, j, k, m in difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes():
        if tag in ("insert", "replace"):
            added.extend((n + 1, new_lines[n]) for n in range(k, m))
        if tag in ("delete", "replace"):
            removed.extend(old_lines[n] for n in range(i, j))
            removed_lines.extend((n + 1, old_lines[n]) for n in range(i, j))
    return {"added": added, "removed": removed, "removed_lines": removed_lines}


def diff_files(root: Path, *args: str) -> dict[str, dict[str, Any]]:
    """Exact changed paths from git; line evidence from raw versions."""
    if len(args) == 1:
        old_version, new_version = args[0], None
    elif len(args) == 2 and args[0] == "--cached":
        old_version, new_version = args[1], ""
    elif len(args) == 2:
        old_version, new_version = args
    else:
        raise ValueError("expected base, --cached base, or old new")
    root = Path(root).resolve()
    out: dict[str, dict[str, Any]] = {}
    for path, status in diff_status(root, *args, "--").items():
        old = b"" if status == "added" else _version_bytes(root, old_version, path)
        new = b"" if status == "deleted" else _version_bytes(root, new_version, path)
        out[path] = {"status": status, **_line_evidence(old, new)}
    return out


def changed_files(root: Path, base: str = "HEAD") -> dict[str, dict[str, Any]]:
    """Working tree vs `base`: `{relpath: {"status", "added": [(lineno, text)],
    "removed": [text]}}`. Untracked, non-ignored files count as fully added."""
    root = Path(root).resolve()
    out = diff_files(root, base)
    untracked = _git(root, "ls-files", "-z", "-o", "--exclude-standard").split("\0")
    for rel in filter(None, untracked):
        path = root / rel
        try:
            content = path.read_bytes()
        except FileNotFoundError:
            continue  # deleted since git listed it
        # Any other OSError propagates: an unreadable file is not empty.
        out[rel] = {"status": "added", **_line_evidence(b"", content)}
    return out


# ---------------------------------------------------------------- items


def _item(item_id: str, ok: bool, detail: str, **extra: Any) -> dict:
    # Bounded at construction (AC-115): test names, paths and output excerpts
    # in a detail never exceed SUITE_BOUND per line / 50 lines. `extra` holds
    # data (log_path, log_sha256, snapshot) that is later read and hashed, so
    # it is kept verbatim -- never display-escaped or truncated (AC-128).
    return {"id": item_id, "ok": ok, "detail": bound_limit(detail, SELFCHECK_DETAIL), **extra}


def _check_full_suite(root: Path, cfg: VerifyConfig, cases: list | None = None) -> dict:
    res = run_tests(root, cfg, clean=True)
    if cases is not None:
        cases.extend(res.cases)
    extra = {"log_path": str(res.log_path), "log_sha256": res.log_sha256, "snapshot": res.snapshot}
    if res.error:
        return _item("full_suite", False, f"suite broken: {safe_text(res.error)}", **extra)
    bad = [f"{c.classname}.{c.name}={c.status}" for c in res.cases if c.status in ("failed", "error")]
    if res.exit_code != 0 or bad:
        shown = ", ".join(bad[:20]) or "(no failing case reported)"
        return _item("full_suite", False, f"exit {safe_text(res.exit_code)}; failing: {shown}", **extra)
    skipped = sum(1 for c in res.cases if c.status == "skipped")
    detail = f"{len(res.cases)} case(s) passed in clean worktree"
    if skipped:
        detail += f" ({skipped} skipped)"
    return _item("full_suite", True, detail, **extra)


_STRING_RE = re.compile(r"""("[^"\\]*(?:\\.[^"\\]*)*"|'[^'\\]*(?:\\.[^'\\]*)*')""")
_PY_COMMENT_RE = re.compile(r"#.*$")
_JS_COMMENT_RE = re.compile(r"//.*$")  # not for Python: `//` is floor division there


def _count_asserts(line: str, path: str = "") -> int:
    """`assert` / `assertX(` / `expect(` occurrences in one diff line, not
    counting ones inside string literals or line comments (`#` in Python,
    `//` elsewhere), so a deleted assertion cannot be "replaced" by a comment
    or a string."""
    code = _STRING_RE.sub('""', line)
    code = (_PY_COMMENT_RE if path.endswith(".py") else _JS_COMMENT_RE).sub("", code)
    return len(_ASSERT_RE.findall(code))


def _py_assertions(source: str) -> int | None:
    """Assertions in Python source by AST: `assert` statements plus calls to
    `assert*` / `expect` (unittest, mock, pytest helpers). Strings, comments
    and docstrings never count. None when the source does not parse."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    n = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            n += 1
        elif isinstance(node, ast.Call):
            f = node.func
            name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
            if name.startswith("assert") or name == "expect":
                n += 1
    return n


class _Unreadable(Exception):
    """A version of a test file could not be read (git/OS failure): the
    weakening check cannot verify it and must fail closed (AC-119)."""


def _py_versions(root: Path, base: str, path: str, head: str | None = None,
                 added: bool = False) -> tuple[str, str]:
    """Read both versions with the same working-tree/index/revision semantics."""
    try:
        before = "" if added else _git(root, "show", f"{base}:{path}")
        if head is None:
            now = (root / path).read_text(encoding="utf-8")
        else:
            now = _git(root, "show", f"{head}:{path}")
    except (SnapshotError, OSError) as exc:
        raise _Unreadable(safe_text(exc, SHORT_TEXT)) from None
    return before, now


def _py_assertion_counts(root: Path, base: str, path: str, head: str | None = None) -> tuple[int, int] | None:
    """(before, now) assertion counts; None when either version does not parse."""
    before_source, now_source = _py_versions(root, base, path, head)
    before, now = _py_assertions(before_source), _py_assertions(now_source)
    return None if before is None or now is None else (before, now)


_DISABLING_NAMES = {"skip", "skipif", "skipIf", "skipUnless", "xfail",
                    "importorskip", "exit", "expectedFailure", "SkipTest", "skipTest"}
_TEST_SUPPORT_NAMES = frozenset({"conftest.py", "pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml"})


def _is_test_support(path: str) -> bool:
    return Path(path).name in _TEST_SUPPORT_NAMES


def _py_disabling_count(source: str) -> int | None:
    """Count executable test-disabling constructs, resolving import aliases."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    nodes = list(ast.walk(tree))
    aliases: dict[str, set[str]] = {}
    assignments: list[tuple[str, ast.AST]] = []

    def relevant(origin: str) -> bool:
        return (origin.partition(".")[0] in {"pytest", "_pytest", "unittest"}
                and origin.count(".") < 8)

    def bindings(node: ast.AST):
        pairs = []
        if isinstance(node, ast.Assign):
            pairs = [(target, node.value) for target in node.targets]
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
            if node.value is not None:
                pairs = [(node.target, node.value)]
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            pairs = [(node.target, node.iter)]
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            pairs = [(item.optional_vars, item.context_expr) for item in node.items
                     if item.optional_vars is not None]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            args = node.args
            positional = args.posonlyargs + args.args
            pairs = list(zip(positional[-len(args.defaults):], args.defaults)) if args.defaults else []
            pairs += [(arg, value) for arg, value in zip(args.kwonlyargs, args.kw_defaults)
                      if value is not None]
        for target, value in pairs:
            for part in ast.walk(target):
                if isinstance(part, (ast.Name, ast.arg)):
                    yield (part.id if isinstance(part, ast.Name) else part.arg), value

    for node in nodes:
        if isinstance(node, ast.Import):
            for item in node.names:
                origin = item.name if item.asname else item.name.split(".")[0]
                if relevant(origin):
                    aliases.setdefault(item.asname or item.name.split(".")[0], set()).add(origin)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for item in node.names:
                if item.name == "*":
                    names = _DISABLING_NAMES | ({"mark"} if node.module.partition(".")[0]
                                                  in {"pytest", "_pytest"} else set())
                    for imported in names:
                        origin = f"{node.module}.{imported}"
                        if relevant(origin):
                            aliases.setdefault(imported, set()).add(origin)
                else:
                    origin = f"{node.module}.{item.name}"
                    if relevant(origin):
                        aliases.setdefault(item.asname or item.name, set()).add(origin)
        assignments.extend(bindings(node))

    def constant_string(node: ast.AST) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = constant_string(node.left), constant_string(node.right)
            if left is not None and right is not None:
                return left + right
        return None

    # Without a disabling terminal in executable syntax or an import, no
    # alias chain in this file can end in a disabling construct.
    if not (any(origin.rsplit(".", 1)[-1] in _DISABLING_NAMES
                for origins in aliases.values() for origin in origins)
            or any(isinstance(node, ast.Attribute)
                   and node.attr in _DISABLING_NAMES | {"Exception"}
                   or isinstance(node, ast.Call)
                   and isinstance(node.func, ast.Name) and node.func.id == "getattr"
                   and len(node.args) >= 2
                   and constant_string(node.args[1]) in _DISABLING_NAMES | {"Exception"}
                   for node in nodes)):
        return 0

    def name(node: ast.AST, memo: dict[ast.AST, set[str]]) -> set[str]:
        if node in memo:
            return memo[node]
        if isinstance(node, ast.Name):
            origins = aliases.get(node.id, set())
        elif isinstance(node, ast.Attribute):
            origins = {origin for parent in name(node.value, memo)
                       if relevant(origin := parent + "." + node.attr)}
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id == "getattr" and len(node.args) >= 2):
            attr = constant_string(node.args[1])
            origins = ({origin for parent in name(node.args[0], memo)
                        if relevant(origin := parent + "." + attr)}
                       if attr is not None else set())
        else:
            origins = set()
        memo[node] = origins
        return origins

    # Index each value once, then revisit only bindings that depend on a
    # newly discovered alias. Capped relevant origins make cycles finite.
    value_nodes: list[list[ast.AST]] = []
    dependents: dict[str, set[int]] = {}
    for index, (_, value) in enumerate(assignments):
        parts = list(ast.walk(value))
        value_nodes.append([part for part in parts if isinstance(part, (ast.Name, ast.Attribute, ast.Call))])
        for part in parts:
            if isinstance(part, ast.Name):
                dependents.setdefault(part.id, set()).add(index)
    queue = deque(range(len(assignments)))
    pending = set(queue)
    while queue:
        index = queue.popleft()
        pending.remove(index)
        target, _ = assignments[index]
        memo: dict[ast.AST, set[str]] = {}
        origins = {origin for part in value_nodes[index] for origin in name(part, memo)}
        bound = aliases.setdefault(target, set())
        if not origins <= bound:
            bound.update(origins)
            for dependent in dependents.get(target, ()):
                if dependent not in pending:
                    queue.append(dependent)
                    pending.add(dependent)

    def disabling(origin: str) -> bool:
        parts = origin.split(".")
        return (parts[0] in {"pytest", "_pytest", "unittest"}
                and (parts[-1] in _DISABLING_NAMES
                     or len(parts) > 2 and parts[-1] == "Exception"
                     and parts[-2] in {"skip", "xfail"}))

    count = 0
    memo = {}
    for node in nodes:
        if isinstance(node, (ast.Name, ast.Attribute)) and any(
                disabling(origin) for origin in name(node, memo)):
            count += 1
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr == "skipTest":
                count += 1
            if (isinstance(node.func, ast.Name) and node.func.id == "getattr"
                    and len(node.args) >= 2
                    and (constant_string(node.args[1]) in _DISABLING_NAMES
                         or any(disabling(origin) for origin in name(node, memo)))):
                count += 1
    return count


def _dynamic_weakening(cfg: VerifyConfig, diff: dict, cases: list) -> list[str]:
    """Find disabled cases, including skipped subtests, in changed tests or after a support/config change."""
    from .hashing import resolve_case_file

    changed_tests = {p for p in diff if classify(p, cfg) == "test"}
    fileset = changed_tests | {c.file for c in cases if c.file}
    case_paths = [(c, resolve_case_file(c, fileset)) for c in cases]
    collected = {path for _, path in case_paths}
    support_changed = any(_is_test_support(p) for p in diff)
    support_changed |= any(p not in collected for p in changed_tests)
    return [f"{safe_text(path or c.file or '?')}: {safe_text(c.classname)}.{safe_text(c.name)}={safe_text('skipped subtest' if c.skipped_subtest else c.status)}"
            for c, path in case_paths if (c.status in ("skipped", "xpassed") or c.skipped_subtest) and (support_changed or path in changed_tests)]


def _check_weakening(
    cfg: VerifyConfig, diff: dict, root: Path | None = None, base: str = "HEAD", head: str | None = None,
    cases: list | None = None,
) -> dict:
    """With `root`, modified Python test files are compared by whole-file AST
    assertion counts of `base` against `head` (see `_py_assertion_counts`:
    None = working tree, "" = index, else a revision); otherwise (and as
    fallback) by the assertions on the diff's added/removed lines. With case
    results from a clean suite, disabled outcomes are checked too. Gates with
    rerun_suite=False apply only the static check."""
    findings: list[str] = []
    for path, info in sorted(diff.items()):
        if classify(path, cfg) != "test":
            continue
        if info.get("undecodable"):
            findings.append(f"{safe_text(path)}: 無法以 UTF-8 解碼或檔案過大，無法驗證測試變更")
            continue
        python_ast = False
        if root is not None and path.endswith(".py") and info["status"] != "deleted":
            try:
                before_source, now_source = _py_versions(
                    Path(root), base, path, head, info["status"] == "added")
            except (_Unreadable, UnicodeDecodeError) as exc:
                findings.append(f"{safe_text(path)}: 無法讀取要比較的版本，無法驗證停用測試，視為未通過（{safe_text(exc, SHORT_TEXT)}）")
                continue
            before_disabled = _py_disabling_count(before_source)
            now_disabled = _py_disabling_count(now_source)
            if before_disabled is not None and now_disabled is not None:
                python_ast = True
                if now_disabled > before_disabled:
                    findings.append(f"{safe_text(path)}: {now_disabled - before_disabled} test-disabling construct(s) added (before {before_disabled}, now {now_disabled})")
        for lineno, text in info["added"]:
            if not python_ast and _WEAKENING_RE.search(text):
                findings.append(f"{safe_text(path)}:{lineno}: added skip/xfail/only: {text.strip()}")
            if _COMMENTED_TEST_RE.search(text):
                findings.append(f"{safe_text(path)}:{lineno}: commented-out test: {text.strip()}")
        if not python_ast and info["added"]:
            # A malformed Python version still needs diff protection. Joining
            # added lines also catches a name and call split across lines.
            added_text = " ".join(re.sub(r"#.*", "", line) for _, line in info["added"])
            if _WEAKENING_RE.search(added_text) and not any(
                _WEAKENING_RE.search(line) for _, line in info["added"]
            ):
                findings.append(f"{safe_text(path)}: added skip/xfail/only across lines")
        counts = None
        if root is not None and path.endswith(".py") and info["status"] == "modified":
            try:
                counts = _py_assertion_counts(Path(root), base, path, head)
            except _Unreadable as exc:
                findings.append(f"{safe_text(path)}: 無法讀取要比較的版本，無法驗證斷言數，視為未通過（{safe_text(exc, SHORT_TEXT)}）")
                continue
        if counts is not None:
            before, now = counts
            if now < before:
                findings.append(f"{safe_text(path)}: {before - now} assertion(s) deleted (before {before}, now {now})")
            continue
        # Count assertions, not lines: `assert a; assert b` -> `assert a` is a deletion.
        removed = sum(_count_asserts(t, path) for t in info["removed"])
        added = sum(_count_asserts(t, path) for _, t in info["added"])
        if removed > added:
            findings.append(
                f"{safe_text(path)}: {removed - added} assert/expect( deleted "
                f"(removed {removed}, added {added})"
            )
    if cases is not None:
        findings.extend(_dynamic_weakening(cfg, diff, cases))
    if findings:
        return _item("weakening", False, "\n".join(findings))
    return _item("weakening", True, "no test weakening in diff")


def untested_files(cfg: VerifyConfig, specs: list[Spec], diff: dict) -> list[str]:
    """The ONE untested-change predicate (selfcheck and the gates): every
    changed impl file no spec covers -- any status, deletions included (AC-123)."""
    return [path for path in sorted(diff) if classify(path, cfg) == "impl" and not features_for_path(specs, path)]


def _check_untested(cfg: VerifyConfig, specs: list[Spec], diff: dict) -> dict:
    untested = untested_files(cfg, specs, diff)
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
        if info.get("undecodable") and classify(path, cfg) != "ignored":
            findings.append(f"{safe_text(path)}: 無法以 UTF-8 解碼或檔案過大，無法檢查新增內容")
            continue
        if info["status"] == "deleted" or classify(path, cfg) == "ignored":
            continue
        for lineno, text in info["added"]:
            if _TODO_RE.search(text):
                findings.append(f"{safe_text(path)}:{lineno}: {text.strip()}")
        if not path.endswith(".py") or not info["added"]:
            continue
        added_lines = {n for n, _ in info["added"]}
        try:
            source = (root / path).read_text(encoding="utf-8")
        except (FileNotFoundError, UnicodeDecodeError):
            continue  # gone or not text; any other OSError propagates (AC-122)
        try:
            stubs = _empty_functions(source)
        except (SyntaxError, ValueError):
            continue  # unparsable files are the full suite's problem
        for name, first, last in stubs:
            if any(first <= n <= last for n in added_lines):
                findings.append(f"{safe_text(path)}:{first}: empty function body: {safe_text(name)}()")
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
            failures.append(f"clean worktree failed: {safe_text(exc, EXC_TEXT)}")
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
    cases: list = []
    items: list[dict] = [_check_full_suite(root, cfg, cases)]
    try:
        diff = changed_files(root, base)
    except (SnapshotError, OSError) as exc:
        why = f"cannot diff against {base}: {exc}"
        items += [_item(i, False, why) for i in ("weakening", "untested_changes", "todo")]
    else:
        items.append(_check_weakening(cfg, diff, root, base, cases=cases))
        items.append(_check_untested(cfg, specs, diff))
        items.append(_check_todo(root, cfg, diff))
    items.append(_check_lint(root, cfg))
    items.append(_check_claims(claim_results))
    return {"ok": all(i["ok"] for i in items), "items": items}
