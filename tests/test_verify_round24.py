"""Codex round-24 fixes for verify-engine: the changed-file set comes from a
complete listing, not from text hunks (AC-123), and paths are never rewritten
on POSIX -- a backslash is a legal filename character (AC-124)."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import engine, gates, selfcheck
from auto_skills_fetcher.verify.config import load_config, match_glob
from auto_skills_fetcher.verify.hashing import feature_files, feature_hash, feature_hash_git
from auto_skills_fetcher.verify.spec import features_for_path, load_specs

SPEC = "---\nfeature: calc\npaths: [calc.py, data.bin]\n---\n- [AC-calc-1] add adds\n"


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True,
                          check=True).stdout


class _Repo(unittest.TestCase):
    spec = SPEC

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
        (self.root / "data.bin").write_bytes(b"\x00\x01\x02binary")
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(self.spec)
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")
        self.base = _git(self.root, "rev-parse", "HEAD").strip()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def gates_for(self, mode: str):
        if mode == "ci":
            _git(self.root, "commit", "-qm", "change", "--no-verify")
        with mock.patch.dict(os.environ, {"VERIFY_BASE": self.base}):
            return gates.gate(self.root, mode, rerun_suite=False)


# ---------------------------------------------------------------- AC-123


class CompleteChangeListingTest(_Repo):
    def check(self, mutate, expect: str) -> None:
        for mode in ("precommit", "ci"):
            self.setUp_fresh()
            mutate()
            ok, msg = self.gates_for(mode)
            self.assertFalse(ok, (mode, msg))
            self.assertNotIn("沒有變更的 feature", msg, mode)
            self.assertIn(expect, msg, mode)

    def setUp_fresh(self) -> None:
        _git(self.root, "reset", "-q", "--hard", self.base)
        _git(self.root, "clean", "-qfd")

    def test_ac_verify_engine_123_empty_new_file_is_an_untested_change(self) -> None:
        def mutate():
            (self.root / "new.py").write_text("")
            _git(self.root, "add", "new.py")
        self.check(mutate, "new.py")

    def test_ac_verify_engine_123_binary_change_selects_the_feature(self) -> None:
        def mutate():
            (self.root / "data.bin").write_bytes(b"\x00\x09\x09other")
            _git(self.root, "add", "data.bin")
        self.check(mutate, "feature calc")

    def test_ac_verify_engine_123_mode_only_change_selects_the_feature(self) -> None:
        def mutate():
            os.chmod(self.root / "calc.py", 0o755)
            _git(self.root, "add", "calc.py")
        self.check(mutate, "feature calc")

    def test_ac_verify_engine_123_rename_shows_both_paths(self) -> None:
        def mutate():
            _git(self.root, "mv", "calc.py", "calc2.py")
        self.check(mutate, "calc2.py")
        self.setUp_fresh()
        _git(self.root, "mv", "calc.py", "calc2.py")
        ok, msg = self.gates_for("precommit")
        self.assertIn("feature calc", msg)  # the old path still belongs to calc

    def test_ac_verify_engine_123_deletion_selects_the_feature(self) -> None:
        def mutate():
            _git(self.root, "rm", "-q", "calc.py")
        self.check(mutate, "feature calc")

    def test_ac_verify_engine_123_stop_and_selfcheck_see_mode_and_empty_changes(self) -> None:
        os.chmod(self.root / "calc.py", 0o755)
        (self.root / "data.bin").write_bytes(b"\x00changed")
        changed = selfcheck.changed_files(self.root)
        self.assertEqual(changed["calc.py"]["status"], "modified")
        self.assertEqual(changed["data.bin"]["status"], "modified")
        ok, msg = gates.gate(self.root, "stop")
        self.assertFalse(ok, msg)
        self.assertIn("calc", msg)


# ---------------------------------------------------------------- AC-124

BS = "pkg\\calc.py"  # a legal POSIX filename with a literal backslash


class BackslashFilenameTest(_Repo):
    spec = "---\nfeature: calc\npaths: [pkg\\calc.py]\n---\n- [AC-calc-1] add adds\n"

    def setUp(self) -> None:
        super().setUp()
        (self.root / BS).write_text("def add(a, b):\n    return a + b\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "backslash file")
        self.base = _git(self.root, "rev-parse", "HEAD").strip()

    def test_ac_verify_engine_124_backslash_paths_are_not_rewritten(self) -> None:
        spec = load_specs(self.root)[0]
        self.assertEqual(spec.paths, [BS])
        self.assertEqual(features_for_path([spec], BS), ["calc"])
        self.assertEqual(features_for_path([spec], "pkg/calc.py"), [])
        self.assertTrue(match_glob(BS, BS))
        cfg = load_config(self.root)
        self.assertIn(BS, feature_files(cfg, spec, [BS, "calc.py"]))
        before_wt, before_git = feature_hash(self.root, cfg, spec), feature_hash_git(self.root, cfg, spec, "HEAD")
        (self.root / BS).write_text("def add(a, b):\n    return a - b\n")
        self.assertNotEqual(feature_hash(self.root, cfg, spec), before_wt)
        _git(self.root, "add", "-A")
        self.assertNotEqual(feature_hash_git(self.root, cfg, spec, None), before_git)
        ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok, msg)
        self.assertIn("feature calc", msg)

    def test_ac_verify_engine_124_green_refuses_spec_paths_matching_nothing(self) -> None:
        (self.root / "specs" / "calc.md").write_text(SPEC.replace("[calc.py, data.bin]", "[calc.py, missing.py]"))
        res = engine.green(self.root, "calc", mutation=False)
        self.assertIs(res["ok"], False)
        self.assertIn("missing.py", res["error"])


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------- round 25: AC-123 / AC-124 completed

KINDS = ("empty new", "binary", "mode", "rename", "delete")


class EveryChangeKindTest(_Repo):
    """AC-123 sentence by sentence: every change kind enters feature selection
    (covered file) and the untested-change check (uncovered file), in
    precommit, ci and stop/selfcheck."""

    def setUp(self) -> None:
        super().setUp()
        (self.root / "orphan.py").write_text("X = 1\n")  # impl, covered by no spec
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "orphan")
        self.base = _git(self.root, "rev-parse", "HEAD").strip()

    def reset(self) -> None:
        _git(self.root, "reset", "-q", "--hard", self.base)
        _git(self.root, "clean", "-qfd")
        (self.root / ".verify" / "state.json").unlink(missing_ok=True)  # fresh stop-block counter

    def apply(self, kind: str, target: str, stage: bool) -> str:
        """Apply one change kind to `target`; returns the path that must be reported."""
        p = self.root / target
        if kind == "empty new":
            target = "new_" + target
            (self.root / target).write_text("")
        elif kind == "binary":
            p.write_bytes(b"\x00\xff\x00binary")
        elif kind == "mode":
            os.chmod(p, 0o755)
        elif kind == "rename":
            os.rename(p, self.root / ("moved_" + target))
        elif kind == "delete":
            p.unlink()
        if stage:
            _git(self.root, "add", "-A")
        return target

    def test_ac_verify_engine_123_uncovered_change_of_every_kind_is_untested(self) -> None:
        for kind in KINDS:
            for mode in ("precommit", "ci"):
                self.reset()
                path = self.apply(kind, "orphan.py", stage=True)
                ok, msg = self.gates_for(mode)
                self.assertFalse(ok, (kind, mode, msg))
                self.assertIn("未受測變更", msg, (kind, mode))
                self.assertIn(path, msg, (kind, mode))
            self.reset()
            path = self.apply(kind, "orphan.py", stage=False)
            cfg = load_config(self.root)
            item = selfcheck._check_untested(cfg, load_specs(self.root), selfcheck.changed_files(self.root))
            self.assertFalse(item["ok"], (kind, item))
            self.assertIn(path, item["detail"], kind)

    def test_ac_verify_engine_123_covered_change_of_every_kind_selects_the_feature(self) -> None:
        for kind in ("binary", "mode", "rename", "delete"):
            for mode in ("precommit", "ci", "stop"):
                self.reset()
                self.apply(kind, "calc.py", stage=mode != "stop")
                if mode == "stop":
                    ok, msg = gates.gate(self.root, "stop")
                else:
                    ok, msg = self.gates_for(mode)
                self.assertFalse(ok, (kind, mode, msg))
                self.assertIn("calc", msg, (kind, mode))
                self.assertNotIn("沒有變更的 feature", msg, (kind, mode))

    def test_ac_verify_engine_123_every_status_letter_is_listed(self) -> None:
        # Every status `git diff --name-status --no-renames` can emit, covered and not.
        letters = {"A": "added", "C": "modified", "D": "deleted", "M": "modified", "T": "modified",
                   "U": "modified", "X": "modified", "B": "modified", "R100": "modified"}
        raw = "".join(f"{code}\0{code.lower()}_orphan.py\0{code}\0calc_{code.lower()}.py\0" for code in letters)
        specs = load_specs(self.root)
        specs[0].paths.extend(f"calc_{c.lower()}.py" for c in letters)
        cfg = load_config(self.root)
        with mock.patch.object(selfcheck, "_git", return_value=raw):
            listing = selfcheck.diff_status(self.root, "HEAD", "--")
        for code, status in letters.items():
            self.assertEqual(listing[f"{code.lower()}_orphan.py"], status, code)
            self.assertEqual(listing[f"calc_{code.lower()}.py"], status, code)
        diff = {path: {"status": status, "added": [], "removed": []} for path, status in listing.items()}
        untested = selfcheck.untested_files(cfg, specs, diff)
        self.assertEqual(sorted(untested), sorted(f"{c.lower()}_orphan.py" for c in letters))
        self.assertIs(gates._untested, selfcheck.untested_files)  # one shared predicate


class SnapshotExistenceTest(_Repo):
    def test_ac_verify_engine_124_deleted_but_tracked_path_is_not_a_match(self) -> None:
        from auto_skills_fetcher.verify.hashing import _git_files

        (self.root / "deleted.py").write_text("Y = 1\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "d")
        (self.root / "deleted.py").unlink()  # unstaged deletion: still in the index
        self.assertNotIn("deleted.py", _git_files(self.root))
        (self.root / "specs" / "calc.md").write_text(SPEC.replace("[calc.py, data.bin]", "[deleted.py]"))
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_x.py").write_text("def test_ac_calc_1():\n    assert True\n")
        res = engine.green(self.root, "calc", mutation=False)
        self.assertIs(res["ok"], False, res)
        self.assertIn("deleted.py", res["error"])
        self.assertFalse((self.root / ".verify" / "receipts" / "calc.jsonl").exists())

    def test_ac_verify_engine_124_security_checks_treat_backslash_as_a_separator(self) -> None:
        import json as _json

        from auto_skills_fetcher.verify import claims, review
        from auto_skills_fetcher.verify.mutation import parse_stryker_report

        err = claims.validate_claim(claims.Claim("AC-calc-1", "artifact", {"path": "..\\escape"}))
        self.assertIn("path", err)
        (self.root / ".verify" / "config.yaml").write_text("junit_path: '..\\\\j.xml'\n")
        with self.assertRaises(ValueError):
            load_config(self.root)
        self.assertNotIn("\\", review._safe_name("..\\test_x.py", "AC-calc-1", 1))
        report = self.root / "m.json"
        report.write_text(_json.dumps({"files": {"web\\a.js": {"mutants": [
            {"mutatorName": "M", "status": "Killed", "location": {"start": {"line": 1, "column": 1}}}]}}}))
        k, _s = parse_stryker_report(report, {"web\\a.js": {1}})  # the name is used as is
        self.assertEqual([m.file for m in k], ["web\\a.js"])
