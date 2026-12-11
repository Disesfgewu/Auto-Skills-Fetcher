"""Codex round-14 fixes for verify-engine (AC-113 / AC-115): one input
chokepoint (`boundary.public_entry`) and one output chokepoint
(`boundary.bound` / `bound_text`) at every public entry -- MCP `*_impl` and
tools, CLI `cmd_*`, the engine functions they call and `gates.gate`."""
from __future__ import annotations

import argparse
import ast
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import boundary, claims, cli_verify, engine, gates, mcp_verify, selfcheck
from auto_skills_fetcher.verify.boundary import BOUND, LINE_BOUND, RECEIPT_BOUND, SUITE_BOUND, bound, bound_text
from auto_skills_fetcher.verify.config import load_config
from test_verify_round13 import VERIFY_DIR, _unsafe, _walk

SPEC = "---\nfeature: calc\npaths: [calc.py]\n---\n- [AC-calc-1] add adds\n"
HUGE = 10 ** 5000
LONG = "x" * 5000
BAD_IDS = [HUGE, [], None, LONG, "Bad Name", "../calc", "", {"a": 1}, 1.5, True]
BAD_ROOTS = [HUGE, [], "y" * 5000, "a\0b", {"a": 1}, 7]


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True,
                          check=True).stdout


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _strings(v)


class _Repo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name).resolve()
        self.root = base / "proj"
        self.root.mkdir()
        self.marker = base / "install-ran"
        self._env = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(base / "home"), "VERIFY_BASE": "",
                                                 "GITHUB_BASE_REF": ""})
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
        self.receipts = self.root / ".verify" / "receipts"
        self.specs_before = sorted(p.name for p in (self.root / "specs").iterdir())

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def assert_bounded_result(self, res, label) -> None:
        self.assertIsInstance(res, dict, label)
        self.assertIs(res.get("ok"), False, label)
        for s in _strings(res):
            self.assertLessEqual(len(s), BOUND, (label, s[:80]))

    def assert_nothing_happened(self, label) -> None:
        self.assertFalse(self.marker.exists(), label)
        self.assertFalse(self.receipts.exists(), label)
        self.assertEqual(sorted(p.name for p in (self.root / "specs").iterdir()), self.specs_before, label)

    def no_runs(self):
        def boom(*a, **k):
            raise AssertionError("nothing may run for invalid input")
        return mock.patch.multiple("auto_skills_fetcher.verify.engine", run_tests=boom, run_claims=boom,
                                   run_codex_review=boom, _selfcheck=boom)


# ---------------------------------------------------------------- input chokepoint


class FeatureSentinelTest(_Repo):
    def test_ac_verify_engine_113_explicit_none_feature_is_invalid(self) -> None:
        good = claims.Claim("AC-calc-1", "command", {"argv": ["true"]})
        self.assertIsNone(claims.validate_claim(good))  # no feature parameter: not checked
        for feature in (None, HUGE, [], ""):
            err = claims.validate_claim(good, feature=feature)
            self.assertIsNotNone(err, feature)
            self.assertIn("feature", err)
        with mock.patch.object(engine, "find_spec", side_effect=AssertionError("find_spec must not run")):
            res = engine.submit_claim(self.root, None, "AC-calc-1", "command", {"argv": ["true"]})
        self.assert_bounded_result(res, "submit_claim None")
        self.assertIn("feature", res["error"])
        self.assert_nothing_happened("None feature")


