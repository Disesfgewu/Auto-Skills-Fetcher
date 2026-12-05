"""Codex round-37 fix for verify-engine: a legacy AC's named test file is the
only way it can be satisfied, on every path a case can gain an AC id or be
matched to a recorded case (AC-135):

1. an AC id from the case's own name or classname (runner._ac_ids),
2. legacy annotation (engine.annotate_cases),
3. recorded receipts read by status (receipts.compute_status),
4. receipt replay (runner.same_case, recorded vs re-run),
5. the whole green flow (engine.green -> status).
Claims can only fail an AC, never satisfy it, so they are not a path."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import engine
from auto_skills_fetcher.verify.receipts import append_entry, compute_status
from auto_skills_fetcher.verify.runner import Case, same_case
from auto_skills_fetcher.verify.spec import AC, Spec, load_specs

A, B = "tests/a/test_calc.py", "tests/b/test_calc.py"


def _spec(token: str) -> Spec:
    return Spec(feature="calc", paths=["calc.py"], acs=[AC("AC-calc-1", f"`{token}` x", legacy=True)])


class OwnNameIdsTest(unittest.TestCase):
    """Path 1: ids a case got from its own name/classname are removed when
    the AC's legacy target names another file."""

    def test_ac_verify_engine_135_name_derived_id_from_another_file_is_removed(self) -> None:
        spec = _spec(f"{A}::test_ac_calc_1")
        b = Case("test_ac_calc_1", "test_calc", "passed", ["AC-calc-1"], B)
        engine.annotate_cases(spec, [b], [A, B])
        self.assertEqual(b.ac_ids, [])
        cls = Case("test_x", "tests.b.test_ac_calc_1", "passed", ["AC-calc-1"])  # id from the classname
        engine.annotate_cases(_spec(A), [cls], [A, B])
        self.assertEqual(cls.ac_ids, [])
        short = Case("test_ac_calc_1", "test_calc", "passed", ["AC-calc-1"])  # ambiguous: no file
        engine.annotate_cases(spec, [short], [A, B])
        self.assertEqual(short.ac_ids, [])
        a = Case("test_ac_calc_1", "test_calc", "passed", ["AC-calc-1"], A)
        engine.annotate_cases(spec, [a], [A, B])
        self.assertEqual(a.ac_ids, ["AC-calc-1"])
        other = Case("test_ac_other_1", "x", "passed", ["AC-other-1"], B)  # not a legacy AC here: kept
        engine.annotate_cases(spec, [other], [A, B])
        self.assertEqual(other.ac_ids, ["AC-other-1"])


class AnnotationTest(unittest.TestCase):
    """Path 2: annotation never adds the id to a same-named case elsewhere."""

    def test_ac_verify_engine_135_annotation_needs_the_named_file(self) -> None:
        for token in (A, f"{A}::test_mul"):
            c = Case("test_mul", "test_calc", "passed", [], B)
            engine.annotate_cases(_spec(token), [c], [A, B])
            self.assertEqual(c.ac_ids, [], token)


class ReplayTest(unittest.TestCase):
    """Path 4: recorded vs re-run is asymmetric."""

    def test_ac_verify_engine_135_same_case_is_recorded_vs_rerun(self) -> None:
        rec_a = {"name": "test_mul", "classname": "test_calc", "file": A}
        old = {"name": "test_mul", "classname": "test_calc"}
        self.assertTrue(same_case(old, Case("test_mul", "test_calc", "passed", [], B)))  # old receipt
        self.assertTrue(same_case(old, Case("test_mul", "test_calc", "passed")))
        self.assertTrue(same_case(rec_a, Case("test_mul", "test_calc", "passed", [], A)))
        self.assertFalse(same_case(rec_a, Case("test_mul", "test_calc", "passed", [], B)))
        # re-run without file: only a classname that names exactly that file
        self.assertFalse(same_case(rec_a, Case("test_mul", "test_calc", "passed"), {A, B}))
        self.assertFalse(same_case(rec_a, Case("test_mul", "test_calc", "passed")))
        self.assertTrue(same_case(rec_a, Case("test_mul", "test_calc", "passed"), {A, "calc.py"}))
        full = {"name": "test_mul", "classname": "tests.a.test_calc", "file": A}
        self.assertTrue(same_case(full, Case("test_mul", "tests.a.test_calc", "passed"), {A, B}))
        self.assertFalse(same_case({**full, "file": B}, Case("test_mul", "tests.a.test_calc", "passed"), {A, B}))

    def test_ac_verify_engine_135_replay_with_a_fileless_rerun(self) -> None:
        rec = [{"name": "test_mul", "classname": "test_calc", "status": "passed", "file": A}]
        run = [Case("test_mul", "test_calc", "passed")]
        self.assertTrue(engine._replay_mismatches(rec, run, {A, B}))
        self.assertEqual(engine._replay_mismatches(rec, run, {A}), [])


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True, check=True).stdout


