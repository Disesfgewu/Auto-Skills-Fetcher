"""Gates (stop / precommit / ci), hook installation, the verify MCP server and
the `verify` builtin bundle. Receipts here are crafted with `append_entry`
(the only writer) so no test suite has to run."""
from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from auto_skills_fetcher import agent_mcp, mcp_server
from auto_skills_fetcher.verify import cli_verify, gates, mcp_verify, state
from auto_skills_fetcher.verify.config import load_config
from auto_skills_fetcher.verify.hashing import tree_hash
from auto_skills_fetcher.verify.receipts import append_entry

SPEC = """---
feature: calc
paths: [calc.py]
---
- [AC-calc-1] add adds
"""


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com",
    )
    return subprocess.run(
        ["git", *args], cwd=root, env=env, capture_output=True, text=True, check=True
    ).stdout


def _write_green(root: Path, feature: str = "calc", ac: str = "AC-calc-1") -> None:
    th = tree_hash(root, load_config(root))
    case = {"name": f"test_{ac.lower().replace('-', '_')}", "classname": "tests.test_calc", "status": "passed", "ac_ids": [ac]}
    common = {"snapshot": "0" * 40, "log_sha256": "0" * 64}
    append_entry(root, feature, "red", {**common, "ac_ids": [ac], "test_files_hash": "t", "impl_hash": "i",
                                       "cases": [{**case, "status": "failed"}]})
    append_entry(root, feature, "green", {**common, "cases": [case], "test_files_hash": "t", "tree_hash": th})
    append_entry(root, feature, "mutation", {"score": 1.0, "total": 2, "killed": 2, "survived": 0,
                                             "unsupported": [], "tree_hash": th})
    append_entry(root, feature, "selfcheck", {"ok": True, "items": [], "tree_hash": th})
    append_entry(root, feature, "review", {"verdict": "pass", "blocking": [], "non_blocking": [], "round": 1,
                                           "tree_hash": th})


class _Repo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name).resolve()
        self.root = base / "proj"
        self.root.mkdir()
        self._env = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(base / "home")})
        self._env.start()
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / "pyproject.toml").write_text("[project]\nname='c'\nversion='0'\n")
        (self.root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        (self.root / "other.py").write_text("X = 1\n")
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(SPEC)
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()


class StopGateTest(_Repo):
    def test_no_changed_feature_files_passes(self) -> None:
        ok, msg = gates.gate(self.root, "stop")
        self.assertTrue(ok, msg)
        (self.root / "README.md").write_text("docs only\n")
        ok, _ = gates.gate(self.root, "stop")
        self.assertTrue(ok)

    def test_changed_feature_blocks_then_releases_after_three(self) -> None:
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a\n")
        for n in range(1, 4):
            ok, msg = gates.gate(self.root, "stop")
            self.assertFalse(ok, f"block #{n}")
            self.assertIn("calc", msg)
        self.assertEqual(state.stop_blocks(self.root, "calc"), 3)
        ok, msg = gates.gate(self.root, "stop")
        self.assertTrue(ok)
        self.assertIn("calc", msg)  # still lists the gaps for the user
        self.assertEqual(state.stop_blocks(self.root, "calc"), 0)

    def test_green_feature_passes(self) -> None:
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a\n")
        _write_green(self.root)
        ok, msg = gates.gate(self.root, "stop")
        self.assertTrue(ok, msg)

    def test_session_files_from_transcript_limit_scope(self) -> None:
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a\n")
        transcript = self.root.parent / "t.jsonl"
        line = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Edit", "input": {"file_path": str(self.root / "other.py")}}]}}
        transcript.write_text(json.dumps(line) + "\n")
        files = gates.session_files_from_transcript(self.root, transcript)
        self.assertEqual(files, ["other.py"])
        # calc.py is dirty but this session did not edit it: not gated here.
        ok, _ = gates.gate(self.root, "stop", session_files=files)
        self.assertTrue(ok)
        ok, _ = gates.gate(self.root, "stop", session_files=["calc.py"])
        self.assertFalse(ok)

    def test_hook_json_output(self) -> None:
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a\n")
        payload = json.dumps({"hook_event_name": "Stop", "cwd": str(self.root), "stop_hook_active": False})
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(payload)), redirect_stdout(out):
            code = cli_verify.main(["gate", "--mode", "stop", "--hook-json"])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["decision"], "block")
        self.assertIn("calc", data["reason"])
        # Nothing to gate -> exit 0 and no block decision.
        _git(self.root, "checkout", "--", "calc.py")
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(payload)), redirect_stdout(out):
            code = cli_verify.main(["gate", "--mode", "stop", "--hook-json"])
        self.assertEqual(code, 0)
        self.assertNotIn('"block"', out.getvalue())


