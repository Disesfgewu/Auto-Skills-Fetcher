"""Codex round-23 fixes for verify-engine: a git read failure is never treated
as "absent" (AC-122: one shared helper, every gate / feature-selection /
selfcheck / snapshot site), and replayed fields accept only exact JSON types
(AC-121)."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import claims, engine, gates, selfcheck, snapshot
from auto_skills_fetcher.verify.boundary import storable
from auto_skills_fetcher.verify.receipts import append_entry, read_entries

SPEC = "---\nfeature: calc\npaths: [calc.py]\n---\n- [AC-calc-1] add adds\n"
TEST = "from calc import add\n\n\ndef test_ac_calc_1():\n    assert add(1, 2) == 3\n"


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
        self._env = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(base / "home"), "VERIFY_BASE": "",
                                                 "GITHUB_BASE_REF": ""})
        self._env.start()
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / "pyproject.toml").write_text("[project]\nname='c'\nversion='0'\n")
        (self.root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(SPEC)
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_calc.py").write_text(TEST)
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def failing_git(self, match):
        """git calls whose argv contains `match` fail like a permission error (128)."""
        real = subprocess.run

        def run(cmd, *a, **k):
            if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "git" and any(match in str(x) for x in cmd):
                out = b"" if not k.get("text") else ""
                err = b"fatal: Permission denied" if not k.get("text") else "fatal: Permission denied"
                return subprocess.CompletedProcess(cmd, 128, stdout=out, stderr=err)
            return real(cmd, *a, **k)
        return mock.patch("subprocess.run", run)


# ---------------------------------------------------------------- AC-122


class GitReadFailureIsNotAbsentTest(_Repo):
    def test_ac_verify_engine_122_file_versions_read_failure_fails_closed(self) -> None:
        _git(self.root, "rm", "-q", "--cached", "tests/test_calc.py")  # staged deletion of the AC test
        with self.failing_git("^{tree}"):
            with self.assertRaises(OSError):
                engine.file_versions(self.root, "tests/test_calc.py", ("", "HEAD"))
            ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok, msg)
        self.assertEqual(msg.count("\n"), 0, msg)  # one-line fail-closed reason
        # Legitimately absent: a revision that does not exist is skipped.
        self.assertEqual(engine.file_versions(self.root, "tests/test_calc.py", ("no-such-rev",)), [])

    def test_ac_verify_engine_122_has_head_read_failure_fails_closed(self) -> None:
        with self.failing_git("HEAD^{commit}"):
            with self.assertRaises(OSError):
                snapshot.rev_exists(self.root, "HEAD^{commit}")
            with self.assertRaises(OSError):
                gates._has_head(self.root)
            with self.assertRaises(OSError):
                snapshot._has_head(self.root)
            ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok, msg)
        fresh = self.root.parent / "fresh"
        fresh.mkdir()
        _git(fresh, "init", "-q", "-b", "main")
        self.assertFalse(gates._has_head(fresh))  # no commits yet: definitely absent
        self.assertFalse(snapshot.rev_exists(fresh, "HEAD^{commit}"))
        self.assertTrue(snapshot.rev_exists(self.root, "HEAD^{commit}"))

    def test_ac_verify_engine_122_ci_base_read_failure_fails_closed(self) -> None:
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a\n")
        _git(self.root, "commit", "-qam", "two")
        self.assertTrue(gates._ci_base(self.root))
        with self.failing_git("HEAD~1"):
            with self.assertRaises(OSError):
                gates._ci_base(self.root)
            ok, msg = gates.gate(self.root, "ci", rerun_suite=False)
        self.assertFalse(ok, msg)
        single = self.root.parent / "single"
        single.mkdir()
        _git(single, "init", "-q", "-b", "main")
        (single / "a").write_text("a")
        _git(single, "add", "a")
        _git(single, "commit", "-qm", "one")
        self.assertIsNone(gates._ci_base(single))  # first commit: no parent, legitimately

    def test_ac_verify_engine_122_selfcheck_file_reads_fail_closed(self) -> None:
        (self.root / "new.py").write_text("def f():\n    pass  # " + "TO" + "DO\n")
        real = Path.read_text
        real_bytes = Path.read_bytes

        def read_text(self, *a, **k):
            if self.name == "new.py":
                raise PermissionError(13, "denied", str(self))
            return real(self, *a, **k)

        def read_bytes(self, *a, **k):
            if self.name == "new.py":
                raise PermissionError(13, "denied", str(self))
            return real_bytes(self, *a, **k)

        with mock.patch.object(Path, "read_bytes", read_bytes):
            with self.assertRaises(PermissionError):
                selfcheck.changed_files(self.root)
        diff = {"new.py": {"status": "added", "added": [(1, "def f():"), (2, "    pass")], "removed": []}}
        cfg = __import__("auto_skills_fetcher.verify.config", fromlist=["load_config"]).load_config(self.root)
        with mock.patch.object(Path, "read_text", read_text):
            with self.assertRaises(PermissionError):
                selfcheck._check_todo(self.root, cfg, diff)
        (self.root / "gone.py").write_text("X = 1\n")
        files = selfcheck.changed_files(self.root)
        self.assertIn("gone.py", files)


# ---------------------------------------------------------------- AC-121


class ExactJsonTypesTest(_Repo):
    def test_ac_verify_engine_121_only_exact_json_types_are_storable(self) -> None:
        class S(str):
            pass

        class D(dict):
            pass

        for value in ((1, 2), {1, 2}, b"x", bytearray(b"x"), S("x"), D(a=1), [(1,)], {"k": (1,)},
                      frozenset(), 1j, object()):
            self.assertIsNotNone(storable(value), repr(value))
            spec = {"path": "a.json", "json_schema": {"default": value}}
            err = claims.validate_claim(claims.Claim("AC-calc-1", "artifact", spec))
            self.assertIsNotNone(err, repr(value))
            self.assertIn("json_schema", err)
        for value in (None, True, False, 0, -5, 1.5, "s", [1, "a", None], {"a": [True, {"b": 2.0}]}):
            self.assertIsNone(storable(value), repr(value))

    def test_ac_verify_engine_121_append_guard_is_type_strict(self) -> None:
        def claim(spec):
            return {"ac_id": "AC-calc-1", "kind": "artifact", "ok": True, "detail": "d", "log_sha256": "l",
                    "claim": {"kind": "artifact", "spec": spec}}

        with mock.patch("auto_skills_fetcher.verify.receipts.storable", return_value=None):
            for bad in ({"path": "a.json", "json_schema": {"default": (1, 2)}},):
                with self.assertRaises(ValueError):
                    append_entry(self.root, "calc", "claim", claim(bad))
        self.assertFalse((self.root / ".verify" / "receipts" / "calc.jsonl").exists())
        good = {"path": "a.json", "json_schema": {"default": [1, 2], "x": True, "y": 1}}
        append_entry(self.root, "calc", "claim", claim(good))
        stored = read_entries(self.root, "calc")[-1]["data"]["claim"]["spec"]
        self.assertEqual(json.dumps(stored, sort_keys=True), json.dumps(good, sort_keys=True))
        self.assertIs(stored["json_schema"]["x"], True)


if __name__ == "__main__":
    unittest.main()
