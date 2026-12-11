"""AC-139: counted hunks and config-independent parsed diffs."""
from __future__ import annotations

import difflib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from auto_skills_fetcher.verify import gates, mutation, selfcheck
from auto_skills_fetcher.verify.snapshot import git_run


def _git(root: Path, *args: str, env: dict[str, str] | None = None) -> str:
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    clean.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                 GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    if env:
        clean.update(env)
    return subprocess.run(["git", *args], cwd=root, env=clean,
                          capture_output=True, text=True, check=True).stdout


class CountedHunkTest(unittest.TestCase):
    def test_ac_verify_engine_139_excess_header_lookalikes_fail(self) -> None:
        base = "@@ -1 +1 @@\n-assert True\n+assert True\n"
        for extra in ("+++ pytest." + "sk" + "ip('off', allow_module_level=True)\n",
                      "--- x\n", "+x\n", "diff --git a/x b/x\n",
                      "garbage\n", "--- a/x\n+++ b/x\n"):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                selfcheck._hunks(base + extra)

    def test_ac_verify_engine_139_truncated_later_hunk_fails(self) -> None:
        with self.assertRaises(ValueError):
            selfcheck._hunks("@@ -1 +1 @@\n-a\n+b\n@@ -3,2 +3,2 @@\n-c\n+d\n")
        with self.assertRaises(ValueError):
            selfcheck._hunks("@@ -1 +1 @@\n-a\n+b\n--- x\n@@ -3,2 +3,2 @@\n-c\n+d\n")

    def test_ac_verify_engine_139_valid_markers_and_header_only(self) -> None:
        patch_text = ("diff --git a/x b/x\nindex 123..456 100644\n--- a/x\n+++ b/x\n"
                      "@@ -1 +1 @@\n-old\n\\ No newline at end of file\n"
                      "+new\n\\ No newline at end of file\n"
                      "@@ -3 +3 @@\n-a\n+b\n")
        got = selfcheck._hunks(patch_text)
        self.assertEqual(got["added"], [(1, "new"), (3, "b")])
        self.assertEqual(got["removed_lines"], [(1, "old"), (3, "a")])
        for header in ("", "diff --git a/x b/x\nold mode 100644\nnew mode 100755\n",
                       "diff --git a/x b/x\nBinary files a/x and b/x differ\n"):
            self.assertEqual(selfcheck._hunks(header)["added"], [])
        with self.assertRaises(ValueError):
            selfcheck._hunks("diff --git a/x b/x\nold mode 100644\nnew mode 100755\nnoise\n")

    def test_ac_verify_engine_139_stray_marker_fails(self) -> None:
        for patch_text in ("@@ -1 +1 @@\n\\ No newline at end of file\n-a\n+b\n",
                           "@@ -1 +1 @@\n-a\n+b\n\\ wrong marker\n",
                           "@@ -1 +1 @@\n-a\n\\ No newline at end of file\n"
                           "\\ No newline at end of file\n+b\n"):
            with self.subTest(patch_text=patch_text), self.assertRaises(ValueError):
                selfcheck._hunks(patch_text)

    def test_ac_verify_engine_139_second_file_header_before_hunk_fails(self) -> None:
        patch_text = "diff --git a/x b/x\ndiff --git a/y b/y\n" + "@@ -1 +1 @@\n-a\n+b\n"
        with self.assertRaises(ValueError):
            selfcheck._hunks(patch_text)

    def test_ac_verify_engine_139_malformed_first_header_fails(self) -> None:
        for prefix in ("+++ b/x\n", "--- a/x\n--- a/y\n",
                       "--- a/x\n+++ b/x\n+++ b/y\n", "noise\n", "@@ bad\n"):
            with self.subTest(prefix=prefix), self.assertRaises(ValueError):
                selfcheck._hunks(prefix + "@@ -1 +1 @@\n-a\n+b\n")

    def test_ac_verify_engine_139_empty_context_advances_both_coordinates(self) -> None:
        patch_text = "@@ -1,4 +1,4 @@\n head\n\n-old\n+new\n tail\n"
        got = selfcheck._hunks(patch_text)
        self.assertEqual(got["added"], [(3, "new")])
        self.assertEqual(got["removed_lines"], [(3, "old")])

    def test_ac_verify_engine_139_header_count_mismatch_fails_closed(self) -> None:
        with self.assertRaises(ValueError):
            selfcheck._hunks("@@ -1,4 +1,4 @@\n head\n-old\n+new\n tail\n")

    def test_ac_verify_engine_139_new_header_cannot_hide_short_prior_hunk(self) -> None:
        with self.assertRaises(ValueError):
            selfcheck._hunks("@@ -1,2 +1,2 @@\n-old\n+new\n@@ -5 +5 @@\n-x\n+y\n")


