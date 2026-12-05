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
from auto_skills_fetcher.verify.hashing import feature_hash
from auto_skills_fetcher.verify.spec import load_specs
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


def _test_file(root: Path) -> None:
    """The test file the recorded cases live in: a passing case whose file
    cannot be located is not green (AC-132)."""
    t = root / "tests" / "test_calc.py"
    if not t.exists():
        t.parent.mkdir(exist_ok=True)
        t.write_text("def test_ac_calc_1():\n    pass\n")


def _write_green(root: Path, feature: str = "calc", ac: str = "AC-calc-1") -> None:
    case = {"name": f"test_{ac.lower().replace('-', '_')}", "classname": "tests.test_calc", "status": "passed", "ac_ids": [ac]}
    _test_file(root)
    spec = {s.feature: s for s in load_specs(root)}[feature]
    th = feature_hash(root, load_config(root), spec, green_cases=[case])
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


TWO_ASSERTS = (
    "from calc import add\n\n\n"
    "def test_add():\n"
    "    assert add(1, 1) == 2\n"
    "    assert add(2, 2) == 4\n"
)
# The second assertion moved into a triple-quoted string: the diff's line
# regex still sees one `assert` removed and one added, the AST sees one gone.
MASKED = TWO_ASSERTS.replace(
    "    assert add(2, 2) == 4\n", '    note = """\n    assert add(2, 2) == 4\n    """\n')
MOVED = TWO_ASSERTS.replace("    assert add(2, 2) == 4\n", "    assert (add(2, 2) == 4)\n")


class WeakeningAstGateTest(_Repo):
    def setUp(self) -> None:
        super().setUp()
        self.test_file = self.root / "tests" / "test_calc.py"
        self.test_file.parent.mkdir()
        self.test_file.write_text(TWO_ASSERTS)
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "tests")

    def test_ac_verify_engine_91_precommit_counts_staged_content_by_ast(self) -> None:
        self.test_file.write_text(MASKED)
        _git(self.root, "add", "tests/test_calc.py")
        # The working tree goes back to the full test: the staged blob decides.
        self.test_file.write_text(TWO_ASSERTS)
        ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok)
        self.assertIn("測試被弱化", msg)
        self.assertIn("tests/test_calc.py", msg)
        # Staged content keeps both assertions; only the working tree is weak.
        self.test_file.write_text(MOVED)
        _git(self.root, "add", "tests/test_calc.py")
        self.test_file.write_text(MASKED)
        ok, msg = gates.gate(self.root, "precommit")
        self.assertNotIn("測試被弱化", msg)

    def test_ac_verify_engine_91_ci_counts_head_against_base_by_ast(self) -> None:
        base = _git(self.root, "rev-parse", "HEAD").strip()
        self.test_file.write_text(MASKED)
        _git(self.root, "commit", "-qam", "weaken")
        self.test_file.write_text(TWO_ASSERTS)  # uncommitted: must not hide HEAD's weakening
        with mock.patch.dict(os.environ, {"VERIFY_BASE": base, "GITHUB_BASE_REF": ""}):
            ok, msg = gates.gate(self.root, "ci", rerun_suite=False)
            self.assertFalse(ok)
            self.assertIn("測試被弱化", msg)
            self.assertIn("before 2, now 1", msg)
        _git(self.root, "checkout", "-q", "--", "tests/test_calc.py")
        self.test_file.write_text(MOVED)
        _git(self.root, "commit", "-qam", "restore")
        head = _git(self.root, "rev-parse", "HEAD").strip()
        self.test_file.write_text(MASKED)  # weak working tree, strong HEAD
        with mock.patch.dict(os.environ, {"VERIFY_BASE": base, "GITHUB_BASE_REF": ""}):
            _, msg = gates.gate(self.root, "ci", rerun_suite=False)
        self.assertNotIn("測試被弱化", msg)
        self.assertEqual(_git(self.root, "rev-parse", "HEAD").strip(), head)


AC_TEST = "from calc import add\n\n\ndef test_ac_calc_1():\n    assert add(1, 2) == 3\n"
AC_TEST_V2 = AC_TEST.replace("add(1, 2) == 3", "add(2, 2) == 4")
NO_TOKEN = AC_TEST_V2.replace("test_ac_calc_1", "test_renamed")


