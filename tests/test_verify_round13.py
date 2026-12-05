"""Codex round-13 fixes for verify-engine (AC-113 / AC-115): public claim entries
pass raw inputs only to the validator (ids included) and fail closed; every
user-facing message routes untrusted values through safe_repr / safe_text,
enforced by an AST scan of verify/*.py."""
from __future__ import annotations

import ast
import io
import json
import os
import random
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import auto_skills_fetcher.verify as verify_pkg
from auto_skills_fetcher.verify import claims, cli_verify, config, engine, mcp_verify, mutation, review
from auto_skills_fetcher.verify.config import load_config, safe_text
from auto_skills_fetcher.verify.receipts import append_entry

VERIFY_DIR = Path(verify_pkg.__file__).parent
SPEC = "---\nfeature: calc\npaths: [calc.py]\n---\n- [AC-calc-1] add adds\n"
HUGE = 10 ** 5000
LONG = "Z" * 500

# Calls whose message reaches a user (exceptions, results, printed lines).
SINKS = {"_Fail", "_Unsupported", "ValueError", "OSError", "RuntimeError", "TypeError", "NotADirectoryError",
         "IsADirectoryError", "SnapshotError", "LockBusy", "_err", "_missing", "print", "append",
         "_item", "_setup_failure", "bad", "gap"}
# Names that hold values from claims, config, receipts, Codex output,
# Stryker/JUnit reports, git output or file names.
UNTRUSTED = {"feature", "aid", "ac_id", "rel", "path", "fpath", "rel_dir", "parent", "kind", "key", "regex",
             "url", "want", "name", "replacement", "status", "verdict", "contains", "selector", "value", "flag",
             "lints", "sub", "mode", "body", "reason", "claim", "step", "action", "raw", "tag", "exc", "c", "d",
             "res", "m", "it", "why", "extra"}
SAFE = {"safe_repr", "safe_text"}
OWNED_ELSEWHERE = {"ruling.py"}  # verify-ruling's file: not part of verify-engine


def _name(f):
    return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None


HARMLESS = {"len", "type", "isinstance", "bool"}  # their result never carries the value's text


def _walk(node):
    """ast.walk that does not descend into safe_repr/safe_text or harmless calls."""
    todo = [node]
    while todo:
        n = todo.pop()
        yield n
        if isinstance(n, ast.Call) and _name(n.func) in SAFE | HARMLESS:
            continue
        todo.extend(ast.iter_child_nodes(n))


def _unsafe(expr) -> bool:
    return any(isinstance(n, ast.Name) and n.id in UNTRUSTED for n in _walk(expr))


def scan(path: Path) -> list[str]:
    out = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not (isinstance(node, ast.Call) and _name(node.func) in SINKS):
            continue
        for sub in _walk(node):
            if isinstance(sub, ast.FormattedValue):
                if sub.conversion == ord("r"):
                    out.append(f"{path.name}:{sub.lineno}: !r in a user-facing message")
                elif sub.format_spec is None and _unsafe(sub.value):
                    out.append(f"{path.name}:{sub.lineno}: unwrapped {ast.unparse(sub.value)[:50]}")
            elif isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.Add):
                for side in (sub.left, sub.right):  # f-strings / nested + are checked on their own
                    if not isinstance(side, (ast.Constant, ast.JoinedStr, ast.BinOp, ast.IfExp)) and _unsafe(side):
                        out.append(f"{path.name}:{sub.lineno}: concatenated {ast.unparse(side)[:50]}")
    return out


class MessageSafetyScanTest(unittest.TestCase):
    def test_ac_verify_engine_115_ast_scan_no_unsafe_interpolation(self) -> None:
        problems = []
        for p in sorted(VERIFY_DIR.glob("*.py")):
            if p.name not in OWNED_ELSEWHERE:
                problems += scan(p)
        self.assertEqual(problems, [])

    def test_ac_verify_engine_115_scanner_catches_violations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.py"
            bad.write_text("def f(value, exc, rel):\n"
                           "    raise ValueError(f'x {value!r}')\n"
                           "    raise _Fail(f'y {rel}')\n"
                           "    problems.append('z ' + exc)\n"
                           "    raise ValueError(f'ok {safe_text(value)} {len(rel)}')\n")
            got = scan(bad)
        self.assertEqual(len(got), 3, got)


# ---------------------------------------------------------------- behaviour


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True,
                          check=True).stdout


