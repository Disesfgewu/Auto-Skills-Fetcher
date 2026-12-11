"""Codex round-30 fixes for verify-engine: glob character classes are used
verbatim with fnmatch semantics, never through a display helper (AC-128), and
filenames serialised into line-based spec formats round-trip exactly (AC-129).
"""
from __future__ import annotations

import fnmatch
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import gates, init as verify_init, mcp_verify, receipts, selfcheck
from auto_skills_fetcher.verify.config import match_glob
from auto_skills_fetcher.verify.spec import AC, LegacyTarget, _parse_spec, legacy_target, load_specs

CJK_210 = "".join(chr(0x4E00 + i) for i in range(210))
CJK_1100 = "".join(chr(0x4E00 + i) for i in range(1100))


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, check=True).stdout.decode()


class _Repo(unittest.TestCase):
    pattern = "data/**"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name).resolve()
        self.root = base / "proj"
        self.root.mkdir()
        self._env = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(base / "home"), "VERIFY_BASE": "",
                                                 "GITHUB_BASE_REF": ""})
        self._env.start()
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(
            f"---\nfeature: calc\npaths: ['{self.pattern}']\n---\n- [AC-calc-1] x\n", encoding="utf-8")
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\n")
        (self.root / ".verify" / "config.yaml").write_text(
            f"impl_globs: ['{self.pattern}']\ntest_globs: ['tests/**']\n", encoding="utf-8")
        (self.root / "data").mkdir()
        (self.root / "data" / "z.py").write_text("X = 1\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")
        self.base = _git(self.root, "rev-parse", "HEAD").strip()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()


# ---------------------------------------------------------------- AC-128 (verbatim glob classes)

CLASS_TOKENS = ["[]]", "[!]]", "[\\]", "[a-c]", "[z-a]", "[^a]", "[&&a]", "[a\\-z]", "[--z]", "[!]", "[",
                "[[]", "[a]b]", "[!a-c]", "[a-]", "[~~]", "[||]", "[]-a]", "[!\n]"]
CHARS = ["a", "b", "c", "z", "]", "[", "\\", "^", "&", "-", "~", "|", "!", "\n", "一", "x"]


class VerbatimGlobClassTest(unittest.TestCase):
    def test_ac_verify_engine_128_long_character_classes_follow_fnmatch(self) -> None:
        for body in (CJK_210, CJK_1100):
            for pat in (f"data/[{body}z].py", f"data/[!{body}z].py"):
                for path in ("data/z.py", "data/一.py", f"data/{body[-1]}.py", "data/q.py", "data/\n.py"):
                    self.assertEqual(match_glob(path, pat), fnmatch.fnmatchcase(path, pat), (len(pat), repr(path)))
        self.assertTrue(match_glob("data/z.py", f"data/[{CJK_210}z].py"))
        self.assertTrue(match_glob("data/z.py", f"data/[{CJK_1100}z].py"))
        self.assertFalse(match_glob("data/z.py", f"data/[!{CJK_1100}z].py"))

    def test_ac_verify_engine_128_class_edge_cases_follow_fnmatch(self) -> None:
        for tok in CLASS_TOKENS:
            pat = f"d/{tok}.py"
            for ch in CHARS:
                for tail in ("", "b]"):
                    path = f"d/{ch}{tail}.py"
                    self.assertEqual(match_glob(path, pat), fnmatch.fnmatchcase(path, pat), (pat, path))


class LongClassGateTest(_Repo):
    pattern = f"data/[{CJK_210}z].py"

    def test_ac_verify_engine_128_gates_see_files_matched_by_long_classes(self) -> None:
        (self.root / "data" / "z.py").write_text("X = 2\n")
        _git(self.root, "add", "-A")
        ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok, msg)
        self.assertIn("feature calc", msg)
        _git(self.root, "commit", "-qm", "x", "--no-verify")
        with mock.patch.dict(os.environ, {"VERIFY_BASE": self.base}):
            ok, msg = gates.gate(self.root, "ci", rerun_suite=False)
        self.assertFalse(ok, msg)
        self.assertIn("feature calc", msg)


class LongerClassGateTest(LongClassGateTest):
    pattern = f"data/[{CJK_1100}z].py"


class DataNotDisplayTest(unittest.TestCase):
    def test_ac_verify_engine_128_data_fields_are_not_display_text(self) -> None:
        long_path = "/x/" + "p" * 5000 + "/\udcff.log"
        item = selfcheck._item("lint", True, "d", log_path=long_path, log_sha256="ab", snapshot="c" * 40)
        self.assertEqual(item["log_path"], long_path)
        self.assertEqual(item["snapshot"], "c" * 40)
        feature = "a" * 3000
        self.assertEqual(receipts._receipt_path(Path("/r"), feature).name, feature + ".jsonl")


# ---------------------------------------------------------------- AC-129 (filename round-trip)

