"""Codex round-6 fixes (verify-engine AC-99..AC-108): unreadable files are
never "missing", malformed receipts are never trusted (and never crash), the
mutation budget/baseline cover every language, gates read what they gate, and
the stop-block counter is locked."""
from __future__ import annotations

import contextlib
import io
import json
import os
import random
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import engine, gates, mutation, ruling, state
from auto_skills_fetcher.verify.config import load_config
from auto_skills_fetcher.verify.hashing import feature_hash, files_hash
from auto_skills_fetcher.verify.mutation import parse_stryker_report, run_mutation
from auto_skills_fetcher.verify.receipts import (
    GENESIS,
    append_entry,
    compute_status,
    entry_hash,
    read_entries,
    read_verified_entries,
    verify_chain,
)
from auto_skills_fetcher.verify.spec import load_specs

SPEC = "---\nfeature: calc\npaths: [calc.py]\n---\n- [AC-calc-1] add adds\n"
@contextlib.contextmanager
def denied(*dirs: Path):
    """Simulate unreadable directories deterministically (any user, incl.
    root): stat/listdir/scandir/open of anything at or below `dirs` raise
    PermissionError -- so `Path.exists()` reports False, as on a real 000 dir."""
    prefixes = [str(Path(d)) for d in dirs]

    def hit(p) -> bool:
        try:
            s = os.fsdecode(os.fspath(p))
        except TypeError:
            return False
        return any(s == x or s.startswith(x + os.sep) for x in prefixes)

    def wrap(fn):
        def guarded(p=".", *a, **k):
            if hit(p):
                raise PermissionError(13, "Permission denied", os.fsdecode(os.fspath(p)))
            return fn(p, *a, **k)
        return guarded

    patches = {n: wrap(getattr(os, n)) for n in ("stat", "lstat", "listdir", "scandir")}
    with mock.patch.multiple(os, **patches), mock.patch("io.open", wrap(io.open)), \
            mock.patch("builtins.open", wrap(io.open)):
        yield



def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True,
                          check=True).stdout


