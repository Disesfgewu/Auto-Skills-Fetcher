import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from auto_skills_fetcher import ui_server
from auto_skills_fetcher.models import ScoreBreakdown, SkillRecord
from auto_skills_fetcher.registry import SkillRegistry
from auto_skills_fetcher.verify import receipts

TOKEN = "test-token-123"
H = {"X-Skillpack-Token": TOKEN}

PACKS_YAML = """version: 1
packs:
  demo:
    skills:
      - {name: alpha, repo: a/b, path: alpha/SKILL.md, url: u}
"""

BUNDLES_YAML = """version: 1
bundles:
  core:
    description: core bundle
    skills: [alpha]
"""


def _record(name: str, desc: str, score: float = 50.0, passed: bool = True, repo: str = "a/b") -> SkillRecord:
    raw = f"---\nname: {name}\ndescription: {desc}\n---\n# {name}\n"
    return SkillRecord(
        skill_id=f"{repo}:{name}/SKILL.md", name=name, description=desc, domain="base", repo=repo,
        path=f"{name}/SKILL.md", url=f"https://github.com/{repo}/{name}", commit_sha="abc",
        content_hash=f"h-{name}", raw_content=raw, estimated_tokens=100, security_passed=passed,
        score=ScoreBreakdown(1.0, 2.0, 3.0, 4.0, 5.0, score),
    )


class UiServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(self.home), "HOME": str(self.root)})
        self.env.start()
        self.db = self.home / "registry.sqlite"
        self.packs = self.root / "packs.yaml"
        self.packs.write_text(PACKS_YAML, encoding="utf-8")
        self.bundles = self.root / "bundles.yaml"
        self.bundles.write_text(BUNDLES_YAML, encoding="utf-8")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _client(self, **kw) -> TestClient:
        app = ui_server.create_app(
            token=TOKEN, db=self.db, packs_cfg=self.packs, bundles_cfg=self.bundles, **kw
        )
        return TestClient(app)

    def _seed_registry(self):
        reg = SkillRegistry(self.db)
        try:
            reg.upsert_skill(_record("alpha", "Write weekly reports for the lab", 80.0))
            reg.upsert_skill(_record("beta", "Write weekly reports for the lab team", 70.0))
            reg.upsert_skill(_record("gamma", "Dangerous", 90.0, passed=False))
        finally:
            reg.close()

    # ------------------------------------------------------------------ named tests

    def test_requires_token(self):
        c = self._client()
        self.assertEqual(c.get("/api/catalog").status_code, 401)
        self.assertEqual(c.get("/api/catalog", headers={"X-Skillpack-Token": "nope"}).status_code, 401)
        self.assertEqual(c.get("/api/bundles?t=" + TOKEN).status_code, 401)  # query param is not auth
        self.assertEqual(c.post("/api/sync").status_code, 401)
        self.assertEqual(c.get("/api/catalog", headers=H).status_code, 200)
        # Static front end needs no token (the page reads it from ?t=).
        self.assertEqual(c.get("/").status_code, 200)
        self.assertEqual(c.get("/some/spa/route").status_code, 200)

    def test_catalog_empty_registry_ok(self):
        c = self._client()
        r = c.get("/api/catalog", headers=H)  # registry file does not exist yet
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), [])
        self.assertFalse(self.db.exists(), "a GET must not create the registry")
        self.assertEqual(c.get("/api/bundles", headers=H).status_code, 200)
        self.assertEqual(c.get("/api/updates", headers=H).json(), [])
        SkillRegistry(self.db).close()  # empty but initialised registry
        self.assertEqual(c.get("/api/catalog", headers=H).json(), [])

        self._seed_registry()
        items = c.get("/api/catalog", headers=H).json()
        self.assertEqual([i["name"] for i in items], ["gamma", "alpha", "beta"])
        a = next(i for i in items if i["name"] == "alpha")
        for key in ("skill_id", "description", "domain", "repo", "url", "score_total", "scores",
                    "security_passed", "tree_hash", "estimated_tokens"):
            self.assertIn(key, a)
        self.assertEqual([i["name"] for i in c.get("/api/catalog?security=failed", headers=H).json()], ["gamma"])
        self.assertEqual([i["name"] for i in c.get("/api/catalog?min_score=75&security=passed", headers=H).json()],
                         ["alpha"])
        self.assertEqual([i["name"] for i in c.get("/api/catalog?q=team", headers=H).json()], ["beta"])
        d = c.get("/api/skills/" + a["skill_id"], headers=H)
        self.assertEqual(d.status_code, 200)
        self.assertIn("raw_content", d.json())
        self.assertIn("files", d.json())
        self.assertIn("security_findings", d.json())
        self.assertEqual(c.get("/api/skills/nope:x", headers=H).status_code, 404)

    def test_builtin_bundle_is_flagged_and_not_editable(self):
        # Live check: the builtin `verify` bundle (served by a module, no skills) appeared as an empty
        # skill bundle and the editor let you "add" skills that the MCP server would silently ignore.
        self.bundles.write_text(BUNDLES_YAML + "  verify: { builtin: verify, description: verifier tools }\n",
                                encoding="utf-8")
        self._seed_registry()
        c = self._client()
        r = c.get("/api/bundles", headers=H)
        by = {b["name"]: b for b in r.json()}
        self.assertEqual(by["verify"]["builtin"], "verify")
        self.assertIsNone(by["core"]["builtin"])
        p = c.post("/api/bundles/plan", json={"name": "verify", "skills": ["alpha"], "description": "x",
                                              "etag": r.headers["ETag"]}, headers=H)
        self.assertEqual(p.status_code, 400, p.text)
        self.assertIn("內建", p.json()["detail"])

    def test_inspector_refuses_tool_calls_on_builtin_bundle(self):
        # Inspector promises "read-only" calls, but the builtin verify tools write specs/claims
        # into the server's working directory. Listing is fine; calling must be refused.
        self.bundles.write_text(BUNDLES_YAML + "  verify: { builtin: verify }\n", encoding="utf-8")
        c = self._client()
        with mock.patch.object(ui_server.Console, "_with_session") as ws:
            r = c.post("/api/inspector/verify/call", json={"tool": "spec_import", "args": {}}, headers=H)
            self.assertEqual(r.status_code, 400, r.text)
            self.assertIn("內建", r.json()["detail"])
            ws.assert_not_called()

    def test_bundle_plan_apply_and_409(self):
        self._seed_registry()
        c = self._client()
        r = c.get("/api/bundles", headers=H)
        self.assertEqual(r.status_code, 200)
        etag = r.headers["ETag"]
        core = next(b for b in r.json() if b["name"] == "core")
        self.assertEqual([s["name"] for s in core["skills"]], ["alpha"])
        self.assertEqual(core["token_estimate"], 100)

        body = {"name": "core", "skills": ["alpha", "beta"], "description": "core bundle", "etag": etag}
        p1 = c.post("/api/bundles/plan", json=body, headers=H)
        self.assertEqual(p1.status_code, 200, p1.text)
        self.assertIn("+", p1.json()["diff"])
        self.assertIn("beta", p1.json()["diff"])
        p2 = c.post("/api/bundles/plan", json={**body, "skills": ["beta"]}, headers=H)
        self.assertEqual(p2.status_code, 200)
        self.assertEqual(self.bundles.read_text(encoding="utf-8"), BUNDLES_YAML, "plan must not write")

        a1 = c.post("/api/bundles/apply", json={"plan_id": p1.json()["plan_id"]}, headers=H)
        self.assertEqual(a1.status_code, 200, a1.text)
        a2 = c.post("/api/bundles/apply", json={"plan_id": p2.json()["plan_id"]}, headers=H)
        self.assertEqual(a2.status_code, 409)
        # plan ids are single-use
        self.assertEqual(c.post("/api/bundles/apply", json={"plan_id": p1.json()["plan_id"]}, headers=H).status_code, 404)

        r = c.get("/api/bundles", headers=H)
        self.assertNotEqual(r.headers["ETag"], etag)
        core = next(b for b in r.json() if b["name"] == "core")
        self.assertEqual([s["name"] for s in core["skills"]], ["alpha", "beta"])
        self.assertEqual(core["token_estimate"], 200, "token estimate is the sum over served skills")
        self.assertTrue(core["collisions"], "alpha/beta descriptions overlap")
        # A stale etag is refused already at plan time.
        self.assertEqual(c.post("/api/bundles/plan", json=body, headers=H).status_code, 409)
        # New bundle
        p3 = c.post("/api/bundles/plan", json={"name": "fresh", "skills": ["beta"], "description": "",
                                               "etag": r.headers["ETag"]}, headers=H)
        self.assertEqual(p3.status_code, 200, p3.text)
        self.assertEqual(c.post("/api/bundles/apply", json={"plan_id": p3.json()["plan_id"]}, headers=H).status_code, 200)
        names = [b["name"] for b in c.get("/api/bundles", headers=H).json()]
        self.assertIn("fresh", names)

    def test_receipts_missing_project_flagged(self):
        proj = self.root / "proj"
        (proj / "specs").mkdir(parents=True)
        (proj / "specs" / "demo.md").write_text(
            "---\nfeature: demo\npaths: [src/**]\n---\n- [AC-demo-1] works\n", encoding="utf-8"
        )
        receipts.append_entry(proj, "demo", "claim", {
            "ac_id": "AC-demo-1", "kind": "cmd", "ok": True, "detail": "x", "log_sha256": "0" * 64,
        })
        gone = self.root / "deleted-proj"
        (self.home / "projects.json").write_text(json.dumps([str(proj), str(gone)]), encoding="utf-8")
        c = self._client()
        r = c.get("/api/receipts", headers=H)
        self.assertEqual(r.status_code, 200, r.text)
        data = {p["project"]: p for p in r.json()}
        self.assertFalse(data["deleted-proj"]["exists"])
        self.assertEqual(data["deleted-proj"]["features"], [])
        self.assertTrue(data["proj"]["exists"])
        feats = data["proj"]["features"]
        self.assertEqual([f["feature"] for f in feats], ["demo"])
        self.assertIn("AC-demo-1", feats[0]["acs"])

        d = c.get("/api/receipts/proj/demo", headers=H)
        self.assertEqual(d.status_code, 200, d.text)
        self.assertEqual(len(d.json()["entries"]), 1)
        self.assertEqual(d.json()["status"]["feature"], "demo")
        self.assertEqual(c.get("/api/receipts/deleted-proj/demo", headers=H).status_code, 404)
        missing = c.get("/api/receipts/proj/no-such-feature", headers=H)
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertIn("no-such-feature", missing.json()["detail"])
        self.assertEqual(c.get("/api/receipts/proj/Bad_Name", headers=H).status_code, 400)
        self.assertEqual(c.get("/api/receipts/nope/demo", headers=H).status_code, 404)

    def test_logs_path_traversal_blocked(self):
        proj = self.root / "proj"
        logs = proj / ".verify" / "logs"
        logs.mkdir(parents=True)
        (logs / "run.log").write_text("PASSED", encoding="utf-8")
        (proj / "secret.txt").write_text("SECRET", encoding="utf-8")
        (self.root / "outside.log").write_text("OUTSIDE", encoding="utf-8")
        os.symlink(self.root / "outside.log", logs / "link.log")
        (self.home / "projects.json").write_text(json.dumps({"proj": str(proj)}), encoding="utf-8")
        c = self._client()
        ok = c.get("/api/logs", params={"project": "proj", "path": ".verify/logs/run.log"}, headers=H)
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json(), "PASSED")
        self.assertEqual(c.get("/api/logs", params={"project": "proj", "path": "run.log"}, headers=H).json(), "PASSED")
        for bad in ("../../secret.txt", ".verify/logs/../../secret.txt", "/etc/passwd",
                    str(proj / "secret.txt"), "link.log", "../logs/../../secret.txt"):
            r = c.get("/api/logs", params={"project": "proj", "path": bad}, headers=H)
            self.assertIn(r.status_code, (400, 404), bad)
            self.assertNotIn("SECRET", r.text)
            self.assertNotIn("OUTSIDE", r.text)
        self.assertEqual(c.get("/api/logs", params={"project": "zzz", "path": "run.log"}, headers=H).status_code, 404)

    # ------------------------------------------------------------------ serve / plans / receipts

    def test_serve_binds_localhost_and_warns_otherwise(self):
        import contextlib
        import io

        def run(**kw):
            out, err = io.StringIO(), io.StringIO()
            with mock.patch("uvicorn.run") as uv, mock.patch("webbrowser.open") as wb, \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = ui_server.serve(open_browser=False, db=self.db, packs_cfg=self.packs, port=9999, **kw)
            self.assertEqual(rc, 0)
            wb.assert_not_called()
            uv.assert_called_once()
            return uv.call_args, out.getvalue(), err.getvalue()

        call, out, err = run()
        self.assertEqual(call.kwargs["host"], "127.0.0.1")
        self.assertEqual(call.kwargs["port"], 9999)
        self.assertEqual(err, "")
        self.assertRegex(out, r"http://127\.0\.0\.1:9999/\?t=[A-Za-z0-9_-]{20,}")
        for local in ("localhost", "::1"):
            self.assertEqual(run(host=local)[2], "", local)

        call, out, err = run(host="0.0.0.0")
        self.assertEqual(call.kwargs["host"], "0.0.0.0")
        self.assertIn("警告", err)
        self.assertIn("0.0.0.0", err)
        self.assertIn("http://127.0.0.1:9999/?t=", out)
        call, out, err = run(host="192.168.1.5")
        self.assertIn("192.168.1.5", err)
        self.assertIn("http://192.168.1.5:9999/?t=", out)

    def test_plan_ids_expire_and_are_kind_scoped(self):
        self._seed_registry()
        c = self._client()
        console = c.app.state.console
        etag = c.get("/api/bundles", headers=H).headers["ETag"]
        body = {"name": "core", "skills": ["alpha", "beta"], "description": "core bundle", "etag": etag}
        clock = [1_000_000.0]
        fake_time = types.SimpleNamespace(time=lambda: clock[0])
        with mock.patch.object(ui_server, "time", fake_time):
            pid = c.post("/api/bundles/plan", json=body, headers=H).json()["plan_id"]
            # A plan id of another kind is not accepted (and not consumed).
            other = console.new_plan("agents", {"action": "uninstall"})
            self.assertEqual(c.post("/api/bundles/apply", json={"plan_id": other}, headers=H).status_code, 404)
            self.assertIn(other, console.plans)
            self.assertEqual(c.post("/api/bundles/apply", json={"plan_id": None}, headers=H).status_code, 404)
            # Exactly at the TTL it is still valid ...
            clock[0] += ui_server.PLAN_TTL_SECONDS
            keep = c.post("/api/bundles/plan", json=body, headers=H).json()["plan_id"]
            self.assertIn(pid, console.plans, "not yet expired at exactly the TTL")
            # ... one second later it is gone, and creating a new plan prunes it.
            clock[0] += 1
            self.assertEqual(c.post("/api/bundles/apply", json={"plan_id": pid}, headers=H).status_code, 404)
            c.post("/api/bundles/plan", json=body, headers=H)
            self.assertNotIn(pid, console.plans)
            self.assertNotIn(other, console.plans)
            self.assertIn(keep, console.plans)
            self.assertEqual(self.bundles.read_text(encoding="utf-8"), BUNDLES_YAML)
            self.assertEqual(c.post("/api/bundles/apply", json={"plan_id": keep}, headers=H).status_code, 200)

    def test_receipts_are_read_only(self):
        proj = self.root / "proj"
        (proj / "specs").mkdir(parents=True)
        (proj / "specs" / "demo.md").write_text(
            "---\nfeature: demo\npaths: [src/**]\n---\n- [AC-demo-1] works\n", encoding="utf-8"
        )
        receipts.append_entry(proj, "demo", "claim", {
            "ac_id": "AC-demo-1", "kind": "cmd", "ok": True, "detail": "x", "log_sha256": "0" * 64,
        })
        (self.home / "projects.json").write_text(json.dumps([str(proj)]), encoding="utf-8")

        def snapshot():
            return {p: p.read_bytes() for p in sorted((proj / ".verify").rglob("*")) if p.is_file()}

        before = snapshot()
        c = self._client()
        for path in ("/api/receipts", "/api/receipts/proj/demo", "/api/receipts/proj/demo/approve",
                     "/api/receipts/proj/demo/entries", "/api/logs"):
            for method in ("POST", "PUT", "PATCH", "DELETE"):
                r = c.request(method, path, json={"ok": True}, headers=H)
                self.assertIn(r.status_code, (404, 405), f"{method} {path}")
        for method in ("PUT", "PATCH", "DELETE"):
            self.assertIn(c.request(method, "/api/receipts/proj/demo/recheck", headers=H).status_code, (404, 405))
        self.assertEqual(snapshot(), before)
        # Route table: the only non-GET receipt route is recheck, and nothing "approves".
        writes = sorted(r.path for r in c.app.routes
                        if r.path.startswith("/api/receipts") and set(r.methods or ()) - {"GET", "HEAD"})
        self.assertEqual(writes, ["/api/receipts/{project}/{feature}/recheck"])
        self.assertFalse([r.path for r in c.app.routes if "approve" in r.path])
        # The one POST, recheck, really re-runs verification through engine.check (which writes receipts).
        fake_engine = types.SimpleNamespace(check=mock.Mock(return_value={"ok": True, "rechecked": 3}))
        with mock.patch.object(ui_server.Console, "_engine", return_value=fake_engine):
            r = c.post("/api/receipts/proj/demo/recheck", json={"sample": True}, headers=H)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json(), {"ok": True, "rechecked": 3})
            fake_engine.check.assert_called_once_with(proj, "demo", 3)
            fake_engine.check.reset_mock()
            self.assertEqual(c.post("/api/receipts/proj/demo/recheck", json={"sample": 5}, headers=H).status_code, 200)
            fake_engine.check.assert_called_once_with(proj, "demo", 5)
            fake_engine.check.reset_mock()
            c.post("/api/receipts/proj/demo/recheck", json={}, headers=H)
            fake_engine.check.assert_called_once_with(proj, "demo", None)
        with mock.patch.object(ui_server.Console, "_engine", return_value=None):
            self.assertEqual(c.post("/api/receipts/proj/demo/recheck", json={}, headers=H).status_code, 503)

    def test_ac_ui_console_12_suspicious_repo_requires_explicit_ack(self):
        from auto_skills_fetcher.trends.store import TrendScore, TrendStore

        # No registry at all: the plan works and reports no suspicious skills.
        c0 = self._client()
        etag0 = c0.get("/api/bundles", headers=H).headers["ETag"]
        r0 = c0.post("/api/bundles/plan", json={"name": "core", "skills": ["alpha", "delta"], "description": "",
                                                "etag": etag0}, headers=H)
        self.assertEqual(r0.status_code, 200, r0.text)
        self.assertEqual(r0.json()["suspicious"], [])

        reg = SkillRegistry(self.db)
        try:
            reg.upsert_skill(_record("alpha", "Write weekly reports for the lab", 80.0))
            reg.upsert_skill(_record("beta", "Summarise papers", 70.0))
            reg.upsert_skill(_record("delta", "Deploy things", 60.0, repo="evil/x"))
            # Same name in a suspicious and in a clean repo: the served (highest score) one is clean.
            reg.upsert_skill(_record("eps", "Plot charts", 40.0, repo="evil/x"))
            reg.upsert_skill(_record("eps", "Plot charts", 95.0, repo="good/y"))
            # A blocked row from a clean repo must not mask the suspicious row that is actually served.
            reg.upsert_skill(_record("zeta", "Lint code", 99.0, passed=False, repo="good/y"))
            reg.upsert_skill(_record("zeta", "Lint code", 30.0, repo="evil/x"))
        finally:
            reg.close()
        c = self._client()
        console = c.app.state.console

        def plan(skills, **extra):
            etag = c.get("/api/bundles", headers=H).headers["ETag"]
            return c.post("/api/bundles/plan", json={"name": "core", "skills": skills, "description": "core bundle",
                                                     "etag": etag, **extra}, headers=H)

        # No trend data yet: nothing is suspicious.
        r = plan(["alpha", "delta"])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["suspicious"], [])
        store = TrendStore(self.db)
        try:
            now = datetime(2026, 11, 30, tzinfo=timezone.utc)
            store.upsert_score(TrendScore("evil/x", 9.0, 9.0, ["hot", "suspicious"], "star 暴增但幾乎沒有 fork", {},
                                          scanned_at=now))
            store.upsert_score(TrendScore("a/b", 5.0, 1.0, ["hot"], "很熱", {}, scanned_at=now))
        finally:
            store.close()

        console.plans.clear()
        for ack in ({}, {"acknowledge_suspicious": False}, {"acknowledge_suspicious": "true"}):
            r = plan(["alpha", "delta"], **ack)
            self.assertEqual(r.status_code, 400, (ack, r.text))
            detail = r.json()["detail"]
            self.assertIn("⚠️ 此 repo 被標為可疑：star 暴增但幾乎沒有 fork", detail)
            self.assertIn("evil/x", detail)
            self.assertIn("delta", detail)
        self.assertEqual(console.plans, {}, "a refused plan must not be stored")
        self.assertEqual(plan(["alpha", "zeta"]).status_code, 400)

        ok = plan(["alpha", "delta"], acknowledge_suspicious=True)
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["suspicious"],
                         [{"skill": "delta", "repo": "evil/x", "reason": "star 暴增但幾乎沒有 fork"}])
        # Clean repos (even labeled hot) and same-name skills served from a clean repo need no ack.
        clean = plan(["alpha", "beta", "eps"])
        self.assertEqual(clean.status_code, 200, clean.text)
        self.assertEqual(clean.json()["suspicious"], [])
        # Applying the acknowledged plan works; afterwards delta is an existing member, not a new one.
        self.assertEqual(c.post("/api/bundles/apply", json={"plan_id": ok.json()["plan_id"]}, headers=H).status_code, 200)
        again = plan(["alpha", "delta"])
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json()["suspicious"], [])
        # A brand-new bundle with a suspicious skill is gated too.
        etag = c.get("/api/bundles", headers=H).headers["ETag"]
        r = c.post("/api/bundles/plan", json={"name": "fresh", "skills": ["zeta"], "description": "", "etag": etag},
                   headers=H)
        self.assertEqual(r.status_code, 400, r.text)

    def test_ac_ui_console_12_retained_pin_decides_the_served_source(self):
        from auto_skills_fetcher.trends.store import TrendScore, TrendStore

        reg = SkillRegistry(self.db)
        try:
            reg.upsert_skill(_record("alpha", "Write weekly reports for the lab", 80.0))
            # delta: the highest-scoring row is clean, but a retained pin selects the suspicious one.
            reg.upsert_skill(_record("delta", "Deploy things (clean)", 90.0, repo="good/y"))
            reg.upsert_skill(_record("delta", "Deploy things (evil)", 10.0, repo="evil/x"))
            # eps: the highest-scoring row is suspicious, but a pin selects the clean one.
            reg.upsert_skill(_record("eps", "Plot charts (evil)", 95.0, repo="evil/x"))
            reg.upsert_skill(_record("eps", "Plot charts (clean)", 40.0, repo="good/y"))
        finally:
            reg.close()
        con = sqlite3.connect(self.db)
        try:
            tree = {(n, r): h for n, r, h in con.execute("SELECT name, repo, tree_hash FROM skills")}
        finally:
            con.close()
        self.assertNotEqual(tree[("delta", "evil/x")], tree[("delta", "good/y")])
        self.bundles.write_text(
            "version: 1\nbundles:\n"
            "  core:\n    description: core bundle\n    skills: [alpha]\n"
            f"    pins:\n      delta: {tree[('delta', 'evil/x')]}\n"
            "  other:\n    description: other bundle\n    skills: [alpha]\n"
            f"    pins:\n      eps: {tree[('eps', 'good/y')]}\n",
            encoding="utf-8",
        )
        store = TrendStore(self.db)
        try:
            now = datetime(2026, 11, 30, tzinfo=timezone.utc)
            store.upsert_score(TrendScore("evil/x", 9.0, 9.0, ["suspicious"], "fake stars", {}, scanned_at=now))
        finally:
            store.close()
        c = self._client()
        console = c.app.state.console

        def plan(name, skills, **extra):
            etag = c.get("/api/bundles", headers=H).headers["ETag"]
            return c.post("/api/bundles/plan", json={"name": name, "skills": skills, "description": "",
                                                     "etag": etag, **extra}, headers=H)

        r = plan("core", ["alpha", "delta"])
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("⚠️ 此 repo 被標為可疑：fake stars", r.json()["detail"])
        self.assertIn("evil/x", r.json()["detail"])
        self.assertEqual(console.plans, {})
        ok = plan("core", ["alpha", "delta"], acknowledge_suspicious=True)
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["suspicious"], [{"skill": "delta", "repo": "evil/x", "reason": "fake stars"}])
        # The pin keeps serving the clean eps even though the top-scoring eps is suspicious.
        clean = plan("other", ["alpha", "eps"])
        self.assertEqual(clean.status_code, 200, clean.text)
        self.assertEqual(clean.json()["suspicious"], [])

    def test_ac_ui_console_13_expired_plan_is_purged_on_access(self):
        self._seed_registry()
        c = self._client()
        console = c.app.state.console
        etag = c.get("/api/bundles", headers=H).headers["ETag"]
        body = {"name": "core", "skills": ["alpha", "beta"], "description": "core bundle", "etag": etag}
        clock = [1_000_000.0]
        with mock.patch.object(ui_server, "time", types.SimpleNamespace(time=lambda: clock[0])):
            # Applying at exactly the TTL still works (expiry is strictly after the TTL).
            edge = c.post("/api/bundles/plan", json=body, headers=H).json()["plan_id"]
            clock[0] += ui_server.PLAN_TTL_SECONDS
            self.assertEqual(c.post("/api/bundles/apply", json={"plan_id": edge}, headers=H).status_code, 200)
            body["etag"] = c.get("/api/bundles", headers=H).headers["ETag"]
            pid = c.post("/api/bundles/plan", json=body, headers=H).json()["plan_id"]
            clock[0] += ui_server.PLAN_TTL_SECONDS + 1
            self.assertEqual(c.post("/api/bundles/apply", json={"plan_id": pid}, headers=H).status_code, 404)
            # Purged by the access itself, without needing a later new_plan() to prune it.
            self.assertNotIn(pid, console.plans)
            # A plan of the wrong kind is still not consumed.
            other = console.new_plan("agents", {"action": "uninstall"})
            self.assertEqual(c.post("/api/bundles/apply", json={"plan_id": other}, headers=H).status_code, 404)
            self.assertIn(other, console.plans)

    def test_ac_ui_console_14_logs_dir_symlinked_outside_project_is_refused(self):
        proj = self.root / "proj"
        (proj / ".verify").mkdir(parents=True)
        outside = self.root / "outside-logs"
        outside.mkdir()
        (outside / "secret.log").write_text("SECRET", encoding="utf-8")
        os.symlink(outside, proj / ".verify" / "logs")
        (self.home / "projects.json").write_text(json.dumps({"proj": str(proj)}), encoding="utf-8")
        c = self._client()
        for rel in ("secret.log", ".verify/logs/secret.log"):
            r = c.get("/api/logs", params={"project": "proj", "path": rel}, headers=H)
            self.assertIn(r.status_code, (400, 404), rel)
            self.assertNotIn("SECRET", r.text)
        # Same when the whole .verify directory is a symlink to somewhere else.
        proj2 = self.root / "proj2"
        proj2.mkdir()
        elsewhere = self.root / "elsewhere"
        (elsewhere / "logs").mkdir(parents=True)
        (elsewhere / "logs" / "x.log").write_text("SECRET2", encoding="utf-8")
        os.symlink(elsewhere, proj2 / ".verify")
        (self.home / "projects.json").write_text(json.dumps({"proj": str(proj), "proj2": str(proj2)}),
                                                 encoding="utf-8")
        r = c.get("/api/logs", params={"project": "proj2", "path": "x.log"}, headers=H)
        self.assertIn(r.status_code, (400, 404))
        self.assertNotIn("SECRET2", r.text)
        # A normal in-project logs dir still works (project path itself may be reached via a symlink).
        proj3 = self.root / "proj3"
        (proj3 / ".verify" / "logs").mkdir(parents=True)
        (proj3 / ".verify" / "logs" / "ok.log").write_text("FINE", encoding="utf-8")
        os.symlink(proj3, self.root / "proj3-link")
        (self.home / "projects.json").write_text(json.dumps({"p3": str(self.root / "proj3-link")}), encoding="utf-8")
        ok = c.get("/api/logs", params={"project": "p3", "path": "ok.log"}, headers=H)
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json(), "FINE")

    def test_ac_ui_console_15_radar_only_database_does_not_break_bundle_plan(self):
        from auto_skills_fetcher.trends.store import TrendScore, TrendStore

        # The radar can create the database before any sync: trend tables exist, `skills` does not.
        store = TrendStore(self.db)
        try:
            store.upsert_score(TrendScore("evil/x", 9.0, 9.0, ["suspicious"], "灌星", {},
                                          scanned_at=datetime(2026, 11, 30, tzinfo=timezone.utc)))
        finally:
            store.close()
        con = sqlite3.connect(self.db)
        try:
            self.assertIsNone(con.execute("SELECT 1 FROM sqlite_master WHERE name='skills'").fetchone())
        finally:
            con.close()
        c = self._client()
        etag = c.get("/api/bundles", headers=H).headers["ETag"]
        r = c.post("/api/bundles/plan", json={"name": "core", "skills": ["alpha", "delta"], "description": "",
                                              "etag": etag}, headers=H)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["suspicious"], [])

    def test_ac_ui_console_16_ipv6_bind_prints_bracketed_url(self):
        import contextlib
        import io
        from urllib.parse import urlsplit

        for host, shown, warn in (("::1", "::1", False), ("2001:db8::1", "2001:db8::1", True),
                                  ("::", "127.0.0.1", True)):
            out, err = io.StringIO(), io.StringIO()
            with mock.patch("uvicorn.run") as uv, mock.patch("threading.Timer") as timer, \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                ui_server.serve(host=host, port=8765, open_browser=True, db=self.db, packs_cfg=self.packs)
            self.assertEqual(uv.call_args.kwargs["host"], host)
            url = re.search(r"http://\S+", out.getvalue()).group(0)
            parts = urlsplit(url)
            self.assertEqual(parts.port, 8765, url)
            self.assertEqual(parts.hostname, shown, url)
            self.assertTrue(parts.query.startswith("t="), url)
            # The browser is opened with the same (valid) URL.
            self.assertEqual(timer.call_args.kwargs["args"], (url,))
            self.assertEqual(bool(err.getvalue()), warn, (host, err.getvalue()))

    # ------------------------------------------------------------------ trends

    def test_trends_top_and_scan(self):
        from auto_skills_fetcher.trends.store import TrendScore, TrendStore

        c = self._client()
        self.assertEqual(c.get("/api/trends", headers=H).json(), [])
        store = TrendStore(self.db)
        try:
            now = datetime(2026, 11, 30, tzinfo=timezone.utc)
            store.upsert_score(TrendScore("a/hot", 9.0, 1.0, ["hot"], "很熱", {"stars": 10}, scanned_at=now))
            store.upsert_score(TrendScore("b/rise", 2.0, 5.0, ["rising"], "上升", {}, scanned_at=now))
        finally:
            store.close()
        rows = c.get("/api/trends", headers=H).json()
        self.assertEqual([r["repo"] for r in rows], ["a/hot", "b/rise"])
        self.assertEqual(rows[0]["labels"], ["hot"])
        self.assertEqual(rows[0]["evidence"], {"stars": 10})
        self.assertTrue(rows[0]["scanned_at"].startswith("2026-11-30"))
        self.assertEqual([r["repo"] for r in c.get("/api/trends?label=rising", headers=H).json()], ["b/rise"])
        self.assertEqual(len(c.get("/api/trends?limit=1", headers=H).json()), 1)
        self.assertEqual(c.get("/api/trends?label=bogus", headers=H).status_code, 400)

        # radar not importable -> 503 with a message
        with mock.patch.dict(sys.modules, {"auto_skills_fetcher.trends.radar": None}):
            r = c.post("/api/trends/scan", json={}, headers=H)
        self.assertEqual(r.status_code, 503)
        self.assertTrue(r.json()["detail"])

        calls = []
        fake = types.ModuleType("auto_skills_fetcher.trends.radar")

        import threading

        started, release = threading.Event(), threading.Event()

        def scan(db_path, sources_cfg, *, http_get, budget, top_n=40):
            calls.append((db_path, top_n, http_get, budget))
            started.set()
            # Blocks until the test has seen the HTTP response: proves the scan runs in the background.
            if not release.wait(5):
                raise RuntimeError("scan was not released")
            return [TrendScore("a/hot", 9.0, 1.0, ["hot"], "很熱")]

        fake.scan = scan
        with mock.patch.dict(sys.modules, {"auto_skills_fetcher.trends.radar": fake}), \
                mock.patch.object(ui_server, "_trend_scan_deps", return_value=("HTTP", "BUDGET")):
            r = c.post("/api/trends/scan", json={"top_n": 7}, headers=H)
            self.assertEqual(r.status_code, 200, r.text)
            job_id = r.json()["job_id"]
            self.assertTrue(started.wait(5))
            self.assertEqual(c.get(f"/api/jobs/{job_id}", headers=H).json()["status"], "running")
            release.set()
            for _ in range(100):
                st = c.get(f"/api/jobs/{job_id}", headers=H).json()
                if st["status"] in ("done", "failed"):
                    break
                time.sleep(0.02)
        self.assertEqual(st["status"], "done", st)
        self.assertEqual(calls[0][1:], (7, "HTTP", "BUDGET"))
        self.assertIn("a/hot", st["log_tail"])
        self.assertEqual(c.get("/api/jobs/nope", headers=H).status_code, 404)


if __name__ == "__main__":
    unittest.main()
