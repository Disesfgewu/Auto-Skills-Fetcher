"""Codex round-29 fixes for verify-engine: globs are newline-safe (AC-127) and
YAML emptiness is decided by the YAML parser, not by our own line split
(AC-126)."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import gates, selfcheck
from auto_skills_fetcher.verify.config import classify, load_config, match_glob, yaml_mapping
from auto_skills_fetcher.verify.hashing import feature_files
from auto_skills_fetcher.verify.spec import features_for_path, load_specs

ODD = ["a\nb.py", "a\rb.py", "a.py\n", "\na.py", "a b.py"]


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, check=True).stdout.decode()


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
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text("---\nfeature: calc\npaths: ['data/**']\n---\n- [AC-calc-1] x\n")
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\n")
        (self.root / ".verify" / "config.yaml").write_text("impl_globs: ['**/*.py', 'data/**']\ntest_globs: ['tests/**']\n")
        (self.root / "data").mkdir()
        (self.root / "data" / "keep.py").write_text("X = 1\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")
        self.base = _git(self.root, "rev-parse", "HEAD").strip()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()


class NewlineSafeGlobTest(_Repo):
    def test_ac_verify_engine_127_globs_match_names_with_line_breaks(self) -> None:
        cfg = load_config(self.root)
        spec = load_specs(self.root)[0]
        for name in ODD:
            path = "data/" + name
            self.assertTrue(match_glob(path, "data/**"), repr(path))
            self.assertTrue(match_glob(path, "**"), repr(path))
            self.assertTrue(match_glob("x/" + path, "**/data/**"), repr(path))
            self.assertEqual(classify(path, cfg), "impl", repr(path))
            self.assertEqual(features_for_path([spec], path), ["calc"], repr(path))
            self.assertIn(path, feature_files(cfg, spec, [path]), repr(path))
            self.assertEqual(selfcheck.untested_files(cfg, [], {path: {"status": "added"}}), [path])
        # Anchors: a trailing newline is not "end of name".
        self.assertFalse(match_glob("a.py\n", "a.py"))
        self.assertFalse(match_glob("\na.py", "a.py"))
        self.assertTrue(match_glob("a.py\n", "a.py*"))
        self.assertFalse(match_glob("a\nb.py", "a*.txt"))
        from auto_skills_fetcher.verify import init as verify_init

        self.assertTrue(verify_init._TEST_FILE_RE.fullmatch("test_a\nb.py"))
        self.assertFalse(verify_init._TEST_FILE_RE.fullmatch("test_a.py\n"))

    def test_ac_verify_engine_127_gates_see_files_with_line_breaks(self) -> None:
        name = "data/a\nb.bin"
        (self.root / name).write_bytes(b"\x00x")
        _git(self.root, "add", "-A")
        ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok, msg)
        self.assertIn("feature calc", msg)
        _git(self.root, "commit", "-qm", "x", "--no-verify")
        with mock.patch.dict(os.environ, {"VERIFY_BASE": self.base}):
            ok, msg = gates.gate(self.root, "ci", rerun_suite=False)
        self.assertFalse(ok, msg)
        self.assertIn("feature calc", msg)


# ---------------------------------------------------------------- AC-126 (YAML emptiness)

EMPTY = ["", "  \n", "# only a comment\n", "﻿", "﻿# bom + comment\n", "---", "---\n", "---\n...\n"]
NOT_EMPTY = ["# comment\u0085null\n", "# comment null\n", "# comment null\n", "﻿null", "--- null",
             "~", "null", "a: 1\n---\nb: 2\n", "--- a\n"]


class YamlEmptinessTest(_Repo):
    def test_ac_verify_engine_126_empty_document_decided_by_the_parser(self) -> None:
        for text in EMPTY:
            self.assertEqual(yaml_mapping(text, "t"), {}, repr(text))
        for text in NOT_EMPTY:
            with self.assertRaises(ValueError, msg=repr(text)):
                yaml_mapping(text, "t")
        self.assertEqual(yaml_mapping("# c a: 1", "t"), {"a": 1})  # U+2029 is a YAML line break

    def test_ac_verify_engine_126_config_and_front_matter_use_the_parser(self) -> None:
        cfg = self.root / ".verify" / "config.yaml"
        for text in NOT_EMPTY:
            cfg.write_text(text, encoding="utf-8")
            with self.assertRaises(ValueError, msg=repr(text)):
                load_config(self.root)
        cfg.write_text("impl_globs: ['**/*.py']\n")
        spec = self.root / "specs" / "calc.md"
        for front in ["# comment paths: null", "# c\u0085null", "# c ~"]:
            spec.write_text("---\nfeature: calc\n" + front + "\n---\n- [AC-calc-1] x\n", encoding="utf-8")
            with self.assertRaises(ValueError, msg=repr(front)):
                load_specs(self.root)

    def test_ac_verify_engine_126_gate_fails_closed_on_hidden_null(self) -> None:
        (self.root / "orphan.py").write_text("Y = 1\n")
        (self.root / ".verify" / "config.yaml").write_text("# comment\u0085null\n", encoding="utf-8")
        _git(self.root, "add", "-A")
        ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok, msg)


if __name__ == "__main__":
    unittest.main()
