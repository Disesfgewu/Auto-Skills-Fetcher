from __future__ import annotations

import ast
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from auto_skills_fetcher.verify.config import load_config
from auto_skills_fetcher.verify.mutation import (
    MAX_MUTANTS,
    Mutant,
    changed_lines,
    generate_python_mutants,
    importing_tests,
    parse_stryker_report,
    run_mutation,
)


def _has_pytest() -> bool:
    try:
        return subprocess.run(
            ["python3", "-m", "pytest", "--version"], capture_output=True
        ).returncode == 0
    except OSError:
        return False


HAS_PYTEST = _has_pytest()


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com",
    )
    return subprocess.run(
        ["git", *args], cwd=root, env=env, capture_output=True, text=True, check=True
    ).stdout


SRC = """def is_adult(age):
    if age >= 18:
        return True
    return False


def total(a, b):
    return a + b
"""


class GenerateTest(unittest.TestCase):
    def test_generates_comparison_and_return_mutants(self) -> None:
        mutants = generate_python_mutants(SRC, None)
        self.assertTrue(mutants)
        ops = {m.op for m, _ in mutants}
        for op in ("compare", "binop", "return-none", "bool-const", "number+1"):
            self.assertIn(op, ops)
        for m, code in mutants:
            self.assertIsInstance(m, Mutant)
            ast.parse(code)  # every mutant is valid Python
            self.assertNotEqual(ast.dump(ast.parse(code)), ast.dump(ast.parse(SRC)))
        by_op = {m.op: code for m, code in mutants}
        self.assertIn("age > 18", by_op["compare"])
        self.assertIn("a - b", by_op["binop"])
        self.assertIn("19", by_op["number+1"])
        descs = [m.description for m, _ in mutants]
        self.assertTrue(any(">=" in d and ">" in d for d in descs), descs)

    def test_bool_op_and_eq_swaps(self) -> None:
        src = "def f(a, b):\n    return a == 1 and b != 2\n"
        codes = [code for _, code in generate_python_mutants(src, None)]
        self.assertTrue(any("a == 1 or b != 2" in c for c in codes), codes)
        self.assertTrue(any("a != 1 and" in c for c in codes), codes)
        self.assertTrue(any("b == 2" in c for c in codes), codes)
        self.assertTrue(any("return None" in c for c in codes), codes)

    def test_only_mutates_selected_lines(self) -> None:
        mutants = generate_python_mutants(SRC, {8})
        self.assertTrue(mutants)
        self.assertEqual({m.lineno for m, _ in mutants}, {8})
        self.assertEqual({m.op for m, _ in mutants}, {"binop", "return-none"})
        self.assertEqual(generate_python_mutants(SRC, set()), [])

    def test_caps_at_30(self) -> None:
        src = "def f(x):\n" + "".join(f"    x = x + {i}\n" for i in range(40)) + "    return x\n"
        self.assertEqual(len(generate_python_mutants(src, None)), MAX_MUTANTS)
        self.assertEqual(MAX_MUTANTS, 30)

    def test_skips_module_level_statements(self) -> None:
        src = ("import os\nLIMIT = 3 + 4\nFLAG = True\n\n\nclass K:\n    N = 5\n\n\n"
               "def f(a, b=2):\n    return a + LIMIT\n")
        mutants = generate_python_mutants(src, None)
        self.assertTrue(mutants)
        self.assertEqual({m.lineno for m, _ in mutants}, {11})

    def test_ac_verify_engine_82_skips_class_attributes_of_function_local_class(self) -> None:
        src = ("def f():\n"
               "    class K:\n"
               "        N = 5\n"
               "        def m(self):\n"
               "            return 7\n"
               "    return K\n")
        lines = {m.lineno for m, _ in generate_python_mutants(src, None)}
        self.assertNotIn(3, lines)
        self.assertIn(5, lines)

    def test_skips_print_and_logging_keyword_args(self) -> None:
        src = ("def f(x, log):\n"
               "    print(x, flush=True, end=1)\n"
               "    log.info('x', stacklevel=2)\n"
               "    return x > 1\n")
        mutants = generate_python_mutants(src, None)
        self.assertNotIn(2, {m.lineno for m, _ in mutants}, [str(m) for m, _ in mutants])
        self.assertNotIn(3, {m.lineno for m, _ in mutants}, [str(m) for m, _ in mutants])
        self.assertIn("compare", {m.op for m, _ in mutants})

    def test_spreads_sites_across_file(self) -> None:
        src = "def f(x):\n" + "".join(f"    x = x + {i}\n" for i in range(40)) + "    return x\n"
        lines = sorted(m.lineno for m, _ in generate_python_mutants(src, None, limit=4))
        self.assertEqual(len(lines), 4)
        self.assertLess(lines[0], 12)
        self.assertGreater(lines[-1], 30)

    def test_no_mutate_pragma_excludes_and_reports(self) -> None:
        src = ("def f(a, b):\n"
               "    if a > b:  # verify: no-mutate (equivalent: a == b returns b anyway)\n"
               "        return a\n"
               "    return b\n")
        excluded: list = []
        mutants = generate_python_mutants(src, None, excluded=excluded)
        self.assertNotIn(2, {m.lineno for m, _ in mutants})
        self.assertTrue(mutants)
        self.assertTrue(excluded)
        self.assertEqual({m.lineno for m in excluded}, {2})

    def test_syntax_error_source_yields_nothing(self) -> None:
        self.assertEqual(generate_python_mutants("def (:\n", None), [])


