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
        blocked = [{"file": "calc.py", "line": 1, "issue": "x", "why": "y"}]
        for i in range(1, 4):
            r = engine.review(root, "calc", runner=fake_codex("blocked", blocked))
            self.assertEqual(r["verdict"], "blocked")
            self.assertEqual(r["round"], i)
        r = engine.review(root, "calc", runner=fake_codex("pass"))
        self.assertFalse(r["ok"])
        self.assertIn("3", r["error"])
        self.assertEqual(sum(e["kind"] == "review" for e in read_entries(root, "calc")), 3)

        def missing(cmd, **kw):
            raise FileNotFoundError("codex")

        state.reset_review_rounds(root, "calc")
        r = engine.review(root, "calc", runner=missing)
        self.assertEqual(r["verdict"], "missing")
        self.assertEqual(sum(e["kind"] == "review" for e in read_entries(root, "calc")), 3)
        self.assertEqual(state.review_round(root, "calc"), 0)


if __name__ == "__main__":
    unittest.main()
