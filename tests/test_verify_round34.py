"""Codex round-34 fix for verify-engine: the JUnit `file` location of a test
case (testcase attribute, or inherited from an enclosing testsuite's
`file`/`filepath`) is kept from the report through the receipt into the
feature hash, and a passing case whose test file cannot be located fails
closed (AC-132)."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import engine
from auto_skills_fetcher.verify.config import load_config
from auto_skills_fetcher.verify.hashing import feature_files
from auto_skills_fetcher.verify.receipts import append_entry, compute_status, data_problems
from auto_skills_fetcher.verify.runner import Case, parse_junit
from auto_skills_fetcher.verify.spec import load_specs


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True, check=True).stdout


class ParseJunitFileTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def parse(self, xml: str, base: Path | None = None) -> dict[str, str | None]:
        p = self.base / "junit.xml"
        p.write_text(xml, encoding="utf-8")
        return {c.name: c.file for c in parse_junit(p, base)}

    def test_ac_verify_engine_132_testcase_and_inherited_suite_files(self) -> None:
        got = self.parse(
            '<testsuites file="ignored/top.py">'
            '<testsuite name="s" file="tests/test_suite.py">'
            '<testcase name="own" classname="Calculator" file="tests/test_calc.py"/>'
            '<testcase name="inherit" classname="Calculator"/>'
            '<testsuite name="inner" filepath="./tests/inner.test.ts">'
            '<testcase name="nested" classname="x"/>'
            '</testsuite>'
            '</testsuite>'
            '<testsuite name="bare"><testcase name="none" classname="Calculator"/></testsuite>'
            '</testsuites>')
        self.assertEqual(got, {"own": "tests/test_calc.py", "inherit": "tests/test_suite.py",
                               "nested": "tests/inner.test.ts", "none": "ignored/top.py"})
        got = self.parse('<testsuite name="s"><testcase name="none" classname="C"/></testsuite>')
        self.assertEqual(got, {"none": None})

    def test_ac_verify_engine_132_paths_outside_the_repo_are_dropped(self) -> None:
        base = self.base / "wt"
        got = self.parse(
            '<testsuite name="s">'
            f'<testcase name="abs_in" classname="C" file="{base}/tests/test_a.py"/>'
            '<testcase name="abs_out" classname="C" file="/etc/passwd"/>'
            '<testcase name="up" classname="C" file="../outside.py"/>'
            '<testcase name="dot" classname="C" file="./tests/test_b.py"/>'
            '<testcase name="empty" classname="C" file=""/>'
            '<testcase name="nul" classname="C" file="tests/a&#10;b.py"/>'
            '</testsuite>', base)
        self.assertEqual(got, {"abs_in": "tests/test_a.py", "abs_out": None, "up": None,
                               "dot": "tests/test_b.py", "empty": None, "nul": "tests/a\nb.py"})
        got = self.parse(f'<testsuite name="s"><testcase name="abs" classname="C" file="{base}/t.py"/></testsuite>')
        self.assertEqual(got, {"abs": None})  # absolute, and no base to make it relative


class CaseDictTest(unittest.TestCase):
    def test_ac_verify_engine_132_case_dict_and_receipt_carry_file(self) -> None:
        d = engine._case_dict(Case("test_ac_calc_1", "Calculator", "passed", ["AC-calc-1"], "tests/test_calc.py"))
        self.assertEqual(d["file"], "tests/test_calc.py")
        old = engine._case_dict(Case("test_ac_calc_1", "Calculator", "passed", ["AC-calc-1"]))
        self.assertNotIn("file", old)  # old shape: no key
        base = {"test_files_hash": "h", "tree_hash": "t", "snapshot": "s", "log_sha256": "l"}
        self.assertEqual(data_problems("green", {**base, "cases": [d]}), [])
        self.assertEqual(data_problems("green", {**base, "cases": [old]}), [])
        for bad in (5, None, ["x"], {"a": 1}):
            self.assertTrue(data_problems("green", {**base, "cases": [{**d, "file": bad}]}), bad)


class _Repo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name).resolve()
        self.root = base / "proj"
        self.root.mkdir()
        self._env = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(base / "home")})
        self._env.start()
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(
            "---\nfeature: calc\npaths: [calc.py]\n---\n# calc\n- [AC-calc-1] mul multiplies\n")
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\njunit.xml\n")
        (self.root / ".verify" / "config.yaml").write_text(
            f"test_command: ['{sys.executable}', 'tests/run.py']\njunit_path: .verify/junit.xml\n"
            "impl_globs: ['calc.py']\ntest_globs: ['tests/**']\n")
        (self.root / "calc.py").write_text("def mul(a, b):\n    return 0\n")
        (self.root / "tests").mkdir()
        # A runner that reports classname "Calculator" (no path) and the file
        # only through the JUnit `file` attribute.
        (self.root / "tests" / "run.py").write_text(
            "import sys, traceback\nsys.path.insert(0, '.')\nns = {}\nstatus = ''\n"
            "try:\n    exec(open('tests/test_calc.py').read(), ns)\n    ns['test_ac_calc_1']()\n"
            "except Exception:\n    status = '<failure message=\"x\"/>'\n"
            "open('.verify/junit.xml', 'w').write('<testsuite name=\"s\"><testcase name=\"test_ac_calc_1\" "
            "classname=\"Calculator\" file=\"tests/test_calc.py\">' + status + '</testcase></testsuite>')\n"
            "sys.exit(1 if status else 0)\n")
        (self.root / "tests" / "test_calc.py").write_text(
            "from calc import mul\n\n\ndef test_ac_calc_1():\n    assert mul(2, 3) == 6\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "init")

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def status(self):
        return next(s for s in engine.status(self.root) if s.feature == "calc")


class EndToEndTest(_Repo):
    def test_ac_verify_engine_132_gutting_a_test_located_only_by_file_stales_green(self) -> None:
        res = engine.red(self.root, "calc", ["AC-calc-1"])
        self.assertTrue(res.get("ok"), res)
        (self.root / "calc.py").write_text("def mul(a, b):\n    return a * b\n")
        res = engine.green(self.root, "calc", mutation=False)
        self.assertTrue(res.get("ok"), res)
        spec = load_specs(self.root)[0]
        cfg = load_config(self.root)
        from auto_skills_fetcher.verify.hashing import _git_files, receipt_cases

        self.assertIn("tests/test_calc.py", feature_files(cfg, spec, _git_files(self.root),
                                                          receipt_cases(self.root, "calc")))
        st = self.status()
        self.assertEqual(st.acs["AC-calc-1"], "pass", st.gaps)
        self.assertFalse([g for g in st.gaps if "綠燈紀錄的樹雜湊" in g], st.gaps)
        (self.root / "tests" / "test_calc.py").write_text("def test_ac_calc_1():\n    assert True\n")
        st = self.status()
        self.assertFalse(st.green)
        self.assertTrue([g for g in st.gaps if "綠燈紀錄的樹雜湊" in g], st.gaps)


class UnlocatedCaseTest(_Repo):
    def _green(self, case: dict) -> None:
        base = {"test_files_hash": "h", "snapshot": "s", "log_sha256": "l"}
        append_entry(self.root, "calc", "red", {**base, "ac_ids": ["AC-calc-1"], "impl_hash": "i",
                                                "cases": [{**case, "status": "failed"}]})
        append_entry(self.root, "calc", "green", {**base, "tree_hash": "t", "cases": [case]})

    def test_ac_verify_engine_132_passing_case_without_a_test_file_fails_closed(self) -> None:
        self._green({"name": "test_ac_calc_1", "classname": "Calculator", "status": "passed",
                     "ac_ids": ["AC-calc-1"]})
        st = compute_status(self.root, load_specs(self.root)[0], "t")
        self.assertEqual(st.acs["AC-calc-1"], "fail", st.gaps)
        self.assertTrue([g for g in st.gaps if "AC-calc-1" in g and "測試檔" in g], st.gaps)
        self.assertFalse(st.green)

    def test_ac_verify_engine_132_old_receipts_without_file_still_verify(self) -> None:
        self._green({"name": "test_ac_calc_1", "classname": "tests.test_calc", "status": "passed",
                     "ac_ids": ["AC-calc-1"]})
        st = compute_status(self.root, load_specs(self.root)[0], "t")
        self.assertEqual(st.acs["AC-calc-1"], "pass", st.gaps)

    def test_ac_verify_engine_132_file_outside_the_listing_fails_closed(self) -> None:
        self._green({"name": "test_ac_calc_1", "classname": "Calculator", "status": "passed",
                     "ac_ids": ["AC-calc-1"], "file": "tests/gone.py"})
        st = compute_status(self.root, load_specs(self.root)[0], "t")
        self.assertEqual(st.acs["AC-calc-1"], "fail", st.gaps)
        self._green({"name": "test_ac_calc_1", "classname": "Calculator", "status": "passed",
                     "ac_ids": ["AC-calc-1"], "file": "tests/test_calc.py"})
        st = compute_status(self.root, load_specs(self.root)[0], "t")
        self.assertEqual(st.acs["AC-calc-1"], "pass", st.gaps)


    def test_ac_verify_engine_132_legacy_ac_whose_test_file_is_hashed_passes(self) -> None:
        (self.root / "specs" / "leg.md").write_text(
            "---\nfeature: leg\npaths: []\n---\n# leg\n- [AC-leg-1] `tests/test_calc.py` ok (legacy)\n")
        spec = next(s for s in load_specs(self.root) if s.feature == "leg")
        # The case must identify the named file (AC-135): the full module path does.
        case = {"name": "test_x", "classname": "tests.test_calc", "status": "passed", "ac_ids": ["AC-leg-1"]}
        append_entry(self.root, "leg", "green", {"test_files_hash": "h", "snapshot": "s", "log_sha256": "l",
                                                 "tree_hash": "t", "cases": [case]})
        self.assertEqual(compute_status(self.root, spec, "t").acs["AC-leg-1"], "pass")
        (self.root / "tests" / "test_calc.py").unlink()
        self.assertEqual(compute_status(self.root, spec, "t").acs["AC-leg-1"], "fail")


if __name__ == "__main__":
    unittest.main()
