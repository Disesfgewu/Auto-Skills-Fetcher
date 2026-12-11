"""AC-138: unified diff coordinates and stable Git output."""
from __future__ import annotations

import difflib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from auto_skills_fetcher.verify import mutation, selfcheck
from auto_skills_fetcher.verify.snapshot import git_run


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env,
                          capture_output=True, text=True, check=True).stdout


class UnifiedDiffTest(unittest.TestCase):
    def test_ac_verify_engine_138_merged_hunk_context_coordinates(self) -> None:
        patch = "@@ -5,4 +5,4 @@\n-old\n+new\n middle\n-old2\n+new2\n tail\n"
        got = selfcheck._hunks(patch)
        self.assertEqual(got["added"], [(5, "new"), (7, "new2")])
        self.assertEqual(got["removed_lines"], [(5, "old"), (7, "old2")])

    def test_ac_verify_engine_138_u3_no_newline_and_short_header(self) -> None:
        patch = ("@@ -2 +2 @@\n-old\n+new\n\\ No newline at end of file\n"
                 "@@ -8,3 +8,3 @@ section\n same\n-old2\n+new2\n more\n")
        got = selfcheck._hunks(patch)
        self.assertEqual(got["added"], [(2, "new"), (9, "new2")])
        self.assertEqual(got["removed_lines"], [(2, "old"), (9, "old2")])
        self.assertEqual(got["removed"], ["old", "old2"])

    def test_ac_verify_engine_138_zero_count_deletion_then_context(self) -> None:
        patch = "@@ -3,1 +2,0 @@\n-gone\n@@ -6,2 +5,2 @@\n keep\n-old\n+new\n"
        got = selfcheck._hunks(patch)
        self.assertEqual(got["added"], [(6, "new")])
        self.assertEqual(got["removed_lines"], [(3, "gone"), (7, "old")])


class ConfiguredRepoTest(unittest.TestCase):
    def test_ac_verify_engine_138_configured_diff_matches_independent_lines(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _git(root, "init", "-q", "-b", "main")
            old = [f"line {i}\n" for i in range(1, 22)]
            path = root / "sample.txt"
            path.write_text("".join(old))
            _git(root, "add", "sample.txt")
            _git(root, "commit", "-qm", "base")
            new = old.copy()
            new[2] = "changed three\n"
            new[7] = "changed eight\n"
            new[12] = "changed thirteen\n"
            path.write_text("".join(new))
            _git(root, "config", "diff.interHunkContext", "10")
            _git(root, "config", "diff.noprefix", "true")
            expected = {j + 1 for tag, _a, _b, c, d in
                        difflib.SequenceMatcher(a=old, b=new).get_opcodes()
                        if tag in {"replace", "insert"} for j in range(c, d)}
            removed_expected = {i + 1 for tag, a, b, _c, _d in
                                difflib.SequenceMatcher(a=old, b=new).get_opcodes()
                                if tag in {"replace", "delete"} for i in range(a, b)}
            info = selfcheck.changed_files(root)["sample.txt"]
            self.assertEqual({n for n, _ in info["added"]}, expected)
            self.assertEqual({n for n, _ in info["removed_lines"]}, removed_expected)
            self.assertEqual(mutation.changed_lines(root)["sample.txt"], expected)
            code, patch, _ = git_run(root, "diff", "-U3", "HEAD", "--", "sample.txt")
            self.assertEqual(code, 0)
            self.assertIn("--- a/sample.txt\n+++ b/sample.txt", patch)
            self.assertEqual({n for n, _ in selfcheck._hunks(patch)["added"]}, expected)
