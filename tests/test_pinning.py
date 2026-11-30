from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher import mcp_server, paths, pinning
from auto_skills_fetcher.models import SkillRecord
from auto_skills_fetcher.pack_manager import bundle_cache_dir
from auto_skills_fetcher.registry import SkillRegistry

PACKS_YAML = """version: 1
packs:
  demo:
    skills:
      - {name: good, repo: a/b, path: good/SKILL.md, url: u}
"""

BUNDLES_YAML = """version: 1
bundles:
  demo-bundle: {from_pack: demo, description: "demo"}
"""


def _record(raw: str, skill_id: str = "a/b:good/SKILL.md") -> SkillRecord:
    return SkillRecord(
        skill_id=skill_id, name="good", description="Good skill", domain="base", repo="a/b",
        path="good/SKILL.md", url="u", commit_sha="c1", content_hash=f"h-{raw}", raw_content=raw,
    )


class TreeHashTests(unittest.TestCase):
    def test_tree_hash_changes_when_reference_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            files = Path(tmp) / "files"
            (files / "references").mkdir(parents=True)
            ref = files / "references" / "a.md"
            ref.write_text("v1", encoding="utf-8")
            h1 = pinning.skill_tree_hash("# SKILL", files)
            self.assertEqual(h1, pinning.skill_tree_hash("# SKILL", files))  # deterministic
            ref.write_text("v2", encoding="utf-8")
            h2 = pinning.skill_tree_hash("# SKILL", files)
            self.assertNotEqual(h1, h2)
            # SKILL.md content also participates; missing dir is allowed.
            self.assertNotEqual(h2, pinning.skill_tree_hash("# OTHER", files))
            self.assertEqual(
                pinning.skill_tree_hash("# SKILL", Path(tmp) / "absent"),
                pinning.tree_hash_from_files("# SKILL", {}),
            )
            self.assertEqual(h2, pinning.tree_hash_from_files("# SKILL", {"references/a.md": b"v2"}))


class SkillpackHomeTests(unittest.TestCase):
    def test_skillpack_home_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"SKILLPACK_HOME": tmp}):
                self.assertEqual(paths.skillpack_home(), Path(tmp).resolve())
                self.assertEqual(paths.default_db(), Path(tmp).resolve() / "registry.sqlite")
                # No bundles.yaml in home -> falls back to repo config/bundles.yaml
                self.assertEqual(paths.default_bundles_cfg(), paths.PACKAGE_ROOT / "config" / "bundles.yaml")
                (Path(tmp) / "bundles.yaml").write_text(BUNDLES_YAML, encoding="utf-8")
                self.assertEqual(paths.default_bundles_cfg(), Path(tmp).resolve() / "bundles.yaml")

    def test_writable_bundles_cfg_seeds_home_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"SKILLPACK_HOME": tmp}):
                target = paths.writable_bundles_cfg()
                self.assertEqual(target, Path(tmp).resolve() / "bundles.yaml")
                self.assertTrue(target.is_file())


class PinningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.db = root / "registry.sqlite"
        self.packs = root / "packs.yaml"
        self.packs.write_text(PACKS_YAML, encoding="utf-8")
        self.bundles = root / "bundles.yaml"
        self.bundles.write_text(BUNDLES_YAML, encoding="utf-8")
        reg = SkillRegistry(self.db)
        try:
            pinning.store_skill(reg, self.db, _record("# V1"), {"references/a.md": b"ref v1"})
        finally:
            reg.close()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _served(self):
        bundles = mcp_server.load_bundles(self.bundles)
        with contextlib.redirect_stderr(io.StringIO()):
            skills = mcp_server.resolve_bundle_skills(
                bundles["demo-bundle"], mcp_server.load_yaml(self.packs), self.db
            )
        self.assertEqual(len(skills), 1)
        return skills[0], mcp_server.list_skills_impl(skills)[0]

    def test_pinned_skill_served_until_approved(self) -> None:
        pins = pinning.pin_bundle(self.bundles, "demo-bundle", mcp_server.load_yaml(self.packs), self.db)
        v1_hash = pins["good"]
        self.assertEqual(mcp_server.load_bundles(self.bundles)["demo-bundle"]["pins"], {"good": v1_hash})

        # A later sync brings a new version: it must be staged, not overwrite the pinned one.
        reg = SkillRegistry(self.db)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                outcome = pinning.store_skill(
                    reg, self.db, _record("# V2"), {"references/a.md": b"ref v2"},
                    pins=pinning.pinned_hashes(mcp_server.load_bundles(self.bundles)),
                )
            self.assertEqual(outcome, "pending")
            self.assertEqual(len(reg.list_pending_updates()), 1)
        finally:
            reg.close()

        skill, listed = self._served()
        self.assertEqual(skill.raw_content, "# V1")
        self.assertEqual(skill.tree_hash, v1_hash)
        self.assertEqual(
            mcp_server.read_skill_file_impl([skill], "good", "references/a.md"), "ref v1"
        )
        self.assertTrue(listed.get("pending_update"))

        new_hash = pinning.approve_skill(
            self.bundles, "demo-bundle", "good", mcp_server.load_yaml(self.packs), self.db
        )
        self.assertNotEqual(new_hash, v1_hash)
        skill, listed = self._served()
        self.assertEqual(skill.raw_content, "# V2")
        self.assertEqual(skill.tree_hash, new_hash)
        self.assertEqual(mcp_server.read_skill_file_impl([skill], "good", "references/a.md"), "ref v2")
        self.assertNotIn("pending_update", listed)
        self.assertEqual(mcp_server.load_bundles(self.bundles)["demo-bundle"]["pins"]["good"], new_hash)

    def test_pin_mismatch_serves_registry_version_with_warning(self) -> None:
        pinning.pin_bundle(self.bundles, "demo-bundle", mcp_server.load_yaml(self.packs), self.db)
        reg = SkillRegistry(self.db)
        try:  # unprotected overwrite (no pins passed) -> registry only has the new version
            pinning.store_skill(reg, self.db, _record("# V3"), {})
        finally:
            reg.close()
        bundles = mcp_server.load_bundles(self.bundles)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            skills = mcp_server.resolve_bundle_skills(
                bundles["demo-bundle"], mcp_server.load_yaml(self.packs), self.db
            )
        self.assertEqual(skills[0].raw_content, "# V3")
        self.assertTrue(mcp_server.list_skills_impl(skills)[0]["pending_update"])
        self.assertIn("pin", err.getvalue())

    def test_explicit_skills_bundle_and_create_delete(self) -> None:
        pinning.create_bundle(self.bundles, "mine", skills=["good"], description="d")
        bundles = mcp_server.load_bundles(self.bundles)
        self.assertEqual(bundles["mine"]["skills"], ["good"])
        with contextlib.redirect_stderr(io.StringIO()):
            skills = mcp_server.resolve_bundle_skills(bundles["mine"], mcp_server.load_yaml(self.packs), self.db)
        self.assertEqual([s.name for s in skills], ["good"])
        with self.assertRaises(ValueError):
            pinning.create_bundle(self.bundles, "mine", skills=["good"])
        pinning.delete_bundle(self.bundles, "mine")
        self.assertNotIn("mine", mcp_server.load_bundles(self.bundles))

    def test_registry_migrates_old_schema(self) -> None:
        import sqlite3

        old = Path(self.tmp.name) / "old.sqlite"
        con = sqlite3.connect(old)
        from auto_skills_fetcher import registry as registry_mod

        legacy_sql = "\n".join(
            line for line in registry_mod.SCHEMA_SQL.splitlines() if "tree_hash" not in line
        )
        legacy_sql = legacy_sql[: legacy_sql.index("CREATE TABLE IF NOT EXISTS pending_updates")]
        con.executescript(legacy_sql)
        self.assertNotIn("tree_hash", {r[1] for r in con.execute("PRAGMA table_info(skills)")})
        con.commit()
        con.close()
        reg = SkillRegistry(old)
        try:
            cols = {r[1] for r in reg.conn.execute("PRAGMA table_info(skills)")}
            self.assertIn("tree_hash", cols)
            tables = {r[0] for r in reg.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("pending_updates", tables)
        finally:
            reg.close()


if __name__ == "__main__":
    unittest.main()
