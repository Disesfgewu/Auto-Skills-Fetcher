"""Codex round-28 fix for verify-engine (AC-106 / AC-100 / AC-126): explicit
falsy-but-wrong YAML / JSON values are never swallowed into defaults."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import gates, mcp_verify, review
from auto_skills_fetcher.verify.config import load_config
from auto_skills_fetcher.verify.spec import load_specs

# The table of Codex's falsy / wrong top-level values, as YAML text.
BAD_YAML = ["null", "~", "false", "0", "[]", "''", "x", "1.5"]
EMPTY_YAML = ["", "   \n", "# only a comment\n", "\n# a\n  # b\n"]
SPEC_BODY = "- [AC-calc-1] add adds\n"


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
        # No auto-detect markers (no pyproject.toml): impl_globs come only from the config.
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text("---\nfeature: calc\npaths: [calc.py]\n---\n" + SPEC_BODY)
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\n")
        (self.root / ".verify" / "config.yaml").write_text("impl_globs: ['**/*.py']\ntest_globs: ['tests/**']\n")
        (self.root / "calc.py").write_text("X = 1\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()


class ConfigTopLevelTest(_Repo):
    def test_ac_verify_engine_126_config_top_level_falsy_or_wrong_is_an_error(self) -> None:
        cfg = self.root / ".verify" / "config.yaml"
        for text in BAD_YAML:
            cfg.write_text(text + "\n")
            with self.assertRaises(ValueError, msg=text):
                load_config(self.root)
        for text in EMPTY_YAML:  # a genuinely empty document: defaults
            cfg.write_text(text)
            self.assertEqual(load_config(self.root).impl_globs, [], repr(text))

    def test_ac_verify_engine_126_precommit_fails_closed_on_null_config(self) -> None:
        (self.root / "orphan.py").write_text("Y = 1\n")
        _git(self.root, "add", "orphan.py")
        (self.root / ".verify" / "config.yaml").write_text("null\n")
        _git(self.root, "add", "-A")
        ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok, msg)
        self.assertEqual(msg.count("\n"), 0)


class SpecFrontMatterTest(_Repo):
    def write_spec(self, front: str) -> None:
        (self.root / "specs" / "calc.md").write_text("---\n" + front + "\n---\n" + SPEC_BODY)

    def test_ac_verify_engine_126_front_matter_top_level_falsy_or_wrong_is_an_error(self) -> None:
        for text in BAD_YAML:
            self.write_spec(text)
            with self.assertRaises(ValueError, msg=text):
                load_specs(self.root)
        for text in ("", "# comment only"):  # empty front matter: the file name decides
            self.write_spec(text)
            self.assertEqual(load_specs(self.root)[0].paths, [], repr(text))

    def test_ac_verify_engine_126_paths_and_feature_values(self) -> None:
        for value in BAD_YAML[:4] + ["''", "1.5", "{}", "[1]", "[null]"]:
            self.write_spec(f"feature: calc\npaths: {value}")
            with self.assertRaises(ValueError, msg=value):
                load_specs(self.root)
        self.write_spec("feature: calc\npaths: []")  # documented baseline
        self.assertEqual(load_specs(self.root)[0].paths, [])
        self.write_spec("feature: calc\npaths: calc.py")  # a single string is one path
        self.assertEqual(load_specs(self.root)[0].paths, ["calc.py"])
        self.write_spec("feature: calc")  # paths absent: baseline
        self.assertEqual(load_specs(self.root)[0].paths, [])
        for value in ("null", "false", "0", "''", "[]"):
            self.write_spec(f"feature: {value}\npaths: [calc.py]")
            with self.assertRaises(ValueError, msg=value):
                load_specs(self.root)

    def test_ac_verify_engine_126_falsy_paths_never_turn_a_feature_into_a_baseline(self) -> None:
        self.write_spec("feature: calc\npaths: null")
        _git(self.root, "add", "-A")
        (self.root / "calc.py").write_text("X = 2\n")
        _git(self.root, "add", "-A")
        ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok, msg)


class CodexAndMcpFalsyTest(_Repo):
    def test_ac_verify_engine_126_codex_falsy_finding_lists_are_malformed(self) -> None:
        for key in ("blocking", "non_blocking"):
            for value in (None, ""):
                data = {"verdict": "pass", "blocking": [], "non_blocking": [], key: value}
                r = review._normalize(data, self.root, "calc", 1, "h")
                self.assertEqual(r["verdict"], "missing", (key, value))
            data = {"verdict": "pass", "blocking": [], "non_blocking": []}
            data.pop(key)
            self.assertEqual(review._normalize(data, self.root, "calc", 1, "h")["verdict"], "missing", key)
            for value in (False, 0, "x", 1.5, {}):
                data = {"verdict": "pass", "blocking": [], "non_blocking": [], key: value}
                r = review._normalize(data, self.root, "calc", 1, "h")
                self.assertEqual(r["verdict"], "blocked", (key, value))  # present but wrong: a defect
        ok = review._normalize({"verdict": "pass", "blocking": [], "non_blocking": []}, self.root, "calc", 1, "h")
        self.assertEqual(ok["verdict"], "pass")

    def test_ac_verify_engine_126_spec_import_paths_must_be_a_list(self) -> None:
        for paths in (None, "", 0, False):
            res = mcp_verify.spec_import_impl(self.root, "newf", paths, ["works"])
            self.assertIs(res["ok"], False, paths)
        self.assertFalse((self.root / "specs" / "newf.md").exists())
        self.assertIs(mcp_verify.spec_import_impl(self.root, "newf", [], ["works"])["ok"], True)


if __name__ == "__main__":
    unittest.main()
