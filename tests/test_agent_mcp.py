from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher import agent_mcp


class FakeRunner:
    def __init__(self, fail_add_for: set[str] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.fail_add_for = fail_add_for or set()

    def __call__(self, cmd, **kwargs):
        self.calls.append(list(cmd))
        rc = 0
        stderr = ""
        if cmd[0] in self.fail_add_for and "add" in cmd:
            rc, stderr = 1, "boom"
        return subprocess.CompletedProcess(cmd, rc, stdout="", stderr=stderr)


def _paths() -> dict[str, Path]:
    return {
        "db": Path("/tmp/x/registry.sqlite"),
        "packs_cfg": Path("/tmp/x/packs.yaml"),
        "bundles_cfg": Path("/tmp/x/bundles.yaml"),
    }


class AgentMcpTests(unittest.TestCase):
    def setUp(self) -> None:
        # Never touch the real HOME: install() backs up agent configs before running.
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        self.sp_home = Path(self._tmp.name) / "skillpack"
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "SKILLPACK_HOME": str(self.sp_home)})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self._tmp.cleanup)

    def test_server_command_uses_absolute_paths(self) -> None:
        cmd = agent_mcp.server_command("b", Path("a.sqlite"), Path("p.yaml"), Path("bb.yaml"))
        self.assertEqual(cmd[:5], [sys.executable, "-m", "auto_skills_fetcher.mcp_server", "--bundle", "b"])
        for flag in ("--db", "--packs-config", "--bundles-config"):
            self.assertTrue(Path(cmd[cmd.index(flag) + 1]).is_absolute())

    def test_build_add_command_per_agent(self) -> None:
        name = agent_mcp.server_name("academic-research")
        self.assertEqual(name, "skillpack-academic-research")
        server = ["python", "-m", "x"]

        claude = agent_mcp.build_add_command("claude", name, server, "user")
        self.assertEqual(claude[:3], ["claude", "mcp", "add"])
        self.assertIn("--scope", claude)
        self.assertEqual(claude[claude.index("--scope") + 1], "user")
        self.assertIn("--", claude)
        sep = claude.index("--")
        self.assertEqual(claude[sep - 1], name)
        self.assertEqual(claude[sep + 1 :], server)

        codex = agent_mcp.build_add_command("codex", name, server, "user")
        self.assertEqual(codex[:3], ["codex", "mcp", "add"])
        sep = codex.index("--")
        self.assertEqual(codex[sep - 1], name)
        self.assertEqual(codex[sep + 1 :], server)

        agy = agent_mcp.build_add_command("agy", name, server, "user")
        self.assertEqual(agy[:3], ["agy", "mcp", "add"])
        sep = agy.index("--")
        self.assertEqual(agy[sep - 1], name)  # agy requires flags before <name>
        self.assertEqual(agy[sep + 1 :], server)

        self.assertEqual(
            agent_mcp.build_remove_command("claude", name, "project"),
            ["claude", "mcp", "remove", "--scope", "project", name],
        )
        self.assertEqual(agent_mcp.build_remove_command("codex", name, "user"), ["codex", "mcp", "remove", name])
        self.assertEqual(agent_mcp.build_remove_command("agy", name, "user"), ["agy", "mcp", "remove", name])

        with self.assertRaises(ValueError):
            agent_mcp.build_add_command("nope", name, server, "user")

    def test_install_removes_then_adds(self) -> None:
        runner = FakeRunner()
        with mock.patch("auto_skills_fetcher.agent_mcp.shutil.which", return_value="/bin/x"):
            status = agent_mcp.install("academic-research", ["claude"], "user", runner=runner, **_paths())
        self.assertEqual(status, {"claude": "installed"})
        self.assertEqual(len(runner.calls), 2)
        self.assertEqual(runner.calls[0][:3], ["claude", "mcp", "remove"])
        self.assertEqual(runner.calls[1][:3], ["claude", "mcp", "add"])
        self.assertIn("skillpack-academic-research", runner.calls[1])

    def test_missing_cli_is_skipped(self) -> None:
        runner = FakeRunner()
        which = lambda exe: None if exe == "codex" else f"/bin/{exe}"  # noqa: E731
        with mock.patch("auto_skills_fetcher.agent_mcp.shutil.which", side_effect=which):
            status = agent_mcp.install("b", ["claude", "codex", "agy"], "user", runner=runner, **_paths())
        self.assertTrue(status["codex"].startswith("skipped"))
        self.assertEqual(status["claude"], "installed")
        self.assertEqual(status["agy"], "installed")
        self.assertFalse(any(c[0] == "codex" for c in runner.calls))

    def test_add_failure_reports_stderr(self) -> None:
        runner = FakeRunner(fail_add_for={"agy"})
        with mock.patch("auto_skills_fetcher.agent_mcp.shutil.which", return_value="/bin/x"):
            status = agent_mcp.install("b", ["agy", "claude"], "user", runner=runner, **_paths())
        self.assertEqual(status["agy"], "failed: boom")
        self.assertEqual(status["claude"], "installed")

    def test_uninstall_only_removes(self) -> None:
        runner = FakeRunner()
        with mock.patch("auto_skills_fetcher.agent_mcp.shutil.which", return_value="/bin/x"):
            status = agent_mcp.uninstall("b", ["claude", "codex"], "user", runner=runner)
        self.assertEqual(status, {"claude": "removed", "codex": "removed"})
        self.assertTrue(all(c[2] == "remove" for c in runner.calls))
        self.assertIn("skillpack-b", runner.calls[0])

    def test_expand_agents(self) -> None:
        self.assertEqual(agent_mcp.expand_agents("all"), list(agent_mcp.SUPPORTED_MCP_AGENTS))
        self.assertEqual(agent_mcp.expand_agents("codex"), ["codex"])
        self.assertIn("gemini", agent_mcp.SUPPORTED_MCP_AGENTS)

    def test_gemini_add_command(self) -> None:
        name = agent_mcp.server_name("b")
        server = ["python", "-m", "x", "--bundle", "b"]
        cmd = agent_mcp.build_add_command("gemini", name, server, "user", env={"PYTHONPATH": "/src"})
        self.assertEqual(cmd[:3], ["gemini", "mcp", "add"])
        self.assertEqual(cmd[cmd.index("-s") + 1], "user")
        self.assertEqual(cmd[cmd.index("-e") + 1], "PYTHONPATH=/src")
        sep = cmd.index("--")
        self.assertEqual(cmd[sep - 1], name)  # options precede <name>
        self.assertLess(cmd.index("-s"), sep - 1)
        self.assertEqual(cmd[sep + 1 :], server)
        self.assertEqual(
            agent_mcp.build_remove_command("gemini", name, "user"), ["gemini", "mcp", "remove", "-s", "user", name]
        )

    def test_gemini_missing_cli_is_skipped(self) -> None:
        runner = FakeRunner()
        which = lambda exe: None if exe == "gemini" else f"/bin/{exe}"  # noqa: E731
        with mock.patch("auto_skills_fetcher.agent_mcp.shutil.which", side_effect=which):
            status = agent_mcp.install("b", ["gemini"], "user", runner=runner, **_paths())
        self.assertTrue(status["gemini"].startswith("skipped"))
        self.assertEqual(runner.calls, [])

    def _write_configs(self) -> tuple[Path, Path]:
        claude = self.home / ".claude.json"
        claude.write_text(
            json.dumps({"numStartups": 3, "mcpServers": {"mine": {"command": "x"}}}), encoding="utf-8"
        )
        codex = self.home / ".codex" / "config.toml"
        codex.parent.mkdir()
        codex.write_text('model = "o3"\n\n[mcp_servers.mine]\ncommand = "x"\n', encoding="utf-8")
        return claude, codex

    def test_install_backs_up_configs(self) -> None:
        claude, codex = self._write_configs()
        claude_before = claude.read_text(encoding="utf-8")
        codex_before = codex.read_text(encoding="utf-8")
        runner = FakeRunner()
        with mock.patch("auto_skills_fetcher.agent_mcp.shutil.which", return_value="/bin/x"):
            status = agent_mcp.install("b", ["claude", "codex"], "user", runner=runner, **_paths())
        self.assertEqual(status, {"claude": "installed", "codex": "installed"})
        backups = sorted((self.sp_home / "backups").iterdir())
        self.assertEqual(len(backups), 1)
        manifest = json.loads((backups[0] / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(set(manifest["files"]), {"claude", "codex"})
        self.assertEqual(Path(manifest["files"]["claude"]["source"]), claude)
        self.assertEqual(
            (backups[0] / manifest["files"]["codex"]["backup"]).read_text(encoding="utf-8"), codex_before
        )
        self.assertEqual(
            (backups[0] / manifest["files"]["claude"]["backup"]).read_text(encoding="utf-8"), claude_before
        )

        # Simulate what the agent CLIs wrote, plus an unrelated user change made afterwards.
        data = json.loads(claude.read_text(encoding="utf-8"))
        data["mcpServers"]["skillpack-b"] = {"command": "py"}
        data["numStartups"] = 4
        claude.write_text(json.dumps(data), encoding="utf-8")
        codex.write_text(codex_before + '\n[mcp_servers.skillpack-b]\ncommand = "py"\n', encoding="utf-8")

        result = agent_mcp.rollback(backups[0].name)
        self.assertEqual(result["claude"], "restored")
        self.assertEqual(result["codex"], "restored")
        restored = json.loads(claude.read_text(encoding="utf-8"))
        self.assertNotIn("skillpack-b", restored["mcpServers"])
        self.assertIn("mine", restored["mcpServers"])
        self.assertEqual(restored["numStartups"], 4)  # only skillpack-* entries are rolled back
        self.assertNotIn("skillpack-b", codex.read_text(encoding="utf-8"))
        self.assertIn("[mcp_servers.mine]", codex.read_text(encoding="utf-8"))

    def test_install_aborts_when_backup_fails(self) -> None:
        self._write_configs()
        runner = FakeRunner()
        with mock.patch("auto_skills_fetcher.agent_mcp.shutil.which", return_value="/bin/x"), mock.patch(
            "auto_skills_fetcher.agent_mcp.backup_configs", side_effect=OSError("disk full")
        ):
            status = agent_mcp.install("b", ["claude"], "user", runner=runner, **_paths())
        self.assertTrue(status["claude"].startswith("failed"))
        self.assertEqual(runner.calls, [])

    def test_install_native_claude_skips_user_skills(self) -> None:
        from auto_skills_fetcher.mcp_server import BundleSkill

        files = Path(self._tmp.name) / "cache"
        (files / "references").mkdir(parents=True)
        (files / "references" / "r.md").write_text("R", encoding="utf-8")
        user_skill = self.home / ".claude" / "skills" / "mine"
        user_skill.mkdir(parents=True)
        (user_skill / "SKILL.md").write_text("USER", encoding="utf-8")
        skills = [
            BundleSkill("good", "d", "a/b:good/SKILL.md", "# GOOD", files),
            BundleSkill("mine", "d", "a/b:mine/SKILL.md", "# OVERWRITE", files),
        ]
        backup = Path(self._tmp.name) / "bk"
        out = agent_mcp.install_native_claude("b", skills, backup)
        target = self.home / ".claude" / "skills"
        self.assertEqual(out["installed"], ["good"])
        self.assertEqual(out["skipped_unmanaged"], ["mine"])
        self.assertEqual((target / "good" / "SKILL.md").read_text(encoding="utf-8"), "# GOOD")
        self.assertEqual((target / "good" / "references" / "r.md").read_text(encoding="utf-8"), "R")
        self.assertEqual((user_skill / "SKILL.md").read_text(encoding="utf-8"), "USER")
        # Re-install backs up the managed folder and lockfile before overwriting.
        out = agent_mcp.install_native_claude("b", skills[:1], Path(self._tmp.name) / "bk2")
        self.assertTrue((Path(out["backup"]) / "good" / "SKILL.md").is_file())
        self.assertTrue((Path(out["backup"]) / "skills-lock.json").is_file())

    def test_plan_install_diff(self) -> None:
        self._write_configs()
        plan = agent_mcp.plan_install("b", ["claude", "codex", "agy", "gemini"], "user", **_paths())
        self.assertEqual(set(plan), {"claude", "codex", "agy", "gemini"})
        self.assertIn("skillpack-b", plan["claude"]["after"])
        self.assertNotIn("skillpack-b", plan["claude"]["before"])
        self.assertNotIn("numStartups", plan["claude"]["before"])  # only the mcpServers fragment
        self.assertIn("+", plan["claude"]["diff"])
        self.assertIn("[mcp_servers.skillpack-b]", plan["codex"]["after"])
        self.assertIn("[mcp_servers.mine]", plan["codex"]["after"])
        # No agy / gemini config present in the temp HOME.
        self.assertEqual(plan["agy"]["diff"], agent_mcp.MANAGED_BY_CLI)
        self.assertEqual(plan["gemini"]["diff"], agent_mcp.MANAGED_BY_CLI)


if __name__ == "__main__":
    unittest.main()
