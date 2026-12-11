"""Tests for the legacy domain dashboards moved out of the main package (Task P3-2).

These tests were moved from tests/test_pipeline.py. They are NOT part of the main
test suite. Run them from the repository root with:

    PYTHONPATH=src:extras/domain-dashboards/src python3 -m unittest discover -s extras/domain-dashboards/tests -v

(The sys.path setup below also makes them runnable without PYTHONPATH.)
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

EXTRAS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = EXTRAS_ROOT.parents[1]
for _p in (REPO_ROOT / "src", EXTRAS_ROOT / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from auto_skills_fetcher.security import scan_skill_security  # noqa: E402


class TestDomainDashboards(unittest.TestCase):
    def test_pm_visual_dashboard_server_and_security(self) -> None:
        import importlib.util
        import json
        import threading
        import urllib.request

        skill_dir = EXTRAS_ROOT / "skills" / "project-command-center"
        serve_py = (skill_dir / "scripts" / "serve_dashboard.py").read_text(encoding="utf-8")
        html_src = (skill_dir / "assets" / "dashboard.html").read_text(encoding="utf-8")
        sec = scan_skill_security(
            (REPO_ROOT / "skills" / "project-command-center" / "SKILL.md").read_text(encoding="utf-8"),
            extra_scripts={"scripts/serve_dashboard.py": serve_py, "assets/dashboard.html": html_src},
        )
        self.assertTrue(sec.passed)

        spec = importlib.util.spec_from_file_location("serve_dashboard", skill_dir / "scripts" / "serve_dashboard.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as tmp:
            hub = Path(tmp) / "project-hub"
            mod.init_sample_hub(hub)
            srv = mod.create_server(hub, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
                    self.assertEqual(r.status, 200)
                    self.assertIn("Auto-Skills-Fetcher", r.read().decode("utf-8"))

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5) as r:
                    state = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(len(state["team"]), 3)
                    self.assertEqual(len(state["objectives"]), 2)

                # Live reassign T-002 from bob -> alice via POST /api/tasks/update
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/tasks/update",
                    data=json.dumps({"task_id": "T-002", "assignee": "alice"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    self.assertEqual(r.status, 200)

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5) as r:
                    state2 = json.loads(r.read().decode("utf-8"))
                    t2 = [x for x in state2["tasks"] if x["id"] == "T-002"][0]
                    self.assertEqual(t2["assignee"], "alice")
                    self.assertIn("assistant", state2)
                    self.assertIn("available_agents", state2["assistant"])

                # Verify CLI command builders & --model / --effort forwarding for agy, claude, codex
                self.assertIn("available_models", state2["assistant"])
                self.assertIn("efforts_by_agent", state2["assistant"])
                agy_cmd = mod.build_agent_command("agy", "hi", model="gemini-4-neon-high", effort="high")
                self.assertEqual(agy_cmd[0], "agy")
                self.assertIn("--print-timeout", agy_cmd)
                self.assertEqual(agy_cmd[agy_cmd.index("--print-timeout") + 1], "870s")
                self.assertIn("--model", agy_cmd)
                self.assertIn("gemini-4-neon-high", agy_cmd)
                self.assertIn("--effort", agy_cmd)
                self.assertIn("high", agy_cmd)
                agy_unlimited = mod.build_agent_command("agy", "hi", timeout_seconds=0)
                self.assertEqual(agy_unlimited[agy_unlimited.index("--print-timeout") + 1], "0s")
                cl_cmd = mod.build_agent_command("claude", "hi", model="opus", effort="max")
                self.assertEqual(cl_cmd[0], "claude")
                self.assertIn("--allowedTools", cl_cmd)
                self.assertIn("WebSearch", cl_cmd[cl_cmd.index("--allowedTools") + 1])
                self.assertIn("WebFetch", cl_cmd[cl_cmd.index("--allowedTools") + 1])
                self.assertIn("--model", cl_cmd)
                self.assertIn("opus", cl_cmd)
                self.assertIn("--effort", cl_cmd)
                self.assertIn("max", cl_cmd)
                cx_cmd = mod.build_agent_command(
                    "codex", "hi", model="gpt-5.6-terra", effort="ultra", add_dirs=[hub]
                )
                self.assertEqual(cx_cmd[0], "codex")
                self.assertIn("--search", cx_cmd)
                self.assertIn("-m", cx_cmd)
                self.assertIn("gpt-5.6-terra", cx_cmd)
                self.assertIn('model_reasoning_effort="ultra"', cx_cmd)
                self.assertIn("--add-dir", cx_cmd)

                cl_local = mod.build_agent_command("claude", "hi", exec_mode="local-exec")
                self.assertIn("Bash", cl_local[cl_local.index("--allowedTools") + 1])
                self.assertIn("--disallowedTools", cl_local)
                self.assertIn("Bash(git push*)", cl_local[cl_local.index("--disallowedTools") + 1])
                cl_yolo = mod.build_agent_command("claude", "hi", exec_mode="yolo")
                self.assertIn("--dangerously-skip-permissions", cl_yolo)
                agy_exec = mod.build_agent_command("agy", "hi", exec_mode="local-exec")
                self.assertIn("--dangerously-skip-permissions", agy_exec)
                cx_yolo = mod.build_agent_command("codex", "hi", exec_mode="yolo")
                self.assertIn("--dangerously-bypass-approvals-and-sandbox", cx_yolo)

                # Verify machine-local hub path stays under ~/.skillpack/workspaces/ (outside project repo)
                from auto_skills_fetcher_extras.assistant_hubs import default_local_hub_path

                fake_proj = Path(tmp) / "my-clean-repo"
                local_hub = default_local_hub_path(fake_proj, "project-mgmt", home_dir=Path(tmp) / "home")
                self.assertNotIn(str(fake_proj.resolve()), str(local_hub))
                self.assertIn(".skillpack/workspaces", str(local_hub))
            finally:
                srv.shutdown()
                srv.server_close()

            # Verify Academic Research continuous workflow, local citation scan, real team & skill routing
            from auto_skills_fetcher_extras import academic_ops, assistant_hubs

            acad_proj = Path(tmp) / "real-research-repo"
            acad_proj.mkdir()
            (acad_proj / "references.bib").write_text(
                "@article{smith2025twin,\n"
                "  title={Digital Twin Predictive Control},\n"
                "  author={Smith, Alice and Lee, Bob},\n"
                "  year={2025},\n"
                "  doi={10.1145/1234567.8901234}\n"
                "}\n",
                encoding="utf-8",
            )
            (acad_proj / "NOTES.md").write_text("See arXiv:2504.01922 for screening baseline.\n", encoding="utf-8")
            acad_hub = Path(tmp) / "real-research-hub"
            academic_ops.init_academic_project_hub(acad_hub, acad_proj)
            (acad_hub / "FEASIBILITY_VERDICT.md").write_text("# Verdict: GO\n", encoding="utf-8")
            (acad_hub / "DRAFT_PAPER.md").write_text("# Draft IMRaD Paper\n", encoding="utf-8")
            acad_state = assistant_hubs.build_academic_state(acad_hub, project_root=acad_proj)
            self.assertEqual(len(acad_state["milestones"]), 6)
            self.assertEqual(len(acad_state["autopilot_plan"]), 6)
            self.assertIn("GO", acad_state["verdict_md"])
            self.assertIn("IMRaD", acad_state["draft_paper_md"])
            self.assertEqual(len(acad_state["skill_lanes"]), 6)
            self.assertTrue(acad_state["researcher"]["acts_on_behalf_of_user"])
            self.assertTrue(acad_state["researcher"]["require_approval_for_external"])
            self.assertNotIn("team", acad_state)
            self.assertIn("idea-evaluator", acad_state["milestones"][0]["skills"])
            self.assertGreaterEqual(len(acad_state["papers"]), 2)
            self.assertFalse(any("GitSkills" in str(p.get("title", "")) for p in acad_state["papers"]))
            self.assertIn("recommended_prompt", acad_state["next_action"])
            self.assertIn("github", acad_state)

            for pack_name, hub_name, kind, item_id, expected_key in [
                ("academic-research", "research-hub", "paper", "P-003", "papers"),
                ("exec-secretary-deck", "secretary-hub", "deck", "DECK-02", "decks"),
            ]:
                phub = Path(tmp) / hub_name
                assistant_hubs.init_hub_for_pack(pack_name, phub)
                psrv = mod.create_server(phub, host="127.0.0.1", port=0, pack_name=pack_name)
                pport = psrv.server_address[1]
                threading.Thread(target=psrv.serve_forever, daemon=True).start()
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{pport}/api/state", timeout=5) as r:
                        st = json.loads(r.read().decode("utf-8"))
                        self.assertEqual(st["pack"], pack_name)
                        self.assertGreater(len(st[expected_key]), 0)
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{pport}/api/items/update",
                        data=json.dumps({"kind": kind, "id": item_id, "status": "ready" if kind == "deck" else "included"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as r:
                        self.assertEqual(r.status, 200)
                finally:
                    psrv.shutdown()
                    psrv.server_close()

    def test_github_pm_readonly_and_approval_gate(self) -> None:
        from auto_skills_fetcher_extras.github_pm import (
            execute_approved_proposal,
            load_github_pm_state,
            parse_github_repo_from_url,
            queue_github_proposal,
            reject_github_proposal,
        )

        self.assertEqual(
            parse_github_repo_from_url("https://github.com/Disesfgewu/Auto-Skills-Fetcher.git"),
            "Disesfgewu/Auto-Skills-Fetcher",
        )
        self.assertEqual(
            parse_github_repo_from_url("git@github.com:Disesfgewu/Auto-Skills-Fetcher.git"),
            "Disesfgewu/Auto-Skills-Fetcher",
        )

        with tempfile.TemporaryDirectory() as tmp:
            hub = Path(tmp) / "project-hub"
            hub.mkdir()
            prop = queue_github_proposal(
                hub,
                action_type="create_issue",
                title="Track Q4 QA gate",
                payload={"title": "Track Q4 QA gate", "body": "Verify criteria"},
                rationale="Proposed by PM assistant",
            )
            self.assertEqual(prop["status"], "awaiting_approval")

            # Hard guardrail: MUST raise PermissionError without explicit approval
            with self.assertRaises(PermissionError):
                execute_approved_proposal(hub, prop["id"], explicit_approval=False)

            # Hard guardrail: git_push MUST NEVER auto-execute even when approved
            push_prop = queue_github_proposal(
                hub,
                action_type="git_push",
                title="Push feature branch",
                payload={"branch": "feat/x"},
                rationale="Manual confirmation only",
            )
            res = execute_approved_proposal(hub, push_prop["id"], explicit_approval=True)
            self.assertFalse(res["executed"])

            # Rejection works cleanly
            self.assertTrue(reject_github_proposal(hub, prop["id"]))
            st = load_github_pm_state(hub)
            self.assertTrue(st["strict_no_push_until_approval"])
            self.assertFalse(st["allow_auto_git_push"])

            # Verify proposal normalization supports LLM-authored aliases (type: issue_draft, milestone_create, batch issues)
            from auto_skills_fetcher_extras.github_pm import normalize_proposal_action

            act1, pay1 = normalize_proposal_action(
                {"id": "PGA-001", "type": "issue_draft", "title": "Add W2", "body": "Details"}
            )
            self.assertEqual(act1, "create_issue")
            self.assertEqual(pay1["body"], "Details")
            act2, pay2 = normalize_proposal_action(
                {"id": "GHA-001", "type": "milestone_create", "payload": {"title": "M1", "due_on": "2026-12-31"}}
            )
            self.assertEqual(act2, "create_milestone")
            act3, pay3 = normalize_proposal_action(
                {"id": "GHA-002", "type": "issue_set_milestone", "target": "issues 101, 102", "payload": {"milestone": "M1"}}
            )
            self.assertEqual(act3, "update_issue")
            self.assertEqual(pay3["issue_numbers"], [101, 102])

            # Verify approved local_command executes safely, while local_command containing `git push` is STILL blocked
            safe_cmd = queue_github_proposal(
                hub,
                action_type="local_git_command",
                title="Echo local test",
                payload={"commands": "echo LOCAL_APPROVED_OK"},
            )
            res_cmd = execute_approved_proposal(hub, safe_cmd["id"], explicit_approval=True, project_root=Path(tmp))
            self.assertTrue(res_cmd["executed"])
            self.assertIn("LOCAL_APPROVED_OK", res_cmd["output"])

            sneaky_push = queue_github_proposal(
                hub,
                action_type="local_git_command",
                title="Sneaky push",
                payload={"commands": "git status && git push origin main"},
            )
            res_sneaky = execute_approved_proposal(hub, sneaky_push["id"], explicit_approval=True, project_root=Path(tmp))
            self.assertFalse(res_sneaky["executed"])

            # Verify real Owner + Collaborators replace demo Alice/Bob/Carol and preserve custom edits on re-sync
            from auto_skills_fetcher_extras.github_pm import is_demo_team, sync_team_from_collaborators
            import yaml as _yaml

            demo_team = {
                "version": 1,
                "members": [
                    {"id": "alice", "name": "Alice", "weekly_capacity_hours": 32},
                    {"id": "bob", "name": "Bob", "weekly_capacity_hours": 35},
                    {"id": "carol", "name": "Carol", "weekly_capacity_hours": 30},
                ],
            }
            (hub / "team.yaml").write_text(_yaml.safe_dump(demo_team), encoding="utf-8")
            self.assertTrue(is_demo_team(demo_team))

            hydrated = sync_team_from_collaborators(
                hub,
                [
                    {"login": "Disesfgewu", "is_owner": True, "role": "Project Owner (Admin)", "permission": "owner"},
                    {"login": "Axisflow", "is_owner": False, "role": "Collaborator (Write)", "permission": "write"},
                ],
                repo="Disesfgewu/DemoRepo",
            )
            ids = [m["id"] for m in hydrated["members"]]
            self.assertEqual(ids, ["Disesfgewu", "Axisflow"])
            self.assertNotIn("alice", ids)

            # Customize capacity and merge a newly added collaborator -> custom capacity must persist
            hydrated["members"][0]["weekly_capacity_hours"] = 20
            (hub / "team.yaml").write_text(_yaml.safe_dump(hydrated), encoding="utf-8")
            merged = sync_team_from_collaborators(
                hub,
                [
                    {"login": "Disesfgewu", "is_owner": True, "role": "Project Owner (Admin)", "permission": "owner"},
                    {"login": "Axisflow", "is_owner": False, "role": "Collaborator (Write)", "permission": "write"},
                    {"login": "DukeTheOne", "is_owner": False, "role": "Collaborator (Write)", "permission": "write"},
                ],
                repo="Disesfgewu/DemoRepo",
            )
            self.assertEqual([m["id"] for m in merged["members"]], ["Disesfgewu", "Axisflow", "DukeTheOne"])
            self.assertEqual(merged["members"][0]["weekly_capacity_hours"], 20)


if __name__ == "__main__":
    unittest.main()