CALC = """def grade(score):
    if score >= 60:
        return "pass"
    return "fail"


def total(a, b):
    return a + b
"""

STRONG = """from calc import grade, total


def test_grade():
    assert grade(60) == "pass"
    assert grade(59) == "fail"


def test_total():
    assert total(2, 3) == 5
"""

WEAK = """from calc import grade, total


def test_grade():
    assert grade(70) is not None
    assert total(2, 3) is not None
"""


class _Repo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "proj"
        self.root.mkdir()
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / "pyproject.toml").write_text("[project]\nname = 'calc'\nversion = '0'\n")
        (self.root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
        (self.root / "calc.py").write_text("def grade(score):\n    return 'fail'\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")

    def tearDown(self) -> None:
        self._tmp.cleanup()


class ChangedLinesTest(_Repo):
    def test_diff_and_untracked(self) -> None:
        (self.root / "calc.py").write_text(CALC)
        (self.root / "new.py").write_text("A = 1\nB = 2\n")
        got = changed_lines(self.root)
        self.assertEqual(got["new.py"], {1, 2})
        self.assertTrue({2, 3, 4, 6, 7, 8} <= got["calc.py"], got)
        self.assertNotIn(1, got["calc.py"])  # `def grade` line unchanged

    def test_clean_tree_has_no_changes(self) -> None:
        self.assertEqual(changed_lines(self.root), {})


class RunMutationTest(_Repo):
    def setUp(self) -> None:
        super().setUp()
        if not HAS_PYTEST:
            self.skipTest("pytest is not installed")
        (self.root / "calc.py").write_text(CALC)
        (self.root / "tests").mkdir()
        self.cfg = load_config(self.root)

    def test_run_mutation_scores_on_tiny_repo(self) -> None:
        (self.root / "tests" / "test_calc.py").write_text(STRONG)
        before = (self.root / "calc.py").read_text()
        changed = changed_lines(self.root)
        self.assertIn("tests/test_calc.py", changed)  # untracked test file
        strong = run_mutation(self.root, self.cfg, {"calc.py": changed["calc.py"]}, [])
        self.assertIsNone(strong.get("error"), strong.get("error"))
        self.assertGreater(strong["total"], 0)
        self.assertEqual(strong["killed"], strong["total"], strong["survived"])
        self.assertEqual(strong["score"], 1.0)
        self.assertEqual(strong["survived"], [])
        self.assertEqual(strong["unsupported"], [])
        # User's tree untouched, worktree cleaned up.
        self.assertEqual((self.root / "calc.py").read_text(), before)
        wt = self.root / ".verify" / "worktrees"
        self.assertEqual(list(wt.iterdir()) if wt.exists() else [], [])
        self.assertTrue(Path(strong["log_path"]).is_file())

        (self.root / "tests" / "test_calc.py").write_text(WEAK)
        weak = run_mutation(self.root, self.cfg, {"calc.py": set(range(1, 9))}, [])
        self.assertIsNone(weak.get("error"), weak.get("error"))
        self.assertLess(weak["score"], 1.0)
        self.assertTrue(weak["survived"])
        self.assertTrue(all(isinstance(s, str) for s in weak["survived"]))

    def test_non_python_files_are_unsupported_or_scored(self) -> None:
        (self.root / "tests" / "test_calc.py").write_text(STRONG)
        (self.root / "notes.txt").write_text("hi\n")
        res = run_mutation(self.root, self.cfg, {"notes.txt": {1}, "calc.py": {2}}, [])
        self.assertIn("notes.txt", res["unsupported"])
        self.assertGreater(res["total"], 0)

    def test_mutant_budget_is_shared_across_files(self) -> None:
        # The first file must not use up the whole budget: every target file gets mutants.
        (self.root / "tests" / "test_calc.py").write_text(STRONG)
        (self.root / "aaa.py").write_text("def g(v):\n" + "".join(f"    v = v + {i}\n" for i in range(10)) + "    return v\n")
        res = run_mutation(self.root, self.cfg, {"aaa.py": set(range(1, 13)), "calc.py": set(range(1, 9))},
                           [], max_mutants=4)
        self.assertIsNone(res.get("error"), res.get("error"))
        self.assertEqual(res["total"], 4, res)
        log = Path(res["log_path"]).read_text()
        self.assertIn("## mutant calc.py:", log)
        self.assertIn("## mutant aaa.py:", log)

    def test_broken_baseline_reports_error(self) -> None:
        (self.root / "tests" / "test_calc.py").write_text(STRONG.replace("== 5\n", "== 6\n"))
        res = run_mutation(self.root, self.cfg, {"calc.py": {2}}, [])
        self.assertTrue(res.get("error"))
        self.assertEqual(res["total"], 0)

    def test_erroring_mutant_counts_as_killed(self) -> None:
        # A mutant that breaks import (runner-level error) is killed, not survived.
        (self.root / "tests" / "test_calc.py").write_text(WEAK)
        (self.root / "calc.py").write_text(
            "def grade(score):\n    return 1\ndef total(a, b):\n    return 0\n"
            "def _limit():\n    return 1 / (2 - 1)\nLIMIT = _limit()\n")
        res = run_mutation(self.root, self.cfg, {"calc.py": {6}}, [])
        self.assertIsNone(res.get("error"), res.get("error"))
        # Mutants: 2/(2-1), 1/(3-1), 1/(2-2) [ZeroDivisionError at import], 1/(2+1), return None.
        self.assertEqual(res["total"], 5, res)
        self.assertEqual(res["killed"], 1, res)
        self.assertEqual(len(res["survived"]), 4)

    def test_mutants_also_run_tests_that_import_the_module(self) -> None:
        # No test carries the AC id, but tests/test_calc.py imports calc: those
        # tests run against every mutant (not only the -k AC selection).
        (self.root / "tests" / "test_calc.py").write_text(STRONG)
        res = run_mutation(self.root, self.cfg, {"calc.py": set(range(1, 9))}, ["AC-calc-9"])
        self.assertIsNone(res.get("error"), res.get("error"))
        self.assertGreater(res["total"], 0)
        self.assertEqual(res["score"], 1.0, res["survived"])

    def test_pragma_excluded_mutants_listed(self) -> None:
        (self.root / "tests" / "test_calc.py").write_text(STRONG)
        (self.root / "calc.py").write_text(CALC.replace("return a + b", "return a + b  # verify: no-mutate"))
        res = run_mutation(self.root, self.cfg, {"calc.py": set(range(1, 9))}, [])
        self.assertIsNone(res.get("error"), res.get("error"))
        self.assertTrue(res["excluded"])
        self.assertTrue(all(":8 " in e for e in res["excluded"]), res["excluded"])
        self.assertNotIn(":8 ", " ".join(res["survived"]))


    def test_ac_verify_engine_92_prefix_collided_unselected_failure_is_ignored(self) -> None:
        # `-k ac_calc_1` also runs test_ac_calc_10 (in a file that does not
        # import calc); its failure must neither break the baseline nor kill mutants.
        (self.root / "tests" / "test_other.py").write_text("def test_ac_calc_10():\n    assert 1 == 2\n")
        (self.root / "tests" / "test_calc.py").write_text(STRONG)
        strong = run_mutation(self.root, self.cfg, {"calc.py": set(range(1, 9))}, ["AC-calc-1"])
        self.assertIsNone(strong.get("error"), strong.get("error"))
        self.assertGreater(strong["total"], 0)
        self.assertEqual(strong["score"], 1.0, strong["survived"])
        (self.root / "tests" / "test_calc.py").write_text(WEAK)
        weak = run_mutation(self.root, self.cfg, {"calc.py": set(range(1, 9))}, ["AC-calc-1"])
        self.assertIsNone(weak.get("error"), weak.get("error"))
        self.assertTrue(weak["survived"], weak)


class ImportingTestsTest(_Repo):
    def test_finds_tests_importing_module(self) -> None:
        pkg = self.root / "src" / "pkg"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text("")
        (pkg / "calc.py").write_text("def f():\n    return 1\n")
        t = self.root / "tests"
        t.mkdir()
        (t / "test_a.py").write_text("from pkg import calc\n")
        (t / "test_b.py").write_text("import pkg.calc as c\n")
        (t / "test_c.py").write_text("from pkg.calc import f\n")
        (t / "test_d.py").write_text("from pkg import (\n    other,\n    calc,\n)\n")
        (pkg / "test_e.py").write_text("from .calc import f\n")  # relative: resolved from its own package
        (t / "test_no.py").write_text("from pkg import other\nimport calculus\nfrom zzz.calc import f\n")
        cfg = load_config(self.root)
        got = importing_tests(self.root, cfg, "src/pkg/calc.py")
        self.assertEqual(got, ["src/pkg/test_e.py"] + [f"tests/test_{x}.py" for x in "abcd"])


    def test_relative_imports_match_only_the_module(self) -> None:
        pkg = self.root / "src" / "pkg"
        pkg.mkdir(parents=True)
        (pkg / "calc.py").write_text("def f():\n    return 1\n")
        (pkg / "sub").mkdir()
        (pkg / "test_a.py").write_text("from . import calc\n")
        (pkg / "sub" / "test_b.py").write_text("from .. import other, calc\n")
        (pkg / "test_no.py").write_text("from .other import calc_helper\nfrom . import other\n")
        cfg = load_config(self.root)
        self.assertEqual(importing_tests(self.root, cfg, "src/pkg/calc.py"),
                         ["src/pkg/sub/test_b.py", "src/pkg/test_a.py"])

    def test_ac_verify_engine_83_relative_import_of_same_named_object_elsewhere(self) -> None:
        pkg = self.root / "src" / "pkg"
        pkg.mkdir(parents=True)
        (pkg / "calc.py").write_text("def f():\n    return 1\n")
        src = self.root / "src"
        (src / "test_a.py").write_text("from .pkg import calc\n")
        (src / "test_no.py").write_text("from .other import calc\n")
        cfg = load_config(self.root)
        self.assertEqual(importing_tests(self.root, cfg, "src/pkg/calc.py"), ["src/test_a.py"])

class StrykerParseTest(unittest.TestCase):
    def test_parse_report_filters_lines(self) -> None:
        report = {
            "files": {
                "src/a.ts": {
                    "mutants": [
                        {"mutatorName": "EqualityOperator", "replacement": "<=",
                         "status": "Killed", "location": {"start": {"line": 3, "column": 1}}},
                        {"mutatorName": "BooleanLiteral", "replacement": "false",
                         "status": "Survived", "location": {"start": {"line": 4, "column": 1}}},
                        {"mutatorName": "StringLiteral", "replacement": "\"\"",
                         "status": "Survived", "location": {"start": {"line": 9, "column": 1}}},
                        {"mutatorName": "X", "status": "Timeout",
                         "location": {"start": {"line": 4, "column": 2}}},
                        {"mutatorName": "Y", "status": "Ignored",
                         "location": {"start": {"line": 4, "column": 3}}},
                    ]
                }
            }
        }
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "mutation.json"
            p.write_text(json.dumps(report))
            killed, survived = parse_stryker_report(p, {"src/a.ts": {3, 4}})
        self.assertEqual(len(killed), 2)
        self.assertEqual(len(survived), 1)
        self.assertEqual(survived[0].file, "src/a.ts")
        self.assertEqual(survived[0].lineno, 4)


if __name__ == "__main__":
    unittest.main()
