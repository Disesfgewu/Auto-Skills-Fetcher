from __future__ import annotations

import subprocess
import sys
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


if __name__ == "__main__":
    unittest.main()
