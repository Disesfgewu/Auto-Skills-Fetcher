import asyncio
import contextlib
import io
import sqlite3
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from auto_skills_fetcher import agent_mcp, config_schema, mcp_server, pack_manager, pinning
from auto_skills_fetcher.pack_manager import bundle_cache_dir
from auto_skills_fetcher.pinning import skill_tree_hash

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


# ---------------------------------------------------------------------------- schema property data
# Valid configs plus, for every field, values of every wrong type (and disallowed values).
WRONG_TYPES = ([], ["x"], {}, {"k": "v"}, 0, 7, 1.5, True, False, None, "", "text")


def _valid_packs() -> dict:
    return {
        "version": 1,
        "packs": {
            "base": {"skills": [{"name": "good", "repo": "a/b", "path": "good/SKILL.md", "url": "u"}]},
            "demo": {
                "description": "d", "domain": "academic", "update_policy": "pinned", "hysteresis_margin": 12.0,
                "extends": ["base"],
                "auto_expand": {"enabled": True, "allow_replace": False, "min_score": 75,
                                "max_skills": 30, "max_add_per_run": 0},
                "skills": [{"slot": "s:x", "name": "good", "repo": "a/b", "path": "g/SKILL.md", "url": "u",
                            "local_path": "l/SKILL.md", "description": "x", "extra": [1]}],
            },
        },
    }


def _valid_bundles() -> dict:
    return {
        "version": 1,
        "bundles": {
            "demo-bundle": {"from_pack": "demo", "description": "demo", "skills": ["good", {"name": "good"},
                            {"id": "a/b:good"}, {"name": "good", "id": "x"}], "pins": {"good": None}, "x": 1},
            "plain": {"skills": None, "pins": None, "from_pack": None, "description": None, "builtin": None},
            "verify": {"builtin": "verify"},
        },
    }


def _name(v) -> bool:
    return isinstance(v, str) and v != ""


def _is_num(v) -> bool:
    return type(v) in (int, float) and -10**6 <= v <= 10**6


# Finite but huge ints (float() of them overflows), out-of-range ints/floats, non-finite floats.
BAD_NUMBERS = [10**400, -10**400, 10**6 + 1, -10**6 - 1, 1e300, float("nan"), float("inf"), float("-inf")]


# (path into the doc, predicate for valid values, extra wrong values, word the message must name)
PACK_FIELDS = [
    (("version",), lambda v: type(v) is int, [], "version"),
    (("packs",), lambda v: isinstance(v, dict), [], "packs"),
    (("packs", "demo"), lambda v: isinstance(v, dict), [], "demo"),
    (("packs", "demo", "description"), lambda v: isinstance(v, str), [], "description"),
    (("packs", "demo", "domain"), lambda v: isinstance(v, str), [], "domain"),
    (("packs", "demo", "update_policy"), lambda v: False, ["Pinned", "latest"], "update_policy"),
    (("packs", "demo", "hysteresis_margin"), _is_num, BAD_NUMBERS, "hysteresis_margin"),
    (("packs", "demo", "extends"), lambda v: v in ([],), [[1], [None], [["base"]], ["nope"], [True]], "extends"),
    (("packs", "demo", "auto_expand"), lambda v: isinstance(v, dict), [], "auto_expand"),
    (("packs", "demo", "auto_expand", "enabled"), lambda v: isinstance(v, bool), ["yes"], "enabled"),
    (("packs", "demo", "auto_expand", "allow_replace"), lambda v: isinstance(v, bool), [], "allow_replace"),
    (("packs", "demo", "auto_expand", "min_score"), _is_num, BAD_NUMBERS, "min_score"),
    (("packs", "demo", "auto_expand", "max_skills"), lambda v: type(v) is int, [-1, *BAD_NUMBERS], "max_skills"),
    (("packs", "demo", "auto_expand", "max_add_per_run"), lambda v: type(v) is int, [-1, *BAD_NUMBERS],
     "max_add_per_run"),
    (("packs", "demo", "skills"), lambda v: v in ([],), [], "skill"),
    (("packs", "demo", "skills", 0), lambda v: False, [], "skill"),
    (("packs", "demo", "skills", 0, "name"), lambda v: isinstance(v, str) and v != "", [], "name"),
    *[(("packs", "demo", "skills", 0, k), lambda v: isinstance(v, str), [], k)
      for k in ("slot", "repo", "path", "url", "local_path", "description")],
]
BUNDLE_FIELDS = [
    (("version",), lambda v: type(v) is int, [], "version"),
    (("bundles",), lambda v: isinstance(v, dict) or v is None, [], "bundles"),
    (("bundles", "demo-bundle"), lambda v: isinstance(v, dict), [], "demo-bundle"),
    *[(("bundles", "demo-bundle", k), lambda v: isinstance(v, str) or v is None, [], k)
      for k in ("description", "from_pack", "builtin")],
    (("bundles", "demo-bundle", "skills"), lambda v: v is None or (isinstance(v, list) and all(_name(i) for i in v)),
     [], "skill"),
    (("bundles", "demo-bundle", "skills", 0), lambda v: isinstance(v, str) and v != "",
     [{"k": "v"}, {"name": 1}, {"id": []}, {"name": "", "id": "x"}, {"name": "x", "id": 3}, {"id": None}], "skill #1"),
    (("bundles", "demo-bundle", "pins"), lambda v: isinstance(v, dict) or v is None, [], "pins"),
    (("bundles", "demo-bundle", "pins", "good"), lambda v: isinstance(v, str) or v is None, [], "pins"),
]
# Wrong-typed names (mapping keys): (path to the mapping, word the message must name).
PACK_NAME_KEYS = [(("packs",), "pack names")]
BUNDLE_NAME_KEYS = [(("bundles",), "bundle names"), (("bundles", "demo-bundle", "pins"), "pins")]
WRONG_KEYS = (1, 1.5, True, None, "")


def _set(doc, path, value) -> None:
    for key in path[:-1]:
        doc = doc[key]
    doc[path[-1]] = value