class _Repo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name).resolve()
        self.root = base / "proj"
        self.root.mkdir()
        self.marker = base / "install-ran"
        self._env = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(base / "home")})
        self._env.start()
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / "pyproject.toml").write_text("[project]\nname='c'\nversion='0'\n")
        (self.root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(SPEC)
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\n")
        install = [sys.executable, "-c", f"open({str(self.marker)!r}, 'a').write('x')"]
        (self.root / ".verify" / "config.yaml").write_text(json.dumps({"install_command": install}))
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")
        self.cfg = load_config(self.root)
        self.receipts = self.root / ".verify" / "receipts" / "calc.jsonl"

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def no_side_effects(self):
        def boom(*a, **k):
            raise AssertionError("snapshot/worktree must not be created for an invalid claim")
        return mock.patch.multiple(claims, snapshot_commit=boom, clean_worktree=boom)

    def entries(self, feature, ac_id, kind, spec) -> list[tuple[str, bool, str]]:
        """(entry, ok, message) through all four public entries (run_claims has
        no feature: it is skipped when only the feature is invalid)."""
        out = []
        valid_rest = claims.validate_claim(claims.Claim(ac_id, kind, spec)) is None
        with self.no_side_effects(), mock.patch.object(engine, "_snapshot", side_effect=AssertionError("snap")):
            if not valid_rest:
                r = claims.run_claims(self.root, self.cfg, [claims.Claim(ac_id, kind, spec)])[0]
                out.append(("run_claims", r["ok"], r["detail"]))
            r = engine.submit_claim(self.root, feature, ac_id, kind, spec)
            out.append(("engine", r["ok"], r.get("error", "")))
            r = mcp_verify.submit_claim_impl(self.root, feature, {"ac_id": ac_id, "kind": kind, "spec": spec})
            out.append(("mcp", r["ok"], r.get("error", "")))
            if all(isinstance(x, str) for x in (feature, ac_id, kind)) and kind in claims.KINDS:
                err = io.StringIO()
                try:
                    spec_json = json.dumps(spec)
                except (TypeError, ValueError, RecursionError):
                    spec_json = None
                if spec_json is not None and feature and not feature.startswith("-"):
                    with redirect_stderr(err), redirect_stdout(io.StringIO()):
                        code = cli_verify.main(["claim", feature, "--root", str(self.root), "--ac", ac_id,
                                                "--kind", kind, "--spec", spec_json])
                    out.append(("cli", code == 0, err.getvalue()))
        return out


class IdValidationTest(_Repo):
    def test_ac_verify_engine_113_ids_validated_at_every_entry(self) -> None:
        good_spec = {"argv": ["true"]}
        for feature, ac_id, param in (("calc", [], "ac_id"),
                                      ("calc", None, "ac_id"), ("calc", HUGE, "ac_id"), ("calc", "", "ac_id"),
                                      ("calc", "not-an-ac", "ac_id"), ("calc", "AC-calc-1" + "9" * 300, "ac_id"),
                                      (HUGE, "AC-calc-1", "feature"), ([], "AC-calc-1", "feature"),
                                      ("Bad Feature", "AC-calc-1", "feature"), ("x" * 500, "AC-calc-1", "feature")):
            for entry, ok, msg in self.entries(feature, ac_id, "command", good_spec):
                self.assertIs(ok, False, (entry, feature, ac_id))
                self.assertIn(param, msg, (entry, feature, ac_id))
                self.assertLess(len(msg), 1000, (entry, msg[:100]))
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.receipts.exists())

    def test_ac_verify_engine_113_kind_huge_int_never_formats_raw(self) -> None:
        for entry, ok, msg in self.entries("calc", "AC-calc-1", HUGE, {"argv": ["true"]}):
            self.assertIs(ok, False, entry)
            self.assertIn("kind", msg, entry)
            self.assertIn("out-of-range", msg, entry)
        self.assertFalse(self.marker.exists())

    def test_ac_verify_engine_113_fuzz_ids_and_kind_through_all_entries(self) -> None:
        rng = random.Random(13)
        weird = [None, True, 0, HUGE, -HUGE, 1.5, "", LONG, "AC-calc-1", "ac_calc_1", "AC-calc-x", [], {},
                 ["AC-calc-1"], "calc", "../calc", "x" * 5000, "\0", "calc\n"]
        specs = [{"argv": ["true"], "timeout_s": -1}, {"argv": HUGE}, "x", None, {"argv": ["true"]}]
        for i in range(150):
            feature = rng.choice(weird + ["calc"] * 3)
            ac_id = rng.choice(weird + ["AC-calc-1"] * 3)
            kind = rng.choice(weird + ["command"] * 3)
            spec = rng.choice(specs)
            if spec == {"argv": ["true"]} and kind == "command" and ac_id in ("AC-calc-1", "ac_calc_1") \
                    and feature == "calc":
                continue  # a fully valid combination would really run
            for entry, ok, msg in self.entries(feature, ac_id, kind, spec):
                self.assertIs(ok, False, (i, entry))
                self.assertLess(len(msg), 2000, (i, entry))
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.receipts.exists())


