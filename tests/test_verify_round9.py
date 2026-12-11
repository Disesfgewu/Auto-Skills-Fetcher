"""Codex round-9 fixes for verify-engine: hooks fail closed (AC-100), versioned
reads mirror working-tree structure rules (AC-100/104), required Stryker fields
(AC-107), no swallowed read errors (AC-99), claim parameters validated first
(AC-113) and machine files split on newlines only (AC-114)."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import claims, cli_verify, engine, gates, selfcheck
from auto_skills_fetcher.verify.config import git_lines, load_config, source_lines
from auto_skills_fetcher.verify.hashing import files_hash
from auto_skills_fetcher.verify.mutation import _pragma_lines, changed_lines
from auto_skills_fetcher.verify.receipts import append_entry, read_entries, read_verified_entries, verify_chain
from auto_skills_fetcher.verify.snapshot import has_files_under, list_files_at, read_bytes_at
from auto_skills_fetcher.verify.spec import load_specs

SPEC = "---\nfeature: calc\npaths: [calc.py]\n---\n- [AC-calc-1] add adds\n"
ODD = ["\x85", " ", " ", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e"]


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True,
                          check=True).stdout


class _Repo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "proj"
        self.root.mkdir()
        self._env = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(self.root.parent / "home"),
                                                 "VERIFY_BASE": "", "GITHUB_BASE_REF": ""})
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


# ---------------------------------------------------------------- AC-100: fail closed


class GateFailsClosedTest(_Repo):
    def hook(self, mode: str = "stop") -> tuple[int, str]:
        payload = json.dumps({"hook_event_name": "Stop", "cwd": str(self.root)})
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(payload)), redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = cli_verify.main(["gate", "--mode", mode, "--hook-json"])
        return code, out.getvalue()

    def test_ac_verify_engine_100_hook_blocks_when_gate_raises(self) -> None:
        for exc in (PermissionError(13, "denied", "x"), ValueError("bad config"), OSError("git broke"),
                    RuntimeError("bug")):
            with mock.patch.object(gates, "gate", side_effect=exc):
                code, out = self.hook()
            self.assertEqual(code, 0)
            data = json.loads(out)
            self.assertEqual(data["decision"], "block", exc)
            self.assertIn(type(exc).__name__, data["reason"])
            self.assertIn("無法判斷", data["reason"])
            self.assertLess(len(data["reason"]), 500)

    def test_ac_verify_engine_100_real_gate_error_blocks_hook_and_fails_cli(self) -> None:
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a\n")
        (self.root / "specs" / "calc.md").unlink()
        (self.root / "specs").rmdir()
        (self.root / "specs").write_text("not a directory")  # load_specs raises NotADirectoryError
        code, out = self.hook()
        self.assertEqual(json.loads(out)["decision"], "block")
        self.assertIn("NotADirectoryError", out)
        _git(self.root, "add", "-A")
        _git(self.root, "rm", "-q", "--cached", "-r", "specs")
        _git(self.root, "add", "specs")
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = cli_verify.main(["gate", "--mode", "precommit", "--root", str(self.root)])
        self.assertEqual(code, 2, err.getvalue())
        self.assertIn("無法判斷", err.getvalue())


# ---------------------------------------------------------------- AC-100 / AC-104: versioned structure


class VersionedStructureTest(_Repo):
    def setUp(self) -> None:
        super().setUp()
        (self.root / "blob.txt").write_text("x")
        (self.root / ".verify" / "config.yaml").mkdir()
        (self.root / ".verify" / "config.yaml" / "child").write_text("y")
        (self.root / "other").write_text("a file, not a dir")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "shapes")

    def test_ac_verify_engine_100_versioned_reads_raise_on_wrong_shape(self) -> None:
        for rev in ("", "HEAD"):
            self.assertEqual(read_bytes_at(self.root, "blob.txt", rev), b"x")
            self.assertIsNone(read_bytes_at(self.root, "missing.txt", rev))
            self.assertIsNone(read_bytes_at(self.root, "nodir/missing.txt", rev))
            with self.assertRaises(IsADirectoryError, msg=rev):
                read_bytes_at(self.root, ".verify/config.yaml", rev)  # a tree where a file is expected
            with self.assertRaises(IsADirectoryError, msg=rev):
                read_bytes_at(self.root, "specs", rev)
            with self.assertRaises(NotADirectoryError, msg=rev):
                read_bytes_at(self.root, "blob.txt/child", rev)  # a blob as a parent component
            with self.assertRaises(NotADirectoryError, msg=rev):
                list_files_at(self.root, "other", rev)  # a blob where a dir is expected
            with self.assertRaises(NotADirectoryError, msg=rev):
                list_files_at(self.root, "blob.txt/sub", rev)
            self.assertEqual(list_files_at(self.root, "nothing", rev), [])
            self.assertEqual(list_files_at(self.root, "specs", rev), ["specs/calc.md"])
            with self.assertRaises(NotADirectoryError, msg=rev):
                has_files_under(self.root, "blob.txt", rev)
            with self.assertRaises(ValueError, msg=rev):
                load_config(self.root, rev)
        # Working tree follows the same rules.
        with self.assertRaises(IsADirectoryError):
            read_bytes_at(self.root, ".verify/config.yaml")
        with self.assertRaises(NotADirectoryError):
            read_bytes_at(self.root, "blob.txt/child")

    def test_ac_verify_engine_104_specs_blob_in_index_or_head_raises(self) -> None:
        _git(self.root, "rm", "-q", "-r", "--cached", "specs")
        (self.root / "specs-file").write_text("x")
        blob = _git(self.root, "hash-object", "-w", "specs-file").strip()
        _git(self.root, "update-index", "--add", "--cacheinfo", f"100644,{blob},specs")
        with self.assertRaises(NotADirectoryError):
            load_specs(self.root, "")
        _git(self.root, "commit", "-qm", "specs is a blob", "--no-verify")
        with self.assertRaises(NotADirectoryError):
            load_specs(self.root, "HEAD")


# ---------------------------------------------------------------- AC-99: no swallowed read errors


class NoSwallowedReadErrorsTest(_Repo):
    def test_ac_verify_engine_99_hash_raises_on_directory_or_file_parent(self) -> None:
        (self.root / "d").mkdir()
        self.assertEqual(files_hash(self.root, ["absent.py"]), files_hash(self.root, []))
        with self.assertRaises(IsADirectoryError):
            files_hash(self.root, ["d"])
        with self.assertRaises(NotADirectoryError):
            files_hash(self.root, ["calc.py/child"])

    def test_ac_verify_engine_99_gate_token_reads_do_not_swallow_errors(self) -> None:
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_x.py").mkdir()  # a directory named like a test file
        with self.assertRaises(IsADirectoryError):
            engine.file_versions(self.root, "tests/test_x.py", (None,))
        with self.assertRaises(IsADirectoryError):
            engine.feature_test_files(self.root, load_config(self.root), load_specs(self.root)[0],
                                      ["tests/test_x.py"])
        self.assertEqual(engine.file_versions(self.root, "tests/absent.py", (None, "", "HEAD", "nope")), [])


# ---------------------------------------------------------------- AC-113: claim parameters first


class ClaimParametersFirstTest(_Repo):
    def run_claim(self, kind: str, spec: dict) -> dict:
        wt = self.root / ".verify" / "worktrees" / "w"
        wt.mkdir(parents=True, exist_ok=True)
        return claims.execute_claim(self.root, load_config(self.root), claims.Claim("AC-calc-1", kind, spec), wt)

    def test_ac_verify_engine_113_ui_params_checked_before_playwright(self) -> None:
        with mock.patch.dict(sys.modules, {"playwright": None, "playwright.sync_api": None}):
            for spec, key in (({"url": "http://x/", "assert_selector": "#a", "wait_s": 10 ** 400}, "wait_s"),
                              ({"url": "http://x/", "assert_selector": "#a", "timeout_s": -1}, "timeout_s"),
                              ({"url": "ftp://x/", "assert_selector": "#a"}, "url"),
                              ({"url": "http://x/", "assert_selector": ""}, "assert_selector"),
                              ({"url": "http://x/", "assert_selector": "#a", "steps": [{"action": "hover"}]},
                               "steps[0].action")):
                res = self.run_claim("ui", spec)
                self.assertIs(res["ok"], False, spec)
                self.assertNotIn("unsupported", res, spec)
                self.assertIn(key, res["detail"], spec)
            ok_spec = self.run_claim("ui", {"url": "http://x/", "assert_selector": "#a"})
            self.assertTrue(ok_spec.get("unsupported"), ok_spec)  # valid params: dependency check next

    def test_ac_verify_engine_113_every_kind_validates_before_acting(self) -> None:
        marker = self.root / "ran"
        act = ["python3", "-c", f"open({str(marker)!r}, 'w').write('x')"]
        cases = [
            ("command", {"argv": act, "expect_exit": "0"}, "expect_exit"),
            ("command", {"argv": act, "stdout_regex": "("}, "stdout_regex"),
            ("command", {"argv": act, "stdout_contains": 5}, "stdout_contains"),
            ("command", {"argv": [], "timeout_s": 1}, "argv"),
            ("command", {"argv": [1, 2]}, "argv"),
            ("http", {"url": "http://127.0.0.1:9/", "start": act, "expect_status": 99}, "expect_status"),
            ("http", {"url": "http://127.0.0.1:9/", "start": act, "method": 5}, "method"),
            ("http", {"url": "http://127.0.0.1:9/", "start": "python3 x"}, "start"),
            ("test", {"tests": "AC-calc-1"}, "tests"),
            ("test", {"tests": [1]}, "tests"),
            ("artifact", {"path": 5}, "path"),
            ("artifact", {"path": "a", "json_schema": []}, "json_schema"),
            ("artifact", {"path": "a", "sha256": 1}, "sha256"),
        ]
        for kind, spec, key in cases:
            res = self.run_claim(kind, spec)
            self.assertIs(res["ok"], False, (kind, spec))
            self.assertIn(key, res["detail"], (kind, spec))
            self.assertFalse(marker.exists(), (kind, spec))


# ---------------------------------------------------------------- AC-114: newline-only splitting


class NewlineOnlySplitTest(_Repo):
    def test_ac_verify_engine_114_receipts_with_unicode_line_separators_round_trip(self) -> None:
        for ch in ODD:
            append_entry(self.root, "calc", "override", {"tampered": False, "reason": f"a{ch}b"})
            append_entry(self.root, "calc", "claim", {"ac_id": "AC-calc-1", "kind": "command", "ok": True,
                                                      "detail": f"x{ch}y{ch}", "log_sha256": "l"})
        self.assertTrue(verify_chain(self.root, "calc"))
        entries = read_verified_entries(self.root, "calc")
        self.assertEqual(len(entries), 2 * len(ODD))
        self.assertEqual([e["data"]["reason"] for e in entries if e["kind"] == "override"], [f"a{c}b" for c in ODD])
        self.assertEqual(entries[-1]["seq"], 2 * len(ODD))  # appends kept chaining (tail read by \n)
        self.assertEqual(read_entries(self.root, "calc"), entries)

    def test_ac_verify_engine_114_line_helpers_split_only_on_newlines(self) -> None:
        text = "a" + "".join(ODD) + "b\nc\r\nd\re\n"
        self.assertEqual(source_lines(text), ["a" + "".join(ODD) + "b", "c", "d", "e"])
        self.assertEqual(git_lines(text), ["a" + "".join(ODD) + "b", "c\r", "d\re"])
        src = "def f():\n    x = '\x0c '\n    return 1  # verify: no-mutate\n"
        self.assertEqual(_pragma_lines(src), {3})

    def test_ac_verify_engine_114_diff_line_numbers_survive_odd_characters(self) -> None:
        (self.root / "calc.py").write_text("def add(a, b):\n    s = '\x0c \x85'\n    return a + b + 1\n")
        got = changed_lines(self.root)
        self.assertEqual(got["calc.py"], {2, 3})
        diff = selfcheck.changed_files(self.root)
        self.assertEqual([n for n, _ in diff["calc.py"]["added"]], [2, 3])
        parsed = selfcheck.diff_files(self.root, "HEAD")
        self.assertEqual([n for n, _ in parsed["calc.py"]["added"]], [2, 3])
        (self.root / "new.py").write_text("A = ' '\nB = 2\n")
        self.assertEqual([n for n, _ in selfcheck.changed_files(self.root)["new.py"]["added"]], [1, 2])


if __name__ == "__main__":
    unittest.main()
