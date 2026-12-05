"""Codex round-31 fixes for verify-engine: every spec writer (spec_import and
init's legacy spec) round-trips through the real spec parser -- paths, AC
texts, ids, legacy flags, feature and title read back exactly as given, or the
write is refused (AC-130)."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import init as verify_init, mcp_verify
from auto_skills_fetcher.verify.spec import LegacyTarget, _parse_spec, legacy_target

GOOD_PATHS = [" data/x.py ", "data/a b.py", "data/'q'.py", 'data/"dq".py', "data/#x.py", "data/a: b.py",
              "- data/x.py", "* data/x.py", "*.py", "data/x.py\t", "[x].py", "{a}.py", "&a.py", "!a.py",
              "%a.py", "@a.py", "`a`.py", "data/null", "true", "~", "123", "data/\u00fc.py", "a\u2028b.py", "\udcff.py"]
GOOD_TEXTS = ["works", "x `y` z", "tab\tinside", "a\u2028b", "a\u0085b", "supports old mode \uff08legacy\uff09",
              "(legacy) at the start", "- [AC-imp-9] looks like an AC line", "---", "feature: other",
              "# heading", "a: b", "paths: ['x']"]
BAD_TEXTS = [" keep spaces ", "keep spaces ", " keep", "\tlead", "trail\t", "supports old mode (legacy)",
             "old (LEGACY)", "old (Legacy)", "old  (legacy)", "old(legacy)", "(legacy)", "a\n", "a\r", "\na",
             "\ra", "a\r\nb", "a\nb", "a\rb", "", "   ", "a\u3000", "a\udcff"]
BAD_TITLES = [" T", "T ", "t\n", "t\r", "t\r- [AC-imp-9] injected", "t\n- [AC-imp-9] injected", "\t",
              "Title (legacy)", "Title (LEGACY)", "Title (Legacy)", "Title  (legacy)", "Title(legacy)",
              "(legacy)", "Title (lEgAcY)"]


class _Repo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name).resolve()
        self.root = base / "proj"
        self.root.mkdir()
        self._env = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(base / "home")})
        self._env.start()
        (self.root / "specs").mkdir()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def parsed(self, feature: str):
        path = self.root / "specs" / f"{feature}.md"
        return _parse_spec(path, path.read_text(encoding="utf-8"))


class SpecImportPathsTest(_Repo):
    def test_ac_verify_engine_130_paths_round_trip_exactly(self) -> None:
        res = mcp_verify.spec_import_impl(self.root, "imp", GOOD_PATHS, ["works"], "T")
        self.assertIs(res["ok"], True, res)
        spec = self.parsed("imp")
        self.assertEqual(spec.paths, GOOD_PATHS)
        self.assertEqual(spec.feature, "imp")
        self.assertEqual(spec.title, "T")

    def test_ac_verify_engine_130_each_path_alone_round_trips(self) -> None:
        for p in GOOD_PATHS:
            res = mcp_verify.spec_import_impl(self.root, "one", [p], ["works"])
            self.assertIs(res["ok"], True, (p, res))
            self.assertEqual(self.parsed("one").paths, [p], repr(p))

    def test_ac_verify_engine_130_bad_paths_are_refused_unwritten(self) -> None:
        for p in ("", "   ", "/abs.py", "a/../b.py"):
            res = mcp_verify.spec_import_impl(self.root, "nope", [p], ["works"])
            self.assertIs(res["ok"], False, repr(p))
        self.assertFalse((self.root / "specs" / "nope.md").exists())


class SpecImportTextsTest(_Repo):
    def test_ac_verify_engine_130_accepted_texts_round_trip_with_semantics(self) -> None:
        res = mcp_verify.spec_import_impl(self.root, "imp", ["data/**"], GOOD_TEXTS, "Title")
        self.assertIs(res["ok"], True, res)
        spec = self.parsed("imp")
        self.assertEqual([a.text for a in spec.acs], GOOD_TEXTS)
        self.assertEqual([a.id for a in spec.acs], res["ac_ids"])
        self.assertEqual(res["ac_ids"], [f"AC-imp-{i}" for i in range(1, len(GOOD_TEXTS) + 1)])
        self.assertEqual([a.legacy for a in spec.acs], [False] * len(GOOD_TEXTS))
        self.assertEqual([legacy_target(a) for a in spec.acs], [None] * len(GOOD_TEXTS))
        self.assertEqual(spec.title, "Title")

    def test_ac_verify_engine_130_texts_that_cannot_round_trip_are_refused(self) -> None:
        for t in BAD_TEXTS:
            res = mcp_verify.spec_import_impl(self.root, "nope", ["data/**"], ["fine", t])
            self.assertIs(res["ok"], False, repr(t))
            self.assertTrue(res["error"], repr(t))
        self.assertFalse((self.root / "specs" / "nope.md").exists())

    def test_ac_verify_engine_130_import_never_creates_a_legacy_ac(self) -> None:
        for t in ("x (legacy)", "x (LEGACY)", "x(legacy)", "`tests/test_a.py` (legacy)"):
            res = mcp_verify.spec_import_impl(self.root, "nope", ["data/**"], [t])
            self.assertIs(res["ok"], False, repr(t))
        self.assertFalse((self.root / "specs" / "nope.md").exists())

    def test_ac_verify_engine_130_legacy_marked_titles_never_overwrite(self) -> None:
        res = mcp_verify.spec_import_impl(self.root, "imp", ["data/**"], ["one"], "Kept")
        self.assertIs(res["ok"], True, res)
        before = (self.root / "specs" / "imp.md").read_bytes()
        for title in ("Title (legacy)", "Title (LEGACY)", "Title (Legacy)", "Title  (legacy)", "Title(legacy)"):
            res = mcp_verify.spec_import_impl(self.root, "imp", ["data/**"], ["two"], title)
            self.assertIs(res["ok"], False, repr(title))
            self.assertIn("legacy", res["error"], repr(title))
        self.assertEqual((self.root / "specs" / "imp.md").read_bytes(), before)

    def test_ac_verify_engine_130_titles_round_trip_or_are_refused(self) -> None:
        for title in BAD_TITLES:
            res = mcp_verify.spec_import_impl(self.root, "nope", ["data/**"], ["one"], title)
            self.assertIs(res["ok"], False, repr(title))
        self.assertFalse((self.root / "specs" / "nope.md").exists())
        for title in ("", "- [AC-imp-9] x", "---", "標題 # 2", "a\u2028b"):
            res = mcp_verify.spec_import_impl(self.root, "imp", ["data/**"], ["one"], title)
            self.assertIs(res["ok"], True, (title, res))
            spec = self.parsed("imp")
            self.assertEqual(spec.title, title or "imp", repr(title))
            self.assertEqual([a.id for a in spec.acs], ["AC-imp-1"], repr(title))


class LegacySpecParseBackTest(_Repo):
    def test_ac_verify_engine_130_init_legacy_spec_parses_back(self) -> None:
        names = ["tests/test_a.py", "tests/test_a\nb.py", " tests/test_b.py", "tests/test_c.py (legacy)"]
        spec = _parse_spec(Path("specs/legacy.md"), verify_init._legacy_spec(names))
        self.assertEqual(spec.feature, "legacy")
        self.assertEqual(spec.title, "legacy")
        self.assertEqual(spec.paths, [])
        self.assertEqual([legacy_target(a) for a in spec.acs], [LegacyTarget(n) for n in names])
        self.assertTrue(verify_init.legacy_spec_round_trips(names))


class Ac130ClausesTest(_Repo):
    def test_ac_verify_engine_130_spec_import_compares_legacy_targets(self) -> None:
        from auto_skills_fetcher.verify.spec import AC, Spec

        spec = Spec("imp", ["data/**"], [AC("AC-imp-1", "`tests/x.py`", legacy=False)], title="T")
        self.assertEqual(mcp_verify._round_trip_problems(spec, "imp", ["data/**"], ["AC-imp-1"], ["`tests/x.py`"],
                                                         "T"), [])
        spec.acs[0].legacy = True
        problems = mcp_verify._round_trip_problems(spec, "imp", ["data/**"], ["AC-imp-1"], ["`tests/x.py`"], "T")
        self.assertTrue(any("legacy" in p for p in problems), problems)
        with mock.patch.object(mcp_verify, "legacy_target", return_value=LegacyTarget("tests/x.py")):
            spec.acs[0].legacy = False
            problems = mcp_verify._round_trip_problems(spec, "imp", ["data/**"], ["AC-imp-1"], ["`tests/x.py`"],
                                                       "T")
        self.assertTrue(any("legacy" in p for p in problems), problems)

    def test_ac_verify_engine_130_untitled_import_uses_the_feature_name(self) -> None:
        self.assertIs(mcp_verify.spec_import_impl(self.root, "imp", ["data/**"], ["one"])["ok"], True)
        self.assertEqual(self.parsed("imp").title, "imp")

    def test_ac_verify_engine_130_init_refuses_a_legacy_spec_that_reads_back_differently(self) -> None:
        import subprocess

        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_a.py").write_text("import unittest\n")
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / "config.yaml").write_text("impl_globs: ['src/**']\ntest_globs: ['tests/**']\n")
        subprocess.run(["git", "add", "-A"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "t",
                        "--no-verify"], cwd=self.root, check=True)
        self.assertEqual(verify_init.legacy_test_files(self.root), ["tests/test_a.py"])
        with mock.patch.object(verify_init, "legacy_spec_round_trips", return_value=False):
            with self.assertRaises(ValueError) as cm:
                verify_init.init(self.root, agents=())
        self.assertIn("legacy.md", str(cm.exception))
        self.assertFalse((self.root / "specs" / "legacy.md").exists())


class Ac128129ClausesTest(_Repo):
    def test_ac_verify_engine_129_encoded_names_are_ascii_on_one_line(self) -> None:
        names = ["tests/test_a\nb.py", "tests/test_a\u2028b.py", "tests/test_\u00fc.py", " tests/t.py", "tests/`x`.py"]
        text = verify_init._legacy_spec(names)
        lines = [ln for ln in text.split("\n") if ln.startswith("- [AC-legacy-")]
        self.assertEqual(len(lines), len(names))
        for ln in lines:
            token = ln[ln.index("`") + 1: ln.rindex("`")]
            self.assertTrue(token.isascii() and token.startswith('"'), ascii(ln))
        plain = verify_init._legacy_spec(["tests/sub/test_b-1.py"])
        self.assertIn("`tests/sub/test_b-1.py`", plain)

    def test_ac_verify_engine_128_claim_log_path_keeps_the_tag(self) -> None:
        from auto_skills_fetcher.verify.claims import Claim, _log_path

        p = _log_path(self.root, Claim("AC-" + "x" * 80 + "-1", "command", {}))
        self.assertTrue(p.name.endswith("-claim-" + ("AC-" + "x" * 80)[:60] + ".log"), p.name)


if __name__ == "__main__":
    unittest.main()
