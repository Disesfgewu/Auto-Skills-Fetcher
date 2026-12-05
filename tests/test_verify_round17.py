"""Codex round-17 fixes for verify-engine (AC-113 / AC-115): common claim
parameters and a per-kind key allowlist validated for every kind; MCP tools
validate every identifier, nested ones included, before resolve_root; one
failure-exit builder per style (enforced by an AST scan)."""
from __future__ import annotations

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

from auto_skills_fetcher.verify import boundary, claims, cli_verify, mcp_verify
from auto_skills_fetcher.verify.config import load_config
from test_verify_round13 import VERIFY_DIR

SPEC = "---\nfeature: calc\npaths: [calc.py]\n---\n- [AC-calc-1] add adds\n"
HUGE = 10 ** 5000
VALID = {"test": {"tests": ["AC-calc-1"]}, "command": {"argv": ["true"]}, "http": {"url": "http://127.0.0.1:9/"},
         "artifact": {"path": "a.json"}, "ui": {"url": "http://x/", "assert_selector": "#a"}}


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
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(SPEC)
        (self.root / ".verify").mkdir()
        install = [sys.executable, "-c", f"open({str(self.marker)!r}, 'a').write('x')"]
        (self.root / ".verify" / "config.yaml").write_text(json.dumps({"install_command": install}))
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()


# ---------------------------------------------------------------- AC-113


class CommonParamsAndAllowlistTest(_Repo):
    def test_ac_verify_engine_113_common_params_checked_for_every_kind(self) -> None:
        for kind, base in VALID.items():
            for key in claims.COMMON_PARAMS:
                for bad in (-1, HUGE, "1", None, float("nan"), [], True):
                    err = claims.validate_claim(claims.Claim("AC-calc-1", kind, {**base, key: bad}))
                    self.assertIsNotNone(err, (kind, key, type(bad)))
                    self.assertIn(key, err, (kind, key))

    def test_ac_verify_engine_113_unknown_keys_rejected_per_kind(self) -> None:
        for kind, base in VALID.items():
            unused = sorted(set().union(*claims.SPEC_KEYS.values()) - claims.SPEC_KEYS[kind]) + ["bogus", "argv2"]
            for key in unused:
                err = claims.validate_claim(claims.Claim("AC-calc-1", kind, {**base, key: "x"}))
                self.assertIsNotNone(err, (kind, key))
                self.assertIn(key, err, (kind, key))
            for key in (5, None, ("t",)):  # non-string keys
                self.assertIsNotNone(claims.validate_claim(claims.Claim("AC-calc-1", kind, {**base, key: 1})))
            self.assertIsNone(claims.validate_claim(claims.Claim("AC-calc-1", kind, dict(base))), kind)
        # wait_s is valid for http/ui but not a parameter of command claims.
        self.assertIsNone(claims.validate_claim(claims.Claim("AC-calc-1", "http", {**VALID["http"], "wait_s": 2})))
        err = claims.validate_claim(claims.Claim("AC-calc-1", "command", {"argv": ["true"], "wait_s": 2}))
        self.assertIn("wait_s", err)

    def test_ac_verify_engine_113_invalid_common_params_never_run(self) -> None:
        def boom(*a, **k):
            raise AssertionError("must not run")
        cfg = load_config(self.root)
        batch = [claims.Claim("AC-calc-1", k, {**b, "wait_s": -1}) for k, b in VALID.items()]
        with mock.patch.multiple(claims, snapshot_commit=boom, clean_worktree=boom):
            res = claims.run_claims(self.root, cfg, batch)
        self.assertEqual([r["ok"] for r in res], [False] * len(batch))
        self.assertTrue(all("wait_s" in r["detail"] for r in res))
        self.assertFalse(self.marker.exists())


# ---------------------------------------------------------------- AC-115: MCP tools


class FakeServer:
    def __init__(self, *a, **k):
        self.tools = {}

    def tool(self, description=""):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


