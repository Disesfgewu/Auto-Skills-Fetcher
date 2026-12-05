"""Codex round-11 fix for verify-engine (AC-113): every public claim entry
(run_claims, engine.submit_claim, the MCP tool and `verify claim`) validates
all claim parameters before any snapshot, worktree, install_command or receipt."""
from __future__ import annotations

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

from auto_skills_fetcher.verify import claims, cli_verify, engine, mcp_verify
from auto_skills_fetcher.verify.config import load_config

SPEC = "---\nfeature: calc\npaths: [calc.py]\n---\n- [AC-calc-1] add adds\n"
INVALID = [
    ("command", {"argv": ["true"], "timeout_s": -1}, "timeout_s"),
    ("command", {"argv": "true"}, "argv"),
    ("http", {"url": "http://127.0.0.1:9/", "method": []}, "method"),
    ("ui", {"url": "http://x/", "assert_selector": "#a", "steps": [{"action": "goto"}]}, "steps[0].url"),
    ("artifact", {"path": "a", "json_schema": "x"}, "json_schema"),
    ("test", {"tests": []}, "tests"),
]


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
        self.receipts = self.root / ".verify" / "receipts" / "calc.jsonl"

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def no_side_effects(self):
        def boom(*a, **k):
            raise AssertionError("snapshot/worktree must not be created for an invalid claim")
        return mock.patch.multiple(claims, snapshot_commit=boom, clean_worktree=boom)

    def assert_nothing_happened(self, label) -> None:
        self.assertFalse(self.marker.exists(), label)
        self.assertFalse(self.receipts.exists(), label)


class RunClaimsValidatesFirstTest(_Repo):
    def test_ac_verify_engine_113_run_claims_rejects_before_any_side_effect(self) -> None:
        cfg = load_config(self.root)
        for kind, spec, param in INVALID:
            with self.no_side_effects():
                res = claims.run_claims(self.root, cfg, [claims.Claim("AC-calc-1", kind, spec)])
            self.assertIs(res[0]["ok"], False, (kind, spec))
            self.assertIn(param, res[0]["detail"], (kind, spec))
            self.assert_nothing_happened((kind, spec))
        with self.no_side_effects():
            res = claims.run_claims(self.root, cfg, [claims.Claim("AC-calc-1", [], {}),
                                                     claims.Claim("AC-calc-1", "command", "x")])
        self.assertIn("kind", res[0]["detail"])
        self.assertIn("spec", res[1]["detail"])

    def test_ac_verify_engine_113_mixed_claims_keep_order_and_only_valid_ones_run(self) -> None:
        cfg = load_config(self.root)
        good = claims.Claim("AC-calc-1", "command", {"argv": [sys.executable, "-c", "print('ok')"],
                                                     "stdout_contains": "ok"})
        bad = claims.Claim("AC-calc-1", "command", {"argv": ["true"], "timeout_s": -1})
        res = claims.run_claims(self.root, cfg, [bad, good, bad])
        self.assertEqual([r["ok"] for r in res], [False, True, False])
        self.assertIn("timeout_s", res[0]["detail"])
        self.assertIn("timeout_s", res[2]["detail"])
        self.assertEqual(self.marker.read_text(), "x")  # install ran exactly once, for the valid claim


class PublicEntriesValidateFirstTest(_Repo):
    def test_ac_verify_engine_113_engine_submit_claim_records_nothing(self) -> None:
        for kind, spec, param in INVALID:
            with self.no_side_effects(), mock.patch.object(engine, "_snapshot",
                                                           side_effect=AssertionError("no snapshot")):
                res = engine.submit_claim(self.root, "calc", "AC-calc-1", kind, spec)
            self.assertIs(res["ok"], False, (kind, spec))
            self.assertIn(param, res["error"], (kind, spec))
            self.assert_nothing_happened((kind, spec))

    def test_ac_verify_engine_113_mcp_and_cli_record_nothing(self) -> None:
        for kind, spec, param in INVALID:
            with self.no_side_effects():
                res = mcp_verify.submit_claim_impl(self.root, "calc", {"ac_id": "AC-calc-1", "kind": kind,
                                                                       "spec": spec})
            self.assertIs(res["ok"], False, (kind, spec))
            self.assertIn(param, res["error"], (kind, spec))
            self.assert_nothing_happened((kind, spec))
            err = io.StringIO()
            with self.no_side_effects(), redirect_stderr(err), redirect_stdout(io.StringIO()):
                code = cli_verify.main(["claim", "calc", "--root", str(self.root), "--ac", "AC-calc-1",
                                        "--kind", kind, "--spec", json.dumps(spec)])
            self.assertNotEqual(code, 0, (kind, spec))
            self.assertIn(param, err.getvalue(), (kind, spec))
            self.assert_nothing_happened((kind, spec))


if __name__ == "__main__":
    unittest.main()