class GateFeatureSelectionTest(_Repo):
    """A test file belongs to its features by the AC ids in the version being
    gated and in the old version, never by the working tree alone."""

    def setUp(self) -> None:
        super().setUp()
        self.test_file = self.root / "tests" / "test_calc.py"
        self.test_file.parent.mkdir()
        self.test_file.write_text(AC_TEST)
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "tests")
        self.base = _git(self.root, "rev-parse", "HEAD").strip()

    def assert_gates_calc(self, mode: str) -> None:
        with mock.patch.dict(os.environ, {"VERIFY_BASE": self.base, "GITHUB_BASE_REF": ""}):
            ok, msg = gates.gate(self.root, mode, rerun_suite=False)
        self.assertFalse(ok, msg)
        # stop prints one compact line per feature (`- calc：…`), others `feature calc`.
        self.assertIn("- calc：" if mode == "stop" else "feature calc", msg)

    def test_ac_verify_engine_95_precommit_reads_staged_and_head_not_working_tree(self) -> None:
        # Staged change keeps the token; the working tree strips it.
        self.test_file.write_text(AC_TEST_V2)
        _git(self.root, "add", "tests/test_calc.py")
        self.test_file.write_text(NO_TOKEN)
        self.assert_gates_calc("precommit")
        # Staged change strips the token (HEAD still has it); working tree too.
        _git(self.root, "add", "tests/test_calc.py")
        self.assert_gates_calc("precommit")
        # Staged deletion of the AC test file.
        _git(self.root, "rm", "-q", "--cached", "tests/test_calc.py")
        self.assert_gates_calc("precommit")

    def test_ac_verify_engine_95_precommit_new_file_token_only_staged(self) -> None:
        new = self.root / "tests" / "test_new.py"
        new.write_text(AC_TEST.replace("test_ac_calc_1", "test_ac_calc_1_more"))
        _git(self.root, "add", "tests/test_new.py")
        new.write_text(NO_TOKEN)
        self.assert_gates_calc("precommit")

    def test_ac_verify_engine_95_ci_reads_head_and_base_not_working_tree(self) -> None:
        self.test_file.write_text(AC_TEST_V2)
        _git(self.root, "commit", "-qam", "change test", "--no-verify")
        self.test_file.write_text(NO_TOKEN)  # uncommitted strip must not hide HEAD
        self.assert_gates_calc("ci")
        _git(self.root, "commit", "-qam", "strip token", "--no-verify")  # HEAD strips, base has it
        self.assert_gates_calc("ci")
        _git(self.root, "rm", "-q", "tests/test_calc.py")
        _git(self.root, "commit", "-qm", "delete test", "--no-verify")
        self.assert_gates_calc("ci")

    def test_ac_verify_engine_95_stop_reads_head_too(self) -> None:
        self.test_file.write_text(NO_TOKEN)
        self.assert_gates_calc("stop")
        self.test_file.unlink()
        self.assert_gates_calc("stop")

    def test_ac_verify_engine_95_unrelated_test_file_selects_nothing(self) -> None:
        other = self.root / "tests" / "test_other.py"
        other.write_text("def test_x():\n    assert 1\n")
        _git(self.root, "add", "tests/test_other.py")
        other.write_text(AC_TEST)  # token only in the working tree: not what is committed
        ok, msg = gates.gate(self.root, "precommit")
        self.assertTrue(ok, msg)
        self.assertNotIn("feature calc", msg)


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

    def test_codeowners_owner_comes_from_origin_remote_not_user_name(self) -> None:
        _git(self.root, "config", "user.name", "Some Person")
        _git(self.root, "remote", "add", "origin", "https://github.com/OrgName/repo.git")
        gates.install(self.root)
        co = (self.root / ".github" / "CODEOWNERS").read_text()
        self.assertIn("/.verify/config.yaml @OrgName", co)
        self.assertNotIn("@SomePerson", co)

    def test_codeowners_owner_from_ssh_origin(self) -> None:
        for url, want in (("git@github.com:Ssh-Owner/repo.git", "@Ssh-Owner"),
                          ("ssh://git@github.com/Owner2/repo", "@Owner2")):
            with self.subTest(url=url):
                self.assertEqual(gates._github_owner_from_url(url), want)
        self.assertIsNone(gates._github_owner_from_url("/local/path/repo.git"))

    def test_installed_precommit_blocks_real_commit(self) -> None:
        gates.install(self.root)
        (self.root / "other.py").write_text("X = 3\n")
        _git(self.root, "add", "other.py")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
        proc = subprocess.run(["git", "commit", "-m", "x"], cwd=self.root, env=env, capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("other.py", proc.stdout + proc.stderr)



LEGACY_SPEC = """---
feature: legacy
paths: []
---
- [AC-legacy-1] `tests/test_old.py` existing tests pass (legacy)
"""


class FeatureScopedGateTest(_Repo):
    def test_stop_ignores_unrelated_edit_after_green(self) -> None:
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a\n")
        _write_green(self.root)
        (self.root / "other.py").write_text("X = 99\n")
        ok, msg = gates.gate(self.root, "stop")
        self.assertTrue(ok, msg)

    def test_precommit_unrelated_staged_file_does_not_stale_feature(self) -> None:
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a\n")
        _write_green(self.root)
        (self.root / "other.py").write_text("X = 99\n")
        _git(self.root, "add", "-A")
        ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok)  # other.py is an untested change
        self.assertIn("other.py", msg)
        self.assertNotIn("樹雜湊", msg)
        self.assertNotIn("feature calc", msg)

    def test_baseline_feature_never_gates(self) -> None:
        (self.root / "specs" / "legacy.md").write_text(LEGACY_SPEC)
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_old.py").write_text("def test_x():\n    assert True\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "legacy")
        (self.root / "tests" / "test_old.py").write_text("def test_x():\n    assert 1 == 1\n")
        ok, msg = gates.gate(self.root, "stop")
        self.assertTrue(ok, msg)
        self.assertNotIn("未全綠", msg)
        _git(self.root, "add", "-A")
        ok, msg = gates.gate(self.root, "precommit")
        self.assertTrue(ok, msg)
        _git(self.root, "commit", "-q", "-m", "x", "--no-verify")
        ok, msg = gates.gate(self.root, "ci", rerun_suite=False)
        self.assertTrue(ok, msg)


