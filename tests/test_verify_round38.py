"""Codex round-38 fixes for verify-engine:

AC-136: one function (`hashing.resolve_case_file`) resolves a test case to
exactly one existing file of the checked version -- its `file`, else a
classname that names one existing path -- and everything that asks "which
file is this case in" (legacy targets, status gaps, replay, annotation)
calls it; unresolvable or ambiguous means "in no file".

AC-137: changed files are never parsed out of patch headers: the exact list
comes from `--name-status -z`, and each file's hunks from a separate
`git diff -- :(literal)<path>`, so names with edge whitespace, tabs, U+2028
or header-like text keep their hunks (weakening, changed lines)."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import engine, gates, mutation, selfcheck
from auto_skills_fetcher.verify.hashing import case_in_target, resolve_case_file
from auto_skills_fetcher.verify.receipts import append_entry, compute_status
from auto_skills_fetcher.verify.runner import Case, same_case
from auto_skills_fetcher.verify.spec import AC, LegacyTarget, Spec, load_specs

A = "tests/a/test_calc.py"
VENDOR = "vendor/tests/a/test_calc.py"


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True, check=True).stdout


# ---------------------------------------------------------------- AC-136


class ResolveCaseFileTest(unittest.TestCase):
    def test_ac_verify_engine_136_one_existing_file_or_none(self) -> None:
        files = {VENDOR, "tests/b/test_calc.py", "tests/x/test_calc.py"}
        self.assertEqual(resolve_case_file({"classname": "tests.a.test_calc"}, files), VENDOR)
        self.assertIsNone(resolve_case_file({"classname": "test_calc"}, files))  # ambiguous
        self.assertIsNone(resolve_case_file({"classname": "nothing.here"}, files))
        self.assertEqual(resolve_case_file({"classname": "x", "file": VENDOR}, files), VENDOR)
        self.assertIsNone(resolve_case_file({"classname": "tests.b.test_calc", "file": A}, files))  # not there
        self.assertEqual(resolve_case_file({"classname": "x.Cls", "file": A}, None), A)  # no listing: trust file
        self.assertIsNone(resolve_case_file({"classname": "tests.a.test_calc"}, None))

    def test_ac_verify_engine_136_in_target_means_resolved_to_the_target(self) -> None:
        t = LegacyTarget(A, None, "test_mul")
        case = Case("test_mul", "tests.a.test_calc", "passed")
        self.assertFalse(case_in_target(t, case, {VENDOR}))
        self.assertFalse(case_in_target(t, case, {A, VENDOR}))  # ambiguous (root unknown): fails closed
        self.assertTrue(case_in_target(t, case, {A, "tests/b/test_calc.py"}))
        self.assertFalse(case_in_target(t, case, set()))  # target missing: cannot pass
        self.assertFalse(case_in_target(t, Case("test_mul", "test_calc", "passed", [], A), {VENDOR}))
        self.assertFalse(same_case({"name": "test_mul", "classname": "tests.a.test_calc", "file": A},
                                   Case("test_mul", "tests.a.test_calc", "passed"), {VENDOR}))
        spec = Spec(feature="calc", paths=["calc.py"],
                           acs=[AC("AC-calc-1", f"`{A}::test_mul` x", legacy=True)])
        c = Case("test_mul", "tests.a.test_calc", "passed", ["AC-calc-1"])
        engine.annotate_cases(spec, [c], [VENDOR])
        self.assertEqual(c.ac_ids, [])


class _Repo(unittest.TestCase):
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
            f"---\nfeature: calc\npaths: [calc.py]\n---\n# calc\n- [AC-calc-1] `{A}::test_mul` mul (legacy)\n"
            "- [AC-calc-2] plain\n")
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\n")
        (self.root / ".verify" / "config.yaml").write_text(
            "impl_globs: ['calc.py', '*.py ']\ntest_globs: ['tests/**', 'vendor/**']\n")
        (self.root / "calc.py").write_text("def mul(a, b):\n    return a * b\n")
        (self.root / "vendor" / "tests" / "a").mkdir(parents=True)
        (self.root / VENDOR).write_text("def test_mul():\n    assert True\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "init")

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def green(self, cases: list[dict]) -> None:
        append_entry(self.root, "calc", "green", {"test_files_hash": "h", "snapshot": "s", "log_sha256": "l",
                                                  "tree_hash": "t", "cases": cases})


class StatusResolutionTest(_Repo):
    def test_ac_verify_engine_136_vendor_copy_does_not_satisfy_the_named_file(self) -> None:
        spec = load_specs(self.root)[0]
        self.green([{"name": "test_mul", "classname": "tests.a.test_calc", "status": "passed",
                     "ac_ids": ["AC-calc-1"]}])
        st = compute_status(self.root, spec, "t")
        self.assertNotEqual(st.acs["AC-calc-1"], "pass", st.gaps)

    def test_ac_verify_engine_136_missing_target_file_cannot_pass(self) -> None:
        spec = load_specs(self.root)[0]
        self.green([{"name": "test_mul", "classname": "x", "file": A, "status": "passed", "ac_ids": ["AC-calc-1"]}])
        self.assertNotEqual(compute_status(self.root, spec, "t").acs["AC-calc-1"], "pass")

    def test_ac_verify_engine_136_ambiguous_case_is_a_gap(self) -> None:
        (self.root / "tests" / "b").mkdir(parents=True)
        (self.root / "tests" / "b" / "test_plain.py").write_text("def test_p():\n    assert 1\n")
        (self.root / "vendor" / "test_plain.py").write_text("def test_p():\n    assert 1\n")
        spec = load_specs(self.root)[0]
        case = {"name": "test_ac_calc_2", "classname": "test_plain", "ac_ids": ["AC-calc-2"]}
        append_entry(self.root, "calc", "red", {"test_files_hash": "h", "snapshot": "s", "log_sha256": "l",
                                                "impl_hash": "i", "ac_ids": ["AC-calc-2"],
                                                "cases": [{**case, "status": "failed"}]})
        self.green([{**case, "status": "passed"}])
        st = compute_status(self.root, spec, "t")
        self.assertEqual(st.acs["AC-calc-2"], "fail", st.gaps)
        self.assertTrue([g for g in st.gaps if "AC-calc-2" in g and "測試檔" in g], st.gaps)


# ---------------------------------------------------------------- AC-137

ODD_TESTS = ["tests/test_x.py ", "tests/test_x.py\t", "tests/test_x.py ", "tests/ test_x.py",
             "tests/+++ b/test_x.py", "tests/--- a/test_x.py", "tests/@@ -1 +1 @@.py", "tests/diff --git a.py"]


class _DiffRepo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name).resolve()
        self.root = base / "proj"
        self.root.mkdir()
        self._env = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(base / "home"), "VERIFY_BASE": "",
                                                 "GITHUB_BASE_REF": ""})
        self._env.start()
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\n")
        (self.root / ".verify" / "config.yaml").write_text("impl_globs: ['src/**']\ntest_globs: ['tests/**']\n")
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text("---\nfeature: calc\npaths: ['src/**']\n---\n- [AC-calc-1] x\n")
        (self.root / "tests").mkdir()
        (self.root / "src").mkdir()
        (self.root / "tests" / "test_x.py").write_text("import pytest\n\n\ndef test_a():\n    assert True\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "init")
        self.base = _git(self.root, "rev-parse", "HEAD").strip()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()


SKIP_LINE = "    pytest." + "skip('off')"  # split so this file itself adds no skip call
SKIPPED = "import pytest\n\n\ndef test_a():\n" + SKIP_LINE + "\n    assert True\n"


class DiffFilesTest(_DiffRepo):
    def test_ac_verify_engine_137_hunks_stay_with_their_exact_names(self) -> None:
        for name in ODD_TESTS:
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text("import pytest\n\n\ndef test_a():\n    assert True\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "odd", "--no-verify")
        for name in ODD_TESTS:
            (self.root / name).write_text(SKIPPED)
        got = selfcheck.changed_files(self.root)
        self.assertEqual(set(got), set(ODD_TESTS))
        for name in ODD_TESTS:
            self.assertEqual(got[name]["status"], "modified", repr(name))
            self.assertIn((5, SKIP_LINE), got[name]["added"], repr(name))
        _git(self.root, "add", "-A")
        staged = selfcheck.diff_files(self.root, "--cached", "HEAD")
        self.assertEqual({k: v["added"] for k, v in staged.items()}, {k: v["added"] for k, v in got.items()})

    def test_ac_verify_engine_137_weakening_in_odd_names_blocks_precommit_and_ci(self) -> None:
        for name in ODD_TESTS:
            with self.subTest(name=name):
                (self.root / name).parent.mkdir(parents=True, exist_ok=True)
                (self.root / name).write_text("import pytest\n\n\ndef test_a():\n    assert True\n")
                _git(self.root, "add", "-A")
                _git(self.root, "commit", "-qm", "add", "--no-verify")
                head = _git(self.root, "rev-parse", "HEAD").strip()
                (self.root / name).write_text(SKIPPED)
                _git(self.root, "add", "-A")
                ok, msg = gates.gate(self.root, "precommit")
                self.assertFalse(ok, msg)
                self.assertIn("測試被弱化", msg)
                _git(self.root, "commit", "-qm", "skip", "--no-verify")
                with mock.patch.dict(os.environ, {"VERIFY_BASE": head}):
                    ok, msg = gates.gate(self.root, "ci", rerun_suite=False)
                self.assertFalse(ok, msg)
                self.assertIn("測試被弱化", msg)

    def test_ac_verify_engine_137_changed_lines_keep_exact_names(self) -> None:
        names = ["src/calc.py ", "src/calc.py\t", "src/+++ b/calc.py", "src/ calc.py"]
        for name in names:
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text("def f():\n    return 1\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "impl", "--no-verify")
        for name in names:
            (self.root / name).write_text("def f():\n    return 2\n")
        got = mutation.changed_lines(self.root)
        self.assertEqual(got, {name: {2} for name in names})


class MutationSurvivorsTest(unittest.TestCase):
    """Survivors of the round-37 mutation run that were real gaps."""

    def test_ac_verify_engine_136_junit_file_rejects_non_strings(self) -> None:
        from auto_skills_fetcher.verify.runner import junit_file

        for bad in (5, ["tests/x.py"], {"a": 1}, b"tests/x.py", None, ""):
            self.assertIsNone(junit_file(bad), repr(bad))
        self.assertEqual(junit_file("tests/x.py"), "tests/x.py")

    def test_ac_verify_engine_136_legacy_round_trip_checks_every_field(self) -> None:
        from auto_skills_fetcher.verify import init as verify_init

        real = verify_init._legacy_spec
        for broken in (lambda fs: real(fs[:-1]), lambda fs: real(fs).replace("(legacy)", ""),
                       lambda fs: real(fs).replace("paths: []", "paths: [x]"),
                       lambda fs: real(fs).replace("# legacy", "# other")):
            with mock.patch.object(verify_init, "_legacy_spec", broken):
                self.assertFalse(verify_init.legacy_spec_round_trips(["tests/test_a.py", "tests/test_b.py"]))
        self.assertTrue(verify_init.legacy_spec_round_trips(["tests/test_a.py", "tests/test_b.py"]))


if __name__ == "__main__":
    unittest.main()