class PrecommitGateTest(_Repo):
    def test_untested_change_blocks(self) -> None:
        (self.root / "other.py").write_text("X = 2\n")
        _git(self.root, "add", "other.py")
        ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok)
        self.assertIn("other.py", msg)

    def test_green_matching_staged_content_passes_and_stale_blocks(self) -> None:
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a\n")
        _write_green(self.root)
        _git(self.root, "add", "-A")
        ok, msg = gates.gate(self.root, "precommit")
        self.assertTrue(ok, msg)
        # Unstaged edit after green: staged content still matches the receipts.
        (self.root / "calc.py").write_text("def add(a, b):\n    return a + b + 0\n")
        ok, msg = gates.gate(self.root, "precommit")
        self.assertTrue(ok, msg)
        _git(self.root, "add", "calc.py")
        ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok)

    def test_ci_uses_head(self) -> None:
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a\n")
        _write_green(self.root)
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "feat")
        ok, msg = gates.gate(self.root, "ci", rerun_suite=False)
        self.assertTrue(ok, msg)
        # Committing a change without new receipts fails CI.
        (self.root / "calc.py").write_text("def add(a, b):\n    return a - b\n")
        _git(self.root, "commit", "-qam", "break")
        ok, _ = gates.gate(self.root, "ci", rerun_suite=False)
        self.assertFalse(ok)