class _Repo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name).resolve()
        self.root = base / "proj"
        self.root.mkdir()
        self._env = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(base / "home")})
        self._env.start()
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / "pyproject.toml").write_text("[project]\nname='c'\nversion='0'\n")
        (self.root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(SPEC)
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def lock_out(self, path: Path) -> None:
        """Make `path` unreadable for the rest of the test (see `denied`)."""
        self.enterContext(denied(path))

    @property
    def rec(self) -> Path:
        return self.root / ".verify" / "receipts" / "calc.jsonl"

    def write_green(self, score: float = 1.0, ac: str = "AC-calc-1") -> None:
        case = {"name": f"test_{ac.lower().replace('-', '_')}", "classname": "tests.test_calc",
                "status": "passed", "ac_ids": [ac]}
        t = self.root / "tests" / "test_calc.py"  # where the recorded case lives (AC-132)
        if not t.exists():
            t.parent.mkdir(exist_ok=True)
            t.write_text("def test_ac_calc_1():\n    pass\n")
        spec = {s.feature: s for s in load_specs(self.root)}["calc"]
        th = feature_hash(self.root, load_config(self.root), spec, green_cases=[case])
        common = {"snapshot": "0" * 40, "log_sha256": "0" * 64}
        append_entry(self.root, "calc", "red", {**common, "ac_ids": [ac], "test_files_hash": "t", "impl_hash": "i",
                                                "cases": [{**case, "status": "failed"}]})
        append_entry(self.root, "calc", "green", {**common, "cases": [case], "test_files_hash": "t", "tree_hash": th})
        append_entry(self.root, "calc", "mutation", {"score": score, "total": 2, "killed": round(2 * score),
                                                     "survived": 2 - round(2 * score), "unsupported": [],
                                                     "tree_hash": th})
        append_entry(self.root, "calc", "selfcheck", {"ok": True, "items": [], "tree_hash": th})
        append_entry(self.root, "calc", "review", {"verdict": "pass", "blocking": [], "non_blocking": [],
                                                   "round": 1, "tree_hash": th})

    def no_codex(self, *a, **k):
        self.fail("codex must not run")


# ---------------------------------------------------------------- AC-99


class UnreadableReceiptsTest(_Repo):
    def test_ac_verify_engine_99_unreadable_receipts_raise_not_empty(self) -> None:
        append_entry(self.root, "calc", "review", {"verdict": "blocked", "blocking": ["x"], "non_blocking": [],
                                                   "round": 1, "tree_hash": "h"})
        # Missing file: an empty, valid chain.
        self.assertEqual(read_entries(self.root, "other"), [])
        self.assertTrue(verify_chain(self.root, "other"))
        self.lock_out(self.rec.parent)
        with self.assertRaises(PermissionError):
            read_entries(self.root, "calc")
        with self.assertRaises(OSError):
            read_verified_entries(self.root, "calc")
        self.assertIs(verify_chain(self.root, "calc"), False)
        spec = load_specs(self.root)[0]
        st = compute_status(self.root, spec, "h")
        self.assertEqual(set(st.acs.values()), {"tampered"})
        self.assertTrue(any("無法讀取" in g for g in st.gaps), st.gaps)
        res = engine.review(self.root, "calc", runner=self.no_codex)
        self.assertFalse(res["ok"])
        self.assertIn("收據", res["error"])
        res = engine.selfcheck(self.root, "calc")
        self.assertFalse(res["ok"])
        self.assertIn("收據", res["error"])

    def test_ac_verify_engine_99_unobtainable_review_lock_refuses(self) -> None:
        logs = self.root / ".verify" / "logs"
        logs.mkdir(parents=True)
        (logs / "locks").write_text("not a directory")
        res = engine.review(self.root, "calc", runner=self.no_codex)
        self.assertFalse(res["ok"])
        self.assertIn("檔案鎖", res["error"])
        self.assertFalse(self.rec.exists())

    def test_ac_verify_engine_99_unreadable_hashed_file_raises(self) -> None:
        (self.root / "data").mkdir()
        (self.root / "data" / "x.py").write_text("X = 1\n")
        self.assertEqual(files_hash(self.root, ["missing.py"]), files_hash(self.root, []))
        self.lock_out(self.root / "data")
        with self.assertRaises(PermissionError):
            files_hash(self.root, ["data/x.py"])


# ---------------------------------------------------------------- AC-100


class UnreadableSpecsConfigTest(_Repo):
    def test_ac_verify_engine_100_unreadable_specs_dir_raises(self) -> None:
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a\n")
        self.assertEqual([s.feature for s in load_specs(self.root)], ["calc"])
        self.lock_out(self.root / "specs")
        with self.assertRaises(PermissionError):
            load_specs(self.root)
        ok, msg = gates.gate(self.root, "stop")  # fails closed, never raises
        self.assertFalse(ok)
        self.assertIn("PermissionError", msg)

    def test_ac_verify_engine_100_missing_specs_dir_is_empty(self) -> None:
        empty = self.root / "sub"
        empty.mkdir()
        self.assertEqual(load_specs(empty), [])
        (empty / "specs").write_text("not a dir")
        # Only a missing specs/ means "no specs"; a file in its place is an error.
        with self.assertRaises(NotADirectoryError):
            load_specs(empty)

    def test_ac_verify_engine_100_unreadable_config_raises(self) -> None:
        cfg = self.root / ".verify" / "config.yaml"
        cfg.write_text("codex:\n  max_rounds: 1\n")
        self.assertEqual(load_config(self.root).review_max_rounds, 1)
        self.lock_out(self.root / ".verify")
        with self.assertRaises(ValueError):
            load_config(self.root)
        res = engine.review(self.root, "calc", runner=self.no_codex)
        self.assertFalse(res["ok"])
        self.assertIn("設定檔", res["error"])

    def test_ac_verify_engine_100_missing_config_uses_defaults(self) -> None:
        cfg = load_config(self.root)
        self.assertIsNone(cfg.review_max_rounds)
        self.assertEqual(cfg.mutation_threshold, 0.8)


# ---------------------------------------------------------------- AC-101

_GOOD = {
    "review": {"verdict": "blocked", "blocking": [{"issue": "x"}], "non_blocking": [], "round": 1, "tree_hash": "h"},
    "mutation": {"score": 0.5, "total": 2, "killed": 1, "survived": 1, "unsupported": [], "tree_hash": "h"},
    "green": {"cases": [{"name": "t", "classname": "c", "status": "passed", "ac_ids": ["AC-calc-1"]}],
              "test_files_hash": "t", "tree_hash": "h", "snapshot": "s", "log_sha256": "l"},
    "red": {"ac_ids": ["AC-calc-1"], "test_files_hash": "t", "impl_hash": "i", "snapshot": "s", "log_sha256": "l",
            "cases": [{"name": "t", "classname": "c", "status": "failed", "ac_ids": ["AC-calc-1"]}]},
    "selfcheck": {"ok": True, "items": [], "tree_hash": "h"},
    "claim": {"ac_id": "AC-calc-1", "kind": "test", "ok": True, "detail": "d", "log_sha256": "l"},
    "override": {"tampered": False, "reason": "r"},
    "ruling": {"action": "grant-round", "reason": "r", "rounds_before": 3},
}

# (description, edit of the *last* entry) -- the hash is recomputed after the
# edit wherever it can be, so only the structure is wrong.
_ENTRY_EDITS = [
    ("kind list", lambda e: e.update(kind=[])),
    ("kind dict", lambda e: e.update(kind={})),
    ("kind int", lambda e: e.update(kind=5)),
    ("kind null", lambda e: e.update(kind=None)),
    ("kind unknown", lambda e: e.update(kind="nope")),
    ("data list", lambda e: e.update(data=[])),
    ("data str", lambda e: e.update(data="x")),
    ("data null", lambda e: e.update(data=None)),
    ("data int", lambda e: e.update(data=7)),
    ("seq str", lambda e: e.update(seq=str(e["seq"]))),
    ("seq float", lambda e: e.update(seq=float(e["seq"]))),
    ("seq bool", lambda e: e.update(seq=True)),
    ("seq list", lambda e: e.update(seq=[e["seq"]])),
    ("ts int", lambda e: e.update(ts=5)),
    ("prev int", lambda e: e.update(prev=5)),
    ("prev null", lambda e: e.update(prev=None)),
    ("extra key", lambda e: e.update(extra=1)),
    ("missing ts", lambda e: e.pop("ts")),
    ("missing data", lambda e: e.pop("data")),
]
_HASH_EDITS = [
    ("hash int", 5), ("hash null", None), ("hash list", []), ("hash dict", {"a": 1}), ("hash short", "abc"),
]
_DATA_EDITS = [
    ("review", "blocking", "x"), ("review", "blocking", 5), ("review", "round", "1"), ("review", "round", True),
    ("review", "verdict", 5), ("review", "non_blocking", {}), ("review", "tree_hash", 1),
    ("mutation", "score", "0.9"), ("mutation", "score", 2.0), ("mutation", "score", -1), ("mutation", "score", True),
    ("mutation", "total", "2"), ("mutation", "total", -1), ("mutation", "killed", 1.5), ("mutation", "killed", 9),
    ("mutation", "unsupported", "x"),
    ("green", "cases", "x"), ("green", "cases", [5]), ("green", "cases", [{"status": 1}]),
    ("green", "cases", [{"status": "passed", "ac_ids": "AC-calc-1"}]), ("green", "tree_hash", None),
    ("red", "ac_ids", "AC-calc-1"), ("red", "ac_ids", [1]), ("red", "cases", {}),
    ("selfcheck", "ok", "yes"), ("selfcheck", "items", {}),
    ("claim", "ok", 1), ("claim", "ac_id", None),
    ("override", "tampered", "true"), ("ruling", "rounds_before", "3"), ("ruling", "action", []),
    ("review", "verdict", None),
]


def _line(e) -> str:
    return json.dumps(e, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class MalformedReceiptsTest(_Repo):
    def setUp(self) -> None:
        super().setUp()
        (self.root / ".verify" / "config.yaml").write_text("codex:\n  max_rounds: 3\n")

    def base_entries(self, kind: str = "review") -> list[dict]:
        self.rec.unlink(missing_ok=True)
        append_entry(self.root, "calc", "selfcheck", dict(_GOOD["selfcheck"]))
        append_entry(self.root, "calc", kind, json.loads(json.dumps(_GOOD[kind])))
        self.assertTrue(verify_chain(self.root, "calc"))
        return read_entries(self.root, "calc")

    def write(self, entries: list, rehash: bool = True) -> None:
        lines = []
        for e in entries:
            if rehash and isinstance(e, dict) and "hash" in e:
                try:
                    e["hash"] = entry_hash(e)
                except (TypeError, ValueError):
                    pass
            lines.append(_line(e))
        self.rec.write_text("".join(ln + "\n" for ln in lines))

    def assert_refused(self, label: str) -> None:
        if True:  # no subTest: a failure fails the whole case
            self.assertIs(verify_chain(self.root, "calc"), False, label)
            with self.assertRaises(ValueError, msg=label):
                read_verified_entries(self.root, "calc")
            with self.assertRaises(ValueError, msg=label):
                ruling.review_rounds(self.root, "calc", 3)
            st = compute_status(self.root, load_specs(self.root)[0], "h")
            self.assertEqual(set(st.acs.values()), {"tampered"}, label)
            self.assertFalse(st.green)
            res = engine.review(self.root, "calc", runner=self.no_codex)
            self.assertFalse(res["ok"], label)
            self.assertIn("收據", res["error"], label)

    def test_ac_verify_engine_101_malformed_entry_shapes_are_tampered_never_raise(self) -> None:
        for label, edit in _ENTRY_EDITS:
            entries = self.base_entries()
            edit(entries[-1])
            self.write(entries)
            self.assert_refused(label)
        for label, value in _HASH_EDITS:
            entries = self.base_entries()
            entries[-1]["hash"] = value
            self.write(entries, rehash=False)
            self.assert_refused(label)
        for label, line in (("line list", "[]"), ("line int", "5"), ("line str", '"x"'), ("line null", "null"),
                            ("deep nesting", "[" * 100000 + "]" * 100000)):
            self.base_entries()
            self.rec.write_text(self.rec.read_text() + line + "\n")
            self.assert_refused(label)

    def test_ac_verify_engine_101_malformed_data_fields_are_tampered(self) -> None:
        for kind, key, value in _DATA_EDITS:
            entries = self.base_entries(kind)
            entries[-1]["data"][key] = value
            self.write(entries)
            self.assert_refused(f"{kind}.{key}={value!r}")
        for kind in _GOOD:  # a required field missing (re-hashed)
            entries = self.base_entries(kind)
            entries[-1]["data"].pop(next(iter(_GOOD[kind])))
            self.write(entries)
            self.assert_refused(f"{kind} missing field")

    def test_ac_verify_engine_101_random_corruption_never_raises(self) -> None:
        rng = random.Random(6)
        values = [None, True, False, 0, -1, 1.5, "", "x", [], [1], {}, {"a": []}, [[[]]], "0" * 64]
        for i in range(300):
            entries = self.base_entries(rng.choice(sorted(_GOOD)))
            target = entries[-1] if rng.random() < 0.5 else entries[-1]["data"]
            key = rng.choice(sorted(target))
            target[key] = rng.choice(values)
            self.write(entries, rehash=rng.random() < 0.8)
            ok = verify_chain(self.root, "calc")  # never raises
            self.assertIsInstance(ok, bool)
            st = compute_status(self.root, load_specs(self.root)[0], "h")
            if not ok:
                self.assertEqual(set(st.acs.values()), {"tampered"}, (i, key))

    def test_ac_verify_engine_101_append_rejects_malformed_data(self) -> None:
        for kind, key, value in _DATA_EDITS:
            data = json.loads(json.dumps(_GOOD[kind]))
            data[key] = value
            with self.assertRaises(ValueError):
                append_entry(self.root, "calc", kind, data)
        with self.assertRaises(ValueError):
            append_entry(self.root, "calc", [], {})  # type: ignore[arg-type]
        self.assertFalse(self.rec.exists())
        # Well-formed data (extra fields allowed) still appends.
        append_entry(self.root, "calc", "mutation", {**_GOOD["mutation"], "score": None, "error": "x"})
        self.assertTrue(verify_chain(self.root, "calc"))

    def test_ac_verify_engine_101_non_dict_claim_field_does_not_crash(self) -> None:
        append_entry(self.root, "calc", "claim", {**_GOOD["claim"], "claim": ["not", "a", "dict"]})
        got = engine.latest_claims(read_entries(self.root, "calc"))
        self.assertEqual(len(got), 1)
        self.assertEqual(engine.latest_claims([{"kind": "claim", "data": "x"}]), [])


# ---------------------------------------------------------------- AC-102 / 103 / 107

CALC = "def grade(score):\n    if score >= 60:\n        return 'pass'\n    return 'fail'\n"
STRONG = ("from calc import grade\n\n\ndef test_grade():\n"
          "    assert grade(60) == 'pass'\n    assert grade(59) == 'fail'\n")
JS = "export function f(a) {\n  return a + 1;\n}\nexport const g = (x) => x > 2;\n"


def _report(statuses: list[str], file: str = "web/a.js") -> dict:
    return {"files": {file: {"mutants": [
        {"mutatorName": f"M{i}", "replacement": f"r{i}", "status": st, "location": {"start": {"line": 1 + i % 4, "column": 1}}}
        for i, st in enumerate(statuses)]}}}


class _MutRepo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "proj"
        self.root.mkdir()
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / "pyproject.toml").write_text("[project]\nname = 'calc'\nversion = '0'\n")
        (self.root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
        (self.root / "calc.py").write_text(CALC)
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_calc.py").write_text(STRONG)
        (self.root / "web").mkdir()
        (self.root / "web" / "a.js").write_text(JS)
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")
        self.cfg = load_config(self.root)
        self.stryker_calls = 0

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def fake_stryker(self, report: dict | str | None, code: int = 0):
        real = mutation._run

        def run(cmd, cwd, log, timeout):
            if cmd[:3] == ["npx", "--no-install", "stryker"]:
                self.stryker_calls += 1
                if report is not None:
                    out = Path(cwd) / "reports" / "mutation" / "mutation.json"
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_text(report if isinstance(report, str) else json.dumps(report))
                return code
            return real(cmd, cwd, log, timeout)

        return mock.patch.multiple(mutation, _run=run, _stryker_available=lambda cwd: True)

    def run_mut(self, files: dict, max_mutants: int = 30, select=()):
        return run_mutation(self.root, self.cfg, files, list(select), max_mutants=max_mutants)


class JsBudgetTest(_MutRepo):
    def test_ac_verify_engine_102_js_results_capped_by_shared_budget(self) -> None:
        with self.fake_stryker(_report(["Killed", "Survived", "Killed", "Killed"])):
            res = self.run_mut({"web/a.js": {1, 2, 3, 4}}, max_mutants=2)
            again = self.run_mut({"web/a.js": {1, 2, 3, 4}}, max_mutants=2)
        self.assertIsNone(res["error"], res)
        self.assertEqual(res["total"], 2, res)
        self.assertEqual(res["killed"] + len(res["survived"]), 2)
        # Deterministic selection.
        self.assertEqual((res["killed"], res["survived"]), (again["killed"], again["survived"]))

    def test_ac_verify_engine_102_mixed_python_and_js_never_exceed_budget(self) -> None:
        files = {"calc.py": set(range(1, 5)), "web/a.js": {1, 2, 3, 4}}
        with self.fake_stryker(_report(["Killed"] * 6)):
            res = self.run_mut(files, max_mutants=4)
        self.assertIsNone(res["error"], res)
        self.assertEqual(res["total"], 4, res)
        log = Path(res["log_path"]).read_text()
        self.assertIn("## mutant calc.py:", log)
        self.assertIn("## mutant web/a.js:", log)  # both languages share the budget
        with self.fake_stryker(_report(["Survived"] * 6)):
            res = self.run_mut(files, max_mutants=3)
        self.assertLessEqual(res["total"], 3, res)


class BaselineAllLanguagesTest(_MutRepo):
    def test_ac_verify_engine_103_js_only_runs_baseline_first(self) -> None:
        (self.root / "tests" / "test_calc.py").write_text(STRONG.replace("'fail'\n", "'nope'\n"))
        with self.fake_stryker(_report(["Killed"] * 4)):
            res = self.run_mut({"web/a.js": {1, 2, 3, 4}})
        self.assertTrue(res["error"])
        self.assertIn("baseline", res["error"])
        self.assertIsNone(res["score"])
        self.assertEqual(res["total"], 0)
        self.assertEqual(self.stryker_calls, 0)

    def test_ac_verify_engine_103_stryker_failure_without_report_is_error(self) -> None:
        with self.fake_stryker(None, code=1):
            res = self.run_mut({"web/a.js": {1, 2, 3, 4}})
        self.assertTrue(res["error"])
        self.assertIn("stryker", res["error"])
        self.assertIsNone(res["score"])
        self.assertEqual(res["total"], 0)

    def test_ac_verify_engine_103_zero_evaluated_mutants_is_never_a_score(self) -> None:
        (self.root / "notes.txt").write_text("hi\n")
        for files in ({}, {"notes.txt": {1}}, {"calc.py": {99}}):
            res = self.run_mut(files)
            if True:  # no subTest: a failure fails the whole case
                self.assertIsNone(res["score"], res)
                self.assertTrue(res["error"], res)
                self.assertEqual(res["total"], 0)
        with mock.patch.object(mutation, "_stryker_available", lambda cwd: False):
            res = self.run_mut({"web/a.js": {1, 2}})
        self.assertIsNone(res["score"])
        self.assertIn("web/a.js", res["unsupported"])

    def test_ac_verify_engine_103_green_and_status_reject_zero_total(self) -> None:
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(SPEC)
        spec = load_specs(self.root)[0]
        fake = {"score": 1.0, "total": 0, "killed": 0, "survived": [], "unsupported": [], "excluded": [],
                "error": None, "log_path": None, "log_sha256": None}
        with mock.patch.object(engine, "run_mutation", return_value=fake):
            data = engine.run_feature_mutation(self.root, self.cfg, spec, "h")
        self.assertIsNone(data["score"])
        # Even an old receipt claiming 1.0 over zero mutants is not a pass.
        append_entry(self.root, "calc", "mutation", {"score": 1.0, "total": 0, "killed": 0, "survived": 0,
                                                     "unsupported": [], "tree_hash": "h"})
        st = compute_status(self.root, spec, "h")
        self.assertTrue(any("突變" in g and "分數" in g for g in st.gaps), st.gaps)
        self.assertIsNone(st.mutation_score)

    def test_ac_verify_engine_103_committed_feature_mutates_whole_files(self) -> None:
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(SPEC.replace("add adds", "grade"))
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "spec")
        spec = load_specs(self.root)[0]
        self.assertTrue(spec.acs and not spec.acs[0].legacy)
        targets = engine._mutation_targets(self.root, self.cfg, spec)
        self.assertEqual(targets, {"calc.py": {1, 2, 3, 4}})


class StrykerReportShapeTest(unittest.TestCase):
    def test_ac_verify_engine_107_malformed_stryker_report_is_value_error(self) -> None:
        bad = [
            [], "x", {"files": []}, {"files": {"web/a.js": []}}, {"files": {"web/a.js": {"mutants": {}}}},
            {"files": {"web/a.js": {"mutants": [5]}}},
            {"files": {"web/a.js": {"mutants": [{"status": "Killed", "location": {"start": {"line": "1"}}}]}}},
            {"files": {"web/a.js": {"mutants": [{"status": "Killed", "location": []}]}}},
            {"files": {"web/a.js": {"mutants": [{"status": "Killed", "location": {"start": {"line": [1]}}}]}}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "m.json"
            for shape in bad:
                p.write_text(json.dumps(shape))
                with self.assertRaises(ValueError):
                    parse_stryker_report(p, {"web/a.js": {1, 2}})
            p.write_text(json.dumps(_report(["Killed", "Survived"])))
            k, s = parse_stryker_report(p, {"web/a.js": {1, 2}})
            self.assertEqual((len(k), len(s)), (1, 1))


class StrykerReportRunTest(_MutRepo):
    def test_ac_verify_engine_107_malformed_report_in_run_is_error_not_crash(self) -> None:
        with self.fake_stryker({"files": {"web/a.js": {"mutants": [5]}}}):
            res = self.run_mut({"web/a.js": {1, 2}})
        self.assertTrue(res["error"])
        self.assertIsNone(res["score"])


# ---------------------------------------------------------------- AC-104


class GateReadsGatedVersionTest(_Repo):
    def setUp(self) -> None:
        super().setUp()
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a\n")

    def gate(self, mode: str):
        with mock.patch.dict(os.environ, {"VERIFY_BASE": "", "GITHUB_BASE_REF": ""}):
            return gates.gate(self.root, mode, rerun_suite=False)

    def test_ac_verify_engine_104_precommit_reads_staged_receipts(self) -> None:
        _git(self.root, "add", "calc.py")
        self.write_green()  # receipts green in the working tree only
        ok, msg = self.gate("precommit")
        self.assertFalse(ok, msg)
        self.assertIn("feature calc", msg)
        _git(self.root, "add", "-A")
        ok, msg = self.gate("precommit")
        self.assertTrue(ok, msg)
        # Breaking the working-tree receipts does not change what is committed.
        self.rec.write_text(self.rec.read_text() + "garbage\n")
        ok, msg = self.gate("precommit")
        self.assertTrue(ok, msg)

    def test_ac_verify_engine_104_precommit_reads_staged_spec_and_config(self) -> None:
        self.write_green(score=0.5)
        cfg = self.root / ".verify" / "config.yaml"
        cfg.write_text("mutation:\n  threshold: 0.4\n")
        spec = self.root / "specs" / "calc.md"
        spec.write_text(SPEC + "- [AC-calc-2] new behaviour\n")
        _git(self.root, "add", "-A")
        ok, msg = self.gate("precommit")
        self.assertFalse(ok, msg)
        self.assertIn("AC-calc-2", msg)
        # Unstaged edits that would make it pass: drop AC-calc-2 from the spec.
        spec.write_text(SPEC)
        ok, msg = self.gate("precommit")
        self.assertFalse(ok, msg)
        self.assertIn("AC-calc-2", msg)

    def test_ac_verify_engine_104_precommit_reads_staged_threshold(self) -> None:
        cfg = self.root / ".verify" / "config.yaml"
        cfg.write_text("mutation:\n  threshold: 0.9\n")
        self.write_green(score=0.5)
        _git(self.root, "add", "-A")
        ok, msg = self.gate("precommit")
        self.assertFalse(ok, msg)
        self.assertIn("突變分數", msg)
        cfg.write_text("mutation:\n  threshold: 0.1\n")  # unstaged
        ok, msg = self.gate("precommit")
        self.assertFalse(ok, msg)
        self.assertIn("突變分數", msg)

    def test_ac_verify_engine_104_ci_reads_head(self) -> None:
        _git(self.root, "commit", "-qam", "change", "--no-verify")
        self.write_green()  # green only in the working tree, not in HEAD
        ok, msg = self.gate("ci")
        self.assertFalse(ok, msg)
        self.assertIn("feature calc", msg)
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "receipts", "--no-verify")
        ok, msg = self.gate("ci")
        self.assertTrue(ok, msg)
        self.rec.write_text("garbage\n")
        (self.root / "specs" / "calc.md").write_text(SPEC.replace("[calc.py]", "[]"))
        ok, msg = self.gate("ci")
        self.assertTrue(ok, msg)


# ---------------------------------------------------------------- AC-105


class StateLockTest(_Repo):
    def test_ac_verify_engine_105_concurrent_bumps_are_not_lost(self) -> None:
        real = state.load_state

        def slow_load(root):
            data = real(root)
            time.sleep(0.002)  # widen the read-modify-write window
            return data

        threads, per = 6, 5
        errors: list[BaseException] = []

        def worker():
            try:
                for _ in range(per):
                    state.bump_stop_block(self.root, "calc")
            except BaseException as exc:  # pragma: no cover - reported below
                errors.append(exc)

        with mock.patch.object(state, "load_state", slow_load):
            ts = [threading.Thread(target=worker) for _ in range(threads)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        self.assertEqual(errors, [])
        self.assertEqual(state.stop_blocks(self.root, "calc"), threads * per)
        self.assertTrue((self.root / state.STATE_LOCK).is_file())

    def test_ac_verify_engine_105_failed_write_keeps_old_state(self) -> None:
        state.bump_stop_block(self.root, "calc")
        before = (self.root / state.STATE_FILE).read_text()
        with self.assertRaises(TypeError):
            state.save_state(self.root, {"stop_blocks": {"calc": object()}})
        with mock.patch.object(state.os, "replace", side_effect=OSError("disk full")), \
                self.assertRaises(OSError):
            state.bump_stop_block(self.root, "calc")
        self.assertEqual((self.root / state.STATE_FILE).read_text(), before)
        leftovers = [p.name for p in (self.root / ".verify").iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])
        state.reset_stop_block(self.root, "calc")
        self.assertEqual(state.stop_blocks(self.root, "calc"), 0)


# ---------------------------------------------------------------- AC-106


class ConfigValidationTest(_Repo):
    def cfg(self, text: str):
        (self.root / ".verify" / "config.yaml").write_text(text)
        return load_config(self.root)

    def test_ac_verify_engine_106_bad_threshold_max_mutants_junit_are_errors(self) -> None:
        bad = [
            "mutation:\n  threshold: .nan\n", "mutation:\n  threshold: .inf\n", "mutation:\n  threshold: 2\n",
            "mutation:\n  threshold: -0.1\n", "mutation:\n  threshold: true\n", "mutation:\n  threshold: '0.8'\n",
            "mutation_threshold: .nan\n", "mutation: [1]\n",
            "mutation:\n  max_mutants: 0\n", "mutation:\n  max_mutants: -3\n", "mutation:\n  max_mutants: true\n",
            "mutation:\n  max_mutants: '5'\n", "mutation:\n  max_mutants: 1.5\n",
            "junit_path: /tmp/j.xml\n", "junit_path: ../j.xml\n", "junit_path: a/../../j.xml\n",
            "junit_path: 'C:/j.xml'\n", "junit_path: ''\n",
        ]
        for text in bad:
            with self.assertRaises(ValueError):
                self.cfg(text)
        ok = self.cfg("mutation:\n  threshold: 1\n  max_mutants: 5\njunit_path: out/j.xml\n")
        self.assertEqual((ok.mutation_threshold, ok.mutation_max_mutants, ok.junit_path), (1.0, 5, "out/j.xml"))
        self.assertEqual(self.cfg("mutation:\n  threshold: 0\n").mutation_threshold, 0.0)


# ---------------------------------------------------------------- AC-108


class QuotedPathGateTest(_Repo):
    def test_ac_verify_engine_108_non_ascii_staged_impl_file_is_untested(self) -> None:
        name = "模組.py"
        (self.root / name).write_text("X = 1\n")
        _git(self.root, "add", name)
        ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok, msg)
        self.assertIn(name, msg)
        _git(self.root, "commit", "-qm", "x", "--no-verify")
        with mock.patch.dict(os.environ, {"VERIFY_BASE": "", "GITHUB_BASE_REF": ""}):
            ok, msg = gates.gate(self.root, "ci", rerun_suite=False)
        self.assertFalse(ok, msg)
        self.assertIn(name, msg)

    def test_ac_verify_engine_108_diff_files_keep_quoted_names(self) -> None:
        # Names git would C-quote in patch headers come from -z listings (AC-137).
        from auto_skills_fetcher.verify import selfcheck

        (self.root / "模.py").write_text("X = 1\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "m", "--no-verify")
        (self.root / "模.py").write_text("X = 2\n")
        (self.root / "t\tab.py").write_text("Y = 1\n")
        _git(self.root, "add", "-A")
        got = selfcheck.diff_files(self.root, "--cached", "HEAD")
        self.assertEqual(set(got), {"模.py", "t\tab.py"})
        self.assertEqual(got["模.py"]["status"], "modified")
        self.assertEqual(got["t\tab.py"]["status"], "added")
        self.assertEqual(got["模.py"]["added"], [(1, "X = 2")])


if __name__ == "__main__":
    unittest.main()
