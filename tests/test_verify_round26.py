"""Codex round-26 fixes for verify-engine: git output is read as bytes with no
newline translation through one shared helper (AC-125), and the shared mutant
budget gives every language a slot (AC-102)."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import gates, mutation, selfcheck, snapshot
from auto_skills_fetcher.verify.config import load_config
from auto_skills_fetcher.verify.hashing import _git_files, feature_files, feature_hash_git
from auto_skills_fetcher.verify.mutation import _share_budget
from auto_skills_fetcher.verify.spec import features_for_path, load_specs

NAMES = ["data\r.py", "data\n.py", 'da"ta\t.py', "naïve\r\n.py"]


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, check=True).stdout.decode()


class _Repo(unittest.TestCase):
    def make(self, name: str) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name).resolve()
        self.root = base / "proj"
        self.root.mkdir()
        self._env = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(base / "home"), "VERIFY_BASE": "",
                                                 "GITHUB_BASE_REF": ""})
        self._env.start()
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / "pyproject.toml").write_text("[project]\nname='c'\nversion='0'\n")
        (self.root / name).write_bytes(b"\x00\x01binary")
        (self.root / "specs").mkdir()
        # YAML double quotes carry the CR/LF/tab/quote escapes exactly.
        (self.root / "specs" / "calc.md").write_text(
            "---\nfeature: calc\npaths: [" + json.dumps(name) + "]\n---\n- [AC-calc-1] x\n")
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")
        self.base = _git(self.root, "rev-parse", "HEAD").strip()

    def tearDown(self) -> None:
        if hasattr(self, "_env"):
            self._env.stop()
            self._tmp.cleanup()
            del self._env


class ExactGitNamesTest(_Repo):
    def test_ac_verify_engine_125_cr_lf_tab_quote_names_survive_every_listing(self) -> None:
        for name in NAMES:
            self.make(name)
            try:
                spec = load_specs(self.root)[0]
                self.assertEqual(spec.paths, [name])
                self.assertIn(name, _git_files(self.root), repr(name))
                self.assertEqual(features_for_path([spec], name), ["calc"], repr(name))
                cfg = load_config(self.root)
                self.assertIn(name, feature_files(cfg, spec, _git_files(self.root)))
                before = feature_hash_git(self.root, cfg, spec, None)
                (self.root / name).write_bytes(b"\x00\x09changed")
                _git(self.root, "add", "-A")
                self.assertEqual(selfcheck.diff_status(self.root, "--cached", "HEAD", "--"), {name: "modified"})
                self.assertNotEqual(feature_hash_git(self.root, cfg, spec, None), before, repr(name))
                ok, msg = gates.gate(self.root, "precommit")
                self.assertFalse(ok, (name, msg))
                self.assertIn("feature calc", msg, repr(name))
                _git(self.root, "commit", "-qm", "c", "--no-verify")
                with mock.patch.dict(os.environ, {"VERIFY_BASE": self.base}):
                    ok, msg = gates.gate(self.root, "ci", rerun_suite=False)
                self.assertFalse(ok, (name, msg))
                self.assertIn("feature calc", msg, repr(name))
                (self.root / name).write_bytes(b"\x00\x09again")
                self.assertIn(name, selfcheck.changed_files(self.root), repr(name))
            finally:
                self.tearDown()

    def test_ac_verify_engine_125_non_utf8_names_round_trip(self) -> None:
        # Policy: names that are not UTF-8 round-trip via surrogateescape (never
        # dropped, never "replaced"); macOS refuses such names on disk, so the
        # git output is simulated.
        raw = b"M\0bad\xff\xfe\r.py\0A\0ok.py\0"
        fake = subprocess.CompletedProcess(["git"], 0, stdout=raw, stderr=b"")
        with mock.patch.object(snapshot.subprocess, "run", return_value=fake):
            code, out, _err = snapshot.git_run(Path("."), "diff", "--name-status", "-z")
        self.assertEqual(code, 0)
        name = out.split("\0")[1]
        self.assertEqual(os.fsencode(name), b"bad\xff\xfe\r.py")  # exact bytes, CR kept
        with mock.patch.object(snapshot.subprocess, "run", return_value=fake):
            listing = selfcheck.diff_status(Path("."), "HEAD", "--")
        self.assertEqual(listing, {name: "modified", "ok.py": "added"})

    def test_ac_verify_engine_125_one_helper_no_text_mode_git(self) -> None:
        import ast

        import auto_skills_fetcher.verify as pkg

        problems = []
        for p in sorted(Path(pkg.__file__).parent.glob("*.py")):
            if p.name in ("ruling.py", "snapshot.py"):
                continue
            for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "run":
                    first = node.args[0] if node.args else None
                    is_git = isinstance(first, ast.List) and first.elts and isinstance(first.elts[0], ast.Constant) \
                        and first.elts[0].value == "git"
                    text = any(k.arg in ("text", "universal_newlines", "encoding") for k in node.keywords)
                    if is_git:
                        problems.append(f"{p.name}:{node.lineno}: git run outside snapshot.git_run"
                                        + (" (text mode)" if text else ""))
        self.assertEqual(problems, [])


class GitRunFailureBranchesTest(_Repo):
    """Every caller routed through git_run keeps its failure branch (AC-125)."""

    def fake(self, failing: str):
        real = snapshot.git_run

        def run(root, *args, **kw):
            if failing in args:
                return 128, "", "fatal: broken"
            return real(root, *args, **kw)
        return mock.patch.object(snapshot, "git_run", run)

    def test_ac_verify_engine_125_listing_failures_fall_back_or_none(self) -> None:
        from auto_skills_fetcher.verify import review
        from auto_skills_fetcher.verify.init import git_toplevel

        self.make("calc.py")
        try:
            (self.root / ".gitignore").write_text("ign.log\n")
            (self.root / "ign.log").write_text("x")
            self.assertNotIn("ign.log", _git_files(self.root))
            for failing in ("-d", "-co"):  # either listing failing -> the non-git walk
                with self.fake(failing):
                    self.assertIn("ign.log", _git_files(self.root), failing)
            ok_hash = review._fallback_tree_hash(self.root)
            with self.fake("-co"):  # git fails: the walk sees the ignored file too
                self.assertNotEqual(review._fallback_tree_hash(self.root), ok_hash)
            (self.root / "ign.log").unlink()  # git works: ignored files never counted
            self.assertEqual(review._fallback_tree_hash(self.root), ok_hash)
            (self.root / "ign.log").write_text("x")
            self.assertEqual(git_toplevel(self.root), self.root)
            with self.fake("--show-toplevel"):
                self.assertIsNone(git_toplevel(self.root))
            with mock.patch.object(snapshot, "git_run", return_value=(0, "\n", "")):
                self.assertIsNone(git_toplevel(self.root))
        finally:
            self.tearDown()


# ---------------------------------------------------------------- AC-102


class EveryLanguageBudgetTest(unittest.TestCase):
    def test_ac_verify_engine_102_every_language_gets_a_slot(self) -> None:
        q = _share_budget({"a.py": 5, "b.py": 5, "z.js": 5}, 2)
        self.assertEqual(sum(q.values()), 2)
        self.assertEqual(q["z.js"], 1)
        self.assertEqual(q["a.py"] + q["b.py"], 1)
        files = {f"p{i:02d}.py": 3 for i in range(30)} | {"zz.js": 3}
        q = _share_budget(files, 30)
        self.assertEqual(sum(q.values()), 30)
        self.assertGreaterEqual(q["zz.js"], 1)
        self.assertEqual(_share_budget(files, 30), q)  # deterministic

    def test_ac_verify_engine_102_budget_smaller_than_languages_and_single_language(self) -> None:
        # Fewer slots than languages: one slot per language in language-name
        # order ("javascript" before "python").
        self.assertEqual(_share_budget({"a.py": 3, "z.js": 3}, 1), {"a.py": 0, "z.js": 1})
        self.assertEqual(_share_budget({"a.py": 3, "z.js": 3}, 0), {"a.py": 0, "z.js": 0})
        # One language: unchanged round-robin across files.
        self.assertEqual(_share_budget({"a.py": 3, "b.py": 1, "c.py": 5}, 6), {"a.py": 3, "b.py": 1, "c.py": 2})
        self.assertEqual(_share_budget({"a.py": 1, "z.js": 0}, 4), {"a.py": 1, "z.js": 0})


if __name__ == "__main__":
    unittest.main()