class EveryEntryFuzzTest(_Repo):
    def test_ac_verify_engine_115_mcp_impls_reject_bad_ids_bounded(self) -> None:
        for bad in BAD_IDS:
            for name, call in (
                ("spec_import", lambda: mcp_verify.spec_import_impl(self.root, bad, ["calc.py"], ["a"])),
                ("submit_claim", lambda: mcp_verify.submit_claim_impl(self.root, bad, {
                    "ac_id": "AC-calc-1", "kind": "command", "spec": {"argv": ["true"]}})),
                ("submit_claim ac_id", lambda: mcp_verify.submit_claim_impl(self.root, "calc", {
                    "ac_id": bad, "kind": "command", "spec": {"argv": ["true"]}})),
            ):
                with self.no_runs():
                    res = call()
                self.assert_bounded_result(res, (name, type(bad).__name__))
        for bad in BAD_ROOTS:
            for res in (mcp_verify.status_impl(bad), mcp_verify.spec_import_impl(bad, "calc", [], ["a"]),
                        mcp_verify.submit_claim_impl(bad, "calc", {"ac_id": "AC-calc-1", "kind": "command",
                                                                   "spec": {"argv": ["true"]}})):
                self.assert_bounded_result(res, ("root", type(bad).__name__))
        self.assert_nothing_happened("mcp")

    def test_ac_verify_engine_115_engine_entries_reject_bad_ids_bounded(self) -> None:
        for bad in BAD_IDS:
            calls = {
                "red": lambda: engine.red(self.root, bad),
                "red ac_ids": lambda: engine.red(self.root, "calc", [bad]),
                "green": lambda: engine.green(self.root, bad),
                "selfcheck": lambda: engine.selfcheck(self.root, bad),
                "review": lambda: engine.review(self.root, bad, runner=lambda *a, **k: self.fail("codex")),
                "check": lambda: engine.check(self.root, bad),
                "submit_claim": lambda: engine.submit_claim(self.root, bad, "AC-calc-1", "command", {"argv": ["t"]}),
                "submit_claim kind": lambda: engine.submit_claim(self.root, "calc", "AC-calc-1", bad, {"argv": ["t"]}),
            }
            for name, call in calls.items():
                with self.no_runs():
                    res = call()
                self.assert_bounded_result(res, (name, type(bad).__name__))
        for bad in BAD_ROOTS:
            self.assert_bounded_result(engine.green(bad, "calc"), ("green root", type(bad).__name__))
        self.assert_nothing_happened("engine")

    def test_ac_verify_engine_115_gate_modes_and_roots_fail_closed(self) -> None:
        for mode in BAD_IDS + ["bogus"]:
            ok, msg = gates.gate(self.root, mode)
            self.assertFalse(ok, mode)
            self.assertIsInstance(msg, boundary.FailClosed)
            self.assertIn("mode", msg)
            self.assertTrue(all(len(ln) <= BOUND for ln in msg.split("\n")))
        for bad in BAD_ROOTS:
            ok, msg = gates.gate(bad, "stop")
            self.assertFalse(ok)
            self.assertIn("root", msg)
        with mock.patch.object(gates, "load_config", side_effect=ValueError("v" * 5000)):
            ok, msg = gates.gate(self.root, "stop")
        self.assertFalse(ok)
        self.assertTrue(all(len(ln) <= BOUND for ln in msg.split("\n")))
        self.assertFalse(self.marker.exists())

    def cli(self, func, **ns) -> tuple[int, str, str]:
        defaults = {"root": str(self.root), "json": False, "feature": None, "feature_opt": None, "ac": None,
                    "kind": "command", "spec": '{"argv": ["true"]}', "mode": "stop", "hook_json": False,
                    "no_rerun": True, "no_mutation": True, "sample": None, "agent": None, "reason": "r"}
        defaults.update(ns)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), self.no_runs():
            code = func(argparse.Namespace(**defaults))
        return code, out.getvalue(), err.getvalue()

    def test_ac_verify_engine_115_every_cli_command_rejects_bad_ids_bounded(self) -> None:
        feature_cmds = [cli_verify.cmd_red, cli_verify.cmd_green, cli_verify.cmd_check, cli_verify.cmd_review,
                        cli_verify.cmd_selfcheck, cli_verify.cmd_claim, cli_verify.cmd_grant_round]
        for bad in BAD_IDS:
            for func in feature_cmds:
                code, out, err = self.cli(func, feature=bad)
                self.assertEqual(code, 2, (func.__name__, bad if not isinstance(bad, (int, str)) else type(bad)))
                self.assertIn("feature", err)
                self.assertTrue(all(len(ln) <= LINE_BOUND for ln in (out + err).split("\n")))
            code, _out, err = self.cli(cli_verify.cmd_claim, feature="calc", ac=bad)
            self.assertEqual(code, 2)
            self.assertIn("ac_id", err)
            code, _out, err = self.cli(cli_verify.cmd_red, feature="calc", ac=[bad])
            self.assertEqual(code, 2)
            self.assertIn("ac_ids", err)
        for bad in BAD_ROOTS:
            for func in feature_cmds + [cli_verify.cmd_init, cli_verify.cmd_status, cli_verify.cmd_gate]:
                code, out, err = self.cli(func, root=bad, feature="calc")
                self.assertNotEqual(code, 0, func.__name__)
                self.assertIn("root", err)
                self.assertTrue(all(len(ln) <= LINE_BOUND for ln in (out + err).split("\n")))
        for mode in BAD_IDS:
            code, _out, err = self.cli(cli_verify.cmd_gate, mode=mode)
            self.assertEqual(code, 2)
            code, out, _err = self.cli(cli_verify.cmd_gate, mode=mode, hook_json=True)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["decision"], "block")
        self.assert_nothing_happened("cli")

    def test_ac_verify_engine_115_unexpected_errors_become_bounded_failures(self) -> None:
        with mock.patch.object(engine, "find_spec", side_effect=RuntimeError("r" * 5000)):
            res = engine.green(self.root, "calc")
        self.assert_bounded_result(res, "green crash")
        self.assertIn("RuntimeError", res["error"])
        with mock.patch.object(engine, "status", side_effect=OSError("o" * 5000)):
            res = mcp_verify.status_impl(self.root)
            self.assert_bounded_result(res, "status crash")
            code, out, err = self.cli(cli_verify.cmd_status)
        self.assertEqual(code, 2)
        self.assertTrue(all(len(ln) <= LINE_BOUND for ln in err.split("\n")))