class _Repo(unittest.TestCase):
    token = f"{A}::test_ac_calc_1"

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
            f"---\nfeature: calc\npaths: [calc.py]\n---\n# calc\n- [AC-calc-1] `{self.token}` mul (legacy)\n")
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\njunit.xml\n")
        (self.root / ".verify" / "config.yaml").write_text(
            f"test_command: ['{sys.executable}', 'tests/run.py']\njunit_path: .verify/junit.xml\n"
            "impl_globs: ['calc.py']\ntest_globs: ['tests/**']\n")
        (self.root / "calc.py").write_text("def mul(a, b):\n    return a * b\n")
        for d in ("a", "b"):
            (self.root / "tests" / d).mkdir(parents=True)
            (self.root / "tests" / d / "test_calc.py").write_text("def test_ac_calc_1():\n    pass\n")
        (self.root / "tests" / "run.py").write_text(
            "open('.verify/junit.xml', 'w').write('<testsuite name=\"s\"><testcase name=\"test_ac_calc_1\" "
            f"classname=\"test_calc\" file=\"{B}\"/></testsuite>')\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "init")

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()


class StatusFromReceiptsTest(_Repo):
    """Path 3: a receipt (e.g. written before this fix) whose case from the
    other file carries the legacy AC id does not satisfy it."""

    def test_ac_verify_engine_135_recorded_case_from_another_file_does_not_pass(self) -> None:
        spec = load_specs(self.root)[0]
        for case in ({"name": "test_ac_calc_1", "classname": "test_calc", "file": B},
                     {"name": "test_ac_calc_1", "classname": "test_calc"},
                     {"name": "test_ac_calc_1", "classname": "tests.b.test_calc"}):
            append_entry(self.root, "calc", "green", {"test_files_hash": "h", "snapshot": "s", "log_sha256": "l",
                                                      "tree_hash": "t",
                                                      "cases": [{**case, "status": "passed", "ac_ids": ["AC-calc-1"]}]})
            st = compute_status(self.root, spec, "t")
            self.assertNotEqual(st.acs["AC-calc-1"], "pass", (case, st.gaps))
        append_entry(self.root, "calc", "green", {"test_files_hash": "h", "snapshot": "s", "log_sha256": "l",
                                                  "tree_hash": "t",
                                                  "cases": [{"name": "test_ac_calc_1", "classname": "test_calc",
                                                             "file": A, "status": "passed", "ac_ids": ["AC-calc-1"]}]})
        self.assertEqual(compute_status(self.root, spec, "t").acs["AC-calc-1"], "pass")


class GreenFlowTest(_Repo):
    """Path 5: the reporter names the test after the AC, but only in tests/b."""

    def test_ac_verify_engine_135_name_matching_test_in_another_file_is_not_green(self) -> None:
        res = engine.green(self.root, "calc", mutation=False)
        st = next(s for s in engine.status(self.root) if s.feature == "calc")
        self.assertNotEqual(st.acs["AC-calc-1"], "pass", (res, st.gaps))
        self.assertFalse(st.green)


if __name__ == "__main__":
    unittest.main()
