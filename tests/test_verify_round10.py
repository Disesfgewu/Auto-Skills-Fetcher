"""Codex round-10 fixes for verify-engine: every claim parameter (incl. each UI
step's per-action params) is type-checked before any membership test or action
(AC-113), the whole Stryker report is validated before filtering to targets
(AC-107), plus boundary tests for `source_lines` (AC-114) and `expect_exit`."""
from __future__ import annotations

import itertools
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import claims
from auto_skills_fetcher.verify.config import git_lines, load_config, source_lines
from auto_skills_fetcher.verify.mutation import parse_stryker_report

GOOD_MUTANT = {"mutatorName": "M", "status": "Killed", "location": {"start": {"line": 1, "column": 1}}}
WRONG = [None, 5, 1.5, True, [], ["x"], {}, {"a": 1}, ""]


class _Wt(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "proj"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / "pyproject.toml").write_text("[project]\nname='c'\nversion='0'\n")
        self.wt = self.root / ".verify" / "worktrees" / "w"
        self.wt.mkdir(parents=True)
        self.marker = self.root / "ran"
        self.cfg = load_config(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_claim(self, kind, spec) -> dict:
        with mock.patch.dict(sys.modules, {"playwright": None, "playwright.sync_api": None}):
            return claims.execute_claim(self.root, self.cfg, claims.Claim("AC-calc-1", kind, spec), self.wt)

    def assert_param_error(self, kind, spec, param: str) -> None:
        res = self.run_claim(kind, spec)
        label = (kind, spec)
        self.assertIs(res["ok"], False, label)
        self.assertNotIn("unsupported", res, label)
        self.assertNotIn("verifier error", res["detail"], label)
        self.assertIn(param, res["detail"], label)
        self.assertFalse(self.marker.exists(), label)


UI_BASE = {"url": "http://127.0.0.1:9/", "assert_selector": "#ok"}
STEP_REQUIRED = {"click": ["selector"], "fill": ["selector", "value"], "goto": ["url"],
                 "press": ["selector"], "wait": ["selector"]}
GOOD_STEP = {"click": {"action": "click", "selector": "#a"},
             "fill": {"action": "fill", "selector": "#a", "value": "v"},
             "goto": {"action": "goto", "url": "http://127.0.0.1:9/x"},
             "press": {"action": "press", "selector": "#a", "key": "Enter"},
             "wait": {"action": "wait", "selector": "#a"}}


class UiStepValidationTest(_Wt):
    def test_ac_verify_engine_113_step_action_type_checked_before_membership(self) -> None:
        for action in [[], {}, ["click"], 5, None, True, "hover", ""]:
            self.assert_param_error("ui", {**UI_BASE, "steps": [{"action": action}]}, "steps[0].action")
        self.assert_param_error("ui", {**UI_BASE, "steps": [{"selector": "#a"}]}, "steps[0].action")
        self.assert_param_error("ui", {**UI_BASE, "steps": ["click"]}, "steps[0]")
        self.assert_param_error("ui", {**UI_BASE, "steps": {"action": "click"}}, "steps")

    def test_ac_verify_engine_113_required_params_per_action(self) -> None:
        for action, required in STEP_REQUIRED.items():
            for param in required:
                missing = {k: v for k, v in GOOD_STEP[action].items() if k != param}
                self.assert_param_error("ui", {**UI_BASE, "steps": [GOOD_STEP["click"], missing]},
                                        f"steps[1].{param}")
                for value in WRONG:
                    if param == "value" and value == "":
                        continue  # fill with an empty value is valid
                    bad = {**GOOD_STEP[action], param: value}
                    self.assert_param_error("ui", {**UI_BASE, "steps": [bad]}, f"steps[0].{param}")
        for value in WRONG:
            self.assert_param_error("ui", {**UI_BASE, "steps": [{**GOOD_STEP["press"], "key": value}]},
                                    "steps[0].key")
        self.assert_param_error("ui", {**UI_BASE, "steps": [{"action": "goto", "url": "file:///etc/passwd"}]},
                                "steps[0].url")

    def test_ac_verify_engine_113_valid_steps_reach_the_dependency_check(self) -> None:
        res = self.run_claim("ui", {**UI_BASE, "steps": list(GOOD_STEP.values())
                                    + [{"action": "fill", "selector": "#a", "value": ""},
                                       {"action": "press", "selector": "#a"}]})
        self.assertTrue(res.get("unsupported"), res)


class EveryKindTypeFirstTest(_Wt):
    def test_ac_verify_engine_113_wrong_types_for_every_kind_name_the_param(self) -> None:
        act = ["python3", "-c", f"open({str(self.marker)!r}, 'w').write('x')"]
        base = {
            "test": {"tests": ["AC-calc-1"]},
            "command": {"argv": act},
            "http": {"url": "http://127.0.0.1:9/", "start": act},
            "artifact": {"path": "a.json"},
            "ui": {**UI_BASE, "start": act},
        }
        params = {
            "test": ["tests", "timeout_s"],
            "command": ["argv", "expect_exit", "stdout_contains", "stdout_regex", "timeout_s"],
            "http": ["url", "method", "expect_status", "wait_s", "start", "body_contains", "timeout_s"],
            "artifact": ["path", "sha256", "contains", "json_schema", "timeout_s"],
            "ui": ["url", "assert_selector", "wait_s", "start", "steps", "timeout_s"],
        }
        for kind, keys in params.items():
            for key, value in itertools.product(keys, WRONG):
                if key == "json_schema" and isinstance(value, dict):
                    continue
                if key in ("timeout_s", "wait_s", "expect_exit") and type(value) in (int, float) \
                        and value in (5, 1.5) and key != "expect_exit":
                    continue  # valid durations
                if key == "expect_exit" and value == 5:
                    continue
                if key in ("tests", "argv", "start") and value == ["x"]:
                    continue  # a valid list of strings
                if key == "steps" and value == []:
                    continue
                if key in ("stdout_contains", "body_contains", "contains", "sha256") and value == "":
                    continue  # an empty string is a valid (if trivial) expectation
                if key == "stdout_regex" and value == "":
                    continue
                self.assert_param_error(kind, {**base[kind], key: value}, key)
        for method in ("FETCH", "", "get x"):
            self.assert_param_error("http", {**base["http"], "method": method}, "method")
        self.assertIsNone(claims._validate_spec("http", {**base["http"], "method": "post"}))

    def test_ac_verify_engine_113_kind_is_type_checked(self) -> None:
        for kind in ([], {}, None, 5, "shell"):
            res = claims.execute_claim(self.root, self.cfg, claims.Claim("AC-calc-1", kind, {"argv": ["true"]}),
                                       self.wt)
            self.assertIs(res["ok"], False, kind)
            self.assertIn("kind", res["detail"], kind)
            self.assertNotIn("verifier error", res["detail"], kind)

    def test_ac_verify_engine_113_expect_exit_bounds(self) -> None:
        for ok in (-255, 0, 255):
            self.assertIsNone(claims._validate_spec("command", {"argv": ["true"], "expect_exit": ok}))
        for bad in (256, -256):
            with self.assertRaises(claims._Fail):
                claims._validate_spec("command", {"argv": ["true"], "expect_exit": bad})


# ---------------------------------------------------------------- AC-107


class WholeReportValidationTest(unittest.TestCase):
    def parse(self, report: dict, targets: dict):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "m.json"
            p.write_text(json.dumps(report))
            return parse_stryker_report(p, targets)

    def test_ac_verify_engine_107_malformed_non_target_entries_are_errors(self) -> None:
        target = {"a.js": {"mutants": [GOOD_MUTANT]}}
        for bad_entry in ({"mutants": "invalid"}, {"mutants": [5]}, [], "x", {},
                          {"mutants": [{**GOOD_MUTANT, "status": []}]},
                          {"mutants": [{**GOOD_MUTANT, "location": {"start": {"line": 1}}}]}):
            with self.assertRaises(ValueError, msg=bad_entry):
                self.parse({"files": {**target, "other.js": bad_entry}}, {"a.js": {1}})
        # Non-target mutants on non-target lines are validated but not counted.
        k, s = self.parse({"files": {**target, "other.js": {"mutants": [GOOD_MUTANT]},
                                     "a2.js": {"mutants": [{**GOOD_MUTANT, "status": "Survived"}]}}},
                          {"a.js": {1}})
        self.assertEqual((len(k), len(s)), (1, 0))


# ---------------------------------------------------------------- AC-114


class LineSplitBoundaryTest(unittest.TestCase):
    def test_ac_verify_engine_114_last_line_without_newline_is_kept(self) -> None:
        self.assertEqual(source_lines("a\nb"), ["a", "b"])
        self.assertEqual(source_lines("a\nb\n"), ["a", "b"])
        self.assertEqual(source_lines(""), [])
        self.assertEqual(source_lines("\n"), [""])
        self.assertEqual(git_lines("a\nb"), ["a", "b"])
        self.assertEqual(git_lines(""), [])


if __name__ == "__main__":
    unittest.main()