class McpToolsValidateFirstTest(_Repo):
    def tools(self) -> dict:
        import mcp.server.mcpserver as mod  # noqa: F401  (the real module is patched below)

        with mock.patch("mcp.server.mcpserver.MCPServer", FakeServer):
            server = mcp_verify.build_server(self.root)
        return server.tools

    def test_ac_verify_engine_115_every_registered_tool_validates_before_resolve_root(self) -> None:
        tools = self.tools()
        self.assertEqual(set(tools), {"spec_import", "submit_claim", "verify_red", "verify_green", "verify_selfcheck",
                                      "request_review", "verify_status"})
        pr = str(self.root)
        good_claim = {"ac_id": "AC-calc-1", "kind": "command", "spec": {"argv": ["true"]}}
        calls = []
        for bad in (HUGE, [], None, "x" * 5000, "Bad Name", "NOT_AN_AC"):
            calls += [
                ("submit_claim ac_id", "ac_id", lambda b=bad: tools["submit_claim"](
                    feature="calc", claim={**good_claim, "ac_id": b}, project_root=pr)),
                ("submit_claim kind", "kind", lambda b=bad: tools["submit_claim"](
                    feature="calc", claim={**good_claim, "kind": b}, project_root=pr)),
                ("submit_claim feature", "feature", lambda b=bad: tools["submit_claim"](
                    feature=b, claim=good_claim, project_root=pr)),
                ("verify_red ac_ids", "ac_ids", lambda b=bad: tools["verify_red"](
                    feature="calc", ac_ids=[b], project_root=pr)),
                ("spec_import feature", "feature", lambda b=bad: tools["spec_import"](
                    feature=b, paths=["calc.py"], acs=["a"], project_root=pr)),
            ]
            for name in ("verify_green", "verify_selfcheck", "request_review"):
                calls.append((f"{name} feature", "feature", lambda b=bad, n=name: tools[n](feature=b, project_root=pr)))
            if bad is not None and not (isinstance(bad, str) and len(bad) < 100):  # None/short strings are valid roots
                calls.append(("verify_status root", "root", lambda b=bad: tools["verify_status"](project_root=b)))
        calls.append(("submit_claim payload", "claim", lambda: tools["submit_claim"](
            feature="calc", claim="free text", project_root=pr)))
        for label, param, call in calls:
            with mock.patch.object(mcp_verify, "resolve_root", side_effect=AssertionError("resolve_root ran")):
                res = call()
            self.assertIs(res["ok"], False, label)
            self.assertNotIn("resolve_root ran", res.get("error", ""), label)
            self.assertIn(param, res["error"], label)
        self.assertFalse(self.marker.exists())
        self.assertFalse((self.root / ".verify" / "receipts").exists())


# ---------------------------------------------------------------- AC-115: one failure builder


class SingleFailureBuilderTest(_Repo):
    def test_ac_verify_engine_115_hook_read_error_blocks_with_one_line(self) -> None:
        import argparse

        nasty = "bad\nhook input\x85here"
        ns = argparse.Namespace(root=str(self.root), mode="stop", hook_json=True, no_rerun=True)
        out = io.StringIO()
        with mock.patch.object(cli_verify, "_read_hook_input", side_effect=RuntimeError(nasty)), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = cli_verify.cmd_gate(ns)
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["decision"], "block")
        self.assertNotRegex(data["reason"], r"[\n\r \x85]")
        self.assertIn("bad hook input here", data["reason"])

    def test_ac_verify_engine_115_failure_exits_only_in_boundary(self) -> None:
        problems = []
        for p in sorted(VERIFY_DIR.glob("*.py")):
            if p.name in ("boundary.py", "ruling.py"):
                continue
            for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Constant) and node.value == "decision":
                    problems.append(f"{p.name}:{node.lineno}: hand-built hook decision")
                if isinstance(node, ast.Return) and isinstance(node.value, ast.Constant) and node.value.value == 2:
                    problems.append(f"{p.name}:{node.lineno}: return 2 outside the failure builder")
                if isinstance(node, ast.Call):
                    fn = node.func
                    name = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else ""
                    if name in ("exit", "SystemExit") and any(
                            isinstance(a, ast.Constant) and a.value == 2 for a in node.args):
                        problems.append(f"{p.name}:{node.lineno}: exit(2) outside the failure builder")
        self.assertEqual(problems, [])

    def test_ac_verify_engine_115_failure_builder_shapes(self) -> None:
        import argparse

        msg = "x\ny z"
        self.assertEqual(boundary.fail_exit("result", msg), {"ok": False, "error": "x y z"})
        ok, text = boundary.fail_exit("gate", msg, "ci")
        self.assertFalse(ok)
        self.assertIsInstance(text, boundary.FailClosed)
        self.assertIn("x y z", text)
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(boundary.fail_exit("cli", msg, ns=argparse.Namespace()), 2)
            self.assertEqual(boundary.fail_exit("cli", msg, ns=argparse.Namespace(), code=3), 3)
        self.assertEqual(err.getvalue(), "錯誤：x y z\n錯誤：x y z\n")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(boundary.fail_exit("cli", msg, ns=argparse.Namespace(hook_json=True)), 0)
        self.assertEqual(json.loads(out.getvalue())["decision"], "block")


if __name__ == "__main__":
    unittest.main()