class WorkflowBranchTest(_Repo):
    def test_workflow_and_protection_target_origin_default_branch(self) -> None:
        _git(self.root, "update-ref", "refs/remotes/origin/trunk", "HEAD")
        _git(self.root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
        _git(self.root, "checkout", "-q", "-b", "feat/x")
        msgs = gates.install(self.root)
        wf = (self.root / ".github" / "workflows" / "verify.yml").read_text()
        self.assertIn("branches: [trunk]", wf)
        self.assertIn("pull_request:", wf)
        self.assertNotIn("feat/x", wf)
        prot = [m for m in msgs if "gh api" in m][0]
        self.assertIn("/branches/trunk/protection", prot)

    def test_default_branch_falls_back_to_main(self) -> None:
        _git(self.root, "checkout", "-q", "-b", "feat/y")
        gates.install(self.root)
        wf = (self.root / ".github" / "workflows" / "verify.yml").read_text()
        self.assertIn("branches: [main]", wf)
        self.assertNotIn("feat/y", wf)



class CliFeatureFlagTest(_Repo):
    def test_feature_flag_is_alias_of_positional(self) -> None:
        from auto_skills_fetcher.verify import engine

        with mock.patch.object(engine, "green", return_value={"ok": True}) as g:
            self.assertEqual(cli_verify.main(["green", "--root", str(self.root), "--feature", "calc", "--no-mutation"]), 0)
            self.assertEqual(g.call_args.args[1], "calc")
            cli_verify.main(["green", "--root", str(self.root), "calc"])
            self.assertEqual(g.call_args.args[1], "calc")
        with mock.patch.object(engine, "red", return_value={"ok": True}) as r:
            cli_verify.main(["red", "--root", str(self.root), "--feature", "calc", "AC-calc-1"])
            self.assertEqual(r.call_args.args[1:], ("calc", ["AC-calc-1"]))
        with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            cli_verify.main(["green", "--root", str(self.root)])


class CliCommandsTest(_Repo):
    def test_red_positional_feature_keeps_ac_list(self) -> None:
        from auto_skills_fetcher.verify import engine

        with mock.patch.object(engine, "red", return_value={"ok": True}) as r:
            self.assertEqual(cli_verify.main(["red", "--root", str(self.root), "calc", "AC-calc-1"]), 0)
            # The positional is the feature, not an extra AC id.
            self.assertEqual(r.call_args.args[1:], ("calc", ["AC-calc-1"]))
            cli_verify.main(["red", "--root", str(self.root), "calc"])
            self.assertEqual(r.call_args.args[1:], ("calc", []))

    def test_claim_passes_structured_claim_and_exit_code(self) -> None:
        from auto_skills_fetcher.verify import engine

        argv = ["claim", "--root", str(self.root), "calc", "--ac", "AC-calc-1", "--kind", "artifact",
                "--spec", json.dumps({"path": "calc.py", "contains": "def add"})]
        with mock.patch.object(engine, "submit_claim", return_value={"ok": True}) as sc, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(cli_verify.main(argv), 0)
            self.assertEqual(sc.call_args.args[1:],
                             ("calc", "AC-calc-1", "artifact", {"path": "calc.py", "contains": "def add"}))
            sc.return_value = {"ok": False, "error": "x"}
            with mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(cli_verify.main(argv), 1)
                self.assertEqual(cli_verify.main(argv[:-1] + ["{not json"]), 2)

    def test_status_exit_code_is_one_until_green(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli_verify.main(["status", "--root", str(self.root)]), 1)
        self.assertIn("AC-calc-1", out.getvalue())
        _write_green(self.root)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli_verify.main(["status", "--root", str(self.root)]), 0)


