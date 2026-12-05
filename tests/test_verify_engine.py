"""End-to-end engine flow on a tiny repo: spec -> test -> red -> impl -> green
(+mutation) -> status -> (fake) review -> green; then weakening is caught by
selfcheck and by the pre-commit gate. Codex is never really called."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import engine, gates, state
from auto_skills_fetcher.verify import init as verify_init
from auto_skills_fetcher.verify.receipts import append_entry, read_entries, verify_chain


def _has_pytest() -> bool:
    try:
        return subprocess.run(
            ["python3", "-m", "pytest", "--version"], capture_output=True
        ).returncode == 0
    except OSError:
        return False


HAS_PYTEST = _has_pytest()

CALC_STUB = "def mul(a, b):\n    return 0\n"
CALC_IMPL = "def mul(a, b):\n    if a == 0:\n        return 0\n    return a * b\n"

TEST_CALC = '''import unittest

from calc import mul


class CalcTest(unittest.TestCase):
    def test_ac_calc_1(self):
        self.assertEqual(mul(2, 3), 6)
        self.assertEqual(mul(0, 5), 0)
        self.assertEqual(mul(4, 1), 4)
'''

SPEC = """---
feature: calc
paths: [calc.py]
---
# calc
- [AC-calc-1] mul multiplies two numbers
"""


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com",
    )
    return subprocess.run(
        ["git", *args], cwd=root, env=env, capture_output=True, text=True, check=True
    ).stdout


def fake_codex(verdict: str = "pass", blocking: list | None = None):
    calls: list[list[str]] = []

    def runner(cmd, input=None, capture_output=True, text=True, timeout=None, **kw):
        calls.append(list(cmd))
        out = Path(cmd[cmd.index("-o") + 1])
        out.write_text(json.dumps({
            "verdict": verdict,
            "blocking": blocking or [],
            "non_blocking": [],
            "proposed_tests": [],
            "disputes_resolved": [],
        }), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    runner.calls = calls  # type: ignore[attr-defined]
    return runner


class _Repo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name).resolve()
        self.home = base / "home"
        self.root = base / "proj"
        self.root.mkdir()
        self._env = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(self.home)})
        self._env.start()
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / "pyproject.toml").write_text("[project]\nname = 'calc'\nversion = '0'\n")
        (self.root / "calc.py").write_text(CALC_STUB)
        (self.root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()


class InitTest(_Repo):
    def test_init_refuses_non_git_dir(self) -> None:
        plain = Path(self._tmp.name) / "plain"
        plain.mkdir()
        with self.assertRaises(verify_init.InitError) as ctx:
            verify_init.init(plain)
        self.assertEqual(ctx.exception.exit_code, 2)
        self.assertFalse((plain / ".verify").exists())
        self.assertFalse((plain / "specs").exists())

    def test_init_creates_config_legacy_hooks_and_registers(self) -> None:
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "tests" / "test_old.py").write_text("def test_x():\n    assert True\n")
        out = verify_init.init(self.root)
        self.assertTrue((self.root / ".verify" / "config.yaml").is_file())
        ignore = (self.root / ".verify" / ".gitignore").read_text()
        self.assertIn("logs/", ignore)
        self.assertIn("worktrees/", ignore)
        legacy = (self.root / "specs" / "legacy.md").read_text()
        self.assertIn("tests/test_old.py", legacy)
        self.assertIn("(legacy)", legacy)
        self.assertNotIn("__init__", legacy)
        self.assertTrue(Path(_git(self.root, "rev-parse", "--git-path", "hooks/pre-commit").strip()).is_absolute()
                        or (self.root / ".git" / "hooks" / "pre-commit").is_file())
        settings = json.loads((self.root / ".claude" / "settings.json").read_text())
        self.assertIn("Stop", settings["hooks"])
        projects = json.loads((self.home / "projects.json").read_text())
        self.assertIn(str(self.root), [p["path"] for p in projects["projects"]])
        self.assertTrue(out["installed"])
        # Idempotent: a second init neither duplicates the project nor the hook.
        verify_init.init(self.root)
        projects = json.loads((self.home / "projects.json").read_text())
        self.assertEqual([p["path"] for p in projects["projects"]].count(str(self.root)), 1)
        settings = json.loads((self.root / ".claude" / "settings.json").read_text())
        self.assertEqual(len(settings["hooks"]["Stop"]), 1)


@unittest.skipUnless(HAS_PYTEST, "pytest not installed")
class EngineFlowTest(_Repo):
    def test_full_red_green_review_flow_and_weakening_blocked(self) -> None:
        root = self.root
        verify_init.init(root)
        (root / "specs" / "calc.md").write_text(SPEC)
        (root / "tests").mkdir()
        (root / "tests" / "test_calc.py").write_text(TEST_CALC)

        # Red: the stub makes the AC test fail -> accepted and recorded.
        red = engine.red(root, "calc", ["AC-calc-1"])
        self.assertTrue(red["ok"], red)
        kinds = [e["kind"] for e in read_entries(root, "calc")]
        self.assertEqual(kinds, ["red"])

        # Implement, then green (+ mutation).
        (root / "calc.py").write_text(CALC_IMPL)
        green = engine.green(root, "calc")
        self.assertTrue(green["ok"], green)
        self.assertIsNotNone(green["mutation"]["score"])
        kinds = [e["kind"] for e in read_entries(root, "calc")]
        self.assertEqual(kinds, ["red", "green", "mutation"])

        # A red attempt on an already-passing test is refused (no receipt).
        again = engine.red(root, "calc", ["AC-calc-1"])
        self.assertFalse(again["ok"])
        self.assertEqual(len(read_entries(root, "calc")), 3)

        sc = engine.selfcheck(root, "calc")
        self.assertTrue(sc["ok"], sc)

        st = {s.feature: s for s in engine.status(root)}["calc"]
        self.assertEqual(st.acs, {"AC-calc-1": "pass"})
        self.assertFalse(st.green)
        self.assertTrue(any("Codex 審查" in g for g in st.gaps), st.gaps)

        # Fake Codex says pass -> feature green.
        rv = engine.review(root, "calc", runner=fake_codex("pass"))
        self.assertEqual(rv["verdict"], "pass")
        st = {s.feature: s for s in engine.status(root)}["calc"]
        self.assertTrue(st.green, st.gaps)
        self.assertTrue(verify_chain(root, "calc"))

        # Everything staged: pre-commit passes.
        _git(root, "add", "-A")
        ok, msg = gates.gate(root, "precommit")
        self.assertTrue(ok, msg)

        # Weaken the test: selfcheck fails and pre-commit blocks.
        (root / "tests" / "test_calc.py").write_text(
            TEST_CALC.replace("    def test_ac_calc_1", "    @unittest.skip('later')\n    def test_ac_calc_1")
        )
        sc = engine.selfcheck(root, "calc")
        self.assertFalse(sc["ok"])
        weak = [i for i in sc["items"] if i["id"] == "weakening"][0]
        self.assertFalse(weak["ok"])
        _git(root, "add", "-A")
        ok, msg = gates.gate(root, "precommit")
        self.assertFalse(ok)
        self.assertIn("calc", msg)

    def test_red_rejects_broken_suite_and_unknown_ac(self) -> None:
        root = self.root
        verify_init.init(root)
        (root / "specs" / "calc.md").write_text(SPEC)
        (root / "tests").mkdir()
        (root / "tests" / "test_calc.py").write_text("import nope_missing_module\n\ndef test_ac_calc_1():\n    assert 0\n")
        res = engine.red(root, "calc", ["AC-calc-1"])
        self.assertFalse(res["ok"])
        self.assertIn("error", res)
        self.assertEqual(read_entries(root, "calc"), [])
        res = engine.red(root, "calc", ["AC-calc-9"])
        self.assertFalse(res["ok"])
        res = engine.red(root, "nope", ["AC-nope-1"])
        self.assertFalse(res["ok"])

    def test_check_detects_tampered_green(self) -> None:
        root = self.root
        verify_init.init(root)
        (root / "specs" / "calc.md").write_text(SPEC)
        (root / "tests").mkdir()
        (root / "tests" / "test_calc.py").write_text(TEST_CALC)
        self.assertTrue(engine.red(root, "calc", ["AC-calc-1"])["ok"])
        (root / "calc.py").write_text(CALC_IMPL)
        self.assertTrue(engine.green(root, "calc", mutation=False)["ok"])
        res = engine.check(root, "calc", None)
        self.assertTrue(res["ok"], res)
        # An agent with filesystem access forges a *chain-valid* green entry that
        # points at a snapshot whose tests actually fail: check() re-runs that
        # snapshot, disagrees, and records an override -> all ACs tampered.
        (root / "calc.py").write_text(CALC_STUB)
        forged = dict(read_entries(root, "calc")[-1]["data"])
        forged["snapshot"] = engine._snapshot(root)
        append_entry(root, "calc", "green", forged)
        res = engine.check(root, "calc", None)
        self.assertFalse(res["ok"], res)
        self.assertTrue(res["tampered"])
        self.assertEqual(read_entries(root, "calc")[-1]["kind"], "override")
        st = {s.feature: s for s in engine.status(root)}["calc"]
        self.assertEqual(set(st.acs.values()), {"tampered"})
        # Editing a receipt line by hand breaks the chain: check refuses.
        rec = root / ".verify" / "receipts" / "calc.jsonl"
        rec.write_text(rec.read_text().replace('"passed"', '"failed"', 1))
        self.assertFalse(engine.check(root, "calc", 1)["ok"])

    def test_review_rounds_capped_and_missing_not_recorded(self) -> None:
        root = self.root
        verify_init.init(root)
        (root / "specs" / "calc.md").write_text(SPEC)
        cfg_file = root / ".verify" / "config.yaml"
        cfg_file.write_text(cfg_file.read_text().replace("max_rounds: null", "max_rounds: 3"))

        def missing(cmd, **kw):
            raise FileNotFoundError("codex")

        # Codex unavailable: nothing recorded, no round used, never a pass.
        r = engine.review(root, "calc", runner=missing)
        self.assertEqual(r["verdict"], "missing")
        self.assertFalse(r["ok"])
        self.assertEqual(read_entries(root, "calc"), [])
        blocked = [{"file": "calc.py", "line": 1, "issue": "x", "why": "y"}]
        for i in range(1, 4):
            r = engine.review(root, "calc", runner=fake_codex("blocked", blocked))
            self.assertEqual(r["verdict"], "blocked")
            self.assertEqual(r["round"], i)
        r = engine.review(root, "calc", runner=fake_codex("pass"))
        self.assertFalse(r["ok"])
        self.assertIn("3", r["error"])
        self.assertEqual(sum(e["kind"] == "review" for e in read_entries(root, "calc")), 3)
        # Rounds live in the receipts only, not in .verify/state.json.
        self.assertNotIn("review_rounds", state.load_state(root))


class InitGitignoreTest(_Repo):
    def test_init_ignores_codex_proposed_and_writes_max_mutants(self) -> None:
        verify_init.init(self.root)
        ignore = (self.root / ".verify" / ".gitignore").read_text().splitlines()
        self.assertIn("codex-proposed/", ignore)
        cfg = (self.root / ".verify" / "config.yaml").read_text()
        self.assertIn("max_mutants: 30", cfg)

    def test_init_creates_baseline_legacy_spec(self) -> None:
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_old.py").write_text("def test_x():\n    assert True\n")
        verify_init.init(self.root)
        spec = engine.find_spec(self.root, "legacy")
        self.assertIsNotNone(spec)
        self.assertEqual(spec.paths, [])


OTHER_SPEC = """---
feature: other
paths: [other.py]
---
- [AC-other-1] other
"""


def _case(classname: str, name: str, ac: str, status: str = "passed") -> dict:
    return {"name": name, "classname": classname, "status": status, "ac_ids": [ac]}


def _record_all(root: Path, feature: str, ac: str, cases: list[dict], th: str) -> None:
    common = {"snapshot": "0" * 40, "log_sha256": "0" * 64}
    append_entry(root, feature, "red", {**common, "ac_ids": [ac], "test_files_hash": "t", "impl_hash": "i",
                                       "cases": [{**c, "status": "failed"} for c in cases]})
    append_entry(root, feature, "green", {**common, "cases": cases, "test_files_hash": "t", "tree_hash": th})
    append_entry(root, feature, "mutation", {"score": 1.0, "total": 1, "killed": 1, "survived": 0,
                                             "unsupported": [], "tree_hash": th})
    append_entry(root, feature, "selfcheck", {"ok": True, "items": [], "tree_hash": th})
    append_entry(root, feature, "review", {"verdict": "pass", "blocking": [], "non_blocking": [], "round": 1,
                                           "tree_hash": th})


class CaseFileTest(unittest.TestCase):
    def test_ac_verify_engine_81_short_classname_maps_to_unique_test_file(self) -> None:
        from auto_skills_fetcher.verify.hashing import case_file

        files = {"tests/test_calc.py", "calc.py", "tests/test_other.py"}
        # pytest run with tests/ on rootdir-less sys.path reports `test_calc.CalcTest`.
        self.assertEqual(case_file({"classname": "test_calc.CalcTest"}, files), "tests/test_calc.py")
        self.assertEqual(case_file({"classname": "test_calc"}, files), "tests/test_calc.py")
        self.assertEqual(case_file({"classname": "tests.test_calc.CalcTest"}, files), "tests/test_calc.py")
        # Ambiguous short names map to no file rather than to an arbitrary one.
        dup = {"a/test_calc.py", "b/test_calc.py"}
        self.assertIsNone(case_file({"classname": "test_calc.CalcTest"}, dup))
        self.assertIsNone(case_file({"classname": "nope.CalcTest"}, files))


class CaseFileAmbiguityTest(unittest.TestCase):
    def test_ac_verify_engine_88_root_and_subdir_same_name_hash_both(self) -> None:
        from auto_skills_fetcher.verify.config import VerifyConfig
        from auto_skills_fetcher.verify.hashing import case_file, feature_files
        from auto_skills_fetcher.verify.spec import Spec

        files = {"test_calc.py", "tests/test_calc.py", "calc.py", "tests/test_other.py"}
        case = {"classname": "test_calc.CalcTest"}
        # A short classname cannot tell the two files apart: no single file ...
        self.assertIsNone(case_file(case, files))
        # ... so the feature hash covers every candidate (editing either stales it).
        cfg = VerifyConfig(test_command=["x"], test_globs=["tests/**", "test_*.py"], impl_globs=["**/*.py"])
        spec = Spec(feature="calc", file=Path("specs/calc.md"), paths=["calc.py"], acs=[])
        got = feature_files(cfg, spec, files, [case])
        self.assertIn("test_calc.py", got)
        self.assertIn("tests/test_calc.py", got)
        self.assertNotIn("tests/test_other.py", got)


class FeatureHashTest(_Repo):
    def setUp(self) -> None:
        super().setUp()
        from auto_skills_fetcher.verify.config import load_config

        root = self.root
        verify_init.init(root)
        (root / "specs" / "calc.md").write_text(SPEC)
        (root / "specs" / "other.md").write_text(OTHER_SPEC)
        (root / "other.py").write_text("Y = 1\n")
        (root / "tests").mkdir()
        (root / "tests" / "test_calc.py").write_text(TEST_CALC)
        (root / "tests" / "test_other.py").write_text("def test_ac_other_1():\n    assert True\n")
        self.cfg = load_config(root)
        self.spec = engine.find_spec(root, "calc")

    def _fh(self) -> str:
        from auto_skills_fetcher.verify.hashing import feature_hash

        return feature_hash(self.root, self.cfg, self.spec)

    def test_feature_hash_scoped_to_paths_tests_and_config(self) -> None:
        root = self.root
        _record_all(root, "calc", "AC-calc-1",
                    [_case("tests.test_calc.CalcTest", "test_ac_calc_1", "AC-calc-1")], "x")
        h0 = self._fh()
        # Unrelated impl / unrelated test / docs edits do not change it.
        (root / "other.py").write_text("Y = 2\n")
        (root / "tests" / "test_other.py").write_text("def test_ac_other_1():\n    assert 1\n")
        (root / "README.md").write_text("doc\n")
        self.assertEqual(self._fh(), h0)
        # The feature's impl path changes it.
        (root / "calc.py").write_text(CALC_IMPL)
        h1 = self._fh()
        self.assertNotEqual(h1, h0)
        # The test file holding the feature's recorded cases changes it.
        (root / "tests" / "test_calc.py").write_text(TEST_CALC + "\n# more\n")
        h2 = self._fh()
        self.assertNotEqual(h2, h1)
        # The verifier config changes it.
        cfg_file = root / ".verify" / "config.yaml"
        cfg_file.write_text(cfg_file.read_text() + "\n# tweak\n")
        self.assertNotEqual(self._fh(), h2)

    def test_unrelated_edit_does_not_stale_feature_status(self) -> None:
        root = self.root
        cases = [_case("tests.test_calc.CalcTest", "test_ac_calc_1", "AC-calc-1")]
        from auto_skills_fetcher.verify.hashing import feature_hash

        th = feature_hash(root, self.cfg, self.spec, green_cases=cases)
        _record_all(root, "calc", "AC-calc-1", cases, th)
        st = {s.feature: s for s in engine.status(root)}["calc"]
        self.assertTrue(st.green, st.gaps)
        (root / "other.py").write_text("Y = 3\n")
        st = {s.feature: s for s in engine.status(root)}["calc"]
        self.assertTrue(st.green, st.gaps)
        (root / "calc.py").write_text(CALC_IMPL)
        st = {s.feature: s for s in engine.status(root)}["calc"]
        self.assertFalse(st.green)
        self.assertTrue(any("樹雜湊" in g for g in st.gaps), st.gaps)


class BaselineStatusTest(_Repo):
    def test_paths_empty_spec_is_baseline_in_status(self) -> None:
        root = self.root
        verify_init.init(root)
        (root / "specs" / "legacy.md").write_text(
            "---\nfeature: legacy\npaths: []\n---\n- [AC-legacy-1] `tests/test_calc.py` ok (legacy)\n")
        st = {s.feature: s for s in engine.status(root)}["legacy"]
        self.assertTrue(st.baseline)
        self.assertFalse(st.green)
        line = engine.summary_line(st, "proj")
        self.assertIn("基準（不阻擋）", line)
        self.assertIn("未通過", line)
        (root / "specs" / "calc.md").write_text(SPEC)
        st = {s.feature: s for s in engine.status(root)}["calc"]
        self.assertFalse(st.baseline)
        self.assertNotIn("基準", engine.summary_line(st))


FILES = ["tests/test_x.py", "tests/test_y.py"]  # the checked version's files (AC-136)


class PerTestTokenTest(unittest.TestCase):
    def _spec(self, *texts: str):
        from auto_skills_fetcher.verify.spec import AC, Spec

        return Spec(feature="leg", paths=[], acs=[AC(f"AC-leg-{i}", t, legacy=True)
                                                  for i, t in enumerate(texts, start=1)])

    def _cases(self):
        from auto_skills_fetcher.verify.runner import Case

        return [
            Case("test_a", "tests.test_x.Cls", "passed"),
            Case("test_b", "tests.test_x.Cls", "passed"),
            Case("test_f", "tests.test_x", "passed"),
            Case("test_a", "tests.test_y.Cls", "passed"),
        ]

    def test_class_and_function_tokens_map_single_case(self) -> None:
        spec = self._spec("`tests/test_x.py::Cls::test_a` does a",
                          "`tests/test_x.py::test_f` does f",
                          "`tests/test_y.py` whole file")
        cases = engine.annotate_cases(spec, self._cases(), FILES)
        got = {(c.classname, c.name): c.ac_ids for c in cases}
        self.assertEqual(got[("tests.test_x.Cls", "test_a")], ["AC-leg-1"])
        self.assertEqual(got[("tests.test_x.Cls", "test_b")], [])
        self.assertEqual(got[("tests.test_x", "test_f")], ["AC-leg-2"])
        self.assertEqual(got[("tests.test_y.Cls", "test_a")], ["AC-leg-3"])

    def test_ac_verify_engine_89_function_token_skips_same_named_method(self) -> None:
        spec = self._spec("`tests/test_x.py::test_a` module-level a")
        from auto_skills_fetcher.verify.runner import Case

        cases = [Case("test_a", "tests.test_x", "passed"), Case("test_a", "tests.test_x.Cls", "failed")]
        got = engine.annotate_cases(spec, cases, FILES)
        self.assertEqual([c.ac_ids for c in got], [["AC-leg-1"], []])

    def test_file_only_token_keeps_file_wide_mapping(self) -> None:
        spec = self._spec("`tests/test_x.py` all")
        cases = engine.annotate_cases(spec, self._cases(), FILES)
        self.assertEqual(sum(1 for c in cases if c.ac_ids == ["AC-leg-1"]), 3)

    def test_select_terms_use_test_name_for_per_test_token(self) -> None:
        spec = self._spec("`tests/test_x.py::Cls::test_a` a", "`tests/test_y.py` y")
        terms = engine._select_terms(spec, ["AC-leg-1", "AC-leg-2"])
        self.assertIn("test_a", terms)
        self.assertIn("test_y", terms)
        self.assertEqual(engine.legacy_files(spec)["AC-leg-1"], "tests/test_x.py")


class FeatureMutationConfigTest(_Repo):
    def test_max_mutants_from_config_and_excluded_recorded(self) -> None:
        root = self.root
        verify_init.init(root)
        cfg_file = root / ".verify" / "config.yaml"
        cfg_file.write_text(cfg_file.read_text().replace("max_mutants: 30", "max_mutants: 7"))
        (root / "specs" / "calc.md").write_text(SPEC)
        from auto_skills_fetcher.verify.config import load_config

        cfg = load_config(root)
        self.assertEqual(cfg.mutation_max_mutants, 7)
        fake = {"score": 1.0, "total": 1, "killed": 1, "survived": [], "unsupported": [], "excluded": ["calc.py:2 [x] y"],
                "error": None, "log_path": None, "log_sha256": None}
        with mock.patch.object(engine, "run_mutation", return_value=fake) as rm:
            data = engine.run_feature_mutation(root, cfg, engine.find_spec(root, "calc"), "h")
        self.assertEqual(rm.call_args.kwargs.get("max_mutants"), 7)
        self.assertEqual(data["excluded"], 1)
        self.assertEqual(data["excluded_mutants"], ["calc.py:2 [x] y"])


class ReviewRoundCapTest(_Repo):
    """Codex review rounds are unlimited unless `codex.max_rounds` is set."""

    def setUp(self) -> None:
        super().setUp()
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(SPEC, encoding="utf-8")

    def write_cfg(self, codex_block: str) -> None:
        (self.root / ".verify").mkdir(exist_ok=True)
        (self.root / ".verify" / "config.yaml").write_text(codex_block, encoding="utf-8")

    def blocked(self, n: int) -> None:
        for i in range(1, n + 1):
            append_entry(self.root, "calc", "review", {
                "verdict": "blocked", "round": i, "tree_hash": "x", "non_blocking": [],
                "blocking": [{"issue": "still wrong"}],
            })

    def test_ac_verify_engine_93_no_cap_never_refuses_on_round_count(self) -> None:
        from auto_skills_fetcher.verify import ruling
        from auto_skills_fetcher.verify.config import load_config

        self.assertIsNone(load_config(self.root).review_max_rounds)
        self.blocked(5)
        self.assertEqual(ruling.review_rounds(self.root, "calc", None), (5, None))
        codex = fake_codex("blocked", [{"issue": "still wrong"}])
        res = engine.review(self.root, "calc", runner=codex)
        self.assertEqual(len(codex.calls), 1)
        self.assertEqual(res.get("round"), 6)
        # Explicit null is the same as missing: no cap.
        self.write_cfg("codex:\n  model: null\n  max_rounds: null\n")
        self.assertIsNone(load_config(self.root).review_max_rounds)
        engine.review(self.root, "calc", runner=codex)
        self.assertEqual(len(codex.calls), 2)
        self.assertEqual(ruling.review_rounds(self.root, "calc", None), (7, None))

    def test_ac_verify_engine_93_configured_cap_plus_rulings_refuses(self) -> None:
        from auto_skills_fetcher.verify import ruling
        from auto_skills_fetcher.verify.config import load_config

        self.write_cfg("codex:\n  max_rounds: 2\n")
        self.assertEqual(load_config(self.root).review_max_rounds, 2)
        self.blocked(2)
        self.assertEqual(ruling.review_rounds(self.root, "calc", 2), (2, 2))
        codex = fake_codex("blocked", [{"issue": "still wrong"}])
        refused = engine.review(self.root, "calc", runner=codex)
        self.assertFalse(refused["ok"])
        self.assertIn("2/2", refused["error"])
        self.assertIn("skillpack verify grant-round calc", refused["error"])
        self.assertIn("codex.max_rounds", refused["error"])
        self.assertEqual(codex.calls, [])
        append_entry(self.root, "calc", "ruling", {"action": "grant-round", "reason": "r", "rounds_before": 2})
        self.assertEqual(ruling.review_rounds(self.root, "calc", 2), (2, 3))
        ran = engine.review(self.root, "calc", runner=codex)
        self.assertEqual(len(codex.calls), 1)
        self.assertEqual(ran.get("round"), 3)
        again = engine.review(self.root, "calc", runner=codex)
        self.assertFalse(again["ok"])
        self.assertIn("3/3", again["error"])
        self.assertEqual(len(codex.calls), 1)

    def test_ac_verify_engine_93_init_writes_max_rounds_null(self) -> None:
        import yaml

        verify_init.init(self.root)
        cfg = yaml.safe_load((self.root / ".verify" / "config.yaml").read_text())
        self.assertIn("max_rounds", cfg["codex"])
        self.assertIsNone(cfg["codex"]["max_rounds"])
        self.assertIn("model", cfg["codex"])

    def test_ac_verify_engine_94_non_positive_or_non_int_max_rounds_is_config_error(self) -> None:
        from auto_skills_fetcher.verify.config import load_config

        for bad in ("0", "-1", "'3'", "2.5", "true", "[3]"):
            self.write_cfg(f"codex:\n  max_rounds: {bad}\n")
            with self.assertRaises(ValueError, msg=bad) as cm:
                load_config(self.root)
            self.assertIn("max_rounds", str(cm.exception))
        codex = fake_codex()
        res = engine.review(self.root, "calc", runner=codex)
        self.assertFalse(res["ok"])
        self.assertIn("max_rounds", res["error"])
        self.assertEqual(codex.calls, [])
        self.write_cfg("codex:\n  max_rounds: 1\n")
        self.assertEqual(load_config(self.root).review_max_rounds, 1)


SPEC2 = SPEC + "- [AC-calc-2] mul by zero is zero\n"


class RedErrorCaseTest(_Repo):
    """A broken AC test (JUnit `error`: setup/fixture/crash) is not red, even
    when the run exits 1 cleanly and another case of the AC failed."""

    def setUp(self) -> None:
        super().setUp()
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(SPEC2, encoding="utf-8")
        self.log = self.root / "run.log"
        self.log.write_text("log\n")

    def fake_run(self, statuses: dict[str, list[str]]):
        from auto_skills_fetcher.verify.runner import Case, RunResult

        cases = []
        for ac, sts in statuses.items():
            for i, st in enumerate(sts):
                cases.append(Case(name=f"test_{ac.lower().replace('-', '_')}_{i}", classname="tests.test_calc",
                                  status=st, ac_ids=[ac]))
        res = RunResult(exit_code=1, cases=cases, log_path=self.log, log_sha256="0" * 64, error=None,
                        snapshot="0" * 40, duration_s=0.0)
        return mock.patch.object(engine, "run_tests", return_value=res)

    def test_ac_verify_engine_96_red_refuses_any_error_case(self) -> None:
        for statuses in (
            {"AC-calc-1": ["failed", "error"], "AC-calc-2": ["failed"]},
            {"AC-calc-1": ["error", "failed"], "AC-calc-2": ["failed"]},
            {"AC-calc-1": ["failed"], "AC-calc-2": ["failed", "passed", "error"]},
        ):
            with self.fake_run(statuses):
                res = engine.red(self.root, "calc")
            self.assertFalse(res["ok"], statuses)
            self.assertIn("錯誤", res["error"])
            bad = next(a for a, sts in statuses.items() if "error" in sts)
            self.assertIn(bad, res["error"])
            self.assertIn(f"test_{bad.lower().replace('-', '_')}_{statuses[bad].index('error')}", res["error"])
        self.assertEqual(read_entries(self.root, "calc"), [])
        # Without error cases the same run is a valid red.
        with self.fake_run({"AC-calc-1": ["failed", "passed"], "AC-calc-2": ["failed"]}):
            res = engine.red(self.root, "calc")
        self.assertTrue(res["ok"], res)
        self.assertEqual([e["kind"] for e in read_entries(self.root, "calc")], ["red"])

    def test_ac_verify_engine_96_green_counts_error_case_as_not_passed(self) -> None:
        with self.fake_run({"AC-calc-1": ["passed", "error"], "AC-calc-2": ["passed"]}):
            res = engine.green(self.root, "calc", mutation=False)
        self.assertFalse(res["ok"])
        self.assertEqual(res["failing"], ["AC-calc-1"])
        self.assertFalse(read_entries(self.root, "calc")[-1]["data"]["all_passed"])


def _rewrite_receipts(root: Path, edit) -> None:
    rec = root / ".verify" / "receipts" / "calc.jsonl"
    lines = [json.loads(ln) for ln in rec.read_text().splitlines()]
    edit(lines)
    rec.write_text("".join(json.dumps(e) + "\n" for e in lines))


class ReviewChainAndLockTest(_Repo):
    def setUp(self) -> None:
        super().setUp()
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(SPEC, encoding="utf-8")

    write_cfg = ReviewRoundCapTest.write_cfg
    blocked = ReviewRoundCapTest.blocked

    def test_ac_verify_engine_97_tampered_receipts_refuse_review(self) -> None:
        self.write_cfg("codex:\n  max_rounds: 2\n")
        for edit in (
            lambda lines: lines[-1]["data"].update(verdict="pass", blocking=[]),
            lambda lines: lines[-1].update(hash="0" * 64),
        ):
            rec = self.root / ".verify" / "receipts" / "calc.jsonl"
            rec.unlink(missing_ok=True)
            self.blocked(2)
            _rewrite_receipts(self.root, edit)
            codex = fake_codex()
            res = engine.review(self.root, "calc", runner=codex)
            self.assertFalse(res["ok"])
            self.assertIn("雜湊鏈", res["error"])
            self.assertEqual(codex.calls, [])
        # Without a cap, too: the round number would come from a forged file.
        self.write_cfg("codex:\n  max_rounds: null\n")
        codex = fake_codex()
        res = engine.review(self.root, "calc", runner=codex)
        self.assertIn("雜湊鏈", res["error"])
        self.assertEqual(codex.calls, [])
        self.assertIs(verify_chain(self.root, "calc"), False)
        # Unparseable lines: the chain check itself reports False (not None).
        rec = self.root / ".verify" / "receipts" / "calc.jsonl"
        rec.write_text(rec.read_text() + "not json\n")
        self.assertIs(verify_chain(self.root, "calc"), False)
        res = engine.review(self.root, "calc", runner=codex)
        self.assertIn("收據", res["error"])
        self.assertEqual(codex.calls, [])

    def test_ac_verify_engine_98_concurrent_review_refused_cap_not_overrun(self) -> None:
        import threading

        self.write_cfg("codex:\n  max_rounds: 3\n")
        self.blocked(2)
        started, release = threading.Event(), threading.Event()
        slow = fake_codex("blocked", [{"issue": "still wrong"}])

        def slow_codex(cmd, **kw):
            started.set()
            self.assertTrue(release.wait(30))
            return slow(cmd, **kw)

        first: dict = {}
        t = threading.Thread(target=lambda: first.update(engine.review(self.root, "calc", runner=slow_codex)))
        t.start()
        try:
            self.assertTrue(started.wait(30))
            # Round 3 of 3 is in flight: a second review (2/3 on disk) must not run.
            second = fake_codex("blocked", [{"issue": "x"}])
            res = engine.review(self.root, "calc", runner=second)
            self.assertFalse(res["ok"])
            self.assertIn("正在進行", res["error"])
            self.assertEqual(second.calls, [])
        finally:
            release.set()
            t.join(30)
        self.assertEqual(first.get("round"), 3)
        from auto_skills_fetcher.verify import ruling

        self.assertEqual(ruling.review_rounds(self.root, "calc", 3), (3, 3))
        # The lock is released afterwards: the next review is refused only by the cap.
        res = engine.review(self.root, "calc", runner=second)
        self.assertIn("3/3", res["error"])
        self.assertEqual(second.calls, [])

    def test_ac_verify_engine_98_lock_released_after_codex_failure(self) -> None:
        from auto_skills_fetcher.verify.receipts import feature_lock

        with feature_lock(self.root, "calc"):
            codex = fake_codex()
            res = engine.review(self.root, "calc", runner=codex)
            self.assertIn("正在進行", res["error"])
            self.assertEqual(codex.calls, [])

        def boom(cmd, **kw):
            raise RuntimeError("codex crashed")

        # A public entry never raises (AC-115): the crash is a bounded error result.
        res = engine.review(self.root, "calc", runner=boom)
        self.assertIs(res["ok"], False)
        self.assertIn("RuntimeError", res["error"])
        self.assertIn("codex crashed", res["error"])
        codex = fake_codex()
        res = engine.review(self.root, "calc", runner=codex)
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(codex.calls), 1)
        self.assertEqual(res["round"], 1)


if __name__ == "__main__":
    unittest.main()