class ConfiguredDiffTest(unittest.TestCase):
    def test_ac_verify_engine_139_both_gates_block_malformed_patch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _git(root, "init", "-q", "-b", "main")
            (root / ".verify").mkdir()
            (root / ".verify" / "config.yaml").write_text("impl_globs: ['src/**']\ntest_globs: ['tests/**']\n")
            (root / "tests").mkdir()
            test_file = root / "tests" / "test_x.py"
            test_file.write_text("def test_x():\n    assert True\n")
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "base")
            base = _git(root, "rev-parse", "HEAD").strip()
            test_file.write_text("import pytest\ndef test_x():\n    pytest." + "sk" + "ip(\"off\")\n    assert True\n")
            _git(root, "add", "-A")
            actual_git = selfcheck._git
            malformed = ("diff --git a/tests/test_x.py b/tests/test_x.py\n"
                         "--- a/tests/test_x.py\n+++ b/tests/test_x.py\n"
                         "@@ -1 +1 @@\n-assert True\n+assert True\n"
                         "+++ pytest." + "sk" + "ip('off', allow_module_level=True)\n")

            def altered_git(path: Path, *args: str) -> str:
                if args[:2] == ("diff", "-U0"):
                    return malformed
                return actual_git(path, *args)

            with patch.object(selfcheck, "_git", side_effect=altered_git):
                ok, msg = gates.gate(root, "precommit", rerun_suite=False)
                self.assertFalse(ok, msg)
                _git(root, "commit", "-qm", "changed")
                with patch.dict(os.environ, {"VERIFY_BASE": base}):
                    ok, msg = gates.gate(root, "ci", rerun_suite=False)
                self.assertFalse(ok, msg)

    def _repo(self, root: Path) -> tuple[list[str], list[str], set[int], set[int]]:
        _git(root, "init", "-q", "-b", "main")
        old = [f"line {i}\n" for i in range(1, 26)]
        old[1] = "\n"
        old[10] = "\n"
        new = old.copy()
        new[2] = "replacement three\n"
        new[11] = "replacement twelve\n"
        new[20] = "replacement twentyone\n"
        (root / "sample.txt").write_text("".join(old))
        _git(root, "add", "sample.txt")
        _git(root, "commit", "-qm", "base")
        (root / "sample.txt").write_text("".join(new))
        opcodes = difflib.SequenceMatcher(a=old, b=new).get_opcodes()
        added = {j + 1 for tag, _, _, c, d in opcodes
                 if tag in {"replace", "insert"} for j in range(c, d)}
        removed = {j + 1 for tag, a, b, _, _ in opcodes
                   if tag in {"replace", "delete"} for j in range(a, b)}
        return old, new, added, removed

    def _assert_truth(self, root: Path, added: set[int], removed: set[int]) -> None:
        self.assertEqual(selfcheck.diff_status(root, "HEAD", "--"), {"sample.txt": "modified"})
        info = selfcheck.changed_files(root)["sample.txt"]
        self.assertEqual({n for n, _ in info["added"]}, added)
        self.assertEqual({n for n, _ in info["removed_lines"]}, removed)
        self.assertEqual(mutation.changed_lines(root)["sample.txt"], added)
        code, patch_text, err = git_run(root, "diff", "-U3", "HEAD", "--", "sample.txt")
        self.assertEqual((code, err), (0, ""))
        hunks = selfcheck._hunks(patch_text)
        self.assertEqual({n for n, _ in hunks["added"]}, added)
        self.assertEqual({n for n, _ in hunks["removed_lines"]}, removed)
        code, default_patch, err = git_run(root, "diff", "HEAD", "--", "sample.txt")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("@@ -1,6 +1,6 @@", default_patch)

    def test_ac_verify_engine_139_local_and_global_config_table(self) -> None:
        settings = {
            "diff.suppressBlankEmpty": "true",
            "diff.interHunkContext": "10",
            "diff.noprefix": "true",
            "diff.mnemonicPrefix": "true",
            "diff.relative": "true",
            "diff.context": "0",
            "diff.algorithm": "minimal",
            "diff.indentHeuristic": "false",
            "diff.renames": "true",
            "diff.orderFile": "sample.txt",
            "color.diff": "always",
            "color.ui": "always",
            "core.quotePath": "false",
            "log.showSignature": "true",
            "diff.external": "/bin/echo",
            "diff.srcPrefix": "old/",
            "diff.dstPrefix": "new/",
            "diff.wsErrorHighlight": "all",
            "diff.colorMoved": "default",
            "log.decorate": "true",
            "log.mailmap": "true",
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            _, _, added, removed = self._repo(root)
            global_config = Path(td) / "global.gitconfig"
            for scope in ("local", "global"):
                for group in ({key: value} for key, value in settings.items()):
                    self._configured_case(root, global_config, scope, group, added, removed)
                self._configured_case(root, global_config, scope, settings, added, removed)

    def _configured_case(self, root: Path, global_config: Path, scope: str,
                         settings: dict[str, str], added: set[int], removed: set[int]) -> None:
        if scope == "local":
            for key, value in settings.items():
                _git(root, "config", "--local", key, value)
            try:
                with self.subTest(scope=scope, settings=settings):
                    self._assert_truth(root, added, removed)
            finally:
                for key in settings:
                    _git(root, "config", "--local", "--unset", key)
        else:
            global_config.write_text("")
            for key, value in settings.items():
                _git(root, "config", "--file", str(global_config), key, value)
            with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(global_config)}):
                with self.subTest(scope=scope, settings=settings):
                    self._assert_truth(root, added, removed)

    def test_ac_verify_engine_139_plain_diff_receives_patch_options(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, _, added, removed = self._repo(root)
            with patch.dict(os.environ, {"GIT_EXTERNAL_DIFF": "/bin/echo"}):
                code, patch_text, err = git_run(root, "diff", "HEAD", "--", "sample.txt")
            self.assertEqual((code, err), (0, ""))
            self.assertIn("@@", patch_text)
            self.assertEqual({n for n, _ in selfcheck._hunks(patch_text)["added"]}, added)
