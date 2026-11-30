import asyncio
import contextlib
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path

from auto_skills_fetcher import mcp_server
from auto_skills_fetcher.pack_manager import bundle_cache_dir

PACKS_YAML = """version: 1
packs:
  demo:
    skills:
      - {name: good, repo: a/b, path: good/SKILL.md, url: u}
      - {name: blocked, repo: a/b, path: blocked/SKILL.md, url: u}
      - {name: missing, repo: a/b, path: missing/SKILL.md, url: u}
"""

BUNDLES_YAML = """version: 1
bundles:
  demo-bundle: {from_pack: demo, description: "demo"}
"""


class McpServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.db = root / "registry.sqlite"
        con = sqlite3.connect(self.db)
        con.execute(
            "CREATE TABLE skills (skill_id TEXT PRIMARY KEY, name TEXT, description TEXT,"
            " raw_content TEXT, security_passed INTEGER, score_total REAL)"
        )
        con.executemany(
            "INSERT INTO skills VALUES (?,?,?,?,?,?)",
            [
                ("a/b:good-low", "good", "low", "LOW", 1, 10.0),
                ("a/b:good", "good", "Good skill", "# GOOD", 1, 90.0),
                ("a/b:blocked", "blocked", "Bad", "# BAD", 0, 99.0),
            ],
        )
        con.commit()
        con.close()
        files = bundle_cache_dir(self.db, "a/b:good")
        (files / "references").mkdir(parents=True)
        (files / "references" / "a.md").write_text("REF A", encoding="utf-8")
        (root / "secret.txt").write_text("SECRET", encoding="utf-8")
        self.packs = root / "packs.yaml"
        self.packs.write_text(PACKS_YAML, encoding="utf-8")
        self.bundles = root / "bundles.yaml"
        self.bundles.write_text(BUNDLES_YAML, encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _skills(self):
        bundles = mcp_server.load_bundles(self.bundles)
        packs_cfg = mcp_server.load_yaml(self.packs)
        with contextlib.redirect_stderr(io.StringIO()):
            return mcp_server.resolve_bundle_skills(bundles["demo-bundle"], packs_cfg, self.db)

    def test_resolve_skips_blocked_and_missing(self):
        skills = self._skills()
        self.assertEqual([s.name for s in skills], ["good"])
        self.assertEqual(skills[0].skill_id, "a/b:good")
        self.assertEqual(skills[0].raw_content, "# GOOD")

    def test_list_and_load_skill(self):
        skills = self._skills()
        self.assertEqual(mcp_server.list_skills_impl(skills), [{"name": "good", "description": "Good skill"}])
        self.assertEqual(mcp_server.load_skill_impl(skills, "good"), "# GOOD")
        self.assertIn("not found", mcp_server.load_skill_impl(skills, "blocked"))
        server = mcp_server.build_server("demo-bundle", skills)
        tools = asyncio.run(server.list_tools())
        self.assertEqual({t.name for t in tools}, {"list_skills", "load_skill", "read_skill_file"})

    def test_read_skill_file_blocks_traversal(self):
        skills = self._skills()
        self.assertTrue(mcp_server.read_skill_file_impl(skills, "good", "../x").startswith("Error"))
        self.assertTrue(mcp_server.read_skill_file_impl(skills, "good", "/etc/passwd").startswith("Error"))
        self.assertTrue(
            mcp_server.read_skill_file_impl(skills, "good", "../../secret.txt").startswith("Error")
        )
        self.assertEqual(mcp_server.read_skill_file_impl(skills, "good", "references/a.md"), "REF A")

    def test_unknown_bundle_exits_nonzero(self):
        err = io.StringIO()
        out = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = mcp_server.main([
                "--bundle", "nope", "--db", str(self.db),
                "--packs-config", str(self.packs), "--bundles-config", str(self.bundles),
            ])
        self.assertEqual(code, 2)
        self.assertIn("demo-bundle", err.getvalue())
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
