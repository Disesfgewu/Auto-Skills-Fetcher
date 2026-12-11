"""Codex round-12 fixes for verify-engine (AC-113 / AC-115): claim path safety,
pathological regexes and huge values are rejected during validation, the
validator never raises, and error messages never crash on untrusted values."""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import claims, engine, mcp_verify, review
from auto_skills_fetcher.verify.config import load_config, safe_repr
from auto_skills_fetcher.verify.receipts import append_entry

SPEC = "---\nfeature: calc\npaths: [calc.py]\n---\n- [AC-calc-1] add adds\n"
HUGE = 10 ** 5000


def _deep(n: int):
    v: list = []
    for _ in range(n):
        v = [v]
    return v


class Broken:
    def __repr__(self) -> str:
        raise RuntimeError("no repr")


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
        self.marker = base / "install-ran"
        self._env = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(base / "home")})
        self._env.start()
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / "pyproject.toml").write_text("[project]\nname='c'\nversion='0'\n")
        (self.root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(SPEC)
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\n")
        install = [sys.executable, "-c", f"open({str(self.marker)!r}, 'a').write('x')"]
        (self.root / ".verify" / "config.yaml").write_text(json.dumps({"install_command": install}))
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")
        self.cfg = load_config(self.root)

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def no_side_effects(self):
        def boom(*a, **k):
            raise AssertionError("snapshot/worktree must not be created for an invalid claim")
        return mock.patch.multiple(claims, snapshot_commit=boom, clean_worktree=boom)

    def rejected(self, kind, spec, param: str) -> None:
        err = claims.validate_claim(claims.Claim("AC-calc-1", kind, spec))
        self.assertIsNotNone(err, (kind, param))
        self.assertIn(param, err, (kind, param))
        with self.no_side_effects():
            res = claims.run_claims(self.root, self.cfg, [claims.Claim("AC-calc-1", kind, spec)])
        self.assertIs(res[0]["ok"], False)
        self.assertIn(param, res[0]["detail"])
        self.assertFalse(self.marker.exists())


# ---------------------------------------------------------------- AC-113


class ArtifactPathSafetyTest(_Repo):
    def test_ac_verify_engine_113_unsafe_artifact_paths_rejected_before_install(self) -> None:
        for path in ("../escape", "/outside", "a/../../x", "a/..", ".", "./", "C:/x", "c:x", "\\\\server\\x",
                     "..\\x", "a\0b", "", "~/../../etc/passwd/..", None, 5, [], HUGE):
            self.rejected("artifact", {"path": path}, "path")
        for ok in ("out/a.json", "./a.json", "a/./b.txt", ".hidden", "a..b"):
            self.assertIsNone(claims.validate_claim(claims.Claim("AC-calc-1", "artifact", {"path": ok})), ok)

    def test_ac_verify_engine_113_pathological_regex_is_a_param_error(self) -> None:
        for regex in ("(" * 1000, "(" * 999 + ")" * 999, "(" * 5000, "a" * (claims.MAX_REGEX_LEN + 1), "[", "a{"
                      "99999999999999999999}"):
            self.rejected("command", {"argv": ["true"], "stdout_regex": regex}, "stdout_regex")
        self.assertIsNone(claims.validate_claim(claims.Claim("AC-calc-1", "command",
                                                             {"argv": ["true"], "stdout_regex": r"sum \d+"})))

    def test_ac_verify_engine_113_huge_values_are_described_not_crashing(self) -> None:
        for key in ("timeout_s",):
            err = claims.validate_claim(claims.Claim("AC-calc-1", "command", {"argv": ["true"], key: HUGE}))
            self.assertIn(key, err)
            self.assertIn("an out-of-range integer", err)
            self.assertLess(len(err), 300)
        self.rejected("http", {"url": "http://x/", "wait_s": HUGE}, "wait_s")
        self.rejected("command", {"argv": ["true"], "expect_exit": HUGE}, "expect_exit")
        self.rejected("ui", {"url": "http://x/", "assert_selector": "#a", "steps": [{"action": HUGE}]},
                      "steps[0].action")
        self.rejected("command", {"argv": ["true"], "stdout_contains": _deep(100000)}, "stdout_contains")


class ValidatorNeverRaisesTest(_Repo):
    def test_ac_verify_engine_113_validator_crash_is_an_invalid_claim(self) -> None:
        with mock.patch.object(claims, "_validate_spec", side_effect=RecursionError("deep")):
            err = claims.validate_claim(claims.Claim("AC-calc-1", "command", {"argv": ["true"]}))
            self.assertIn("參數驗證失敗", err)
            self.assertIn("RecursionError", err)
            with self.no_side_effects():
                res = claims.run_claims(self.root, self.cfg, [claims.Claim("AC-calc-1", "command", {"argv": ["true"]})])
            self.assertIs(res[0]["ok"], False)
            res = engine.submit_claim(self.root, "calc", "AC-calc-1", "command", {"argv": ["true"]})
            self.assertIs(res["ok"], False)
            self.assertIn("參數驗證失敗", res["error"])
        self.assertFalse(self.marker.exists())
        self.assertFalse((self.root / ".verify" / "receipts" / "calc.jsonl").exists())

    def test_ac_verify_engine_113_entries_reject_non_string_ids(self) -> None:
        res = engine.submit_claim(self.root, "calc", HUGE, "command", {"argv": ["true"]})
        self.assertIs(res["ok"], False)
        res = mcp_verify.submit_claim_impl(self.root, "calc", {"ac_id": HUGE, "kind": "command",
                                                               "spec": {"argv": ["true"]}})
        self.assertIs(res["ok"], False)
        self.assertIn("ac_id", res["error"])
        self.assertFalse(self.marker.exists())

    def test_ac_verify_engine_113_fuzz_validate_never_raises_and_invalid_never_runs(self) -> None:
        rng = random.Random(12)
        params = {
            "test": ["tests"], "command": ["argv", "expect_exit", "stdout_contains", "stdout_regex"],
            "http": ["url", "method", "expect_status", "wait_s", "start", "body_contains"],
            "artifact": ["path", "sha256", "contains", "json_schema"],
            "ui": ["url", "assert_selector", "wait_s", "start", "steps"],
        }
        base = {"test": {"tests": ["AC-calc-1"]}, "command": {"argv": ["true"]},
                "http": {"url": "http://127.0.0.1:9/"}, "artifact": {"path": "a.json"},
                "ui": {"url": "http://x/", "assert_selector": "#a"}}
        pool = [None, True, 0, -1, 1.5, float("nan"), float("inf"), HUGE, -HUGE, "", "x", "x" * 200000,
                "../up", "/abs", "a\0b", "C:\\x", "(" * 3000, "[", [], ["true"], [HUGE], [None], {}, {"a": 1},
                _deep(50000), [{"action": []}], [{"action": "goto"}], [{"action": "click", "selector": HUGE}],
                {"x": _deep(3000)}, Broken()]
        invalid: list[claims.Claim] = []
        for i in range(3000):
            kind = rng.choice(sorted(params))
            spec = dict(base[kind])
            for _ in range(rng.randint(1, 3)):
                key = rng.choice(params[kind] + ["timeout_s", "unknown"])
                spec[key] = rng.choice(pool)
            if rng.random() < 0.05:
                spec = rng.choice(pool)  # not even a dict
            claim = claims.Claim("AC-calc-1", rng.choice([kind, kind, [], HUGE, None]), spec)
            err = claims.validate_claim(claim)  # must never raise
            self.assertTrue(err is None or isinstance(err, str), i)
            if err is not None:
                self.assertLess(len(err), 2000, i)
                if len(invalid) < 200:
                    invalid.append(claim)
        self.assertGreater(len(invalid), 100)
        with self.no_side_effects():
            res = claims.run_claims(self.root, self.cfg, invalid)
        self.assertEqual([r["ok"] for r in res], [False] * len(invalid))
        self.assertFalse(self.marker.exists())


# ---------------------------------------------------------------- AC-115


class SafeReprTest(_Repo):
    def test_ac_verify_engine_115_safe_repr_never_raises(self) -> None:
        self.assertEqual(safe_repr(HUGE), "an out-of-range integer")
        self.assertEqual(safe_repr(-HUGE), "an out-of-range integer")
        self.assertEqual(safe_repr(12), "12")
        self.assertEqual(safe_repr("ab"), "'ab'")
        self.assertIn("Broken", safe_repr(Broken()))  # described by type, never raises
        deep = safe_repr(_deep(100000))  # either a truncated repr or "<unprintable list>"
        self.assertLessEqual(len(deep), 80)
        self.assertEqual(len(safe_repr("x" * 10000)), 80)
        self.assertTrue(safe_repr("x" * 10000).endswith("…"))
        self.assertLessEqual(len(safe_repr([HUGE])), 80)

    def test_ac_verify_engine_115_untrusted_values_in_module_errors(self) -> None:
        for text in (f"mutation:\n  threshold: {'9' * 5000}\n", f"codex:\n  max_rounds: {'9' * 5000}\n",
                     f"mutation:\n  max_mutants: {'9' * 5000}\n", "codex:\n  block_on_test_gaps: " + "9" * 5000 + "\n"):
            (self.root / ".verify" / "config.yaml").write_text(text)
            with self.assertRaises(ValueError) as cm:
                load_config(self.root)
            self.assertLess(len(str(cm.exception)), 300)
        with self.assertRaises(ValueError):
            append_entry(self.root, HUGE, "review", {})  # type: ignore[arg-type]
        with self.assertRaises(ValueError) as cm:
            append_entry(self.root, "calc", HUGE, {})  # type: ignore[arg-type]
        self.assertIn("out-of-range", str(cm.exception))
        r = review._normalize({"verdict": HUGE}, self.root, "calc", 1, "h")
        self.assertEqual(r["verdict"], "missing")
        self.assertIn("out-of-range", r["error"])


if __name__ == "__main__":
    unittest.main()