# ---------------------------------------------------------------- output chokepoint


class OutputBoundTest(_Repo):
    def test_ac_verify_engine_115_bound_and_bound_text(self) -> None:
        self.assertEqual(bound("abc"), "abc")
        self.assertEqual(len(bound(LONG)), BOUND)
        deep: list = []
        for _ in range(100):
            deep = [deep]
        got = bound({"k" * 900: [LONG, (LONG, 1, None, True, 1.5)], "d": deep, "h": HUGE})
        self.assertTrue(all(len(s) <= BOUND for s in _strings(got)))
        self.assertEqual(got["h"], "an out-of-range integer")
        text = bound_text("\n".join(["z" * 5] * 500), 10_000, 10)  # notice counts toward the line cap
        self.assertEqual(len(text.split("\n")), 10)
        self.assertLessEqual(len(bound_text("\n".join(["z" * 3000] * 500), 100, 10)), 100)  # total chars
        self.assertIsInstance(bound(object()), str)

    def test_ac_verify_engine_115_long_argv0_claim_detail_is_bounded(self) -> None:
        cfg = load_config(self.root)
        res = claims.run_claims(self.root, cfg, [claims.Claim("AC-calc-1", "command", {"argv": ["q" * 5000]})])[0]
        self.assertIs(res["ok"], False)
        self.assertLessEqual(len(res["detail"]), BOUND)
        # Over the receipt limit: rejected before running (AC-121), nothing recorded.
        res = engine.submit_claim(self.root, "calc", "AC-calc-1", "command", {"argv": ["q" * 5000]})
        self.assertIs(res["ok"], False)
        self.assertFalse((self.receipts / "calc.jsonl").exists())
        # Within it: runs (command not found), detail bounded, receipt stores it faithfully.
        res = engine.submit_claim(self.root, "calc", "AC-calc-1", "command", {"argv": ["q" * 1900]})
        for s in _strings(res):
            self.assertLessEqual(len(s), BOUND)
        for line in (self.receipts / "calc.jsonl").read_text().split("\n"):
            if line:
                for s in _strings(json.loads(line)["data"]):
                    self.assertLessEqual(len(s), RECEIPT_BOUND)

    def test_ac_verify_engine_115_long_junit_names_in_selfcheck_are_bounded(self) -> None:
        (self.root / ".verify" / "config.yaml").unlink()
        (self.root / "tests").mkdir()
        name = "test_" + "n" * 5000
        cls = "Test" + "C" * 5000
        (self.root / "tests" / "test_long.py").write_text(
            f"import unittest\n\n\nclass {cls}(unittest.TestCase):\n    def {name}(self):\n        self.assertEqual(1, 2)\n")
        res = engine.selfcheck(self.root, "calc")
        item = next(i for i in res["items"] if i.get("id") == "full_suite")
        self.assertFalse(item["ok"])
        self.assertTrue(all(len(ln) <= SUITE_BOUND for ln in item["detail"].split("\n")), len(item["detail"]))
        for s in _strings(res):
            self.assertLessEqual(len(s), BOUND)
        for line in (self.receipts / "calc.jsonl").read_text().split("\n"):
            if line:
                for s in _strings(json.loads(line)["data"]):
                    self.assertLessEqual(len(s), RECEIPT_BOUND)


