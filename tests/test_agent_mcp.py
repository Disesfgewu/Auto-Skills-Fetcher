from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import tomllib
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

        # Valid TOML that line-based splitting would misread: a multi-line string holding a
        # header-like line, and a nested array continuation line. Rollback keeps the user's text.
        user = (
            '[mcp_servers.mine]\nnotes = """\n[mcp_servers.skillpack-pretend]\nKEEP\n"""\n'
            "lit = '''\n[mcp_servers.skillpack-lit]\n'''\n"
        )
        codex.write_text(
            user + "[mcp_servers.skillpack-b]\nargs = [\n [1]\n]\n[mcp_servers.other]\ncommand = \"o\"\n",
            encoding="utf-8",
        )
        self.assertEqual(agent_mcp.rollback(backups[0].name)["codex"], "restored")
        self.assertEqual(codex.read_text(encoding="utf-8"), user + '[mcp_servers.other]\ncommand = "o"\n')

        # If the restored text would not parse, refuse to write and leave the file untouched.
        broken = 'mcp_servers = { mine = { command = "x" } }\n'
        codex.write_text(broken, encoding="utf-8")
        (backups[0] / manifest["files"]["codex"]["backup"]).write_text(
            '[mcp_servers.skillpack-b]\ncommand = "py"\n', encoding="utf-8"
        )
        result = agent_mcp.rollback(backups[0].name)
        self.assertTrue(result["codex"].startswith("failed: "), result["codex"])
        self.assertIn("not valid TOML", result["codex"])
        self.assertEqual(codex.read_text(encoding="utf-8"), broken)
        self.assertEqual([p.name for p in codex.parent.iterdir()], ["config.toml"])  # no temp left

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
        self.assertIn('\n   "mine": {\n', plan["claude"]["diff"])  # unchanged context line, one per line
        self.assertIn('\n+  "skillpack-b": {\n', plan["claude"]["diff"])
        # No agy / gemini config present in the temp HOME.
        self.assertEqual(plan["agy"]["diff"], agent_mcp.MANAGED_BY_CLI)
        self.assertEqual(plan["gemini"]["diff"], agent_mcp.MANAGED_BY_CLI)

    # ---------------------------------------------------------------- builtin bundles / commands

    def test_builtin_module_resolution(self) -> None:
        cfg = Path(self._tmp.name) / "bundles.yaml"
        cfg.write_text(
            "bundles:\n  myverify: {builtin: verify}\n  verify: {description: user override}\n"
            "  plain: {from_pack: x}\n  odd: {builtin: nope}\n",
            encoding="utf-8",
        )
        module = "auto_skills_fetcher.verify.mcp_verify"
        self.assertEqual(agent_mcp.builtin_module("myverify", cfg), module)
        self.assertIsNone(agent_mcp.builtin_module("verify", cfg))  # explicit entry without builtin wins
        self.assertIsNone(agent_mcp.builtin_module("plain", cfg))
        self.assertIsNone(agent_mcp.builtin_module("odd", cfg))
        self.assertEqual(agent_mcp.builtin_module("verify", Path(self._tmp.name) / "missing.yaml"), module)
        self.assertEqual(agent_mcp.builtin_module("verify"), module)
        self.assertIsNone(agent_mcp.builtin_module("absent", cfg))
        empty = Path(self._tmp.name) / "empty.yaml"
        empty.write_text("", encoding="utf-8")
        self.assertEqual(agent_mcp.builtin_module("verify", empty), module)
        nobundles = Path(self._tmp.name) / "nobundles.yaml"
        nobundles.write_text("version: 1\n", encoding="utf-8")
        self.assertEqual(agent_mcp.builtin_module("verify", nobundles), module)
        self.assertEqual(
            agent_mcp.server_command("myverify", Path("a"), Path("b"), cfg), [sys.executable, "-m", module]
        )

    def test_server_command_exact_argv_with_spaces(self) -> None:
        # Adapted from Codex proposal (AC-5): exact argv, absolute paths, env and every agent's add command.
        db, packs, bundles = map(Path, ("relative dir/db.sqlite", "relative dir/packs.yaml", "relative dir/bundles.yaml"))
        cmd = agent_mcp.server_command("demo", db, packs, bundles)
        self.assertEqual(
            cmd,
            [sys.executable, "-m", "auto_skills_fetcher.mcp_server", "--bundle", "demo",
             "--db", str(db.resolve()), "--packs-config", str(packs.resolve()),
             "--bundles-config", str(bundles.resolve())],
        )
        self.assertEqual(agent_mcp.server_env(), {"PYTHONPATH": str(Path(agent_mcp.__file__).resolve().parents[1])})
        server = ["/python with spaces", "-m", "module", "--bundle", "demo"]
        name = "skillpack-demo"
        env = {"PYTHONPATH": "/source with spaces"}
        expected = {
            "claude": ["claude", "mcp", "add", "-e", "PYTHONPATH=/source with spaces", "--scope", "user", name, "--", *server],
            "codex": ["codex", "mcp", "add", "--env", "PYTHONPATH=/source with spaces", name, "--", *server],
            "agy": ["agy", "mcp", "add", "--env", "PYTHONPATH=/source with spaces", name, "--", *server],
            "gemini": ["gemini", "mcp", "add", "-e", "PYTHONPATH=/source with spaces", "-s", "user", name, "--", *server],
        }
        for agent, want in expected.items():
            with self.subTest(agent=agent):
                self.assertEqual(agent_mcp.build_add_command(agent, name, server, "user", env=env), want)
        with self.assertRaises(ValueError):
            agent_mcp.build_remove_command("nope", name, "user")

    # ---------------------------------------------------------------- install / uninstall

    def test_install_continues_after_remove_failure_and_reports_errors(self) -> None:
        # Adapted from Codex proposal (AC-6).
        calls: list[list[str]] = []

        def runner(cmd, **kwargs):
            self.assertEqual(kwargs, {"capture_output": True, "text": True, "check": False})
            calls.append(list(cmd))
            failed = cmd[2] == "remove" or cmd[0] == "gemini"
            return subprocess.CompletedProcess(cmd, int(failed), stdout="", stderr=" precise failure \n" if failed else "")

        agents = ["claude", "codex", "agy", "gemini"]
        with mock.patch.object(agent_mcp.shutil, "which", return_value="/fake/cli"):
            status = agent_mcp.install("demo", agents, "user", runner=runner, **_paths())
            self.assertEqual(
                status, {"claude": "installed", "codex": "installed", "agy": "installed", "gemini": "failed: precise failure"}
            )
            self.assertEqual([(c[0], c[2]) for c in calls], [(a, op) for a in agents for op in ("remove", "add")])
            calls.clear()
            status = agent_mcp.uninstall("demo", agents, "user", runner=runner)
            self.assertEqual(status, dict.fromkeys(agents, "failed: precise failure"))
            self.assertEqual([(c[0], c[2]) for c in calls], [(a, "remove") for a in agents])
        calls.clear()
        with mock.patch.object(agent_mcp.shutil, "which", return_value=None):
            for operation in ("install", "uninstall"):
                kwargs = _paths() if operation == "install" else {}
                status = getattr(agent_mcp, operation)("demo", agents, "user", runner=runner, **kwargs)
                self.assertEqual(status, {a: f"skipped: '{a}' CLI not found on PATH" for a in agents})
        self.assertEqual(calls, [])

    def test_error_text_falls_back_to_stdout_then_exit_code(self) -> None:
        def runner_for(stdout: str, stderr: str, rc: int):
            def runner(cmd, **kwargs):
                rcode = rc if "add" in cmd or "remove" in cmd else 0
                return subprocess.CompletedProcess(cmd, rcode, stdout=stdout, stderr=stderr)
            return runner

        with mock.patch.object(agent_mcp.shutil, "which", return_value="/bin/x"):
            out = agent_mcp.install("b", ["codex"], "user", runner=runner_for(" out msg \n", "", 3), **_paths())
            self.assertEqual(out, {"codex": "failed: out msg"})
            out = agent_mcp.install("b", ["codex"], "user", runner=runner_for("", "", 3), **_paths())
            self.assertEqual(out, {"codex": "failed: exit code 3"})
            out = agent_mcp.install("b", ["codex"], "user", runner=runner_for(" useful stdout \n", " \n", 3), **_paths())
            self.assertEqual(out, {"codex": "failed: useful stdout"})
            out = agent_mcp.install("b", ["codex"], "user", runner=runner_for(" \n", "\t", 5), **_paths())
            self.assertEqual(out, {"codex": "failed: exit code 5"})
            out = agent_mcp.uninstall("b", ["codex"], "user", runner=runner_for("", "err", 4))
            self.assertEqual(out, {"codex": "failed: err"})

    def test_runner_oserror_is_reported(self) -> None:
        def runner(cmd, **kwargs):
            raise OSError("exec format error")

        with mock.patch.object(agent_mcp.shutil, "which", return_value="/bin/x"):
            self.assertEqual(
                agent_mcp.install("b", ["claude"], "user", runner=runner, **_paths()),
                {"claude": "failed: exec format error"},
            )
            self.assertEqual(
                agent_mcp.uninstall("b", ["claude"], "user", runner=runner), {"claude": "failed: exec format error"}
            )

    def test_uninstall_aborts_when_backup_fails(self) -> None:
        runner = FakeRunner()
        with mock.patch("auto_skills_fetcher.agent_mcp.shutil.which", return_value="/bin/x"), mock.patch(
            "auto_skills_fetcher.agent_mcp.backup_configs", side_effect=OSError("disk full")
        ):
            status = agent_mcp.uninstall("b", ["claude", "codex"], "user", runner=runner)
        self.assertEqual(status, dict.fromkeys(["claude", "codex"], "failed: backup failed, nothing changed (disk full)"))
        self.assertEqual(runner.calls, [])

    def test_unsupported_agent_rejected_before_backup(self) -> None:
        with self.assertRaises(ValueError):
            agent_mcp.install("b", ["claude", "nope"], "user", runner=FakeRunner(), **_paths())
        self.assertFalse((self.sp_home / "backups").exists())

    # ---------------------------------------------------------------- config files / plan

    def test_config_file_locations(self) -> None:
        home = self.home
        cwd = Path.cwd()
        self.assertEqual(agent_mcp.config_file("claude", "user", home), agent_mcp.ConfigFile("claude", home / ".claude.json", "json"))
        self.assertEqual(agent_mcp.config_file("claude", "project", home).path, cwd / ".mcp.json")
        self.assertEqual(agent_mcp.config_file("codex", "project", home), agent_mcp.ConfigFile("codex", home / ".codex" / "config.toml", "toml"))
        self.assertEqual(agent_mcp.config_file("agy", "user", home).path, home / ".gemini" / "config" / "mcp_config.json")
        self.assertEqual(agent_mcp.config_file("gemini", "user", home).path, home / ".gemini" / "settings.json")
        self.assertEqual(agent_mcp.config_file("gemini", "project", home).path, cwd / ".gemini" / "settings.json")
        self.assertEqual(agent_mcp.config_file("claude").path, self.home / ".claude.json")  # $HOME at call time
        self.assertEqual(agent_mcp.native_skills_dir("project"), cwd / ".claude" / "skills")
        self.assertEqual(agent_mcp.native_skills_dir("user", home), home / ".claude" / "skills")

    def test_plan_install_exact_entries_per_agent(self) -> None:
        paths = _paths()
        cmd = agent_mcp.server_command("b", **{"db": paths["db"], "packs_cfg": paths["packs_cfg"], "bundles_cfg": paths["bundles_cfg"]})
        env = agent_mcp.server_env()
        for agent in ("claude", "agy", "gemini"):
            cfg = agent_mcp.config_file(agent, "user", self.home)
            cfg.path.parent.mkdir(parents=True, exist_ok=True)
            cfg.path.write_text(json.dumps({"other": 1}), encoding="utf-8")  # no mcpServers key yet
        codex = agent_mcp.config_file("codex", "user", self.home).path
        codex.parent.mkdir(parents=True)
        codex.write_text("", encoding="utf-8")
        plan = agent_mcp.plan_install("b", ["claude", "codex", "agy", "gemini"], "user", home=self.home, **paths)
        base = {"command": cmd[0], "args": cmd[1:], "env": env}
        expected = {
            "claude": {"type": "stdio", **base},
            "agy": {**base, "disabled": False},
            "gemini": base,
        }
        for agent, entry in expected.items():
            with self.subTest(agent=agent):
                self.assertEqual(plan[agent]["before"], "{}\n")
                self.assertEqual(
                    plan[agent]["after"],
                    json.dumps({"skillpack-b": entry}, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                )
                self.assertIn('\n+  "skillpack-b": {\n', plan[agent]["diff"])
        block = (
            "[mcp_servers.skillpack-b]\n"
            f"command = {json.dumps(cmd[0])}\n"
            "args = [" + ", ".join(json.dumps(a) for a in cmd[1:]) + "]\n\n"
            "[mcp_servers.skillpack-b.env]\n"
            f"PYTHONPATH = {json.dumps(env['PYTHONPATH'])}\n"
        )
        self.assertEqual(plan["codex"], {"path": str(codex), "before": "", "after": block,
                                         "diff": plan["codex"]["diff"]})
        self.assertTrue(plan["codex"]["diff"].startswith(f"--- {codex} (before)\n+++ {codex} (after)\n"))

    def test_plan_install_reinstall_is_no_change(self) -> None:
        paths = _paths()
        plan = None
        claude = self.home / ".claude.json"
        claude.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
        plan = agent_mcp.plan_install("b", ["claude"], "user", **paths)
        claude.write_text(json.dumps({"mcpServers": json.loads(plan["claude"]["after"])}), encoding="utf-8")
        again = agent_mcp.plan_install("b", ["claude"], "user", **paths)
        self.assertEqual(again["claude"]["diff"], agent_mcp.NO_CHANGE)
        self.assertEqual(again["claude"]["before"], again["claude"]["after"])
        codex = self.home / ".codex" / "config.toml"
        codex.parent.mkdir()
        codex.write_text('model = "o3"\n', encoding="utf-8")
        first = agent_mcp.plan_install("b", ["codex"], "user", **paths)["codex"]
        block = first["after"][len('model = "o3"\n\n'):]
        # Installed entry identical to ours, followed by a user table: nothing would change.
        codex.write_text('model = "o3"\n\n' + block + '\n[mcp_servers.mine]\ncommand = "x"\n', encoding="utf-8")
        same = agent_mcp.plan_install("b", ["codex"], "user", **paths)["codex"]
        self.assertEqual(same["diff"], agent_mcp.NO_CHANGE)
        self.assertEqual(same["after"], same["before"])
        # A stale entry is still replaced.
        codex.write_text(codex.read_text(encoding="utf-8").replace("--bundle", "--bundlX"), encoding="utf-8")
        stale = agent_mcp.plan_install("b", ["codex"], "user", **paths)["codex"]
        self.assertNotEqual(stale["diff"], agent_mcp.NO_CHANGE)
        self.assertIn('"--bundle"', stale["after"])
        self.assertNotIn("--bundlX", stale["after"])
        claude.write_text("[1, 2]", encoding="utf-8")  # not a JSON object
        bad = agent_mcp.plan_install("b", ["claude"], "user", **paths)
        self.assertEqual(bad["claude"]["diff"], agent_mcp.MANAGED_BY_CLI)

    def test_toml_helpers_preserve_user_text(self) -> None:
        text = (
            "# top comment\nmodel = \"o3\"\n\n[mcp_servers.mine]\ncommand = \"x\"\n\n"
            "[mcp_servers.\"skillpack-q\"]\ncommand = \"q\"\n[mcp_servers.skillpack-a.env]\nK = \"v\"\n"
            "[[profiles]]\nname = \"KEEP\"\n[mcp_servers.'skillpack-s']\ncommand = \"s\"\n"
            "[[mcp_servers.skillpack-a.tools]]\nt = 1\n[other] # trailing\nz = 1\n"
        )
        rest, removed = agent_mcp._toml_split(text, agent_mcp._is_ours)
        # A user array table that follows one of our tables is the user's, never removed.
        self.assertEqual(
            rest,
            "# top comment\nmodel = \"o3\"\n\n[mcp_servers.mine]\ncommand = \"x\"\n\n"
            "[[profiles]]\nname = \"KEEP\"\n[other] # trailing\nz = 1\n",
        )
        self.assertEqual(
            removed,
            "[mcp_servers.\"skillpack-q\"]\ncommand = \"q\"\n[mcp_servers.skillpack-a.env]\nK = \"v\"\n"
            "[mcp_servers.'skillpack-s']\ncommand = \"s\"\n[[mcp_servers.skillpack-a.tools]]\nt = 1\n",
        )
        tricky = (
            "[mcp_servers.skillpack-b]\ncommand = \"py\"\n"
            "[profiles.\"[user]\"]\nname = \"KEEP\"\n"
            "[ mcp_servers . \"skillpack-c\" ] # spaced\nargs = [\n  [\"a\", \"b\"],\n]\n"
            "[mcp_servers.\"x.y\"]\ncommand = \"u\"\n"
            "[mcp_servers.\"skillpack-\\u0065\"]\ncommand = \"esc\"\n"
        )
        rest, removed = agent_mcp._toml_split(tricky, agent_mcp._is_ours)
        self.assertEqual(
            rest, "[profiles.\"[user]\"]\nname = \"KEEP\"\n[mcp_servers.\"x.y\"]\ncommand = \"u\"\n"
        )
        self.assertEqual(
            removed,
            "[mcp_servers.skillpack-b]\ncommand = \"py\"\n"
            "[ mcp_servers . \"skillpack-c\" ] # spaced\nargs = [\n  [\"a\", \"b\"],\n]\n"
            "[mcp_servers.\"skillpack-\\u0065\"]\ncommand = \"esc\"\n",
        )
        # Header-looking lines inside multi-line strings or array continuations are not headers.
        ours = "[mcp_servers.skillpack-b]\nargs = [\n [1]\n]\n"
        user = '[mcp_servers.mine]\ncommand="x"\n'
        self.assertEqual(agent_mcp._toml_split(ours + user, agent_mcp._is_ours), (user, ours))
        cases = (
            ('[mcp_servers.mine]\nnotes = """\n[mcp_servers.skillpack-fake]\nKEEP\n"""\n', ours),
            ('[mcp_servers.mine]\nnotes = """a\\"""\n[mcp_servers.skillpack-fake]\n"""\n', ours),
            ('[mcp_servers.mine]\nnotes = """\n[mcp_servers.skillpack-fake]\nend"""""\n', ours),
            ("[mcp_servers.mine]\nnotes = '''\n[mcp_servers.skillpack-fake]\n'''\n", ours),
            ("[mcp_servers.mine]\nnotes = '''\n[mcp_servers.skillpack-fake]\n'''''\n", ours),
            (user, '[mcp_servers.skillpack-b]\nx = [ "{", [\n["k"]\n] ]\n'),
            (user, '[mcp_servers.skillpack-b]\nargs = [ # [ comment ]]\n  "]", \'[\', "\\"]",\n  [\n["k"]\n]]\n'),
            (user, '[mcp_servers.skillpack-b]\ns = "a # ]"\nargs = [\n["k"]\n]\n'),
            (user, '[mcp_servers.skillpack-b]\nt = { a = [\n1 ] }\nu = 2 # ]\n'),
            (user, '[mcp_servers.skillpack-b]\nargs = [\n\'\'\'\n]\n["k"]\n\'\'\'\n]\n'),
        )
        for user_text, ours_text in cases:
            with self.subTest(user=user_text, ours=ours_text):
                tomllib.loads(user_text + ours_text)
                self.assertEqual(
                    agent_mcp._toml_split(user_text + ours_text, agent_mcp._is_ours), (user_text, ours_text)
                )
                self.assertEqual(
                    agent_mcp._toml_split(ours_text + user_text, agent_mcp._is_ours), (user_text, ours_text)
                )
        # An empty string closes immediately; the bracket after it still closes the array.
        empty = '[mcp_servers.skillpack-b]\nargs = [""]\n'
        self.assertEqual(agent_mcp._toml_split(empty + '["k"]\nx = 1\n', agent_mcp._is_ours), ('["k"]\nx = 1\n', empty))
        self.assertEqual(agent_mcp._toml_header_key('[a."b.c".\'d\']'), (False, ["a", "b.c", "d"]))
        self.assertEqual(agent_mcp._toml_header_key("[[ t . u ]] # c"), (True, ["t", "u"]))
        rest, removed = agent_mcp._toml_split("[mcp_servers]\nx = 1\n[mcp_servers.skillpack-z]\ny = 2\n", agent_mcp._is_ours)
        self.assertEqual((rest, removed), ("[mcp_servers]\nx = 1\n", "[mcp_servers.skillpack-z]\ny = 2\n"))
        for line in ("[", "[[", "[a.", '  ["a", "b"],', "[a] x", "[a", "[[a]", "[]", "[a.]", "[\"a]", "['a]", "[a b]", "x = 1", "[a.b]]"):
            with self.subTest(line=line):
                self.assertIsNone(agent_mcp._toml_header_key(line))
        self.assertEqual(
            agent_mcp._toml_block("skillpack-x", ["/pÿ", "-m", "é"], {}),
            '[mcp_servers.skillpack-x]\ncommand = "/pÿ"\nargs = ["-m", "é"]\n',
        )
        self.assertEqual(agent_mcp._toml_append(" \n", "B\n"), "B\n")
        self.assertEqual(agent_mcp._toml_append("a = 1\n\n\n", "B\n"), "a = 1\n\nB\n")
        self.assertEqual(agent_mcp._json_fragment({"b": "é", "a": 1}), '{\n  "a": 1,\n  "b": "é"\n}\n')

    # ---------------------------------------------------------------- backup / rollback

    def test_all_configs_backed_up_before_first_cli_call(self) -> None:
        # Adapted from Codex proposal (AC-7).
        agents = ["claude", "codex", "agy", "gemini"]
        originals = {}
        for agent in agents:
            cfg = agent_mcp.config_file(agent, "user", self.home)
            cfg.path.parent.mkdir(parents=True, exist_ok=True)
            text = (
                'model = "old"\n[mcp_servers.mine]\ncommand = "x"\n' if agent == "codex"
                else json.dumps({"unrelated": 7, "mcpServers": {"mine": {"command": "x"}}})
            )
            cfg.path.write_text(text, encoding="utf-8")
            originals[agent] = cfg.path.read_bytes()
        calls = []

        def runner(cmd, **kwargs):
            calls.append(cmd)
            backups = list((self.sp_home / "backups").iterdir())
            self.assertEqual(len(backups), 1)
            manifest = json.loads((backups[0] / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(set(manifest["files"]), set(agents))
            for agent in agents:
                self.assertEqual((backups[0] / manifest["files"][agent]["backup"]).read_bytes(), originals[agent])
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(agent_mcp.shutil, "which", return_value="/fake/cli"):
            plan = agent_mcp.plan_install("demo", agents, "user", **_paths())
            for agent in agents:
                self.assertNotIn("skillpack-demo", plan[agent]["before"])
                self.assertIn("skillpack-demo", plan[agent]["after"])
                self.assertIn("mine", plan[agent]["after"])
                self.assertIn("+", plan[agent]["diff"])
                self.assertEqual(agent_mcp.config_file(agent).path.read_bytes(), originals[agent])
            info: dict[str, str] = {}
            self.assertEqual(
                agent_mcp.install("demo", agents, "user", runner=runner, backup_info=info, **_paths()),
                dict.fromkeys(agents, "installed"),
            )
            self.assertEqual(len(calls), 8)
            backups = list((self.sp_home.resolve() / "backups").iterdir())
            self.assertEqual(info, {"ts": backups[0].name, "dir": str(backups[0])})
            calls.clear()
            with mock.patch.object(agent_mcp.shutil, "copy2", side_effect=OSError("disk full")):
                status = agent_mcp.install("demo", agents, "user", runner=runner, **_paths())
            self.assertTrue(all(v.startswith("failed: backup failed") for v in status.values()))
            self.assertEqual(calls, [])

    def test_backup_configs_manifest_and_unique_dirs(self) -> None:
        claude, _codex = self._write_configs()
        fixed = agent_mcp.datetime(2026, 1, 2, 3, 4, 5, 6, tzinfo=agent_mcp.timezone.utc)

        class FixedDatetime(agent_mcp.datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed

        with mock.patch.object(agent_mcp, "datetime", FixedDatetime):
            dirs = [agent_mcp.backup_configs(["claude", "claude", "gemini"]) for _ in range(3)]
        ts = "20260102T030405000006Z"
        root = self.sp_home.resolve() / "backups"
        self.assertEqual(dirs, [root / ts, root / f"{ts}-1", root / f"{ts}-2"])
        text = (dirs[0] / "manifest.json").read_text(encoding="utf-8")
        manifest = json.loads(text)
        self.assertEqual(manifest["created_at"], fixed.isoformat())
        self.assertEqual(manifest["scope"], "user")
        self.assertEqual(manifest["files"], {"claude": {"source": str(claude), "backup": "claude/.claude.json", "kind": "json"}})
        self.assertEqual(
            manifest["absent"], {"gemini": {"source": str(self.home / ".gemini" / "settings.json"), "kind": "json"}}
        )
        self.assertTrue(text.startswith('{\n  "created_at"'))
        self.assertTrue(text.endswith("}\n"))
        self.assertEqual(
            [b["ts"] for b in agent_mcp.list_backups()], [ts, f"{ts}-1", f"{ts}-2"]
        )
        self.assertEqual(agent_mcp.list_backups()[0], {"ts": ts, "agents": ["claude"], "created_at": fixed.isoformat()})

    def test_backup_manifest_keeps_non_ascii_paths(self) -> None:
        home = Path(self._tmp.name) / "家"
        (home / ".codex").mkdir(parents=True)
        (home / ".codex" / "config.toml").write_text("", encoding="utf-8")
        dest = agent_mcp.backup_configs(["codex"], home=home)
        self.assertIn("家", (dest / "manifest.json").read_text(encoding="utf-8"))

    def test_list_backups_skips_invalid_entries(self) -> None:
        self.assertEqual(agent_mcp.list_backups(), [])
        root = self.sp_home / "backups"
        root.mkdir(parents=True)
        self.assertEqual(agent_mcp.list_backups(), [])
        (root / "stray.txt").write_text("x", encoding="utf-8")
        (root / "nomanifest").mkdir()
        (root / "broken").mkdir()
        (root / "broken" / "manifest.json").write_text("{", encoding="utf-8")
        for i, bad in enumerate(("[]", "null", '{"files": []}', '"x"')):
            (root / f"shape{i}").mkdir()
            (root / f"shape{i}" / "manifest.json").write_text(bad, encoding="utf-8")
        (root / "manifestdir").mkdir()
        (root / "manifestdir" / "manifest.json").mkdir()
        (root / "ok").mkdir()
        (root / "ok" / "manifest.json").write_text(json.dumps({"files": {"codex": {}, "agy": {}}}), encoding="utf-8")
        self.assertEqual(agent_mcp.list_backups(), [{"ts": "ok", "agents": ["agy", "codex"], "created_at": None}])

    def test_rollback_rejects_bad_ids(self) -> None:
        for bad in ("", ".", "..", "../x", "a/b"):
            with self.subTest(ts=bad), self.assertRaises(ValueError):
                agent_mcp.rollback(bad)
        with self.assertRaises(FileNotFoundError):
            agent_mcp.rollback("20990101T000000000000Z")

    def test_rollback_handles_missing_sections_and_absent_configs(self) -> None:
        claude = self.home / ".claude.json"
        claude.write_text(json.dumps({"numStartups": 1}), encoding="utf-8")  # no mcpServers at backup time
        agy = agent_mcp.config_file("agy", "user", self.home).path
        agy.parent.mkdir(parents=True)
        agy.write_text(json.dumps({"mcpServers": {"skillpack-old": {"command": "o"}, "u": {"command": "u"}}}), encoding="utf-8")
        dest = agent_mcp.backup_configs(["claude", "codex", "agy", "gemini"])
        # After the backup: CLIs added entries, codex config appeared, agy's whole dir vanished.
        claude.write_text(json.dumps({"numStartups": 2, "mcpServers": {"skillpack-b": {}, "mine": {"c": "é"}}}), encoding="utf-8")
        codex = self.home / ".codex" / "config.toml"
        codex.parent.mkdir()
        codex.write_text('model = "o3"\n\n[mcp_servers.skillpack-b]\ncommand = "py"\n', encoding="utf-8")
        import shutil as _sh

        _sh.rmtree(self.home / ".gemini")
        result = agent_mcp.rollback(dest.name)
        self.assertEqual(
            result,
            {
                "claude": "restored",
                "agy": "restored",
                "codex": "restored (removed skillpack entries)",
                "gemini": "unchanged (no config before or now)",
            },
        )
        restored = claude.read_text(encoding="utf-8")
        self.assertEqual(json.loads(restored), {"numStartups": 2, "mcpServers": {"mine": {"c": "é"}}})
        self.assertIn('\n  "mcpServers": {\n    "mine"', restored)
        self.assertIn("é", restored)
        self.assertEqual(codex.read_text(encoding="utf-8"), 'model = "o3"\n\n')
        self.assertEqual(json.loads(agy.read_text(encoding="utf-8")), {"mcpServers": {"skillpack-old": {"command": "o"}}})

    def test_rollback_reports_unreadable_configs(self) -> None:
        claude = self.home / ".claude.json"
        claude.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
        dest = agent_mcp.backup_configs(["claude", "gemini"])
        claude.write_text("not json", encoding="utf-8")
        gemini = self.home / ".gemini" / "settings.json"
        gemini.parent.mkdir()
        gemini.write_text("[]", encoding="utf-8")
        result = agent_mcp.rollback(dest.name)
        self.assertTrue(result["claude"].startswith("failed: "))
        self.assertTrue(result["gemini"].startswith("failed: "))
        self.assertEqual(claude.read_text(encoding="utf-8"), "not json")

    def test_atomic_write_keeps_mode_and_creates_parents(self) -> None:
        target = Path(self._tmp.name) / "a" / "b" / "c.json"
        agent_mcp._atomic_write(target, "one")
        self.assertEqual(target.read_text(encoding="utf-8"), "one")
        os.chmod(target, 0o600)
        agent_mcp._atomic_write(target, "two")
        self.assertEqual(target.read_text(encoding="utf-8"), "two")
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertEqual(sorted(p.name for p in target.parent.iterdir()), ["c.json"])

    # ---------------------------------------------------------------- native skills

    def test_native_reinstall_backs_up_old_bytes_and_preserves_user_skill(self) -> None:
        # Adapted from Codex proposal (AC-8).
        from auto_skills_fetcher.mcp_server import BundleSkill

        self.assertEqual(agent_mcp.expand_agents("all"), ["claude", "codex", "agy", "gemini"])
        with self.assertRaises(ValueError):
            agent_mcp.expand_agents("unknown")
        root = Path(self._tmp.name)
        target = self.home / ".claude" / "skills"
        user = target / "mine"
        user.mkdir(parents=True)
        (user / "SKILL.md").write_bytes(b"USER CONTENT")
        (user / "notes.txt").write_bytes(b"USER NOTES")
        cache = root / "cache"
        cache.mkdir()
        (cache / "ref.txt").write_bytes(b"OLD REFERENCE")
        good = BundleSkill("good", "d", "a/b:dir:x/SKILL.md", "# OLD", cache)
        mine = BundleSkill("mine", "d", "a/b:mine", "# OVERWRITE", cache)
        first = agent_mcp.install_native_claude("demo", [good, mine], root / "backup1", home=self.home)
        self.assertEqual(first, {"target": str(target), "installed": ["good"], "skipped_unmanaged": ["mine"], "skipped_unsafe": [], "backup": ""})
        lock = json.loads((target / "skills-lock.json").read_text(encoding="utf-8"))
        self.assertEqual(lock["pack"], "bundle:demo")
        self.assertEqual((lock["skills"]["good"]["repo"], lock["skills"]["good"]["path"]), ("a/b", "dir:x/SKILL.md"))
        old_lock = (target / "skills-lock.json").read_bytes()
        (cache / "ref.txt").write_bytes(b"NEW REFERENCE")
        good.raw_content = "# NEW"
        second = agent_mcp.install_native_claude("demo", [good, mine], root / "backup2", home=self.home)
        backup = Path(second["backup"])
        self.assertEqual(backup, root / "backup2" / "claude-native")
        self.assertEqual((backup / "good" / "SKILL.md").read_bytes(), b"# OLD")
        self.assertEqual((backup / "good" / "ref.txt").read_bytes(), b"OLD REFERENCE")
        self.assertEqual((backup / "skills-lock.json").read_bytes(), old_lock)
        self.assertEqual((target / "good" / "SKILL.md").read_bytes(), b"# NEW")
        self.assertEqual((target / "good" / "ref.txt").read_bytes(), b"NEW REFERENCE")
        self.assertEqual((user / "SKILL.md").read_bytes(), b"USER CONTENT")
        self.assertEqual((user / "notes.txt").read_bytes(), b"USER NOTES")
        # Only user-owned skills: nothing is assembled or backed up.
        only_user = agent_mcp.install_native_claude("demo", [mine], root / "backup3", home=self.home)
        self.assertEqual(only_user["installed"], [])
        self.assertEqual(only_user["backup"], "")
        self.assertFalse((root / "backup3").exists())
        self.assertEqual(json.loads((target / "skills-lock.json").read_bytes())["skills"]["good"]["repo"], "a/b")

    # ---------------------------------------------------------------- round 5: TOML keys / parser / structures

    def _codex_backup(self, text: str) -> tuple[Path, Path]:
        codex = self.home / ".codex" / "config.toml"
        codex.parent.mkdir(exist_ok=True)
        codex.write_text(text, encoding="utf-8")
        return codex, agent_mcp.backup_configs(["codex"])

    def test_ac_mcp_server_55_toml_keys_decoded_or_refused(self) -> None:
        # Every TOML 1.0 escape in a basic-string key is decoded exactly like tomllib does.
        header = '[profiles."\\U00000075ser"."\\b\\t\\n\\f\\r\\"\\\\\\u00e9\\U0001F600".\'l\\it\'.bare-K_9]'
        expected = ["profiles", "user", "\b\t\n\f\r\"\\é\U0001F600", "l\\it", "bare-K_9"]
        self.assertEqual(agent_mcp._toml_header_key(header), (False, expected))
        doc = tomllib.loads(header)
        self.assertEqual(list(doc["profiles"]["user"]), [expected[2]])
        self.assertEqual(agent_mcp._toml_header_key('[["\\u0041" . "\\U0000004a"]]'), (True, ["A", "J"]))
        self.assertEqual(agent_mcp._toml_header_key('["\\U0010FFFF"]'), (False, ["\U0010FFFF"]))
        self.assertEqual(agent_mcp._toml_header_key('["\\uD7FF\\uE000"]'), (False, ["\ud7ff\ue000"]))
        for bad in ('["\\x41"]', '["\\e"]', '["\\u12"]', '["\\u12"x]', '["\\U0000004"]', '["\\uD800"]',
                    '["\\uDFFF"]', '["\\U00110000"]', '["\\u00G0"]', '["\\ "]', '["a\\'):
            with self.subTest(bad=bad):
                self.assertIsNone(agent_mcp._toml_header_key(bad))
        # A user table after one of ours is kept even when its key uses \U escapes.
        user = '[profiles."\\U00000075ser"]\nname = "KEEP"\n'
        ours = '[mcp_servers.skillpack-b]\ncommand = "py"\n'
        self.assertEqual(agent_mcp._toml_split(ours + user, agent_mcp._is_ours), (user, ours))
        # Multi-line strings: an escaped backslash right before the closing delimiter, and empty ones.
        for text in ('[mcp_servers.mine]\nnotes = """\\\\"""\n', '[mcp_servers.mine]\nnotes = """"""\n',
                     "[mcp_servers.mine]\nnotes = ''''''\n", '[mcp_servers.mine]\nx = ["""a"""]\n'):
            with self.subTest(user=text):
                tomllib.loads(text + ours)
                self.assertEqual(agent_mcp._toml_split(text + ours, agent_mcp._is_ours), (text, ours))
        # A header line it cannot decode is refused (ValueError), never treated as table content.
        for bad_line in ('[profiles."\\e"]\n', "[a b]\n", "  [a.b]] \n"):
            with self.subTest(line=bad_line):
                with self.assertRaises(ValueError) as cm:
                    agent_mcp._toml_split(ours + bad_line + 'x = 1\n', agent_mcp._is_ours)
                self.assertIn("無法解析 TOML 表頭", str(cm.exception))
                self.assertIn(bad_line.strip(), str(cm.exception))
        # rollback: the \U-keyed user table survives; an undecodable header leaves the file untouched.
        codex, dest = self._codex_backup('model = "o3"\n')
        codex.write_text('model = "o3"\n' + ours + user, encoding="utf-8")
        self.assertEqual(agent_mcp.rollback(dest.name), {"codex": "restored"})
        self.assertEqual(codex.read_text(encoding="utf-8"), 'model = "o3"\n' + user)
        undecodable = 'model = "o3"\n' + ours + '[profiles."\\e"]\nname = "KEEP"\n'
        codex.write_text(undecodable, encoding="utf-8")
        status = agent_mcp.rollback(dest.name)["codex"]
        self.assertTrue(status.startswith("failed: "), status)
        self.assertIn("無法解析 TOML 表頭", status)
        self.assertEqual(codex.read_text(encoding="utf-8"), undecodable)
        # Our servers written as inline tables / dotted keys cannot be split by table: refuse.
        for current in (
            'model = "o3"\n[mcp_servers]\n"skillpack-b" = { command = "py" }\n',
            'model = "o3"\nmcp_servers.skillpack-c.command = "py"\n',
            'model = "o3"\nmcp_servers = { skillpack-d = { command = "py" } }\n',
        ):
            with self.subTest(current=current):
                codex.write_text(current, encoding="utf-8")
                status = agent_mcp.rollback(dest.name)["codex"]
                self.assertTrue(status.startswith("failed: "), status)
                self.assertIn("還原結果與預期不符", status)
                self.assertEqual(codex.read_text(encoding="utf-8"), current)
                self.assertEqual([p.name for p in codex.parent.iterdir()], ["config.toml"])
        # Our backed-up entries come back exactly; other tables may move without counting as changed.
        codex2, dest2 = self._codex_backup('[mcp_servers.skillpack-a]\ncommand = "old"\n')
        moved = '[mcp_servers.skillpack-b]\ncommand = "py"\n[z]\nk = nan\n[mcp_servers.mine]\nx = 1\n'
        codex2.write_text(moved, encoding="utf-8")
        self.assertEqual(agent_mcp.rollback(dest2.name), {"codex": "restored"})
        self.assertEqual(
            codex2.read_text(encoding="utf-8"),
            '[z]\nk = nan\n[mcp_servers.mine]\nx = 1\n\n[mcp_servers.skillpack-a]\ncommand = "old"\n',
        )
        # A backup that does not parse cannot be restored from.
        backup_file = dest2 / "codex" / "config.toml"
        backup_file.write_text('[mcp_servers.skillpack-a]\ncommand = "old"\n[x\n', encoding="utf-8")
        codex2.write_text(moved, encoding="utf-8")
        status = agent_mcp.rollback(dest2.name)["codex"]
        self.assertTrue(status.startswith("failed: "), status)
        self.assertEqual(codex2.read_text(encoding="utf-8"), moved)

    def test_ac_mcp_server_56_no_toml_parser_refuses_to_write(self) -> None:
        codex, dest = self._codex_backup('model = "o3"\n')
        current = 'model = "o3"\n[mcp_servers.skillpack-b]\ncommand = "py"\n'
        codex.write_text(current, encoding="utf-8")
        with mock.patch.object(agent_mcp, "_tomllib", None):
            status = agent_mcp.rollback(dest.name)
            self.assertTrue(status["codex"].startswith("failed: "), status)
            self.assertIn("找不到 TOML 解析器", status["codex"])
            self.assertIn("tomli", status["codex"])
            self.assertEqual(codex.read_text(encoding="utf-8"), current)
            # Also for a config that did not exist at backup time.
            dest_absent = agent_mcp.backup_configs(["claude"])
            manifest = json.loads((dest_absent / "manifest.json").read_text(encoding="utf-8"))
            manifest["absent"]["codex"] = {"source": str(codex), "kind": "toml"}
            (dest_absent / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            status = agent_mcp.rollback(dest_absent.name)
            self.assertTrue(status["codex"].startswith("failed: "), status)
            self.assertIn("找不到 TOML 解析器", status["codex"])
            self.assertEqual(codex.read_text(encoding="utf-8"), current)
        self.assertEqual([p.name for p in codex.parent.iterdir()], ["config.toml"])
        # Python < 3.11 gets tomli as a dependency so a parser is normally available.
        pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
        deps = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["dependencies"]
        self.assertIn("tomli>=1.1; python_version < '3.11'", deps)

    def test_ac_mcp_server_57_builtin_module_rejects_wrong_structures(self) -> None:
        module = "auto_skills_fetcher.verify.mcp_verify"
        cfg = Path(self._tmp.name) / "b.yaml"
        for raw in ("~\n", "null\n", "bundles:\n", "bundles: ~\n", "bundles: {}\n", "bundles: {other: {}}\n"):
            with self.subTest(raw=raw):
                cfg.write_text(raw, encoding="utf-8")
                self.assertEqual(agent_mcp.builtin_module("verify", cfg), module)
        for raw in ("[]\n", "false\n", "0\n", "'text'\n", "bundles: []\n", "bundles: false\n", "bundles: 0\n",
                    "bundles: [verify]\n", "bundles:\n  verify: []\n", "bundles:\n  verify:\n",
                    "bundles:\n  verify: false\n", "bundles: [\n"):
            with self.subTest(raw=raw):
                cfg.write_text(raw, encoding="utf-8")
                self.assertIsNone(agent_mcp.builtin_module("verify", cfg))
                self.assertEqual(
                    agent_mcp.server_command("verify", Path("a"), Path("b"), cfg)[1:4],
                    ["-m", "auto_skills_fetcher.mcp_server", "--bundle"],
                )
        cfg.write_bytes(b"bundles: {}\n\xff\xfe\n")  # not UTF-8
        self.assertIsNone(agent_mcp.builtin_module("verify", cfg))
        self.assertIsNone(agent_mcp.builtin_module("verify", Path(self._tmp.name)))  # unreadable (a directory)
        self.assertEqual(agent_mcp.builtin_module("verify", Path(self._tmp.name) / "missing.yaml"), module)


    # Every character str.splitlines() treats as a line break, apart from LF / CR.
    UNICODE_BREAKS = ("\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", " ", " ")
    TOML_LEGAL_BREAKS = ("\x85", " ", " ")  # the others are control characters TOML forbids

    def test_ac_mcp_server_59_toml_lines_split_only_on_lf_and_crlf(self) -> None:
        ours = '[mcp_servers.skillpack-b]\ncommand = "py"\n'
        fake = "[mcp_servers.skillpack-z] # "
        templates = (
            'k = "x{c}' + fake + '"\n',
            "k = 'x{c}" + fake + "'\n",
            'k = """x{c}' + fake + '"""\n',
            "k = '''x{c}" + fake + "'''\n",
            "# x{c}" + fake + "\n",
            "k = 1 # x{c}" + fake + "\n",
        )
        self.assertEqual(agent_mcp._lines("a\nb\r\nc d\x85e\x0bf"), ["a\n", "b\r\n", "c d\x85e\x0bf"])
        self.assertEqual(agent_mcp._lines(""), [])
        # Nested brackets close one level at a time: after `[1], [2],` the array is still open, so
        # a following `[3],` line is array content, not a header to decode.
        nested = '[mcp_servers.skillpack-b]\nargs = [\n  [1], [2],\n  [3],\n  [[4]],\n]\n'
        tomllib.loads(nested + "[u]\nk = 1\n")
        self.assertEqual(agent_mcp._toml_split(nested + "[u]\nk = 1\n", agent_mcp._is_ours), ("[u]\nk = 1\n", nested))
        self.assertEqual(agent_mcp._toml_scan_line("x = [[1], [2],", None, 0), (None, 1))
        self.assertEqual(agent_mcp._toml_scan_line("]]]", None, 2), (None, 0))
        # An unterminated single-line string (invalid TOML) ends the scan without an IndexError.
        self.assertEqual(agent_mcp._toml_scan_line('k = "abc', None, 0), (None, 0))
        self.assertEqual(agent_mcp._toml_scan_line("k = 'abc", None, 0), (None, 0))
        self.assertEqual(agent_mcp._lines("\n\n"), ["\n", "\n"])
        codex, dest = self._codex_backup('model = "o3"\n')
        for ch in self.UNICODE_BREAKS:
            for tmpl in templates:
                user = "[u]\n" + tmpl.format(c=ch)
                with self.subTest(char=hex(ord(ch)), line=tmpl):
                    # Header-looking text after the break stays inside the user's table, whether the
                    # user's table comes after ours or before it.
                    self.assertEqual(agent_mcp._toml_split(ours + user, agent_mcp._is_ours), (user, ours))
                    self.assertEqual(agent_mcp._toml_split(user + ours, agent_mcp._is_ours), (user, ours))
                    current = 'model = "o3"\n' + user + ours
                    codex.write_text(current, encoding="utf-8")
                    status = agent_mcp.rollback(dest.name)["codex"]
                    if ch in self.TOML_LEGAL_BREAKS:
                        tomllib.loads(current)  # legal TOML
                        self.assertEqual(status, "restored")
                        self.assertEqual(codex.read_text(encoding="utf-8"), 'model = "o3"\n' + user)
                    else:  # not valid TOML at all: refused, file untouched
                        self.assertTrue(status.startswith("failed: "), status)
                        self.assertEqual(codex.read_text(encoding="utf-8"), current)
                    self.assertEqual([p.name for p in codex.parent.iterdir()], ["config.toml"])
        # plan_install previews against the same lines: an identical entry after such a table is no change.
        block = agent_mcp._toml_block(
            agent_mcp.server_name("b"), agent_mcp.server_command("b", **_paths()), agent_mcp.server_env()
        )
        codex.write_text('[u]\nk = "x [mcp_servers.skillpack-b]"\n\n' + block, encoding="utf-8")
        self.assertEqual(agent_mcp.plan_install("b", ["codex"], **_paths())["codex"]["diff"], agent_mcp.NO_CHANGE)
        # A diff of text holding U+2028 inside a value keeps that line whole.
        diff = agent_mcp._diff('k = "a b"\n', 'k = "a c"\n', "f")
        self.assertIn('-k = "a b"\n', diff)
        self.assertIn('+k = "a c"\n', diff)

    def test_ac_mcp_server_60_toml_bytes_crlf_bom_and_comments_preserved(self) -> None:
        ours = '[mcp_servers.skillpack-b]\ncommand = "py"\n'
        # CRLF files: rollback keeps every CRLF of the user's text byte for byte (no newline
        # translation on read or write); CRLF inside a multi-line string survives too.
        codex, dest = self._codex_backup('model = "o3"\n')
        crlf = 'model = "o3"\r\n[mcp_servers.skillpack-b]\r\ncommand = "py"\r\n[u]\r\nk = """a\r\nb"""\r\n'
        codex.write_bytes(crlf.encode("utf-8"))
        self.assertEqual(agent_mcp.rollback(dest.name), {"codex": "restored"})
        self.assertEqual(codex.read_bytes(), b'model = "o3"\r\n[u]\r\nk = """a\r\nb"""\r\n')
        self.assertEqual(agent_mcp._read_text(codex), 'model = "o3"\r\n[u]\r\nk = """a\r\nb"""\r\n')
        # Our backed-up block written with CRLF is restored with its own bytes.
        codex2, dest2 = self._codex_backup("x = 1\n")
        dest2_file = dest2 / "codex" / "config.toml"
        dest2_file.write_bytes(b'x = 1\r\n[mcp_servers.skillpack-a]\r\ncommand = "old"\r\n')
        codex2.write_bytes(b"x = 1\r\n")
        self.assertEqual(agent_mcp.rollback(dest2.name), {"codex": "restored"})
        self.assertEqual(codex2.read_bytes(), b'x = 1\r\n\n[mcp_servers.skillpack-a]\r\ncommand = "old"\r\n')
        # A UTF-8 BOM (which TOML parsers reject) is set aside, the rest restored, and the BOM kept;
        # a BOM in the backup is dropped before its block is reused.
        dest2_file.write_bytes(b'\xef\xbb\xbfx = 1\n[mcp_servers.skillpack-a]\ncommand = "old"\n')
        codex2.write_bytes(b'\xef\xbb\xbf[mcp_servers.skillpack-b]\ncommand = "py"\n[u]\nk = 1\n')
        self.assertEqual(agent_mcp.rollback(dest2.name), {"codex": "restored"})
        self.assertEqual(
            codex2.read_bytes(), b'\xef\xbb\xbf[u]\nk = 1\n\n[mcp_servers.skillpack-a]\ncommand = "old"\n'
        )
        self.assertEqual(agent_mcp._split_bom("﻿a"), ("﻿", "a"))
        self.assertEqual(agent_mcp._split_bom("a﻿"), ("", "a﻿"))
        # plan_install: a BOM file with our identical block is no change; otherwise the BOM is kept.
        block = agent_mcp._toml_block(
            agent_mcp.server_name("b"), agent_mcp.server_command("b", **_paths()), agent_mcp.server_env()
        )
        codex2.write_text("﻿" + block, encoding="utf-8")
        self.assertEqual(agent_mcp.plan_install("b", ["codex"], **_paths())["codex"]["diff"], agent_mcp.NO_CHANGE)
        codex2.write_bytes(b"\xef\xbb\xbfk = 1\r\n")
        plan = agent_mcp.plan_install("b", ["codex"], **_paths())["codex"]
        crlf_block = block.replace("\n", "\r\n")
        self.assertEqual((plan["before"], plan["after"]), ("\ufeffk = 1\r\n", "\ufeffk = 1\r\n\r\n" + crlf_block))
        # An identical entry saved with CRLF (with or without BOM, or with mixed line ends) is no
        # change; plan_install never writes, so the file keeps its bytes.
        stale = block.replace('command = "', 'command = "old-')
        for raw in (crlf_block, "\ufeff" + crlf_block, "k = 1\r\n\r\n" + crlf_block,
                    "\ufeffk = 1\n" + block.replace("\n", "\r\n", 2), "k = 1\n\n" + crlf_block + "[u]\r\nx = 2\r\n"):
            with self.subTest(identical=raw[:12]):
                codex2.write_bytes(raw.encode("utf-8"))
                plan = agent_mcp.plan_install("b", ["codex"], **_paths())["codex"]
                self.assertEqual((plan["diff"], plan["after"]), (agent_mcp.NO_CHANGE, raw))
                self.assertEqual(codex2.read_bytes(), raw.encode("utf-8"))
        # A real change is written in the file's own newline style (the majority one when mixed).
        results = {}
        for label, raw in (("crlf", "k = 1\r\n" + stale.replace("\n", "\r\n")),
                           ("bom+crlf", "\ufeffk = 1\r\n" + stale.replace("\n", "\r\n")),
                           ("lf", "k = 1\n" + stale),
                           ("mixed, mostly crlf", "a = 1\r\nb = 2\r\nc = 3\n"),
                           ("mixed, mostly lf", "a = 1\nb = 2\nc = 3\r\n"),
                           ("half and half", "a = 1\r\nb = 2\n")):
            codex2.write_bytes(raw.encode("utf-8"))
            results[label] = agent_mcp.plan_install("b", ["codex"], **_paths())["codex"]["after"]
        self.assertEqual(results, {
            "crlf": "k = 1\r\n\r\n" + crlf_block,
            "bom+crlf": "\ufeffk = 1\r\n\r\n" + crlf_block,
            "lf": "k = 1\n\n" + block,
            "mixed, mostly crlf": "a = 1\r\nb = 2\r\nc = 3\r\n\r\n" + crlf_block,
            "mixed, mostly lf": "a = 1\nb = 2\nc = 3\r\n\n" + block,
            "half and half": "a = 1\r\nb = 2\n\n" + block,
        })
        # Comments at the end of one of our tables belong to what follows (we never write comments):
        # they stay with the user's text, while blank lines before them go with our table.
        text = (
            'model = "o3"\n' + ours + "\n# about [u]\n\n# more\n[u]\nk = 1\n" + ours.replace("-b", "-c")
            + "# trailing note\n"
        )
        rest, removed = agent_mcp._toml_split(text, agent_mcp._is_ours)
        self.assertEqual(rest, 'model = "o3"\n# about [u]\n\n# more\n[u]\nk = 1\n# trailing note\n')
        self.assertEqual(removed, ours + "\n" + ours.replace("-b", "-c"))
        # A comment between our keys stays in our table; comments inside a multi-line array too.
        inner = '[mcp_servers.skillpack-b]\n# ours\nargs = [\n  # in array\n  "a",\n]\n'
        self.assertEqual(agent_mcp._toml_split(inner + "[u]\n", agent_mcp._is_ours), ("[u]\n", inner))
        codex.write_text(text, encoding="utf-8")
        self.assertEqual(agent_mcp.rollback(dest.name), {"codex": "restored"})
        self.assertEqual(
            codex.read_text(encoding="utf-8"), 'model = "o3"\n# about [u]\n\n# more\n[u]\nk = 1\n# trailing note\n'
        )
        # A server name that is not a bare key is written quoted (never as a nested table) and
        # round-trips through split / plan_install.
        dotted = agent_mcp._toml_block("skillpack-a.b", ["py", "x"], {"P": "1", "a b": "2"})
        self.assertTrue(dotted.startswith('[mcp_servers."skillpack-a.b"]\n'))
        self.assertIn('\n"a b" = "2"', dotted)
        self.assertEqual(tomllib.loads(dotted)["mcp_servers"]["skillpack-a.b"]["env"], {"P": "1", "a b": "2"})
        self.assertEqual(agent_mcp._toml_split("[u]\n" + dotted, lambda n: n == "skillpack-a.b"), ("[u]\n", dotted))
        self.assertEqual(agent_mcp._toml_key("skillpack-a_B9"), "skillpack-a_B9")
        codex.write_text(agent_mcp._toml_block(agent_mcp.server_name("a.b"), agent_mcp.server_command("a.b", **_paths()),
                                               agent_mcp.server_env()), encoding="utf-8")
        self.assertEqual(agent_mcp.plan_install("a.b", ["codex"], **_paths())["codex"]["diff"], agent_mcp.NO_CHANGE)
        # Non-UTF-8 config: refused, untouched.
        codex.write_bytes(b'k = "\xff"\n')
        self.assertTrue(agent_mcp.rollback(dest.name)["codex"].startswith("failed: "))
        self.assertEqual(codex.read_bytes(), b'k = "\xff"\n')
        self.assertEqual(agent_mcp.plan_install("b", ["codex"], **_paths())["codex"]["diff"], agent_mcp.MANAGED_BY_CLI)

    def test_ac_mcp_server_61_wrong_json_types_and_corrupt_manifest_are_reported(self) -> None:
        claude = self.home / ".claude.json"
        # mcpServers that is not an object: plan_install leaves it to the CLI, rollback fails cleanly
        # (current or backed-up config alike) and never rewrites the file.
        good = {"mcpServers": {"skillpack-a": {"command": "old"}}, "x": 1}
        claude.write_text(json.dumps(good), encoding="utf-8")
        dest = agent_mcp.backup_configs(["claude"])
        for servers in ([], ["skillpack-a"], "text", 0, 1.5, True, False):
            with self.subTest(current=servers):
                raw = json.dumps({"mcpServers": servers, "x": 2})
                claude.write_text(raw, encoding="utf-8")
                self.assertEqual(agent_mcp.plan_install("b", ["claude"], **_paths())["claude"]["diff"],
                                 agent_mcp.MANAGED_BY_CLI)
                status = agent_mcp.rollback(dest.name)["claude"]
                self.assertTrue(status.startswith("failed: "), status)
                self.assertIn("mcpServers is not a JSON object", status)
                self.assertEqual(claude.read_text(encoding="utf-8"), raw)
        for servers in (None, {}):  # absent / null / empty mean "no servers"
            with self.subTest(current=servers):
                claude.write_text(json.dumps({"mcpServers": servers, "x": 2}), encoding="utf-8")
                self.assertEqual(agent_mcp.rollback(dest.name), {"claude": "restored"})
                self.assertEqual(json.loads(claude.read_text(encoding="utf-8")),
                                 {"mcpServers": {"skillpack-a": {"command": "old"}}, "x": 2})
        backup_file = dest / "claude" / ".claude.json"
        backup_file.write_text(json.dumps({"mcpServers": ["skillpack-a"]}), encoding="utf-8")
        claude.write_text("{}", encoding="utf-8")
        status = agent_mcp.rollback(dest.name)["claude"]
        self.assertTrue(status.startswith("failed: "), status)
        self.assertEqual(claude.read_text(encoding="utf-8"), "{}")
        # A JSON config with a UTF-8 BOM is read (and written back without it).
        backup_file.write_text(json.dumps(good), encoding="utf-8")
        claude.write_bytes(b'\xef\xbb\xbf{"y": 1}')
        self.assertEqual(agent_mcp.plan_install("b", ["claude"], **_paths())["claude"]["before"], "{}\n")
        self.assertEqual(agent_mcp.rollback(dest.name), {"claude": "restored"})
        self.assertEqual(json.loads(claude.read_bytes()), {"y": 1, "mcpServers": {"skillpack-a": {"command": "old"}}})
        # A config that is a symlink (e.g. into a dotfiles repo) is written through: the link stays.
        real = self.home / "dotfiles" / "claude.json"
        real.parent.mkdir()
        real.write_text('{"y": 1}', encoding="utf-8")
        claude.unlink()
        claude.symlink_to(real)
        self.assertEqual(agent_mcp.rollback(dest.name), {"claude": "restored"})
        self.assertTrue(claude.is_symlink())
        self.assertEqual(json.loads(real.read_bytes()), {"y": 1, "mcpServers": {"skillpack-a": {"command": "old"}}})
        self.assertEqual(sorted(p.name for p in real.parent.iterdir()), ["claude.json"])
        # A corrupt manifest is a ValueError naming it, never a TypeError / KeyError, and changes nothing.
        manifest = dest / "manifest.json"
        before = claude.read_bytes()
        src = str(claude)
        for bad in (
            "[]", "1", "null", '"x"', "{", b"\xff",
            {"files": []}, {"files": "x"}, {"absent": []}, {"files": {"claude": None}},
            {"files": {"claude": "x"}}, {"files": {"claude": {"backup": "claude/.claude.json", "kind": "json"}}},
            {"files": {"claude": {"source": 1, "backup": "claude/.claude.json", "kind": "json"}}},
            {"files": {"claude": {"source": "", "backup": "claude/.claude.json", "kind": "json"}}},
            {"files": {"claude": {"source": src, "kind": "json"}}},
            {"files": {"claude": {"source": src, "backup": 3, "kind": "json"}}},
            {"files": {"claude": {"source": src, "backup": "", "kind": "json"}}},
            {"files": {"claude": {"source": src, "backup": "/etc/passwd", "kind": "json"}}},
            {"files": {"claude": {"source": src, "backup": "../../x", "kind": "json"}}},
            {"files": {"claude": {"source": src, "backup": "claude/.claude.json", "kind": "yaml"}}},
            {"files": {"claude": {"source": src, "backup": "claude/.claude.json", "kind": None}}},
            {"absent": {"codex": {"kind": "toml"}}}, {"absent": {"codex": {"source": src, "kind": 1}}},
            {"absent": {"codex": None}},
        ):
            with self.subTest(manifest=bad):
                if isinstance(bad, bytes):
                    manifest.write_bytes(bad)
                else:
                    manifest.write_text(bad if isinstance(bad, str) else json.dumps(bad), encoding="utf-8")
                with self.assertRaises(ValueError) as cm:
                    agent_mcp.rollback(dest.name)
                self.assertIn(str(manifest), str(cm.exception))
                self.assertEqual(claude.read_bytes(), before)
        # A config path that exists but cannot be read is never treated as "absent": only a missing
        # file is. Backup of a directory config fails (install/uninstall then change nothing), and
        # rollback of a directory config fails instead of reporting "unchanged".
        self.assertFalse(agent_mcp._exists(self.home / "none.json"))
        self.assertTrue(agent_mcp._exists(self.home))
        with mock.patch.object(agent_mcp.os, "stat", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(PermissionError):  # cannot tell: an error, never "absent"
                agent_mcp._exists(claude)
        with self.assertRaises(OSError):
            agent_mcp._exists(claude / "x")  # through a file: an error, not "absent"
        gemini_cfg = self.home / ".gemini" / "settings.json"
        gemini_cfg.mkdir(parents=True)
        with self.assertRaises(OSError):
            agent_mcp.backup_configs(["gemini"])
        runner = FakeRunner()
        status = agent_mcp.uninstall("b", ["gemini"], "user", runner=runner)
        self.assertTrue(status["gemini"].startswith("failed: backup failed"), status)
        self.assertEqual(runner.calls, [])
        saved = manifest.read_text(encoding="utf-8")
        manifest.write_text(json.dumps({"files": {"claude": {"source": str(gemini_cfg), "backup": "claude/.claude.json"}},
                                        "absent": {"gemini": {"source": str(gemini_cfg)},
                                                   "codex": {"source": str(gemini_cfg), "kind": "toml"},
                                                   "agy": {"source": str(self.home / "none.json")}}}),
                            encoding="utf-8")
        status = agent_mcp.rollback(dest.name)
        self.assertEqual(status["agy"], "unchanged (no config before or now)")
        for agent in ("claude", "gemini", "codex"):
            self.assertTrue(status[agent].startswith("failed: "), status)
        self.assertTrue(gemini_cfg.is_dir())
        manifest.write_text(saved, encoding="utf-8")
        # A manifest that exists but cannot be read (a directory) is a ValueError; a missing one is
        # FileNotFoundError.
        manifest.rename(dest / "manifest.bak")
        with self.assertRaises(FileNotFoundError):
            agent_mcp.rollback(dest.name)
        manifest.mkdir()
        with self.assertRaises(ValueError) as cm:
            agent_mcp.rollback(dest.name)
        self.assertIn("cannot be read", str(cm.exception))
        manifest.rmdir()
        (dest / "manifest.bak").rename(manifest)
        # A stat error is reported, never raised as an unexpected exception: on the manifest it is a
        # ValueError, on a config it is that agent's failed status.
        real_stat = os.stat
        denied = {str(manifest)}

        def stat_denied(path, *args, **kwargs):
            if str(path) in denied:
                raise PermissionError(13, "Permission denied")
            return real_stat(path, *args, **kwargs)

        with mock.patch.object(agent_mcp.os, "stat", side_effect=stat_denied):
            with self.assertRaises(ValueError) as cm:
                agent_mcp.rollback(dest.name)
        self.assertIn("cannot be read (Permission denied)", str(cm.exception))
        saved = manifest.read_text(encoding="utf-8")
        manifest.write_text(json.dumps({"absent": {"gemini": {"source": str(self.home / "locked.json")}}}),
                            encoding="utf-8")
        denied = {str(self.home / "locked.json")}
        with mock.patch.object(agent_mcp.os, "stat", side_effect=stat_denied):
            self.assertEqual(agent_mcp.rollback(dest.name), {"gemini": "failed: [Errno 13] Permission denied"})
        manifest.write_text(saved, encoding="utf-8")
        # Valid shapes: sections may be missing; a manifest without "kind" (older versions) means json.
        manifest.write_text(json.dumps({}), encoding="utf-8")
        self.assertEqual(agent_mcp.rollback(dest.name), {})
        manifest.write_text(json.dumps({"files": {"claude": {"source": src, "backup": "claude/.claude.json"}}}),
                            encoding="utf-8")
        self.assertEqual(agent_mcp.rollback(dest.name), {"claude": "restored"})
        manifest.write_text(json.dumps({"absent": {"claude": {"source": src}}}), encoding="utf-8")
        self.assertEqual(agent_mcp.rollback(dest.name), {"claude": "restored (removed skillpack entries)"})
        self.assertEqual(json.loads(claude.read_bytes()), {"y": 1, "mcpServers": {}})
    def test_ac_mcp_server_67_atomic_write_never_leaks_temp_files(self) -> None:
        target = self.home / "cfg" / "config.toml"
        target.parent.mkdir()
        target.write_bytes(b"secret = 'orig'\n")
        os.chmod(target, 0o640)
        seen_modes: list[int] = []
        real_replace = os.replace

        def spy_replace(src, dst):
            seen_modes.append(os.stat(src).st_mode & 0o777)
            return real_replace(src, dst)

        class BadFile:
            def __init__(self, fd, *args, **kwargs):
                self.fh = open(fd, "wb", closefd=True)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.fh.close()

            def write(self, data):
                raise OSError(28, "No space left on device")

        def tmp_names():
            return sorted(p.name for p in target.parent.iterdir() if p.name != "config.toml")

        # The temp file is 0600 while its content is written (checked at every step below).
        real_chmod = os.chmod
        modes_before_chmod: list[int] = []

        def spy_chmod(path, mode, *args, **kwargs):
            modes_before_chmod.append(os.stat(path).st_mode & 0o777)
            return real_chmod(path, mode, *args, **kwargs)

        failures = {
            "write": mock.patch.object(agent_mcp.os, "fdopen", BadFile),
            "fsync": mock.patch.object(agent_mcp.os, "fsync", side_effect=OSError(5, "Input/output error")),
            "chmod": mock.patch.object(agent_mcp.os, "chmod", side_effect=PermissionError(1, "Operation not permitted")),
            "replace": mock.patch.object(agent_mcp.os, "replace", side_effect=PermissionError(13, "Permission denied")),
            "interrupt": mock.patch.object(agent_mcp.os, "replace", side_effect=KeyboardInterrupt()),
        }
        outcome = {}
        for step, patcher in failures.items():
            with patcher:
                try:
                    agent_mcp._atomic_write(target, "secret = 'new'\n")
                    outcome[step] = "no error"
                except BaseException as exc:  # noqa: BLE001 - KeyboardInterrupt included on purpose
                    outcome[step] = type(exc).__name__
            outcome[step] = (outcome[step], tmp_names(), target.read_bytes(), target.stat().st_mode & 0o777)
        self.assertEqual(outcome, {
            "write": ("OSError", [], b"secret = 'orig'\n", 0o640),
            "fsync": ("OSError", [], b"secret = 'orig'\n", 0o640),
            "chmod": ("PermissionError", [], b"secret = 'orig'\n", 0o640),
            "replace": ("PermissionError", [], b"secret = 'orig'\n", 0o640),
            "interrupt": ("KeyboardInterrupt", [], b"secret = 'orig'\n", 0o640),
        })
        # A failing cleanup never masks the original error.
        with mock.patch.object(agent_mcp.os, "replace", side_effect=PermissionError(13, "Permission denied")), \
                mock.patch.object(agent_mcp.os, "unlink", side_effect=OSError(1, "cleanup failed")):
            with self.assertRaises(PermissionError):
                agent_mcp._atomic_write(target, "x")
        for name in tmp_names():
            (target.parent / name).unlink()
        # Success: the temp file was 0600 until it got the original mode right before the replace;
        # a new config stays 0600; nothing is left behind.
        with mock.patch.object(agent_mcp.os, "chmod", side_effect=spy_chmod), \
                mock.patch.object(agent_mcp.os, "replace", side_effect=spy_replace):
            agent_mcp._atomic_write(target, "secret = 'new'\n")
            new = target.parent / "new.json"
            agent_mcp._atomic_write(new, "{}")
        self.assertEqual((modes_before_chmod, seen_modes), ([0o600], [0o640, 0o600]))
        self.assertEqual((target.read_bytes(), target.stat().st_mode & 0o777), (b"secret = 'new'\n", 0o640))
        self.assertEqual((new.read_bytes(), new.stat().st_mode & 0o777), (b"{}", 0o600))
        self.assertEqual(tmp_names(), ["new.json"])
        # backup_configs: a failure part-way (copy or manifest) leaves no partial backup directory.
        claude = self.home / ".claude.json"
        claude.write_text('{"token": "s"}', encoding="utf-8")
        for patcher in (mock.patch.object(agent_mcp.shutil, "copy2", side_effect=OSError(28, "No space left")),
                        mock.patch.object(agent_mcp.json, "dumps", side_effect=KeyboardInterrupt())):
            with patcher:
                with self.assertRaises(BaseException):
                    agent_mcp.backup_configs(["claude"])
            root = self.sp_home / "backups"
            self.assertEqual(list(root.iterdir()) if root.exists() else [], [])
        done = agent_mcp.backup_configs(["claude"])
        self.assertEqual(sorted(p.name for p in done.iterdir()), ["claude", "manifest.json"])
    def test_ac_mcp_server_68_skill_names_never_escape_the_skills_root(self) -> None:
        import contextlib
        import io
        import sqlite3

        from auto_skills_fetcher import config_schema, mcp_server, pack_manager
        from auto_skills_fetcher.mcp_server import BundleSkill

        unsafe = ["../skills/mine", "../../x", "a/../../x", "/abs/x", "a\\b", "C:x", ".", "..", "", "x\x00y",
                  "x\ty", "~x", "x.", "x ", "é", "CON", "nul.txt", "x" * 129, ".mine", "x\x85", "a\u200b", "\u202ex", "x\u2028", " x", "\u3000x", "x\ue000"]
        for name in unsafe:
            with self.subTest(name=name):
                with self.assertRaises(ValueError) as cm:
                    config_schema.safe_skill_dirname(name)
                self.assertTrue(str(cm.exception).startswith("unsafe skill name"), str(cm.exception))
        for name in ("pdf", "a.b", "a b", "x" * 128, "研究-工具_1", "conx", "eé"):
            self.assertEqual(config_schema.safe_skill_dirname(name), name)
        self.assertRaises(ValueError, config_schema.safe_skill_dirname, None)
        # Windows device names: every name ntpath.isreserved flags (CON/PRN/AUX/NUL/CONIN$/CONOUT$,
        # COM/LPT with 0-9 and superscript digits, any case, with or without extensions and
        # trailing spaces/dots) is rejected, through ntpath.isreserved and through the fallback table.
        import ntpath

        bases = ["CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"]
        bases += [f"{dev}{d}" for dev in ("COM", "LPT") for d in "0123456789\u00b9\u00b2\u00b3"]
        generated = [f"{case(b)}{ext}{tail}" for b in bases for case in (str.upper, str.lower, str.title)
                     for ext in ("", ".txt", ".tar.gz", ".md") for tail in ("", " ", ".", " .")]
        flagged = [n for n in generated if ntpath.isreserved(n)]
        self.assertTrue({"COM\u00b9", "com\u00b2.txt", "LPT\u00b3.md", "nul ", "CONIN$"} <= set(flagged))
        self.assertGreater(len(flagged), 500)
        for fallback in (False, True):
            with mock.patch.object(config_schema, "_ntpath_isreserved", None if fallback else ntpath.isreserved):
                accepted = []
                for n in flagged:
                    try:
                        config_schema.safe_skill_dirname(n)
                        accepted.append(n)
                    except ValueError:
                        pass
                self.assertEqual(accepted, [], f"fallback={fallback}")
                self.assertTrue(config_schema.is_windows_reserved("COM\u00b9.txt"))
                self.assertFalse(config_schema.is_windows_reserved("COM10"))
        # The table alone agrees with ntpath on every device name (trailing dots/spaces aside, which
        # other rules reject).
        devices = [n for n in flagged if ntpath.isreserved(n.rstrip(". "))]
        self.assertGreater(len(devices), 400)
        self.assertEqual([n for n in devices if not config_schema._reserved_by_table(n)], [])
        for ok in ("COM0x", "COM10", "LPT", "console", "nulls", "auxiliary.txt", "CONIN"):
            self.assertEqual(config_schema.safe_skill_dirname(ok), ok)
        # Names of the manager's own entries in the skills root are refused (any case), and an
        # install into an empty directory writes nothing for them.
        fresh = pack_manager.PackManager(Path(self._tmp.name) / "fresh" / "skills")
        for name in ("skills-lock.json", "SKILLS-LOCK.JSON", "Skills-Lock.Json"):
            with self.assertRaises(ValueError) as cm:
                fresh.skill_dir(name)
            self.assertIn("collides with the skill manager's own 'skills-lock.json'", str(cm.exception))
            with self.assertRaises(ValueError):
                fresh.assemble("p", [{"name": "ok", "raw_content": "x"}, {"name": name, "raw_content": "x"}])
            self.assertFalse(fresh.target_dir.exists())
        self.assertEqual(pack_manager.PackManager.OWN_ENTRIES, ("skills-lock.json", ".backups"))
        self.assertEqual((fresh.lock_path.name, fresh.backup_dir.name), pack_manager.PackManager.OWN_ENTRIES)
        # Every code point in an unsafe Unicode category is rejected: all of U+0000-U+00FF and a
        # sample across the whole range (every 97th code point), at the validator ...
        import unicodedata

        cps = set(range(0x100)) | set(range(0, 0x110000, 97))
        cps |= {0x200B, 0x202E, 0xFEFF, 0x2028, 0x2029, 0xD800, 0xE000, 0x0378, 0xF0000}
        bad_chars = [chr(c) for c in sorted(cps) if unicodedata.category(chr(c)) in config_schema.UNSAFE_CATEGORIES]
        self.assertGreater(len(bad_chars), 1000)
        self.assertTrue({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"} <= {unicodedata.category(c) for c in bad_chars})
        accepted = []
        for ch in bad_chars:
            for name in (f"a{ch}b", f"{ch}ab", f"ab{ch}"):
                try:
                    config_schema.safe_skill_dirname(name)
                    accepted.append(name)
                except ValueError:
                    pass
        self.assertEqual(accepted, [])
        # ... at the schema (packs and bundles) and at the final write guard.
        mgr0 = pack_manager.PackManager(Path(self._tmp.name) / "guard")
        layer_accepts = []
        for ch in bad_chars[::7] + [chr(0x85), chr(0x9F), chr(0x80)]:
            name = f"a{ch}b"
            calls = (
                ("packs", lambda: pack_manager.resolve_pack_skills({"packs": {"p": {"skills": [{"name": name}]}}}, "p")),
                ("bundles", lambda: mcp_server.validate_bundle("b", {"skills": [name]})),
                ("guard", lambda: mgr0.skill_dir(name)),
            )
            for label, call in calls:
                try:
                    call()
                    layer_accepts.append((label, hex(ord(ch))))
                except ValueError:
                    pass
        self.assertEqual(layer_accepts, [])

        def snapshot(root: Path) -> dict:
            out = {}
            for p in sorted(root.rglob("*")):
                rel = str(p.relative_to(root))
                out[rel] = ("link", os.readlink(p)) if p.is_symlink() else ("dir",) if p.is_dir() else p.read_bytes()
            return out

        # A real HOME: the user's own skill, a symlink inside the root pointing outside it, and
        # unrelated files around the root.
        target = agent_mcp.native_skills_dir("user")
        (target / "mine").mkdir(parents=True)
        (target / "mine" / "SKILL.md").write_text("USER", encoding="utf-8")
        outside = self.home / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("KEEP", encoding="utf-8")
        (target / "link").symlink_to(outside, target_is_directory=True)
        # Things the user owns that the old listing missed: a hidden skill, a directory without a
        # SKILL.md, a plain file.
        (target / ".mine").mkdir()
        (target / ".mine" / "SKILL.md").write_text("HIDDEN", encoding="utf-8")
        (target / "plain").mkdir()
        (target / "plain" / "notes.txt").write_text("NOTES", encoding="utf-8")
        (target / "afile").write_text("FILE", encoding="utf-8")
        case_insensitive = (target / "MINE").exists()
        files = Path(self._tmp.name) / "cache"
        files.mkdir()
        (files / "ref.md").write_text("REF", encoding="utf-8")
        skills = [BundleSkill(n, "d", "a/b:x", "EVIL", files)
                  for n in unsafe + ["skills-lock.json", "SKILLS-LOCK.JSON", "link", "MINE", "plain", "afile"]]
        skills.append(BundleSkill("good", "d", "a/b:good", "GOOD", files))
        before = snapshot(self.home)
        backup_dir = Path(self._tmp.name) / "bk"
        out = agent_mcp.install_native_claude("b", skills, backup_dir)
        # "MINE" is the user's "mine" only on a case-insensitive file system; elsewhere it is new.
        self.assertEqual(out["installed"], ["good"] if case_insensitive else ["MINE", "good"])
        self.assertEqual(out["skipped_unmanaged"], (["MINE"] if case_insensitive else []) + ["plain", "afile"])
        self.assertEqual(len(out["skipped_unsafe"]), len(unsafe) + 3)
        self.assertTrue(all(r.startswith("unsafe skill name") for r in out["skipped_unsafe"][:-1]))
        self.assertEqual(sum("collides with the skill manager's own" in r for r in out["skipped_unsafe"]), 2)
        self.assertTrue((target / "skills-lock.json").is_file())  # the lockfile, not a skill directory
        self.assertIn("resolves outside", out["skipped_unsafe"][-1])
        after = snapshot(self.home)
        changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
        expected = {".claude/skills/good", ".claude/skills/good/SKILL.md", ".claude/skills/good/ref.md",
                    ".claude/skills/skills-lock.json"}
        if not case_insensitive:
            expected |= {".claude/skills/MINE", ".claude/skills/MINE/SKILL.md", ".claude/skills/MINE/ref.md"}
        self.assertEqual(changed, expected)
        self.assertEqual((target / ".mine" / "SKILL.md").read_text(encoding="utf-8"), "HIDDEN")
        self.assertFalse(backup_dir.exists())  # nothing pre-existing was replaced
        # assemble never overwrites an existing destination its lockfile does not manage.
        mgr = pack_manager.PackManager(target)
        lock_now = mgr.lock_path.read_bytes()
        mgr.assemble("p", [{"name": "plain", "raw_content": "X"}, {"name": "afile", "raw_content": "X"},
                           {"name": "good", "raw_content": "GOOD2"}])
        self.assertEqual(mgr.skipped_unmanaged, ["plain", "afile"])
        self.assertEqual(((target / "plain" / "notes.txt").read_text(encoding="utf-8"),
                          (target / "afile").read_text(encoding="utf-8"), (target / "plain" / "SKILL.md").exists()),
                         ("NOTES", "FILE", False))
        self.assertEqual((target / "good" / "SKILL.md").read_text(encoding="utf-8"), "GOOD2")  # managed: updated
        self.assertNotIn("plain", json.loads(mgr.lock_path.read_text(encoding="utf-8"))["skills"])
        mgr.lock_path.write_bytes(lock_now)
        (target / "good" / "SKILL.md").write_text("GOOD", encoding="utf-8")
        after = snapshot(self.home)
        # assemble itself refuses any unsafe name before writing anything (final guard).
        lock_before = mgr.lock_path.read_bytes()
        for name in unsafe + ["link"]:
            with self.subTest(assemble=name):
                with self.assertRaises(ValueError):
                    mgr.assemble("p", [{"name": "ok2", "raw_content": "x"}, {"name": name, "raw_content": "EVIL"}])
                self.assertEqual(mgr.lock_path.read_bytes(), lock_before)
                self.assertFalse((target / "ok2").exists())
        self.assertEqual(snapshot(self.home), after)
        # Unsafe names in a tampered lockfile are never removed by prune / clean.
        lock = json.loads(lock_before)
        lock["skills"]["../outside"] = {}
        lock["skills"]["link"] = {}
        mgr.lock_path.write_text(json.dumps(lock), encoding="utf-8")
        mgr.assemble("p", [{"name": "other", "raw_content": "x"}], prune_previous=True)
        self.assertEqual((outside / "keep.txt").read_text(encoding="utf-8"), "KEEP")
        self.assertFalse((target / "good").exists())  # a safe previous entry is pruned
        lock = json.loads(mgr.lock_path.read_text(encoding="utf-8"))
        lock["skills"]["../outside"] = {}
        mgr.lock_path.write_text(json.dumps(lock), encoding="utf-8")
        self.assertEqual(mgr.clean_managed(), ["other"])
        self.assertEqual((outside / "keep.txt").read_text(encoding="utf-8"), "KEEP")
        self.assertEqual((target / "mine" / "SKILL.md").read_text(encoding="utf-8"), "USER")
        for call in (lambda: mgr.apply_update("../mine", "EVIL", new_commit_sha="s", decision="replace"),
                     lambda: mgr.rollback("../mine"), lambda: mgr.skill_dir("../x"), lambda: mgr.skill_dir("link")):
            self.assertRaises(ValueError, call)
        # Cache directories of hostile skill ids stay inside the bundles dir.
        db = Path(self._tmp.name) / "data" / "registry.sqlite"
        for sid in ("..", ".", "", "/", "...", "a/b:good"):
            d = pack_manager.bundle_cache_dir(db, sid)
            self.assertEqual(d.parent, db.parent / "bundles", sid)
            self.assertNotIn(d.name, ("", ".", ".."))
        self.assertEqual(pack_manager.bundle_cache_dir(db, "a/b:good").name, "a__b__good")
        # Configs naming unsafe skills are schema errors; names read from the registry are filtered.
        with self.assertRaises(ValueError) as cm:
            pack_manager.resolve_pack_skills({"packs": {"p": {"skills": [{"name": "../mine"}]}}}, "p")
        self.assertIn("unsafe skill name", str(cm.exception))
        for entry in ("../mine", {"name": "../mine"}):
            with self.assertRaises(ValueError):
                mcp_server.validate_bundle("b", {"skills": [entry]})
        mcp_server.validate_bundle("b", {"skills": [{"id": "a/b:good"}]})  # ids are not directory names
        db.parent.mkdir(parents=True)
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE skills (skill_id TEXT, name TEXT, description TEXT, raw_content TEXT,"
                    " security_passed INTEGER, score_total REAL)")
        con.executemany("INSERT INTO skills VALUES (?,?,?,?,1,1.0)",
                        [("a/b:x", "../mine", "d", "EVIL"), ("a/b:g", "good", "d", "GOOD"),
                         ("a/b:c1", "a\x85b", "d", "EVIL"), ("a/b:bidi", "a\u202eb", "d", "EVIL"),
                         ("a/b:h", ".mine", "d", "EVIL")])
        con.commit()
        con.close()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            served = mcp_server.resolve_bundle_skills(
                {"skills": ["../mine", "a\x85b", "a\u202eb", ".mine", "good"]}, {}, db)
        self.assertEqual([s.name for s in served], ["good"])
        self.assertIn("warning: unsafe skill name '../mine'", err.getvalue())

if __name__ == "__main__":
    unittest.main()