class InstallTest(_Repo):
    def test_install_merges_settings_and_chains_existing_hook(self) -> None:
        hooks = self.root / ".git" / "hooks"
        hooks.mkdir(exist_ok=True)
        (hooks / "pre-commit").write_text("#!/bin/sh\necho old\n")
        (hooks / "pre-commit").chmod(0o755)
        claude = self.root / ".claude"
        claude.mkdir()
        (claude / "settings.json").write_text(json.dumps({
            "permissions": {"allow": ["Bash(ls)"]},
            "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo mine"}]}],
                      "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "x"}]}]},
        }))
        msgs = gates.install(self.root)
        self.assertTrue(any("gh api" in m for m in msgs))
        self.assertTrue((hooks / "pre-commit.bak").read_text().endswith("echo old\n"))
        hook = (hooks / "pre-commit").read_text()
        self.assertIn("pre-commit.bak", hook)
        self.assertIn("auto_skills_fetcher.verify.cli_verify gate --mode precommit", hook)
        self.assertTrue(os.access(hooks / "pre-commit", os.X_OK))

        settings = json.loads((claude / "settings.json").read_text())
        self.assertEqual(settings["permissions"], {"allow": ["Bash(ls)"]})
        self.assertIn("PreToolUse", settings["hooks"])
        cmds = [h["command"] for e in settings["hooks"]["Stop"] for h in e["hooks"]]
        self.assertIn("echo mine", cmds)
        ours = [c for c in cmds if "cli_verify gate --mode stop --hook-json" in c]
        self.assertEqual(len(ours), 1)
        self.assertTrue(list(claude.glob("settings.json.bak*")))

        wf = (self.root / ".github" / "workflows" / "verify.yml").read_text()
        self.assertIn("gate --mode ci", wf)
        co = (self.root / ".github" / "CODEOWNERS").read_text()
        self.assertIn(".verify/config.yaml", co)
        self.assertIn(".github/workflows/verify.yml", co)

        # Idempotent: no duplicate hook, the user's backup is not overwritten.
        gates.install(self.root)
        settings = json.loads((claude / "settings.json").read_text())
        cmds = [h["command"] for e in settings["hooks"]["Stop"] for h in e["hooks"]]
        self.assertEqual(sum("cli_verify gate --mode stop" in c for c in cmds), 1)
        self.assertTrue((hooks / "pre-commit.bak").read_text().endswith("echo old\n"))
        co = (self.root / ".github" / "CODEOWNERS").read_text()
        self.assertEqual(co.count(".verify/config.yaml"), 1)

    def test_installed_precommit_blocks_real_commit(self) -> None:
        gates.install(self.root)
        (self.root / "other.py").write_text("X = 3\n")
        _git(self.root, "add", "other.py")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
        proc = subprocess.run(["git", "commit", "-m", "x"], cwd=self.root, env=env, capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("other.py", proc.stdout + proc.stderr)


class McpVerifyTest(_Repo):
    def test_tools_have_no_receipt_writer(self) -> None:
        server = mcp_verify.build_server(self.root)
        names = {t.name for t in asyncio.run(server.list_tools())}
        self.assertEqual(names, {
            "spec_import", "submit_claim", "verify_red", "verify_green",
            "verify_selfcheck", "request_review", "verify_status",
        })
        self.assertFalse(any("receipt" in n or "write" in n or "append" in n for n in names))

    def test_spec_import_and_status(self) -> None:
        out = mcp_verify.spec_import_impl(self.root, "login", ["auth/**"], ["user can log in", "bad pw rejected"])
        self.assertTrue(out["ok"], out)
        text = (self.root / "specs" / "login.md").read_text()
        self.assertIn("- [AC-login-1] user can log in", text)
        self.assertIn("- [AC-login-2] bad pw rejected", text)
        bad = mcp_verify.spec_import_impl(self.root, "Bad Name", [], ["x"])
        self.assertFalse(bad["ok"])
        st = mcp_verify.status_impl(self.root)
        self.assertIn("login", [f["feature"] for f in st["features"]])

    def test_submit_claim_rejects_free_text(self) -> None:
        res = mcp_verify.submit_claim_impl(self.root, "calc", {"ac_id": "AC-calc-1", "kind": "prose", "spec": {}})
        self.assertFalse(res["ok"])
        res = mcp_verify.submit_claim_impl(self.root, "calc", {"ac_id": "AC-other-1", "kind": "command",
                                                               "spec": {"argv": ["true"]}})
        self.assertFalse(res["ok"])

    def test_submit_claim_executes_then_records(self) -> None:
        res = mcp_verify.submit_claim_impl(self.root, "calc", {
            "ac_id": "AC-calc-1", "kind": "artifact", "spec": {"path": "calc.py", "contains": "def add"}})
        self.assertTrue(res["ok"], res)
        from auto_skills_fetcher.verify.receipts import read_entries
        entries = read_entries(self.root, "calc")
        self.assertEqual(entries[-1]["kind"], "claim")
        self.assertEqual(entries[-1]["data"]["claim"]["kind"], "artifact")


class BuiltinBundleTest(unittest.TestCase):
    def test_server_command_for_builtin_verify(self) -> None:
        cmd = agent_mcp.server_command("verify", Path("a.sqlite"), Path("p.yaml"), Path("b.yaml"))
        self.assertEqual(cmd, [sys.executable, "-m", "auto_skills_fetcher.verify.mcp_verify"])
        self.assertEqual(agent_mcp.server_name("verify"), "skillpack-verify")

    def test_load_bundles_includes_builtin_and_resolve_ignores_it(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bundles.yaml"
            p.write_text("version: 1\nbundles:\n  demo: {skills: [a]}\n")
            bundles = mcp_server.load_bundles(p)
            self.assertEqual(bundles["verify"]["builtin"], "verify")
            self.assertEqual(mcp_server.bundle_skill_names(bundles["verify"], {}), [])
            self.assertEqual(mcp_server.resolve_bundle_skills(bundles["verify"], {}, Path(td) / "none.sqlite"), [])

    def test_repo_bundles_yaml_declares_verify(self) -> None:
        bundles = mcp_server.load_yaml(Path(__file__).resolve().parents[1] / "config" / "bundles.yaml")["bundles"]
        self.assertEqual(bundles["verify"]["builtin"], "verify")


if __name__ == "__main__":
    unittest.main()
