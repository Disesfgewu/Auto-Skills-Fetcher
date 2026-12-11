"""Codex round-36 fix for verify-engine: a test case is identified by its
file as well as its classname and name -- legacy AC mapping requires the case
to live in exactly the named file (its JUnit `file`, or a classname that
identifies the file uniquely), and receipt replay compares cases by the same
identity (AC-134)."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import engine
from auto_skills_fetcher.verify.runner import Case, case_identity, same_case
from auto_skills_fetcher.verify.spec import AC, Spec


def _spec(*texts: str) -> Spec:
    return Spec(feature="leg", paths=[], acs=[AC(f"AC-leg-{i}", t, legacy=True) for i, t in enumerate(texts, 1)])


A, B = "tests/a/test_calc.py", "tests/b/test_calc.py"


class LegacyMappingTest(unittest.TestCase):
    def ids(self, spec: Spec, cases: list[Case], files=None) -> list[list[str]]:
        return [c.ac_ids for c in engine.annotate_cases(spec, cases, files)]

    def test_ac_verify_engine_134_codex_case_in_another_directory_does_not_count(self) -> None:
        spec = _spec(f"`{A}::test_mul` mul")
        self.assertEqual(self.ids(spec, [Case("test_mul", "test_calc", "passed", [], B)]), [[]])
        self.assertEqual(self.ids(spec, [Case("test_mul", "test_calc", "passed", [], A)]), [["AC-leg-1"]])
        self.assertEqual(self.ids(spec, [Case("test_mul", "test_calc", "failed", [], A),
                                         Case("test_mul", "test_calc", "passed", [], B)]), [["AC-leg-1"], []])

    def test_ac_verify_engine_134_file_wins_over_classname(self) -> None:
        for token in (f"`{A}`", f"`{A}::test_mul`", f"`{A}::Cls::test_mul`"):
            spec = _spec(token + " x")
            cls = "tests.a.test_calc.Cls" if "Cls" in token else "tests.a.test_calc"
            self.assertEqual(self.ids(spec, [Case("test_mul", cls, "passed", [], B)]), [[]], token)
            self.assertEqual(self.ids(spec, [Case("test_mul", cls, "passed", [], A)]), [["AC-leg-1"]], token)
        spec = _spec(f"`{A}::Cls::test_mul` x")
        self.assertEqual(self.ids(spec, [Case("test_mul", "Cls", "passed", [], A)]), [["AC-leg-1"]])
        self.assertEqual(self.ids(spec, [Case("test_mul", "Other", "passed", [], A)]), [[]])
        spec = _spec(f"`{A}::test_mul` x")  # module-level only
        self.assertEqual(self.ids(spec, [Case("test_mul", "tests.a.test_calc.Cls", "passed", [], A)]), [[]])

    def test_ac_verify_engine_134_short_classname_needs_a_unique_file(self) -> None:
        spec = _spec(f"`{A}::test_mul` mul", f"`{A}` all")
        short = [Case("test_mul", "test_calc", "passed")]
        self.assertEqual(self.ids(spec, short, [A, B]), [[]])
        self.assertEqual(self.ids(spec, [Case("test_mul", "test_calc", "passed")], None), [[]])
        self.assertEqual(self.ids(spec, [Case("test_mul", "test_calc", "passed")], [A, "calc.py"]),
                         [["AC-leg-1", "AC-leg-2"]])
        self.assertEqual(self.ids(spec, [Case("test_mul", "a.test_calc", "passed")], [A, B]),
                         [["AC-leg-1", "AC-leg-2"]])
        full = [Case("test_mul", "tests.a.test_calc", "passed")]  # the full module path names the file
        self.assertEqual(self.ids(spec, full, [A, B]), [["AC-leg-1", "AC-leg-2"]])
        # ... among the checked version's files: no listing, no resolution (AC-136)
        self.assertEqual(self.ids(spec, [Case("test_mul", "tests.a.test_calc", "passed")], None), [[]])
        self.assertEqual(self.ids(spec, [Case("test_mul", "tests.b.test_calc", "passed")], [A, B]), [[]])


class CaseIdentityTest(unittest.TestCase):
    def test_ac_verify_engine_134_identity_includes_the_file(self) -> None:
        a = Case("test_mul", "test_calc", "passed", [], A)
        b = Case("test_mul", "test_calc", "passed", [], B)
        self.assertNotEqual(case_identity(a), case_identity(b))
        self.assertEqual(case_identity(a), case_identity({"name": "test_mul", "classname": "test_calc", "file": A}))
        self.assertFalse(same_case(a, b))
        self.assertTrue(same_case({"name": "test_mul", "classname": "test_calc"}, a))  # old receipt: no file
        self.assertTrue(same_case({"name": "test_mul", "classname": "test_calc", "file": A}, a))
        self.assertFalse(same_case({"name": "test_mul", "classname": "test_calc", "file": B}, a))
        self.assertFalse(same_case({"name": "test_x", "classname": "test_calc", "file": A}, a))

    def test_ac_verify_engine_134_replay_compares_by_identity(self) -> None:
        run = [Case("test_mul", "test_calc", "failed", [], A), Case("test_mul", "test_calc", "passed", [], B)]
        rec_b = [{"name": "test_mul", "classname": "test_calc", "status": "passed", "file": B}]
        rec_a = [{"name": "test_mul", "classname": "test_calc", "status": "passed", "file": A}]
        self.assertEqual(engine._replay_mismatches(rec_b, run), [])
        self.assertTrue(engine._replay_mismatches(rec_a, run))
        old = [{"name": "test_mul", "classname": "test_calc", "status": "passed"}]  # no file: every same-named case
        self.assertTrue(engine._replay_mismatches(old, run))
        self.assertEqual(engine._replay_mismatches(old, run[1:]), [])
        self.assertTrue(engine._replay_mismatches([{**rec_b[0], "file": "tests/c/test_calc.py"}], run))


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True, check=True).stdout


class EndToEndTest(unittest.TestCase):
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
            f"---\nfeature: calc\npaths: [calc.py]\n---\n# calc\n- [AC-calc-1] `{A}::test_mul` mul (legacy)\n")
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\njunit.xml\n")
        (self.root / ".verify" / "config.yaml").write_text(
            f"test_command: ['{sys.executable}', 'tests/run.py']\njunit_path: .verify/junit.xml\n"
            "impl_globs: ['calc.py']\ntest_globs: ['tests/**']\n")
        (self.root / "calc.py").write_text("def mul(a, b):\n    return a * b\n")
        for d in ("a", "b"):
            (self.root / "tests" / d).mkdir(parents=True)
            (self.root / "tests" / d / "test_calc.py").write_text("def test_mul():\n    pass\n")
        # Only tests/b reports a case; the named file tests/a ran nothing.
        (self.root / "tests" / "run.py").write_text(
            "open('.verify/junit.xml', 'w').write('<testsuite name=\"s\"><testcase name=\"test_mul\" "
            f"classname=\"test_calc\" file=\"{B}\"/></testsuite>')\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "init")

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def test_ac_verify_engine_134_named_file_that_ran_nothing_is_not_green(self) -> None:
        res = engine.green(self.root, "calc", mutation=False)
        st = next(s for s in engine.status(self.root) if s.feature == "calc")
        self.assertNotEqual(st.acs["AC-calc-1"], "pass", (res, st.gaps))
        self.assertFalse(st.green)


if __name__ == "__main__":
    unittest.main()