ODD_NAMES = ["tests/test_a\nb.py", "tests/test_a\rb.py", "tests/test_a\r\nb.py", "tests/test_a\u2028b.py",
             "tests/test_a\u0085b.py", "tests/test_a\u2029b.py", "tests/test_`x`.py", "tests/test_``.py",
             " tests/test_lead.py", "tests/test_trail.py ", "tests/test_tab.py\t", 'tests/test_"q\\.py',
             "tests/test_a b.py", "tests/test_ü.py", "tests/test_(legacy).py", "tests/test_x.py (legacy)",
             "tests/test_a\x0bb.py", "tests/test_a\x00b.py", "tests/test_\udcff.py", "tests/test_plain.py"]


class LegacySpecRoundTripTest(unittest.TestCase):
    def test_ac_verify_engine_129_legacy_spec_round_trips_every_name(self) -> None:
        spec = _parse_spec(Path("specs/legacy.md"), verify_init._legacy_spec(ODD_NAMES))
        self.assertEqual(spec.feature, "legacy")
        self.assertEqual(spec.paths, [])
        self.assertEqual([a.id for a in spec.acs], [f"AC-legacy-{i}" for i in range(1, len(ODD_NAMES) + 1)])
        for ac, name in zip(spec.acs, ODD_NAMES):
            self.assertTrue(ac.legacy, repr(name))
            self.assertEqual(legacy_target(ac), LegacyTarget(name), repr(name))

    def test_ac_verify_engine_129_plain_names_keep_the_readable_format(self) -> None:
        text = verify_init._legacy_spec(["tests/test_plain.py", "tests/sub/test_b.py"])
        self.assertIn("- [AC-legacy-1] `tests/test_plain.py` 既有測試全數通過 (legacy)\n", text)
        self.assertIn("- [AC-legacy-2] `tests/sub/test_b.py` 既有測試全數通過 (legacy)\n", text)

    def test_ac_verify_engine_129_encoded_token_accepts_a_case_suffix(self) -> None:
        ac = AC("AC-legacy-1", '`"tests/test a.py"::Case::test_x` 既有測試', legacy=True)
        self.assertEqual(legacy_target(ac), LegacyTarget("tests/test a.py", "Case", "test_x"))
        ac = AC("AC-legacy-2", '`"tests/test\\nb.py"::test_y`', legacy=True)
        self.assertEqual(legacy_target(ac), LegacyTarget("tests/test\nb.py", None, "test_y"))
        plain = AC("AC-legacy-3", "`tests/x.py::C::t` ok", legacy=True)
        self.assertEqual(legacy_target(plain), LegacyTarget("tests/x.py", "C", "t"))


class InitLegacyImportTest(_Repo):
    def test_ac_verify_engine_129_init_imports_odd_test_names_exactly(self) -> None:
        (self.root / "tests").mkdir()
        names = ["tests/test_a\nb.py", "tests/test_a\rb.py", "tests/test_`x`.py", "tests/test_a\u2028b.py"]
        for n in names:
            (self.root / n).write_text("import unittest\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "tests", "--no-verify")
        self.assertEqual(verify_init.legacy_test_files(self.root), sorted(names))
        verify_init.init(self.root, agents=())
        spec = next(s for s in load_specs(self.root) if s.feature == "legacy")
        self.assertEqual(sorted(legacy_target(a).path for a in spec.acs), sorted(names))
        self.assertTrue(all(a.legacy for a in spec.acs))


class SpecImportRoundTripTest(_Repo):
    def test_ac_verify_engine_129_spec_import_round_trips_or_refuses(self) -> None:
        texts = ["a\u2028b", "a\u0085b", "x `y` z", "tab\tinside"]
        res = mcp_verify.spec_import_impl(self.root, "imp", ["data/**"], texts, title="T")
        self.assertTrue(res["ok"], res)
        spec = next(s for s in load_specs(self.root) if s.feature == "imp")
        self.assertEqual([a.text for a in spec.acs], texts)
        self.assertEqual([a.id for a in spec.acs], res["ac_ids"])
        self.assertFalse(any(a.legacy for a in spec.acs))
        for bad in (["a\rb"], ["a\r\nb"], ["a\nb"]):
            self.assertFalse(mcp_verify.spec_import_impl(self.root, "imp2", ["data/**"], bad)["ok"], repr(bad))
        for title in ("t\r- [AC-imp3-9] injected", "t\n- [AC-imp3-9] injected"):
            res = mcp_verify.spec_import_impl(self.root, "imp3", ["data/**"], ["one"], title=title)
            if res["ok"]:
                spec = next(s for s in load_specs(self.root) if s.feature == "imp3")
                self.assertEqual([a.id for a in spec.acs], ["AC-imp3-1"], repr(title))


if __name__ == "__main__":
    unittest.main()
