"""Codex round-22 fix for verify-engine (AC-121): replayed receipt fields are
stored exactly as validated -- never passed through `bound` -- and the one
storability check is shared by validate_claim and append_entry."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import claims, engine
from auto_skills_fetcher.verify.boundary import RECEIPT_STRING, STORE_MAX_DEPTH, bound, storable
from auto_skills_fetcher.verify.receipts import append_entry, read_entries, verify_chain

LIMIT = RECEIPT_STRING[0]
SPEC = "---\nfeature: calc\npaths: [calc.py]\n---\n- [AC-calc-1] add adds\n"


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True,
                          check=True).stdout


def nested_schema(levels: int) -> dict:
    schema: dict = {"type": "integer"}
    for i in range(levels):
        schema = {"type": "object", "properties": {f"p{i}": schema}}
    return schema


def deep(levels: int):
    v: list = []
    for _ in range(levels):
        v = [v]
    return v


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
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(SPEC)
        (self.root / "a.json").write_text("12")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def stored_claim_spec(self, spec: dict) -> dict:
        append_entry(self.root, "calc", "claim", {"ac_id": "AC-calc-1", "kind": "artifact", "ok": True, "detail": "d",
                                                  "log_sha256": "l", "claim": {"kind": "artifact", "spec": spec}})
        return read_entries(self.root, "calc")[-1]["data"]["claim"]["spec"]


class StoredEqualsValidatedTest(_Repo):
    # Every transformation `bound` (or a JSON round trip) can make, as a value
    # inside a replayed claim spec: (label, value, json_roundtrips_exactly).
    CASES = [
        ("long string", "s" * (LIMIT + 1)),
        ("string at the limit", "s" * LIMIT),
        ("long key", {"k" * (LIMIT + 1): 1}),
        ("non-string key", {1: "x"}),
        ("big integer", 10 ** 80),
        ("huge integer", 10 ** 5000),
        ("nan", float("nan")),
        ("infinity", float("inf")),
        ("deep nesting", deep(STORE_MAX_DEPTH + 5)),
        ("nesting within the cap", deep(STORE_MAX_DEPTH - 5)),
        ("non-JSON object", object()),
        ("path object", Path("x")),
        ("bytes", b"x"),
        ("set", {1, 2}),
    ]

    def test_ac_verify_engine_121_every_bound_transformation_rejected_or_unchanged(self) -> None:
        for label, value in self.CASES:
            spec = {"path": "a.json", "json_schema": {"description": "d", "examples": [value]}}
            err = claims.validate_claim(claims.Claim("AC-calc-1", "artifact", spec))
            if err is None:
                stored = self.stored_claim_spec(spec)
                self.assertEqual(json.dumps(stored, sort_keys=True), json.dumps(spec, sort_keys=True), label)
            else:
                self.assertIn("json_schema", err, label)
                self.assertEqual(err.count("\n"), 0, label)
                self.assertIsNotNone(storable(spec["json_schema"]), label)
                with self.assertRaises(ValueError, msg=label):
                    append_entry(self.root, "calc", "claim", {
                        "ac_id": "AC-calc-1", "kind": "artifact", "ok": True, "detail": "d", "log_sha256": "l",
                        "claim": {"kind": "artifact", "spec": spec}})
            # The invariant itself: a storable value survives the JSON round trip
            # unchanged (replayed fields never go through `bound`).
            if storable(value) is None:
                self.assertEqual(json.loads(json.dumps(value)), value, label)
        self.assertTrue(verify_chain(self.root, "calc"))

    def test_ac_verify_engine_121_codex_cases_round_trip_and_replay(self) -> None:
        for schema in ({"type": "integer", "minimum": 10 ** 80}, nested_schema(16)):
            spec = {"path": "a.json", "json_schema": schema}
            self.assertIsNone(claims.validate_claim(claims.Claim("AC-calc-1", "artifact", spec)))
            self.assertEqual(self.stored_claim_spec(spec), spec)
            # Replay through the real flow: submit, then check re-runs the stored spec.
            res = engine.submit_claim(self.root, "calc", "AC-calc-1", "artifact", spec)
            stored = [e["data"] for e in read_entries(self.root, "calc") if e["kind"] == "claim"][-1]
            self.assertEqual(stored["claim"]["spec"], spec)
            self.assertIsNone(claims.validate_claim(claims.Claim("AC-calc-1", "artifact", stored["claim"]["spec"])))
            check = engine.check(self.root, "calc")
            self.assertIs(check["tampered"], False, (res, check))

    def test_ac_verify_engine_121_cases_and_ac_ids_stored_exactly(self) -> None:
        case = {"name": "test_" + "n" * 1900, "classname": "c", "status": "passed", "ac_ids": ["AC-calc-1"],
                "extra": {"nested": deep(10)}}
        append_entry(self.root, "calc", "green", {"cases": [case], "test_files_hash": "t", "tree_hash": "h",
                                                  "snapshot": "s", "log_sha256": "l", "note": "z" * 5000})
        data = read_entries(self.root, "calc")[-1]["data"]
        self.assertEqual(data["cases"], [case])
        self.assertEqual(len(data["note"]), LIMIT)  # display-only: bounded
        for bad in ({**case, "name": "t" * (LIMIT + 1)}, {**case, "extra": deep(STORE_MAX_DEPTH + 3)},
                    {**case, "extra": 10 ** 5000}):
            with self.assertRaises(ValueError):
                append_entry(self.root, "calc", "green", {"cases": [bad], "test_files_hash": "t", "tree_hash": "h",
                                                          "snapshot": "s", "log_sha256": "l"})
        with self.assertRaises(ValueError):
            append_entry(self.root, "calc", "red", {"ac_ids": ["AC-calc-1" + "1" * LIMIT], "test_files_hash": "t",
                                                    "impl_hash": "i", "snapshot": "s", "log_sha256": "l", "cases": []})


if __name__ == "__main__":
    unittest.main()