class BoundLimitsTest(_Repo):
    def test_ac_verify_engine_115_claim_failure_and_hook_line_caps(self) -> None:
        msg = "\n".join(f"line {i} " + "w" * 900 for i in range(60))
        detail = str(claims._Fail(msg))
        self.assertLessEqual(len(detail.split("\n")), 20)
        self.assertLessEqual(len(detail), BOUND)  # total, not per line
        out = io.StringIO()
        with redirect_stdout(out):
            cli_verify._hook_json({"decision": "block", "reason": msg, "n": 3})
        data = json.loads(out.getvalue())
        self.assertLessEqual(len(data["reason"].split("\n")), 40)  # notice included
        self.assertLessEqual(len(data["reason"]), 4000)
        self.assertEqual(data["n"], 3)

    def test_ac_verify_engine_115_green_without_acs_is_an_error(self) -> None:
        (self.root / "specs" / "empty.md").write_text("---\nfeature: empty\npaths: [calc.py]\n---\nno ACs\n")
        res = engine.green(self.root, "empty")
        self.assertIs(res["ok"], False)
        self.assertIn("沒有任何 AC", res["error"])

    def test_ac_verify_engine_115_number_mutant_description_is_exact(self) -> None:
        from auto_skills_fetcher.verify.mutation import generate_python_mutants

        ms = generate_python_mutants("def f():\n    return 41\n", {2}, file="m.py")
        self.assertIn("41 -> 42", [m.description for m, _code in ms])


# ---------------------------------------------------------------- enforcement


class ScanEverywhereTest(unittest.TestCase):
    def test_ac_verify_engine_115_no_repr_conversions_and_safe_return_fstrings(self) -> None:
        problems = []
        for p in sorted(VERIFY_DIR.glob("*.py")):
            if p.name == "ruling.py":
                continue
            for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
                if isinstance(node, ast.FormattedValue) and node.conversion == ord("r"):
                    problems.append(f"{p.name}:{node.lineno}: !r")
                if isinstance(node, ast.Return) and node.value is not None:
                    for sub in _walk(node.value):
                        if isinstance(sub, ast.FormattedValue) and sub.format_spec is None and _unsafe(sub.value):
                            problems.append(f"{p.name}:{sub.lineno}: return f-string {ast.unparse(sub.value)[:40]}")
        self.assertEqual(problems, [])

    def test_ac_verify_engine_115_every_public_entry_is_wrapped(self) -> None:
        for fn in (mcp_verify.spec_import_impl, mcp_verify.submit_claim_impl, mcp_verify.status_impl,
                   engine.red, engine.green, engine.submit_claim, engine.selfcheck, engine.review, engine.check,
                   gates.gate):
            self.assertTrue(hasattr(fn, "__wrapped__"), fn.__name__)
        for name in dir(cli_verify):
            if name.startswith("cmd_"):
                self.assertTrue(hasattr(getattr(cli_verify, name), "__wrapped__"), name)


if __name__ == "__main__":
    unittest.main()