class EntryEdgeCasesTest(_Repo):
    def test_ac_verify_engine_113_required_argv_and_unknown_mcp_fields(self) -> None:
        err = claims.validate_claim(claims.Claim("AC-calc-1", "command", {}))
        self.assertIsNotNone(err)
        self.assertIn("argv", err)
        res = mcp_verify.submit_claim_impl(self.root, "calc", {"ac_id": "AC-calc-1", "kind": "command",
                                                               "spec": {"argv": ["true"]}, LONG: 1})
        self.assertIs(res["ok"], False)
        self.assertIn("不支援的欄位", res["error"])
        self.assertLess(len(res["error"]), 400)
        self.assertFalse(self.marker.exists())

    def test_ac_verify_engine_96_green_with_broken_suite_returns_error(self) -> None:
        (self.root / ".verify" / "config.yaml").write_text(json.dumps({"test_command": ["false"]}))
        res = engine.green(self.root, "calc", mutation=False)
        self.assertIsInstance(res, dict)
        self.assertIs(res["ok"], False)
        self.assertIn("測試執行壞掉", res["error"])


class LongValueMessagesTest(_Repo):
    def test_ac_verify_engine_115_long_untrusted_values_are_bounded(self) -> None:
        bound = 400
        # claims: validator messages and the runtime mismatch messages
        err = claims.validate_claim(claims.Claim("AC-calc-1", "ui", {"url": "http://x/" + LONG,
                                                                     "assert_selector": "#a",
                                                                     "steps": [{"action": LONG}]}))
        self.assertLess(len(err), bound)
        wt = self.root / ".verify" / "worktrees" / "w"
        wt.mkdir(parents=True)
        res = claims.execute_claim(self.root, self.cfg, claims.Claim("AC-calc-1", "command", {
            "argv": [sys.executable, "-c", "print('hi')"], "stdout_regex": "q" * 900,
            "stdout_contains": LONG}), wt)
        self.assertIs(res["ok"], False)
        self.assertLess(len(res["detail"]), bound)
        # config
        (self.root / ".verify" / "config.yaml").write_text(json.dumps({"junit_path": "/" + LONG}))
        with self.assertRaises(ValueError) as cm:
            load_config(self.root)
        self.assertLess(len(str(cm.exception)), bound)
        # receipts
        with self.assertRaises(ValueError) as cm:
            append_entry(self.root, LONG, "review", {})
        self.assertLess(len(str(cm.exception)), bound)
        with self.assertRaises(ValueError) as cm:
            append_entry(self.root, "calc", LONG, {})
        self.assertLess(len(str(cm.exception)), bound)
        # Codex output
        r = review._normalize({"verdict": LONG}, self.root, "calc", 1, "h")
        self.assertLess(len(r["error"]), bound)
        # Stryker report file names
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "m.json"
            p.write_text(json.dumps({"files": {LONG + ".js": {"mutants": "invalid"}}}))
            with self.assertRaises(ValueError) as cm:
                mutation.parse_stryker_report(p, {})
        self.assertLess(len(str(cm.exception)), bound)

    def test_ac_verify_engine_115_safe_text(self) -> None:
        self.assertEqual(safe_text("abc"), "abc")
        self.assertEqual(len(safe_text(LONG)), 200)
        self.assertEqual(safe_text(LONG, 10), "Z" * 9 + "…")
        self.assertEqual(safe_text(HUGE), "an out-of-range integer")
        self.assertEqual(safe_text(3), "3")
        self.assertEqual(safe_text(None), "None")
        self.assertEqual(safe_text(ValueError("boom")), "ValueError: boom")
        self.assertLessEqual(len(safe_text(ValueError(LONG), 50)), 50)
        self.assertIsInstance(config.safe_text([HUGE]), str)


if __name__ == "__main__":
    unittest.main()