class PrecommitChainTest(_Repo):
    def test_ac_verify_engine_86_existing_bak_chains_the_hook_just_replaced(self) -> None:
        hooks = self.root / ".git" / "hooks"
        hooks.mkdir(exist_ok=True)
        marker = self.root / "ran"
        (hooks / "pre-commit.bak").write_text(f"#!/bin/sh\necho older >> {marker}\n")
        (hooks / "pre-commit.bak").chmod(0o755)
        (hooks / "pre-commit").write_text(f"#!/bin/sh\necho current >> {marker}\nexit 3\n")
        (hooks / "pre-commit").chmod(0o755)
        gates.install(self.root)
        gates.install(self.root)  # re-install keeps chaining the same backup
        baks = sorted(p.name for p in hooks.glob("pre-commit.bak.*"))
        self.assertEqual(len(baks), 1, baks)
        proc = subprocess.run([str(hooks / "pre-commit")], cwd=self.root, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertEqual(marker.read_text(), "current\n")


class CliStatusJsonTest(_Repo):
    def test_ac_verify_engine_87_status_json_exit_code_matches_text_mode(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli_verify.main(["status", "--root", str(self.root), "--json"]), 1)
        self.assertEqual([s["feature"] for s in json.loads(out.getvalue())], ["calc"])
        _write_green(self.root)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli_verify.main(["status", "--root", str(self.root), "--json"]), 0)


class CodeownersFallbackTest(_Repo):
    def test_codeowner_falls_back_to_sanitized_user_name_then_owner_placeholder(self) -> None:
        _git(self.root, "config", "user.name", "Jane Doe")
        self.assertEqual(gates._fallback_codeowner(self.root), "@JaneDoe")
        _git(self.root, "config", "user.name", "張三")
        gates.install(self.root)
        co = (self.root / ".github" / "CODEOWNERS").read_text()
        self.assertIn("/.verify/config.yaml @OWNER", co)
        self.assertIn("請把 @OWNER 改成實際的 GitHub 帳號", co)


class GitEnvIsolationTest(_Repo):
    def test_git_listing_ignores_inherited_git_redirect_vars(self) -> None:
        """Hooks run with GIT_DIR / GIT_INDEX_FILE set for the outer repo; the
        git-content hashes must read the repo at `root`, not those."""
        from auto_skills_fetcher.verify.hashing import git_blobs_hash, git_listing

        want_index = git_listing(self.root, None)
        want_head = git_listing(self.root, "HEAD")
        self.assertIn("calc.py", want_head)
        bogus = Path(self._tmp.name) / "nowhere"
        with mock.patch.dict(os.environ, {"GIT_DIR": str(bogus / ".git"),
                                          "GIT_INDEX_FILE": str(bogus / "index")}):
            self.assertEqual(git_listing(self.root, None), want_index)
            self.assertEqual(git_listing(self.root, "HEAD"), want_head)
            h = git_blobs_hash(self.root, [("calc.py", want_head["calc.py"])])
        self.assertEqual(h, git_blobs_hash(self.root, [("calc.py", want_head["calc.py"])]))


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
