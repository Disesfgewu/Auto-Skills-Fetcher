import json
import os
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


def _record(name: str, desc: str, score: float = 50.0, passed: bool = True) -> SkillRecord:
    raw = f"---\nname: {name}\ndescription: {desc}\n---\n# {name}\n"
    return SkillRecord(
        skill_id=f"a/b:{name}/SKILL.md", name=name, description=desc, domain="base", repo="a/b",
        path=f"{name}/SKILL.md", url=f"https://github.com/a/b/{name}", commit_sha="abc",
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

        def scan(db_path, sources_cfg, *, http_get, budget, top_n=40):
            calls.append((db_path, top_n, http_get, budget))
            return [TrendScore("a/hot", 9.0, 1.0, ["hot"], "很熱")]

        fake.scan = scan
        with mock.patch.dict(sys.modules, {"auto_skills_fetcher.trends.radar": fake}), \
                mock.patch.object(ui_server, "_trend_scan_deps", return_value=("HTTP", "BUDGET")):
            r = c.post("/api/trends/scan", json={"top_n": 7}, headers=H)
            self.assertEqual(r.status_code, 200, r.text)
            job_id = r.json()["job_id"]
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