def wrong_configs(valid, fields, name_keys):
    """Yield (label, doc, word) for every wrong value of every field and every wrong name."""
    for path, ok, extra, word in fields:
        for value in [*WRONG_TYPES, *extra]:
            if ok(value):
                continue
            doc = valid()
            _set(doc, path, value)
            yield f"{'.'.join(map(str, path))}={value!r}", doc, word
    for path, word in name_keys:
        for key in WRONG_KEYS:
            doc = valid()
            target = doc
            for p in path:
                target = target[p]
            target[key] = next(iter(target.values()))
            yield f"{'.'.join(path)} key {key!r}", doc, word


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

    def _main(self, bundle: str, **over: str) -> tuple[int, str, str]:
        args = {"--db": str(self.db), "--packs-config": str(self.packs), "--bundles-config": str(self.bundles)}
        args.update({f"--{k.replace('_', '-')}": v for k, v in over.items()})
        argv = ["--bundle", bundle] + [x for kv in args.items() for x in kv]
        err, out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = mcp_server.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_skill_without_disk_cache_is_served_from_registry(self):
        # AC-1: content comes from registry raw_content; only read_skill_file needs the cache.
        con = sqlite3.connect(self.db)
        con.execute("INSERT INTO skills VALUES (?,?,?,?,?,?)", ("a/b:gone", "gone", "Gone", "# GONE", 1, 50.0))
        con.commit()
        con.close()
        self.assertFalse(bundle_cache_dir(self.db, "a/b:gone").exists())
        with contextlib.redirect_stderr(io.StringIO()):
            skills = mcp_server.resolve_bundle_skills({"skills": ["gone", "blocked", "good"]}, {}, self.db)
        self.assertEqual([s.name for s in skills], ["gone", "good"])
        self.assertEqual(mcp_server.load_skill_impl(skills, "gone"), "# GONE")
        self.assertEqual(skills[0].tree_hash, skill_tree_hash("# GONE", bundle_cache_dir(self.db, "a/b:gone")))
        self.assertEqual(
            mcp_server.read_skill_file_impl(skills, "gone", "references/a.md"),
            "Error: file 'references/a.md' not found for skill 'gone'",
        )

    def test_resolve_logs_skipped_skills_to_stderr(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            mcp_server.resolve_bundle_skills({"skills": ["missing"]}, {}, self.db)
        self.assertIn("[skillpack-mcp] warning: skill 'missing' not in registry or failed security scan", err.getvalue())

    def test_bundle_skill_names_sources(self):
        packs_cfg = mcp_server.load_yaml(self.packs)
        bundle = {"from_pack": "demo", "skills": [{"id": "x"}, {"name": "y", "id": "ignored"}, "good", {}, None]}
        self.assertEqual(mcp_server.bundle_skill_names(bundle, packs_cfg), ["good", "blocked", "missing", "x", "y"])
        self.assertEqual(mcp_server.bundle_skill_names({"builtin": "verify", "skills": ["good"]}, packs_cfg), [])
        self.assertIs(mcp_server.is_builtin({"builtin": "verify"}), True)
        self.assertIs(mcp_server.is_builtin({}), False)
        self.assertIs(mcp_server.is_builtin("verify"), False)
        self.assertEqual(mcp_server.resolve_bundle_skills({"builtin": "verify"}, packs_cfg, self.db), [])

    def test_load_bundles_adds_builtin_verify(self):
        bundles = mcp_server.load_bundles(self.bundles)
        self.assertEqual(set(bundles), {"demo-bundle", "verify"})
        self.assertTrue(mcp_server.is_builtin(bundles["verify"]))
        empty = Path(self.tmp.name) / "empty.yaml"
        empty.write_text("", encoding="utf-8")
        self.assertEqual(mcp_server.load_yaml(empty), {})
        self.assertEqual(set(mcp_server.load_bundles(empty)), {"verify"})

    def test_default_path_prefers_cwd_then_package_root(self):
        old = os.getcwd()
        os.chdir(self.tmp.name)
        try:
            self.assertEqual(mcp_server._default_path("packs.yaml"), self.packs.resolve())
            self.assertEqual(
                mcp_server._default_path("config/none.yaml"), mcp_server.PACKAGE_ROOT / "config/none.yaml"
            )
        finally:
            os.chdir(old)

    def _add_tree_and_pending(self) -> None:
        con = sqlite3.connect(self.db)
        con.execute("ALTER TABLE skills ADD COLUMN tree_hash TEXT")
        con.execute("UPDATE skills SET tree_hash = 'h-' || skill_id")
        con.execute("CREATE TABLE pending_updates (skill_name TEXT, skill_id TEXT)")
        con.execute("INSERT INTO pending_updates VALUES ('good', 'a/b:good')")
        con.commit()
        con.close()

    def test_pinned_skill_serves_matching_version(self):
        self._add_tree_and_pending()
        packs_cfg = mcp_server.load_yaml(self.packs)
        bundle = {"from_pack": "demo", "pins": {"good": "h-a/b:good-low"}}
        with contextlib.redirect_stderr(io.StringIO()):
            skills = mcp_server.resolve_bundle_skills(bundle, packs_cfg, self.db)
        self.assertEqual([(s.skill_id, s.tree_hash) for s in skills], [("a/b:good-low", "h-a/b:good-low")])
        self.assertEqual(skills[0].raw_content, "LOW")
        self.assertIs(skills[0].pending_update, True)  # a pending update is staged for 'good'
        self.assertEqual(
            mcp_server.list_skills_impl(skills), [{"name": "good", "description": "low", "pending_update": True}]
        )

    def test_unpinned_or_unstaged_skill_has_no_pending_flag(self):
        self._add_tree_and_pending()
        with contextlib.redirect_stderr(io.StringIO()):
            skills = mcp_server.resolve_bundle_skills({"skills": ["good"], "pins": {"good": ""}}, {}, self.db)
        self.assertEqual((skills[0].skill_id, skills[0].tree_hash), ("a/b:good", "h-a/b:good"))
        self.assertIs(skills[0].pending_update, False)
        self.assertEqual(mcp_server.list_skills_impl(skills), [{"name": "good", "description": "Good skill"}])

    def test_pinned_skill_with_other_version_warns_and_flags(self):
        self._add_tree_and_pending()
        con = sqlite3.connect(self.db)
        con.execute("UPDATE skills SET tree_hash = 'fedcba9876543210ZZ' WHERE skill_id = 'a/b:good'")
        con.commit()
        con.close()
        err = io.StringIO()
        pin = "0123456789abcdefXYZ"
        with contextlib.redirect_stderr(err):
            skills = mcp_server.resolve_bundle_skills({"skills": ["good"], "pins": {"good": pin}}, {}, self.db)
        self.assertEqual(skills[0].skill_id, "a/b:good")
        self.assertIs(skills[0].pending_update, True)
        self.assertIn("pinned to 0123456789ab but the registry only has fedcba987654; serving", err.getvalue())

    def test_complete_unicode_content_and_exact_lookup(self):
        # Adapted from Codex proposal (AC-2): no truncation/rewrite, exact-name lookup, exactly three tools.
        raw = "---\nname: good\n---\n# 完整內容\n" + ("保留空白與換行  \n" * 1000) + "\nEND\n"
        skills = [mcp_server.BundleSkill("good", "多行描述\nsecond line", "a/b:good", raw, Path("."))]
        self.assertEqual(mcp_server.list_skills_impl(skills), [{"name": "good", "description": "多行描述\nsecond line"}])
        self.assertEqual(mcp_server.load_skill_impl(skills, "good"), raw)
        for name in ("blocked", "GOOD", "", "good-extra"):
            with self.subTest(name=name):
                self.assertEqual(
                    mcp_server.load_skill_impl(skills, name), f"Error: skill '{name}' not found in this bundle"
                )
        tools = asyncio.run(mcp_server.build_server("bundle", skills).list_tools())
        self.assertEqual(sorted(t.name for t in tools), ["list_skills", "load_skill", "read_skill_file"])

    def test_server_tools_and_resource_return_content(self):
        skills = self._skills()
        server = mcp_server.build_server("demo-bundle", skills)

        def call(tool, **kw):
            return asyncio.run(server.call_tool(tool, kw)).structured_content["result"]

        self.assertEqual(call("list_skills"), [{"name": "good", "description": "Good skill"}])
        self.assertEqual(call("load_skill", name="good"), "# GOOD")
        self.assertEqual(call("read_skill_file", name="good", path="references/a.md"), "REF A")
        contents = list(asyncio.run(server.read_resource("skill://good/SKILL.md")))
        self.assertEqual([c.content for c in contents], ["# GOOD"])

    def test_read_skill_file_errors(self):
        skills = self._skills()
        files = skills[0].files_dir
        self.assertEqual(
            mcp_server.read_skill_file_impl(skills, "nope", "references/a.md"),
            "Error: skill 'nope' not found in this bundle",
        )
        rel_err = "Error: path must be relative to the skill bundle and must not contain '..'"
        for bad in ("", "/etc/passwd", "../x", "references/../a.md"):
            with self.subTest(path=bad):
                self.assertEqual(mcp_server.read_skill_file_impl(skills, "good", bad), rel_err)
        self.assertEqual(mcp_server.read_skill_file_impl(skills, "good", "."), "Error: path escapes the skill bundle")
        self.assertEqual(
            mcp_server.read_skill_file_impl(skills, "good", "references/none.md"),
            "Error: file 'references/none.md' not found for skill 'good'",
        )
        (files / "exact.txt").write_bytes(b"x" * mcp_server.MAX_FILE_BYTES)
        self.assertEqual(len(mcp_server.read_skill_file_impl(skills, "good", "exact.txt")), mcp_server.MAX_FILE_BYTES)
        (files / "big.txt").write_bytes(b"x" * (mcp_server.MAX_FILE_BYTES + 1))
        self.assertEqual(
            mcp_server.read_skill_file_impl(skills, "good", "big.txt"),
            f"Error: file 'big.txt' too large ({mcp_server.MAX_FILE_BYTES + 1} bytes)",
        )
        (files / "bin.dat").write_bytes(b"\xff\xfe\x00")
        self.assertEqual(
            mcp_server.read_skill_file_impl(skills, "good", "bin.dat"), "Error: file 'bin.dat' is not UTF-8 text"
        )

    def test_read_skill_file_blocks_existing_secret_and_symlink_escape(self):
        # Adapted from Codex proposal (AC-3): every escape targets a real file.
        root = Path(self.tmp.name)
        secret = root / "secret.txt"
        base = root / "skill"
        (base / "references").mkdir(parents=True)
        (base / "references" / "ok.md").write_text("ALLOWED", encoding="utf-8")
        (base / "leak").symlink_to(secret)
        skills = [mcp_server.BundleSkill("good", "d", "id", "# GOOD", base)]
        for path in ("../secret.txt", "references/../../secret.txt", str(secret), "leak", "", "."):
            with self.subTest(path=path):
                result = mcp_server.read_skill_file_impl(skills, "good", path)
                self.assertTrue(result.startswith("Error"), result)
                self.assertNotIn("SECRET", result)
        self.assertEqual(
            mcp_server.read_skill_file_impl(skills, "good", "leak"), "Error: path escapes the skill bundle"
        )
        self.assertEqual(mcp_server.read_skill_file_impl(skills, "good", "references/ok.md"), "ALLOWED")

    def test_unknown_bundle_real_process_exit_and_clean_stdout(self):
        # Adapted from Codex proposal (AC-4): real process, nonexistent db/packs must not matter.
        root = Path(self.tmp.name)
        bundles = root / "ab.yaml"
        bundles.write_text("bundles:\n  alpha: {skills: []}\n  omega: {skills: []}\n", encoding="utf-8")
        env = dict(os.environ, PYTHONPATH=str(Path(mcp_server.__file__).resolve().parents[1]))
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "auto_skills_fetcher.mcp_server", "--bundle", "absent",
             "--bundles-config", str(bundles), "--db", str(root / "none.sqlite"),
             "--packs-config", str(root / "none.yaml")],
            cwd=root, env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("error: unknown bundle 'absent'. Available bundles: alpha, omega, verify", proc.stderr)

    def test_main_requires_bundle_argument(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            mcp_server.main([])
        self.assertEqual(ctx.exception.code, 2)

    def test_main_error_exits(self):
        root = Path(self.tmp.name)
        code, out, err = self._main("demo-bundle", bundles_config=str(root / "nope.yaml"))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("error: cannot read bundles config", err)
        broken = root / "broken.yaml"
        broken.write_text("bundles: [", encoding="utf-8")
        code, out, err = self._main("demo-bundle", bundles_config=str(broken))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("error: cannot read bundles config", err)
        broken.write_text("- a\n- b\n", encoding="utf-8")  # valid YAML, not a mapping
        code, out, err = self._main("demo-bundle", bundles_config=str(broken))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("error: cannot read bundles config", err)
        broken.write_text("bundles: [a, b]\n", encoding="utf-8")  # 'bundles' is not a mapping
        code, out, err = self._main("demo-bundle", bundles_config=str(broken))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("expected a mapping with a 'bundles' mapping", err)
        broken.write_text("packs: [", encoding="utf-8")
        code, out, err = self._main("demo-bundle", packs_config=str(broken))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("error: cannot resolve bundle 'demo-bundle'", err)
        for entry in ("invalid", "{pins: [a]}", "{skills: good}", "{from_pack: [x]}"):
            with self.subTest(entry=entry):
                broken.write_text(f"bundles:\n  demo: {entry}\n", encoding="utf-8")
                code, out, err = self._main("demo", bundles_config=str(broken))
                self.assertEqual((code, out), (2, ""))
                self.assertIn("error: invalid bundle 'demo'", err)
        code, out, err = self._main("demo-bundle", db=str(root / "none.sqlite"))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("error: registry not found at", err)
        code, out, err = self._main("demo-bundle", packs_config=str(root / "none.yaml"))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("error: cannot resolve bundle 'demo-bundle'", err)
        # Structurally wrong packs config (valid YAML) must be reported, not crash.
        bad_packs = root / "bad_packs.yaml"
        for raw, why in (
            ("- x\n", "packs config must be a mapping"),
            ("packs: [x]\n", "'packs' must be a mapping"),
            ("packs:\n  demo: invalid\n", "pack 'demo' must be a mapping"),
            ("packs:\n  demo: {skills: good}\n", "pack 'demo': 'skills' must be a list"),
            ("packs:\n  demo: {skills: [good]}\n", "pack 'demo': skill entries must be mappings"),
            ("packs:\n  demo: {extends: base, skills: []}\n", "pack 'demo': 'extends' must be a list"),
            ("packs:\n  demo: {extends: [base]}\n  base: [x]\n", "pack 'base' must be a mapping"),
            ("packs:\n  demo: {extends: [[x]]}\n", "pack 'demo': 'extends' must be a list of pack names"),
            ("packs:\n", "'packs' must be a mapping"),
            ("packs:\n  demo: {skills: null}\n", "pack 'demo': 'skills' must be a list"),
            ("packs:\n  demo: {extends: null}\n", "pack 'demo': 'extends' must be a list"),
        ):
            with self.subTest(packs=raw):
                bad_packs.write_text(raw, encoding="utf-8")
                code, out, err = self._main("demo-bundle", packs_config=str(bad_packs))
                self.assertEqual((code, out), (2, ""))
                self.assertIn("error: cannot resolve bundle 'demo-bundle'", err)
                self.assertIn(why, err)
        # A well-formed cyclic / unknown chain is still reported (not a crash).
        bad_packs.write_text("packs:\n  demo: {extends: [demo]}\n", encoding="utf-8")
        code, out, err = self._main("demo-bundle", packs_config=str(bad_packs))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("error: cannot resolve bundle 'demo-bundle'", err)

    def test_main_builtin_bundle_dispatch(self):
        with mock.patch("auto_skills_fetcher.verify.mcp_verify.main", return_value=7) as verify_main:
            code, out, _err = self._main("verify")
        self.assertEqual((code, out), (7, ""))
        verify_main.assert_called_once_with([])
        self.bundles.write_text("bundles:\n  odd: {builtin: nope}\n", encoding="utf-8")
        with mock.patch("auto_skills_fetcher.verify.mcp_verify.main", return_value=7) as verify_main:
            code, out, err = self._main("odd")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("error: unknown builtin for bundle 'odd'", err)
        verify_main.assert_not_called()

    def test_main_serves_bundle(self):
        fake = mock.Mock()
        with mock.patch.object(mcp_server, "build_server", return_value=fake) as build:
            code, out, err = self._main("demo-bundle")
        self.assertEqual((code, out), (0, ""))
        fake.run.assert_called_once_with()
        name, skills = build.call_args.args
        self.assertEqual((name, [s.name for s in skills]), ("demo-bundle", ["good"]))
        self.assertIn("serving bundle 'demo-bundle' with 1 skills over stdio", err)

    def test_ac_mcp_server_58_wrong_config_structures_exit_2(self):
        root = Path(self.tmp.name)
        cfg = root / "b.yaml"
        # Only an empty document / null means "empty"; other YAML values are returned as-is.
        for raw, value in (("", {}), ("~\n", {}), ("null\n", {}), ("[]\n", []), ("false\n", False), ("0\n", 0)):
            with self.subTest(raw=raw):
                cfg.write_text(raw, encoding="utf-8")
                self.assertEqual(mcp_server.load_yaml(cfg), value)
                self.assertIs(type(mcp_server.load_yaml(cfg)), type(value))
        for raw in ("bundles:\n", "bundles: ~\n", "version: 1\n", "~\n"):
            with self.subTest(raw=raw):
                cfg.write_text(raw, encoding="utf-8")
                self.assertEqual(set(mcp_server.load_bundles(cfg)), {"verify"})
        # Wrong structures never fall back to an empty config (or launch the builtin verify server).
        for raw in ("[]\n", "false\n", "0\n", "'text'\n", "bundles: []\n", "bundles: false\n", "bundles: 0\n",
                    "bundles: ''\n"):
            with self.subTest(raw=raw):
                cfg.write_text(raw, encoding="utf-8")
                with self.assertRaises(ValueError):
                    mcp_server.load_bundles(cfg)
                with mock.patch("auto_skills_fetcher.verify.mcp_verify.main", return_value=0) as verify_main:
                    code, out, err = self._main("verify", bundles_config=str(cfg))
                self.assertEqual((code, out), (2, ""))
                self.assertIn("error: cannot read bundles config", err)
                self.assertIn("expected a mapping with a 'bundles' mapping", err)
                verify_main.assert_not_called()
        # The packs config must be a mapping even for a bundle without from_pack.
        cfg.write_text("bundles:\n  plain: {skills: [good]}\n", encoding="utf-8")
        packs = root / "p.yaml"
        for raw in ("[]\n", "false\n", "0\n", "packs: []\n", "packs: false\n"):
            with self.subTest(packs=raw):
                packs.write_text(raw, encoding="utf-8")
                with mock.patch.object(mcp_server, "build_server") as build:
                    code, out, err = self._main("plain", bundles_config=str(cfg), packs_config=str(packs))
                self.assertEqual((code, out), (2, ""))
                self.assertIn("error: cannot resolve bundle 'plain'", err)
                self.assertIn("must be a mapping", err)
                build.assert_not_called()
        for raw in ("", "~\n", "packs: {}\n"):
            with self.subTest(packs=raw):
                packs.write_text(raw, encoding="utf-8")
                fake = mock.Mock()
                with mock.patch.object(mcp_server, "build_server", return_value=fake) as build:
                    code, out, err = self._main("plain", bundles_config=str(cfg), packs_config=str(packs))
                self.assertEqual((code, out), (0, ""), err)
                self.assertEqual([s.name for s in build.call_args.args[1]], ["good"])


    def _main_no_crash(self, bundle: str, **over: str) -> tuple[int, str, str]:
        try:
            return self._main(bundle, **over)
        except Exception as exc:  # noqa: BLE001 - an escaping exception is the bug under test
            self.fail(f"main raised {type(exc).__name__}: {exc}")

    def test_ac_mcp_server_62_schema_wrong_types_exit_2(self):
        root = Path(self.tmp.name)
        packs, bundles = root / "p.yaml", root / "b.yaml"
        # The valid configs serve normally (so every failure below is caused by the one wrong field).
        packs.write_text(yaml.safe_dump(_valid_packs()), encoding="utf-8")
        bundles.write_text(yaml.safe_dump(_valid_bundles()), encoding="utf-8")
        for name in ("demo-bundle", "plain"):
            with mock.patch.object(mcp_server, "build_server") as build:
                code, out, err = self._main(name, packs_config=str(packs), bundles_config=str(bundles))
            self.assertEqual((code, out), (0, ""), err)
            build.assert_called_once()
        cases = [("packs", label, doc, word) for label, doc, word in wrong_configs(_valid_packs, PACK_FIELDS,
                                                                                     PACK_NAME_KEYS)]
        cases += [("bundles", label, doc, word) for label, doc, word in wrong_configs(_valid_bundles, BUNDLE_FIELDS,
                                                                                        BUNDLE_NAME_KEYS)]
        self.assertGreater(len(cases), 300)
        # Every bad config x a registry bundle and the builtin bundle: all configs are validated
        # before any branch, so neither the registry server nor the builtin verify server starts.
        with mock.patch("auto_skills_fetcher.verify.mcp_verify.main", return_value=5) as verify:
            code, out, err = self._main_no_crash("verify", packs_config=str(packs), bundles_config=str(bundles))
        self.assertEqual((code, out), (5, ""), err)
        verify.assert_called_once_with([])
        for which, label, doc, word in cases:
            for chosen in ("demo-bundle", "verify"):
                with self.subTest(config=which, field=label, bundle=chosen):
                    target = packs if which == "packs" else bundles
                    packs.write_text(yaml.safe_dump(_valid_packs()), encoding="utf-8")
                    bundles.write_text(yaml.safe_dump(_valid_bundles()), encoding="utf-8")
                    target.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")
                    with mock.patch.object(mcp_server, "build_server") as build, \
                            mock.patch("auto_skills_fetcher.verify.mcp_verify.main", return_value=0) as verify:
                        code, out, err = self._main_no_crash(chosen, packs_config=str(packs),
                                                             bundles_config=str(bundles))
                    self.assertEqual((code, out), (2, ""), err)
                    self.assertTrue(err.startswith("[skillpack-mcp] error: "), err)
                    self.assertIn(word, err)
                    self.assertNotIn("Traceback", err)
                    self.assertNotIn("serving bundle", err)
                    build.assert_not_called()
                    verify.assert_not_called()
        bundles.write_text(yaml.safe_dump(_valid_bundles()), encoding="utf-8")
        # A packs config that exists but cannot be read (a directory) is an error for the builtin too.
        with mock.patch("auto_skills_fetcher.verify.mcp_verify.main", return_value=0) as verify:
            code, out, err = self._main_no_crash("verify", packs_config=str(root), bundles_config=str(bundles))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("error: cannot resolve bundle 'verify'", err)
        verify.assert_not_called()
        # A missing packs config only matters to registry bundles: the builtin server still starts.
        packs.write_text(yaml.safe_dump(_valid_packs()), encoding="utf-8")
        bundles.write_text(yaml.safe_dump(_valid_bundles()), encoding="utf-8")
        with mock.patch("auto_skills_fetcher.verify.mcp_verify.main", return_value=0) as verify:
            code, out, err = self._main_no_crash("verify", packs_config=str(root / "none.yaml"),
                                                 bundles_config=str(bundles))
        self.assertEqual((code, out), (0, ""), err)
        verify.assert_called_once_with([])
        with mock.patch.object(mcp_server, "build_server") as build:
            code, out, err = self._main_no_crash("demo-bundle", packs_config=str(root / "none.yaml"),
                                                 bundles_config=str(bundles))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("error: cannot resolve bundle 'demo-bundle'", err)
        self.assertIn("none.yaml", err)
        build.assert_not_called()
        # Messages name the YAML type of the wrong value (a mapping is named "mapping").
        doc = _valid_bundles()
        doc["bundles"]["demo-bundle"]["skills"] = {"a": 1}
        bundles.write_text(yaml.safe_dump(doc), encoding="utf-8")
        self.assertIn("'skills' must be a list (got mapping)", self._main_no_crash("demo-bundle", bundles_config=str(bundles))[2])
        for value, kind in ((None, "null"), (True, "bool"), ([], "list"), (7, "int"), (1.5, "float"), ("t", "str")):
            doc = _valid_bundles()
            doc["bundles"]["demo-bundle"] = value
            bundles.write_text(yaml.safe_dump(doc), encoding="utf-8")
            err = self._main_no_crash("demo-bundle", bundles_config=str(bundles))[2]
            self.assertIn(f"error: invalid bundle 'demo-bundle': entry must be a mapping (got {kind})", err)
        # Any broken bundle stops every bundle (the whole config is validated before use), builtin too.
        doc = _valid_bundles()
        doc["bundles"]["plain"]["pins"] = ["x"]
        bundles.write_text(yaml.safe_dump(doc), encoding="utf-8")
        with mock.patch("auto_skills_fetcher.verify.mcp_verify.main", return_value=0) as verify:
            code, out, err = self._main_no_crash("verify", bundles_config=str(bundles))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("error: invalid bundle 'plain': 'pins' must be a mapping (got list)", err)
        verify.assert_not_called()
        # The reported case, as a real process: a skill entry whose name is a list -> exit 2, no traceback.
        packs.write_text("packs:\n  demo:\n    skills:\n      - {name: [x], slot: {a: 1}}\n", encoding="utf-8")
        bundles.write_text(BUNDLES_YAML, encoding="utf-8")
        env = {**os.environ, "PYTHONPATH": str(Path(mcp_server.__file__).resolve().parents[1])}
        proc = subprocess.run(
            [sys.executable, "-m", "auto_skills_fetcher.mcp_server", "--bundle", "demo-bundle", "--db", str(self.db),
             "--packs-config", str(packs), "--bundles-config", str(bundles)],
            capture_output=True, text=True, env=env, timeout=60,
        )
        self.assertEqual((proc.returncode, proc.stdout), (2, ""))
        self.assertIn("pack 'demo': skill #1: 'name' must be a non-empty string (got list)", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_ac_mcp_server_63_pack_manager_and_pinning_validate_before_use(self):
        root = Path(self.tmp.name)
        cfg = root / "c.yaml"
        # One shared YAML reader: absurd nesting (RecursionError), syntax errors, non-UTF-8 and other
        # read errors become ConfigReadError (a ValueError and a YAMLError) at every reader; a missing
        # file stays FileNotFoundError. load_pinned_hashes then pins nothing and sync continues.
        deep = root / "deep.yaml"
        deep.write_text("bundles: " + "[" * 5000 + "]" * 5000 + "\n", encoding="utf-8")
        broken = root / "broken.yaml"
        broken.write_text("a: [\n", encoding="utf-8")
        latin = root / "latin.yaml"
        latin.write_bytes(b"a: \xff\n")
        readers = {
            "load_yaml_file": config_schema.load_yaml_file,
            "mcp_server.load_yaml": mcp_server.load_yaml,
            "mcp_server.load_bundles": mcp_server.load_bundles,
            "load_yaml_config": pack_manager.load_yaml_config,
            "load_bundles_doc": pinning.load_bundles_doc,
        }
        outcome = {}
        for label, reader in readers.items():
            for bad in (deep, broken, latin, root):  # root: a directory
                try:
                    reader(bad)
                    outcome[(label, bad.name)] = "no error"
                except config_schema.ConfigReadError as exc:
                    outcome[(label, bad.name)] = "ConfigReadError" if str(bad) in str(exc) else str(exc)
                except Exception as exc:  # noqa: BLE001 - the bug under test
                    outcome[(label, bad.name)] = f"{type(exc).__name__} escaped"
        self.assertEqual(set(outcome.values()), {"ConfigReadError"}, outcome)
        self.assertTrue(issubclass(config_schema.ConfigReadError, ValueError))
        self.assertTrue(issubclass(config_schema.ConfigReadError, yaml.YAMLError))
        with self.assertRaises(config_schema.ConfigReadError) as cm:
            config_schema.load_yaml_file(deep)
        self.assertEqual(str(cm.exception), f"{deep}: cannot read YAML (YAML nested too deeply)")
        self.assertEqual({str(p): pinning.load_pinned_hashes(p) for p in (deep, broken, latin)},
                         {str(p): {} for p in (deep, broken, latin)})
        self.assertIsNone(agent_mcp.builtin_module("verify", deep))
        self.assertIsNone(agent_mcp.builtin_module("verify", latin))
        self.assertRaises(FileNotFoundError, config_schema.load_yaml_file, root / "none.yaml")
        # Only a missing bundles file is the empty default (also under a missing directory); a
        # directory or unreadable file is an error, and create_bundle does not write over it.
        self.assertEqual(pinning.load_bundles_doc(root / "none.yaml"), {"version": 1, "bundles": {}})
        self.assertEqual(pinning.load_bundles_doc(root / "no-dir" / "b.yaml"), {"version": 1, "bundles": {}})
        with self.assertRaises(config_schema.ConfigReadError):  # a path through a file is broken, not missing
            pinning.load_bundles_doc(self.packs / "b.yaml")
        self.assertEqual(pinning.load_pinned_hashes(root), {})
        with self.assertRaises(config_schema.ConfigReadError):
            pinning.create_bundle(root, "new", skills=["good"])
        unreadable = root / "unreadable.yaml"
        unreadable.write_text("bundles: {}\n", encoding="utf-8")
        unreadable.chmod(0)
        try:
            if not os.access(unreadable, os.R_OK):  # root can read any file
                with self.assertRaises(config_schema.ConfigReadError):
                    pinning.load_bundles_doc(unreadable)
                with self.assertRaises(config_schema.ConfigReadError):
                    pinning.create_bundle(unreadable, "new", skills=["good"])
                self.assertEqual(pinning.load_pinned_hashes(unreadable), {})
        finally:
            unreadable.chmod(0o600)
        self.assertEqual(unreadable.read_text(encoding="utf-8"), "bundles: {}\n")
        cfg.write_text("", encoding="utf-8")
        self.assertIsNone(config_schema.load_yaml_file(cfg))
        # load_yaml_config: empty / null is {}, a mapping is returned, anything else is a ValueError.
        # (The reported neighbours first, outside subtests: a list used to become {} silently.)
        cfg.write_text("- a\n", encoding="utf-8")
        self.assertRaises(ValueError, pack_manager.load_yaml_config, cfg)
        cfg.write_text("bundles: [a]\n", encoding="utf-8")
        self.assertRaises(ValueError, pinning.load_bundles_doc, cfg)
        self.assertRaises(ValueError, pack_manager.resolve_pack_skills, {"packs": {"demo": {"skills": [{"name": []}]}}},
                          "demo")
        for raw, value in (("", {}), ("~\n", {}), ("a: 1\n", {"a": 1})):
            cfg.write_text(raw, encoding="utf-8")
            self.assertEqual(pack_manager.load_yaml_config(cfg), value)
        for raw, kind in (("[]\n", "list"), ("- a\n", "list"), ("0\n", "int"), ("false\n", "bool"),
                          ("'t'\n", "str"), ("1.5\n", "float")):
            with self.subTest(raw=raw):
                cfg.write_text(raw, encoding="utf-8")
                with self.assertRaises(ValueError) as cm:
                    pack_manager.load_yaml_config(cfg)
                self.assertEqual(str(cm.exception), f"{cfg}: expected a mapping at the top level (got {kind})")
        # resolve_pack_skills / apply_pack_expansion validate first: ValueError (not TypeError), no change.
        self.assertEqual([i["name"] for i in pack_manager.resolve_pack_skills(_valid_packs(), "demo")],
                         ["good", "good"])
        prop = mock.Mock(pack_name="demo", action="add", slot="s:new", repo="r", path="p", url="u")
        prop.name = "new"
        valid = _valid_packs()
        self.assertEqual(pack_manager.apply_pack_expansion(valid, [prop]), 1)
        self.assertEqual(valid["packs"]["demo"]["skills"][-1]["name"], "new")
        for label, doc, word in wrong_configs(_valid_packs, PACK_FIELDS, PACK_NAME_KEYS):
            with self.subTest(packs=label):
                with self.assertRaises(ValueError) as cm:
                    pack_manager.resolve_pack_skills(doc, "demo")
                self.assertIn(word, str(cm.exception))
                before = yaml.safe_dump(doc)
                with self.assertRaises(ValueError):
                    pack_manager.apply_pack_expansion(doc, [prop])
                with self.assertRaises(ValueError):
                    pack_manager.plan_pack_expansion(doc, {}, "demo", champions_by_id={}, candidates=[])
                self.assertEqual(yaml.safe_dump(doc), before)
        # Huge finite numbers are rejected before any float() (which would raise OverflowError), and
        # messages never print them (repr of a >4300-digit int itself fails).
        huge = _valid_packs()
        huge["packs"]["demo"]["hysteresis_margin"] = 10**400
        for call in (lambda: pack_manager.resolve_pack_skills(huge, "demo"),
                     lambda: pack_manager.plan_pack_expansion(huge, {}, "demo", champions_by_id={}, candidates=[])):
            with self.assertRaises(ValueError) as cm:
                call()
            self.assertEqual(str(cm.exception), "packs config: pack 'demo': 'hysteresis_margin' must be a number"
                             " from -1000000 to 1000000 (got an out-of-range integer)")
        for edge in (10**6, -10**6, 0, 0.5):
            ok = _valid_packs()
            ok["packs"]["demo"]["hysteresis_margin"] = edge
            ok["packs"]["demo"]["auto_expand"]["min_score"] = edge
            self.assertEqual(len(pack_manager.resolve_pack_skills(ok, "demo")), 2)
        ok["packs"]["demo"]["auto_expand"].update(max_skills=10**6, max_add_per_run=0)
        self.assertEqual(len(pack_manager.resolve_pack_skills(ok, "demo")), 2)
        with self.assertRaises(ValueError) as cm:
            mcp_server.validate_bundle("b", {"skills": [[10**5000]]})
        self.assertEqual(str(cm.exception), "invalid bundle 'b': skill #1 must be a skill name or a mapping with a"
                         " 'name' / 'id' string (got a list too large to print)")
        with self.assertRaises(ValueError) as cm:
            mcp_server.validate_bundle("b", {"pins": {"s": 10**400}})
        self.assertIn("(got 's': an out-of-range integer)", str(cm.exception))
        # load_bundles_doc: a wrong structure is a ValueError naming the file, never coerced to an empty
        # document that a later save would write over the user's file.
        path = root / "pinning-bundles.yaml"
        self.assertEqual(pinning.load_bundles_doc(path), {"version": 1, "bundles": {}})  # missing file
        for raw, value in (("", {"version": 1, "bundles": {}}), ("bundles:\n", {"bundles": {}, "version": 1}),
                           ("version: 3\n", {"version": 3, "bundles": {}})):
            path.write_text(raw, encoding="utf-8")
            self.assertEqual(pinning.load_bundles_doc(path), value)
        path.write_text(yaml.safe_dump(_valid_bundles()), encoding="utf-8")
        self.assertEqual(pinning.load_bundles_doc(path), _valid_bundles())
        self.assertEqual(pinning.load_pinned_hashes(path), {})
        doc = _valid_bundles()
        doc["bundles"]["plain"]["pins"] = {"good": "h1", "other": ""}
        path.write_text(yaml.safe_dump(doc), encoding="utf-8")
        self.assertEqual(pinning.load_pinned_hashes(path), {"good": {"h1"}})
        top_level = [("list", []), ("int", 0), ("str", "t"), ("bundles list", {"bundles": ["a"]}),
                     ("bundles bool", {"bundles": False})]
        cases = top_level + [(label, d) for label, d, _ in wrong_configs(_valid_bundles, BUNDLE_FIELDS,
                                                                            BUNDLE_NAME_KEYS)]
        for label, bad in cases:
            with self.subTest(bundles=label):
                raw = yaml.safe_dump(bad)
                path.write_text(raw, encoding="utf-8")
                with self.assertRaises(ValueError) as cm:
                    pinning.load_bundles_doc(path)
                self.assertTrue(str(cm.exception).startswith(f"{path}: "), str(cm.exception))
                with self.assertRaises(ValueError):
                    pinning.create_bundle(path, "new", skills=["good"])
                self.assertEqual(path.read_text(encoding="utf-8"), raw)  # untouched
                self.assertEqual(pinning.load_pinned_hashes(path), {})  # sync keeps going, pins nothing

    def test_ac_mcp_server_65_pack_inheritance_diamond_and_cycles(self):
        root = Path(self.tmp.name)

        def skill(name, slot=None):
            return {"name": name, "repo": "a/b", "path": f"{name}/SKILL.md", **({"slot": slot} if slot else {})}

        diamond = {"packs": {
            "base": {"skills": [skill("good"), skill("b2", "s:b2")]},
            "left": {"extends": ["base"], "skills": [skill("l")]},
            "right": {"extends": ["base"], "skills": [skill("r", "s:b2")]},
            "leaf": {"extends": ["left", "right"], "skills": [skill("x")]},
        }}
        # Deep diamond: two long branches meeting at one ancestor, plus a repeated parent.
        deep = {"packs": {"top": {"skills": [skill("good")]}}}
        for side in ("a", "b"):
            prev = "top"
            for i in range(300):
                deep["packs"][f"{side}{i}"] = {"extends": [prev], "skills": [skill(f"{side}{i}")]}
                prev = f"{side}{i}"
        deep["packs"]["leaf"] = {"extends": ["a299", "b299", "a299"], "skills": [skill("x")]}
        chain = {"packs": {f"c{i}": {"extends": [f"c{i + 1}"], "skills": [skill(f"s{i}")]} for i in range(5000)}}
        chain["packs"]["c4999"] = {"skills": [skill("good")]}
        cycle = {"packs": {f"p{i}": {"extends": [f"p{i + 1}"]} for i in range(1100)}}
        cycle["packs"]["p1099"] = {"extends": ["p0"]}
        cycle["packs"]["leaf"] = {"extends": ["p0"]}
        cycles = {
            "self": ({"packs": {"leaf": {"extends": ["leaf"]}}}, "leaf -> leaf"),
            "two": ({"packs": {"leaf": {"extends": ["x"]}, "x": {"extends": ["leaf"]}}}, "leaf -> x -> leaf"),
            "behind a diamond": ({"packs": {"leaf": {"extends": ["a", "b"]}, "a": {}, "b": {"extends": ["c"]},
                                            "c": {"extends": ["b"]}}}, "b -> c -> b"),
            "1100": (cycle, "p0 -> p1 -> p2"),
        }
        # Shared ancestors resolve once, at their first (depth-first, parents-first) position; a later
        # pack overriding a slot keeps that slot's position.
        self.assertEqual(pack_manager.pack_lineage(diamond["packs"], "leaf"), ["base", "left", "right", "leaf"])
        self.assertEqual([(i["name"], i["source_pack"]) for i in pack_manager.resolve_pack_skills(diamond, "leaf")],
                         [("good", "base"), ("r", "right"), ("l", "left"), ("x", "leaf")])
        lineage = pack_manager.pack_lineage(deep["packs"], "leaf")
        self.assertEqual((len(lineage), len(set(lineage)), lineage[0], lineage[-1]), (602, 602, "top", "leaf"))
        self.assertEqual(lineage[1:301], [f"a{i}" for i in range(300)])
        names = [i["name"] for i in pack_manager.resolve_pack_skills(chain, "c0")]
        self.assertEqual((len(names), names[0], names[-1]), (5000, "good", "s0"))
        self.assertEqual(mcp_server.bundle_skill_names({"from_pack": "leaf"}, diamond), ["good", "r", "l", "x"])
        self.assertEqual(pack_manager.plan_pack_expansion(diamond, {}, "leaf", champions_by_id={}, candidates=[]), [])
        self.assertEqual(pack_manager.plan_pack_expansion(chain, {}, "c0", champions_by_id={}, candidates=[]), [])
        prop = mock.Mock(pack_name="leaf", action="add", slot="s:n", repo="r", path="p", url="u")
        prop.name = "n"
        self.assertEqual(pack_manager.apply_pack_expansion(diamond, [prop]), 1)
        # Every cycle x auto_expand enabled / disabled / absent x every entry point: the lineage is
        # checked before any early return (plan_pack_expansion used to return [] when disabled) and
        # before apply_pack_expansion changes anything.
        import copy

        outcomes = {}
        for label, (base_cfg, named) in cycles.items():
            for ae in ("enabled", "disabled", "absent"):
                cfg = copy.deepcopy(base_cfg)
                if ae != "absent":
                    cfg["packs"]["leaf"]["auto_expand"] = {"enabled": ae == "enabled"}
                before = copy.deepcopy(cfg)
                entry_points = {
                    "resolve_pack_skills": lambda: pack_manager.resolve_pack_skills(cfg, "leaf"),
                    "bundle_skill_names": lambda: mcp_server.bundle_skill_names({"from_pack": "leaf"}, cfg),
                    "plan_pack_expansion": lambda: pack_manager.plan_pack_expansion(
                        cfg, {}, "leaf", champions_by_id={}, candidates=[]),
                    "apply_pack_expansion": lambda: pack_manager.apply_pack_expansion(
                        cfg, [mock.Mock(pack_name="leaf", action="add", slot="s:n", repo="r", path="p", url="u")]),
                    "checked_lineage": lambda: pack_manager.checked_lineage(cfg, "leaf"),
                }
                for entry, call in entry_points.items():
                    try:
                        call()
                        outcomes[(label, ae, entry)] = "no error"
                    except ValueError as exc:
                        ok = str(exc).startswith("Circular pack inheritance: ") and named in str(exc)
                        outcomes[(label, ae, entry)] = "cycle reported" if ok else str(exc)
                    except Exception as exc:  # noqa: BLE001 - the bug under test
                        outcomes[(label, ae, entry)] = f"{type(exc).__name__} escaped"
                    self.assertEqual(cfg, before, (label, ae, entry))  # nothing changed
        self.assertEqual(outcomes, {k: "cycle reported" for k in outcomes})
        self.assertEqual(len(outcomes), 4 * 3 * 5)
        # A disabled pack without a cycle still plans nothing; proposals for unknown packs are skipped.
        off = copy.deepcopy(diamond)
        off["packs"]["leaf"]["auto_expand"] = {"enabled": False}
        self.assertEqual(pack_manager.plan_pack_expansion(off, {}, "leaf", champions_by_id={}, candidates=[]), [])
        self.assertEqual(pack_manager.apply_pack_expansion(off, [mock.Mock(pack_name="nope")]), 0)
        with self.assertRaises(KeyError):
            pack_manager.plan_pack_expansion(off, {}, "nope", champions_by_id={}, candidates=[])
        with self.assertRaises(KeyError):
            pack_manager.checked_lineage(off, "nope")
        # Through the real server entry point: diamond and long chain serve, cycles are exit 2.
        packs, bundles = root / "inh-packs.yaml", root / "inh-bundles.yaml"
        bundles.write_text("bundles:\n  b: {from_pack: leaf}\n  c: {from_pack: c0}\n", encoding="utf-8")
        results = {}
        for label, cfg in [("diamond", diamond), ("deep", deep), ("chain", {"packs": {**chain["packs"], "leaf": {}}})] + [
                (label, cfg) for label, (cfg, _) in cycles.items()]:
            packs.write_text(yaml.safe_dump(cfg), encoding="utf-8")
            with mock.patch.object(mcp_server, "build_server") as build:
                code, out, err = self._main_no_crash("c" if label == "chain" else "b", packs_config=str(packs),
                                                     bundles_config=str(bundles))
            served = [s.name for s in build.call_args.args[1]] if build.called else None
            results[label] = (code, out, "Traceback" in err, served,
                              "Circular pack inheritance" in err and "cannot resolve bundle" in err)
        self.assertEqual(results, {
            "diamond": (0, "", False, ["good"], False),
            "deep": (0, "", False, ["good"], False),
            "chain": (0, "", False, ["good"], False),
            **{label: (2, "", False, None, True) for label in cycles},
        })

    def test_ac_mcp_server_66_optional_fields_may_be_omitted_everywhere(self):
        import copy
        from types import SimpleNamespace

        root = Path(self.tmp.name)

        def candidate(name, domain, sid):
            return SimpleNamespace(
                name=name, description=f"{name} tool for unrelated work", domain=domain, skill_id=sid,
                repo=sid.split(":")[0], path=sid.split(":", 1)[1], url="u", security_passed=True,
                score=SimpleNamespace(total=95.0), raw_content="# Tool\nUse it.", stars=5, stars_90d_growth=1,
            )

        candidates = [candidate("zebra-weaver", "academic", "a/b:None"), candidate("quartz-loom", "base", "c/d:x")]
        packs_paths = [("version",), ("packs",), ("packs", "base"), ("packs", "demo", "description"),
                       ("packs", "demo", "domain"), ("packs", "demo", "update_policy"),
                       ("packs", "demo", "hysteresis_margin"), ("packs", "demo", "extends"),
                       ("packs", "demo", "auto_expand"), ("packs", "demo", "skills")]
        packs_paths += [("packs", "demo", "auto_expand", k)
                        for k in ("enabled", "allow_replace", "min_score", "max_skills", "max_add_per_run")]
        packs_paths += [("packs", "demo", "skills", 0, k)
                        for k in ("slot", "repo", "path", "url", "local_path", "description", "extra")]
        packs_paths += [("packs", "base", "skills", 0, k) for k in ("repo", "path", "url")]
        bundle_paths = [("version",), ("bundles",), ("bundles", "plain"), ("bundles", "verify")]
        bundle_paths += [("bundles", "demo-bundle", k) for k in ("from_pack", "description", "skills", "pins", "x")]

        def without(valid, path):
            doc = valid()
            target = doc
            for key in path[:-1]:
                target = target[key]
            del target[path[-1]]
            if path == ("packs", "base"):
                doc["packs"]["demo"]["extends"] = []
            return doc

        variants = [("minimal", {"packs": {"demo": {"skills": [{"name": "good"}]}}}), ("empty pack", {"packs": {"demo": {}}}),
                    ("repo without path", {"packs": {"demo": {"skills": [{"name": "good", "repo": "a/b"}]}}}),
                    ("path without repo", {"packs": {"demo": {"skills": [{"name": "good", "path": "x"}]}}})]
        variants += [("-" + ".".join(map(str, p)), without(_valid_packs, p)) for p in packs_paths]
        outcomes = {}
        for label, cfg in variants:
            calls = {
                "checked_lineage": lambda: pack_manager.checked_lineage(cfg, "demo"),
                "resolve_pack_skills": lambda: pack_manager.resolve_pack_skills(cfg, "demo"),
                "bundle_skill_names": lambda: mcp_server.bundle_skill_names({"from_pack": "demo"}, cfg),
                "plan_pack_expansion": lambda: pack_manager.plan_pack_expansion(
                    copy.deepcopy(cfg), {}, "demo", champions_by_id={}, candidates=candidates),
                "apply_pack_expansion": lambda: pack_manager.apply_pack_expansion(
                    copy.deepcopy(cfg), pack_manager.plan_pack_expansion(
                        copy.deepcopy(cfg), {}, "demo", champions_by_id={}, candidates=candidates,
                        allow_replace=True)),
            }
            for entry, call in calls.items():
                try:
                    call()
                    outcomes[(label, entry)] = "ok"
                except KeyError as exc:  # documented only for an unknown pack
                    outcomes[(label, entry)] = "ok" if "Unknown pack 'demo'" in str(exc) and label == "-packs" else repr(exc)
                except Exception as exc:  # noqa: BLE001 - the bug under test
                    outcomes[(label, entry)] = f"{type(exc).__name__}: {exc}"
        self.assertEqual({k: v for k, v in outcomes.items() if v != "ok"}, {})
        # An entry without repo or path has no skill id: a candidate whose id would be "repo:None"
        # is not taken as already present.
        plan = pack_manager.plan_pack_expansion(
            {"packs": {"demo": {"domain": "academic", "skills": [{"name": "good", "repo": "a/b"}]}}}, {}, "demo",
            champions_by_id={}, candidates=candidates)
        self.assertEqual([p.skill_id for p in plan], ["a/b:None"])
        self.assertIsNone(pack_manager._config_skill_id({"name": "x", "repo": "a/b"}))
        self.assertIsNone(pack_manager._config_skill_id({"name": "x", "path": "p"}))
        self.assertEqual(pack_manager._config_skill_id({"name": "x", "repo": "a/b", "path": "p"}), "a/b:p")
        # The server itself with minimal configs and with each optional bundle field omitted.
        packs, bundles = root / "opt-packs.yaml", root / "opt-bundles.yaml"
        served = {}
        for label, bdoc in [("minimal", {"bundles": {"demo-bundle": {}}})] + [
                ("-" + ".".join(p), without(_valid_bundles, p)) for p in bundle_paths]:
            for plabel, pdoc in (("minimal packs", {"packs": {"demo": {"skills": [{"name": "good"}]}}}),
                                 ("no packs file", None)):
                bundles.write_text(yaml.safe_dump(bdoc), encoding="utf-8")
                if pdoc is None:
                    packs.unlink(missing_ok=True)
                else:
                    packs.write_text(yaml.safe_dump(pdoc), encoding="utf-8")
                with mock.patch.object(mcp_server, "build_server") as build:
                    code, out, err = self._main_no_crash("demo-bundle", packs_config=str(packs),
                                                         bundles_config=str(bundles))
                served[(label, plabel)] = (code, out, "Traceback" in err)
        expected = {k: (0, "", False) for k in served}
        for k in served:  # documented exit 2: a registry bundle needs its packs file; no bundles = unknown bundle
            if k[1] == "no packs file" or k[0] == "-bundles":
                expected[k] = (2, "", False)
        self.maxDiff = None
        self.assertEqual(served, expected)

    def test_ac_mcp_server_64_unusual_files_and_paths_are_errors_not_crashes(self):
        root = Path(self.tmp.name)
        skills = self._skills()
        files = skills[0].files_dir
        # A NUL byte in the path is refused like any other invalid path (no ValueError escapes).
        for bad in ("references/a\x00.md", "\x00", "a\x00/../b"):
            with self.subTest(path=bad):
                self.assertEqual(
                    mcp_server.read_skill_file_impl(skills, "good", bad),
                    "Error: path must be relative to the skill bundle and must not contain '..'",
                )
        # A huge (sparse) file is refused without being read into memory.
        huge = files / "huge.bin"
        with open(huge, "wb") as fh:
            fh.truncate(1 << 30)
        # Intercept the real handle: every read asks for a bounded size and the total read is bounded.
        requested: list = []
        got: list[int] = []
        real_open = open

        class Spy:
            def __init__(self, fh):
                self.fh = fh

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.fh.close()

            def __getattr__(self, attr):
                return getattr(self.fh, attr)

            def read(self, *args):
                requested.append(args[0] if args else None)
                data = self.fh.read(*args)
                got.append(len(data))
                return data

            def __iter__(self):
                raise AssertionError("unbounded line iteration")

        def spy_open(file, mode="r", *args, **kwargs):
            return Spy(real_open(file, mode, *args, **kwargs))

        limit = mcp_server.MAX_FILE_BYTES + 1
        with mock.patch("pathlib.Path.read_bytes", side_effect=AssertionError("whole file read")), \
                mock.patch("pathlib.Path.read_text", side_effect=AssertionError("whole file read")), \
                mock.patch.object(mcp_server, "open", spy_open, create=True):
            self.assertEqual(mcp_server.read_skill_file_impl(skills, "good", "huge.bin"),
                             f"Error: file 'huge.bin' too large ({1 << 30} bytes)")
        self.assertTrue(requested, "the file was not read through open()")
        for size in requested:
            self.assertIsInstance(size, int)
            self.assertTrue(0 <= size <= limit, requested)
        self.assertLessEqual(sum(got), limit)
        # Every file-system step (resolve, is_file, stat, open, read) may fail: each gives the normal
        # "cannot read file" error, never an exception.
        denied = PermissionError(13, "Permission denied")

        class BadRead:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, *args):
                raise OSError(5, "Input/output error")

            def fileno(self):
                raise OSError(5, "Input/output error")

        real_stat = os.stat

        def stat_denied(target, *args, **kwargs):
            # The real Path methods stay in place: only stat of the requested file is denied.
            if str(target).endswith(os.path.join("references", "a.md")):
                raise PermissionError(13, "Permission denied")
            return real_stat(target, *args, **kwargs)

        injections = [
            ("resolve", mock.patch("pathlib.Path.resolve", side_effect=denied), "Permission denied"),
            ("resolve loop", mock.patch("pathlib.Path.resolve", side_effect=RuntimeError("Symlink loop")),
             "Symlink loop"),
            ("os.stat", mock.patch.object(mcp_server.os, "stat", side_effect=stat_denied), "Permission denied"),
            ("open", mock.patch.object(mcp_server, "open", side_effect=denied, create=True), "Permission denied"),
            ("read", mock.patch.object(mcp_server, "open", return_value=BadRead(), create=True), "Input/output error"),
            ("stat", mock.patch.object(mcp_server.os, "fstat", side_effect=OSError(5, "Input/output error")),
             "Input/output error"),
        ]
        results = {}
        for step, patcher, why in injections:
            target = "huge.bin" if step == "stat" else "references/a.md"
            with patcher:
                try:
                    results[step] = mcp_server.read_skill_file_impl(skills, "good", target)
                except Exception as exc:  # noqa: BLE001 - the bug under test
                    results[step] = f"{type(exc).__name__} escaped: {exc}"
        self.assertEqual(results, {step: f"Error: cannot read file '{'huge.bin' if step == 'stat' else 'references/a.md'}': {why}"
                                   for step, _, why in injections})
        self.assertEqual(mcp_server.read_skill_file_impl(skills, "good", "references/a.md"), "REF A")
        # Missing paths, a path through a file (NotADirectoryError), a directory and a FIFO (which must
        # never be opened: that would block) are all "not found".
        os.mkfifo(files / "pipe")
        for rel in ("references/none.md", "references/a.md/x", "references", "pipe"):
            self.assertEqual(mcp_server.read_skill_file_impl(skills, "good", rel),
                             f"Error: file '{rel}' not found for skill 'good'")
        # An unreadable file is an error message, not an exception.
        locked = files / "locked.md"
        locked.write_text("x", encoding="utf-8")
        locked.chmod(0)
        try:
            if not os.access(locked, os.R_OK):  # root can read any file
                self.assertEqual(mcp_server.read_skill_file_impl(skills, "good", "locked.md"),
                                 "Error: cannot read file 'locked.md': Permission denied")
        finally:
            locked.chmod(0o600)
        # UTF-8 with BOM / CRLF / U+2028 content is returned exactly as stored.
        (files / "bom.md").write_bytes("﻿a\r\nb c\n".encode("utf-8"))
        self.assertEqual(mcp_server.read_skill_file_impl(skills, "good", "bom.md"), "﻿a\r\nb c\n")
        # Absurdly nested YAML (RecursionError in the parser) is a config error with exit 2.
        deep = root / "deep.yaml"
        deep.write_text("x: " + "[" * 5000 + "]" * 5000 + "\n", encoding="utf-8")
        code, out, err = self._main_no_crash("demo-bundle", bundles_config=str(deep))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("error: cannot read bundles config", err)
        code, out, err = self._main_no_crash("demo-bundle", packs_config=str(deep))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("error: cannot resolve bundle 'demo-bundle'", err)
        self.assertIsNone(agent_mcp.builtin_module("verify", deep))
        # Configs with a UTF-8 BOM and CRLF line ends are read normally.
        bom = root / "bom.yaml"
        bom.write_bytes(b"\xef\xbb\xbf" + BUNDLES_YAML.replace("\n", "\r\n").encode("utf-8"))
        pk = root / "pk.yaml"
        pk.write_bytes(b"\xef\xbb\xbf" + PACKS_YAML.replace("\n", "\r\n").encode("utf-8"))
        with mock.patch.object(mcp_server, "build_server") as build:
            code, out, err = self._main_no_crash("demo-bundle", bundles_config=str(bom), packs_config=str(pk))
        self.assertEqual((code, out), (0, ""), err)
        self.assertEqual([s.name for s in build.call_args.args[1]], ["good"])
        # Non-UTF-8 configs are exit 2 errors.
        bad = root / "bad.yaml"
        bad.write_bytes(b"bundles: {}\n\xff\n")
        self.assertEqual(self._main_no_crash("demo-bundle", bundles_config=str(bad))[0], 2)
        self.assertEqual(self._main_no_crash("demo-bundle", packs_config=str(bad))[0], 2)

if __name__ == "__main__":
    unittest.main()
