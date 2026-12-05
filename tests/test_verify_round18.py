"""【使用者】2026-12-02 (verify-engine AC-116..AC-119): a third Codex finding
kind `hardening` (recorded, non-blocking by default), and the pre-commit /
CI weakening check fails closed when git cannot read a version."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from auto_skills_fetcher.verify import engine, gates, review, selfcheck
from auto_skills_fetcher.verify import init as verify_init
from auto_skills_fetcher.verify.config import load_config
from auto_skills_fetcher.verify.hashing import feature_hash
from auto_skills_fetcher.verify.receipts import append_entry, compute_status, read_entries
from auto_skills_fetcher.verify.snapshot import SnapshotError
from auto_skills_fetcher.verify.spec import load_specs

SPEC = "---\nfeature: calc\npaths: [calc.py]\n---\n- [AC-calc-1] add adds\n"
DEFECT = {"kind": "defect", "file": "calc.py", "line": 2, "issue": "gate passes weakened tests", "why": "repro"}
GAP = {"kind": "test-gap", "file": "t.py", "line": 1, "issue": "weak test", "why": "behaviour verified"}
HARD = {"kind": "hardening", "file": "claims.py", "line": 9, "issue": "NUL in argv crashes", "why": "contrived input"}


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True,
                          check=True).stdout


class FakeCodex:
    def __init__(self, data: dict):
        self.data = data

    def __call__(self, cmd, **kwargs):
        Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


def payload(verdict, blocking, non_blocking=()):
    return {"verdict": verdict, "blocking": list(blocking), "non_blocking": list(non_blocking),
            "proposed_tests": [], "disputes_resolved": []}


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
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")
        self.spec = load_specs(self.root)[0]

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def config(self, text: str) -> None:
        (self.root / ".verify" / "config.yaml").write_text(text)

    def normalize(self, data, **kw):
        return review.run_codex_review(self.root, self.spec, runner=FakeCodex(data), round_no=1, **kw)

    def write_green(self, review_data: dict) -> None:
        case = {"name": "test_ac_calc_1", "classname": "tests.test_calc", "status": "passed", "ac_ids": ["AC-calc-1"]}
        t = self.root / "tests" / "test_calc.py"  # where the recorded case lives (AC-132)
        if not t.exists():
            t.parent.mkdir(exist_ok=True)
            t.write_text("def test_ac_calc_1():\n    pass\n")
        th = feature_hash(self.root, load_config(self.root), self.spec, green_cases=[case])
        common = {"snapshot": "0" * 40, "log_sha256": "0" * 64}
        append_entry(self.root, "calc", "red", {**common, "ac_ids": ["AC-calc-1"], "test_files_hash": "t",
                                                "impl_hash": "i", "cases": [{**case, "status": "failed"}]})
        append_entry(self.root, "calc", "green", {**common, "cases": [case], "test_files_hash": "t", "tree_hash": th})
        append_entry(self.root, "calc", "mutation", {"score": 1.0, "total": 2, "killed": 2, "survived": 0,
                                                     "unsupported": [], "tree_hash": th})
        append_entry(self.root, "calc", "selfcheck", {"ok": True, "items": [], "tree_hash": th})
        append_entry(self.root, "calc", "review", {**review_data, "round": 1, "tree_hash": th})


# ---------------------------------------------------------------- AC-116


class HardeningKindTest(_Repo):
    def test_ac_verify_engine_116_three_kinds_unknown_is_defect(self) -> None:
        issue = review.REVIEW_SCHEMA["properties"]["blocking"]["items"]
        self.assertEqual(issue["properties"]["kind"]["enum"], ["defect", "test-gap", "hardening"])
        for value, want in (("defect", "defect"), ("test-gap", "test-gap"), ("hardening", "hardening"),
                            ("Hardening", "defect"), ("robustness", "defect"), (None, "defect"), ([], "defect")):
            r = self.normalize(payload("pass", [], [{**HARD, "kind": value}]))
            self.assertEqual([i["kind"] for i in r["blocking"] + r["non_blocking"]], [want], value)
            self.assertEqual(r["verdict"], "blocked" if want == "defect" else "pass", value)

    def test_ac_verify_engine_116_prompt_carries_the_hardening_definition(self) -> None:
        prompt = review.build_prompt("spec", "diff", "tests", "status", [])
        self.assertIn(review.HARDENING_DEFINITION, prompt)
        for phrase in ("`hardening`", "malformed, contrived, or hostile-by-construction input",
                       "It is NOT hardening (it stays `defect`)", "pass/green when it should not"):
            self.assertIn(phrase, prompt)


# ---------------------------------------------------------------- AC-117


class HardeningVerdictTest(_Repo):
    def test_ac_verify_engine_117_only_defects_block_by_default(self) -> None:
        r = self.normalize(payload("blocked", [HARD], [GAP]))
        self.assertEqual(r["verdict"], "pass")
        self.assertEqual(r["blocking"], [])
        self.assertEqual(sorted(i["kind"] for i in r["non_blocking"]), ["hardening", "test-gap"])
        self.assertEqual((r["hardening"], r["test_gaps"]), (1, 1))
        r = self.normalize(payload("pass", [HARD], [DEFECT]))
        self.assertEqual(r["verdict"], "blocked")
        self.assertEqual([i["kind"] for i in r["blocking"]], ["defect"])
        self.assertEqual([i["kind"] for i in r["non_blocking"]], ["hardening"])

    def test_ac_verify_engine_117_each_block_flag_only_affects_its_kind(self) -> None:
        r = self.normalize(payload("pass", [HARD, GAP]), block_on_test_gaps=True)
        self.assertEqual(r["verdict"], "blocked")
        self.assertEqual([i["kind"] for i in r["blocking"]], ["test-gap"])
        self.assertEqual([i["kind"] for i in r["non_blocking"]], ["hardening"])
        r = self.normalize(payload("pass", [HARD, GAP]), block_on_hardening=True)
        self.assertEqual([i["kind"] for i in r["blocking"]], ["hardening"])
        self.assertEqual([i["kind"] for i in r["non_blocking"]], ["test-gap"])

    def test_ac_verify_engine_117_config_default_false_strict_bool_and_engine_wiring(self) -> None:
        self.assertIs(load_config(self.root).review_block_on_hardening, False)
        for bad in ("null", "'no'", "1", "[]"):
            self.config(f"codex:\n  block_on_hardening: {bad}\n")
            with self.assertRaises(ValueError, msg=bad):
                load_config(self.root)
        self.config("codex:\n  block_on_hardening: true\n")
        self.assertIs(load_config(self.root).review_block_on_hardening, True)
        res = engine.review(self.root, "calc", runner=FakeCodex(payload("pass", [HARD])))
        self.assertIs(res["ok"], False)
        (self.root / ".verify" / "config.yaml").unlink()
        res = engine.review(self.root, "calc", runner=FakeCodex(payload("blocked", [HARD])))
        self.assertIs(res["ok"], True, res)
        rec = [e["data"] for e in read_entries(self.root, "calc") if e["kind"] == "review"][-1]
        self.assertEqual(rec["verdict"], "pass")
        self.assertEqual(rec["non_blocking"][0]["kind"], "hardening")
        self.assertEqual(rec["hardening"], 1)
        doc = yaml.safe_load(verify_init._config_yaml(self.root))
        self.assertIs(doc["codex"]["block_on_hardening"], False)


# ---------------------------------------------------------------- AC-118


class HardeningDisplayTest(_Repo):
    def test_ac_verify_engine_118_status_and_gate_show_one_short_line(self) -> None:
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a\n")
        self.write_green({"verdict": "pass", "blocking": [], "non_blocking": [HARD, {**HARD, "issue": "x"}, GAP]})
        st = engine.status(self.root)[0]
        self.assertTrue(st.green, st.gaps)
        self.assertEqual((st.hardening, st.test_gaps), (2, 1))
        line = engine.summary_line(st)
        self.assertIn("強韌度可加強 2 項，不阻擋", line)
        self.assertIn("測試可加強 1 項，不阻擋", line)
        ok, msg = gates.gate(self.root, "stop")
        self.assertTrue(ok, msg)
        self.assertIn("強韌度可加強 2 項，不阻擋", msg)
        feature_lines = [ln for ln in msg.split("\n") if ln.startswith("- ")]
        self.assertEqual(len(feature_lines), 1, msg)  # one line per feature

    def test_ac_verify_engine_118_red_feature_line_carries_the_note(self) -> None:
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a\n")
        self.write_green({"verdict": "pass", "blocking": [], "non_blocking": [HARD]})
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a + 0\n")  # stale -> red
        ok, msg = gates.gate(self.root, "stop")
        self.assertFalse(ok)
        lines = [ln for ln in msg.split("\n") if ln.startswith("- ")]
        self.assertEqual(len(lines), 1, msg)
        self.assertIn("強韌度可加強 1 項，不阻擋", lines[0])
        st = compute_status(self.root, self.spec, "x")
        self.assertEqual(st.hardening, 1)

    def test_ac_verify_engine_118_no_hardening_no_note(self) -> None:
        self.write_green({"verdict": "pass", "blocking": [], "non_blocking": []})
        st = engine.status(self.root)[0]
        self.assertEqual(st.hardening, 0)
        self.assertNotIn("強韌度可加強", engine.summary_line(st))


# ---------------------------------------------------------------- AC-119


class WeakeningFailsClosedTest(_Repo):
    def setUp(self) -> None:
        super().setUp()
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_calc.py").write_text(
            "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n    assert add(2, 2) == 4\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "tests")
        # A weakening the line-diff fallback cannot see: the assert moves into a
        # triple-quoted block whose middle line still reads `assert ...`.
        (self.root / "tests" / "test_calc.py").write_text(
            'from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n'
            '    """\n    assert add(2, 2) == 4\n    """\n')
        _git(self.root, "add", "-A")

    def failing_show(self):
        real = selfcheck._git

        def git(root, *args):
            if args and args[0] == "show":
                raise SnapshotError("git show failed: object unreadable")
            return real(root, *args)
        return mock.patch.object(selfcheck, "_git", git)

    def test_ac_verify_engine_119_unreadable_version_fails_the_weakening_check(self) -> None:
        cfg = load_config(self.root)
        diff = selfcheck.diff_files(self.root, "--cached", "HEAD")
        ok_item = selfcheck._check_weakening(cfg, diff, self.root, "HEAD", "")
        self.assertFalse(ok_item["ok"])  # the AST count sees the deleted assertion
        with self.failing_show():
            item = selfcheck._check_weakening(cfg, diff, self.root, "HEAD", "")
        self.assertFalse(item["ok"], item)
        self.assertIn("tests/test_calc.py", item["detail"])
        self.assertIn("無法讀取", item["detail"])

    def test_ac_verify_engine_119_precommit_blocks_when_git_cannot_read(self) -> None:
        with self.failing_show():
            ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok, msg)
        self.assertIn("測試被弱化", msg)
        self.assertIn("無法讀取", msg)

    def test_ac_verify_engine_119_unparsable_source_still_uses_the_diff_fallback(self) -> None:
        cfg = load_config(self.root)
        (self.root / "tests" / "test_calc.py").write_text("def test_add(:\n    assert 1\n    assert 2\n    assert 3\n")
        _git(self.root, "add", "-A")
        diff = selfcheck.diff_files(self.root, "--cached", "HEAD")
        item = selfcheck._check_weakening(cfg, diff, self.root, "HEAD", "")
        self.assertNotIn("無法讀取", item["detail"])


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------- round-18 items 2-4 (AC-113 / AC-115)


class Round18RemainingTest(_Repo):
    def setUp(self) -> None:
        super().setUp()
        import sys

        self.marker = self.root.parent / "install-ran"
        install = [sys.executable, "-c", f"open({str(self.marker)!r}, 'a').write('x')"]
        self.config(json.dumps({"install_command": install}))
        self.cfg = load_config(self.root)

    def test_ac_verify_engine_113_nul_argv_and_bad_schema_rejected_before_install(self) -> None:
        from auto_skills_fetcher.verify import claims

        cases = [("command", {"argv": ["bad\x00program"]}, "argv"),
                 ("command", {"argv": ["true", "a\x00b"]}, "argv"),
                 ("http", {"url": "http://127.0.0.1:9/", "start": ["x\x00y"]}, "start"),
                 ("ui", {"url": "http://x/", "assert_selector": "#a", "start": ["\x00"]}, "start"),
                 ("artifact", {"path": "a.json", "json_schema": {"type": 17}}, "json_schema"),
                 ("artifact", {"path": "a.json", "json_schema": {"properties": []}}, "json_schema")]
        for kind, spec, param in cases:
            err = claims.validate_claim(claims.Claim("AC-calc-1", kind, spec))
            self.assertIsNotNone(err, (kind, spec))
            self.assertIn(param, err, (kind, spec))
        res = claims.run_claims(self.root, self.cfg, [claims.Claim("AC-calc-1", "command", {"argv": ["bad\x00p"]})])
        self.assertIs(res[0]["ok"], False)
        self.assertIn("argv", res[0]["detail"])
        self.assertFalse(self.marker.exists())
        self.assertIsNone(claims.validate_claim(claims.Claim(
            "AC-calc-1", "artifact", {"path": "a.json", "json_schema": {"type": "object"}})))

    def test_ac_verify_engine_113_run_claims_root_resolve_error_is_not_run(self) -> None:
        from auto_skills_fetcher.verify import claims

        with mock.patch.object(claims, "Path", side_effect=OSError("cannot resolve\nroot")):
            res = claims.run_claims(self.root, self.cfg, [claims.Claim("AC-calc-1", "command", {"argv": ["true"]})])
        self.assertEqual(len(res), 1)
        self.assertIs(res[0]["ok"], False)
        self.assertIn("未執行", res[0]["detail"])
        self.assertFalse(self.marker.exists())

    def test_ac_verify_engine_115_engine_errors_are_one_line(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        from auto_skills_fetcher.verify import cli_verify

        nasty = "bad config\nline two three\x85four"
        with mock.patch.object(engine, "load_config", side_effect=ValueError(nasty)):
            res = engine.review(self.root, "calc", runner=FakeCodex(payload("pass", [])))
            self.assertIs(res["ok"], False)
            self.assertNotRegex(res["error"], r"[\n\r \x85]")
            self.assertIn("bad config line two three four", res["error"])
            err = io.StringIO()
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                cli_verify.main(["review", "calc", "--root", str(self.root)])
        self.assertEqual(err.getvalue().count("\n"), 1, err.getvalue())
        self.assertEqual(engine._err("a\nb c")["error"], "a b c")


class HardeningNotesAllModesTest(_Repo):
    """AC-118 in precommit and ci too, green and non-green, pass and blocked exits."""

    NOTES = ("強韌度可加強 2 項，不阻擋", "測試可加強 1 項，不阻擋")

    def setUp(self) -> None:
        super().setUp()
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a\n")
        self.write_green({"verdict": "pass", "blocking": [], "non_blocking": [HARD, {**HARD, "issue": "x"}, GAP]})
        _git(self.root, "add", "-A")

    def assert_notes(self, msg: str) -> None:
        for note in self.NOTES:
            self.assertIn(note, msg)

    def test_ac_verify_engine_118_precommit_green_pass_and_blocked_exits(self) -> None:
        ok, msg = gates.gate(self.root, "precommit")
        self.assertTrue(ok, msg)
        self.assert_notes(msg)
        (self.root / "other.py").write_text("X = 1\n")  # an untested change blocks the commit
        _git(self.root, "add", "other.py")
        ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok, msg)
        self.assertIn("other.py", msg)
        self.assert_notes(msg)

    def test_ac_verify_engine_118_precommit_and_ci_non_green_feature(self) -> None:
        (self.root / "calc.py").write_text("def add(a, b):\n    return b + a + 0\n")  # stale -> red
        _git(self.root, "add", "-A")
        ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok, msg)
        self.assertIn("feature calc", msg)
        self.assert_notes(msg)
        _git(self.root, "commit", "-qm", "x", "--no-verify")
        ok, msg = gates.gate(self.root, "ci", rerun_suite=False)
        self.assertFalse(ok, msg)
        self.assert_notes(msg)

    def test_ac_verify_engine_118_ci_green_pass_and_blocked_exits(self) -> None:
        _git(self.root, "commit", "-qm", "green", "--no-verify")
        ok, msg = gates.gate(self.root, "ci", rerun_suite=False)
        self.assertTrue(ok, msg)
        self.assert_notes(msg)
        (self.root / "other.py").write_text("X = 1\n")
        _git(self.root, "add", "other.py")
        _git(self.root, "commit", "-qm", "untested", "--no-verify")
        with mock.patch.dict(os.environ, {"VERIFY_BASE": _git(self.root, "rev-parse", "HEAD~2").strip()}):
            ok, msg = gates.gate(self.root, "ci", rerun_suite=False)
        self.assertFalse(ok, msg)
        self.assertIn("other.py", msg)
        self.assert_notes(msg)

    def test_ac_verify_engine_118_stop_blocked_by_another_feature_keeps_notes(self) -> None:
        (self.root / "specs" / "other.md").write_text("---\nfeature: other\npaths: [other.py]\n---\n- [AC-other-1] o\n")
        (self.root / "other.py").write_text("Y = 2\n")
        ok, msg = gates.gate(self.root, "stop")
        self.assertFalse(ok, msg)
        self.assert_notes(msg)
        self.assertEqual(len([ln for ln in msg.split("\n") if ln.startswith("- calc")]), 1)


class HardeningNotesCliExitsTest(HardeningNotesAllModesTest):
    """AC-118 at the CLI exits: every gate mode, with and without --hook-json."""

    def cli(self, argv, stdin_obj=None):
        import io
        from contextlib import redirect_stderr, redirect_stdout

        from auto_skills_fetcher.verify import cli_verify

        out, err = io.StringIO(), io.StringIO()
        stdin = io.StringIO(json.dumps(stdin_obj if stdin_obj is not None else {"cwd": str(self.root)}))
        with mock.patch("sys.stdin", stdin), redirect_stdout(out), redirect_stderr(err):
            code = cli_verify.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_ac_verify_engine_118_hook_pass_carries_the_notes(self) -> None:
        for mode in ("stop", "precommit"):
            code, out, _err = self.cli(["gate", "--mode", mode, "--hook-json", "--root", str(self.root)])
            self.assertEqual(code, 0, mode)
            data = json.loads(out)
            self.assertNotIn("decision", data, mode)
            self.assert_notes(data["systemMessage"])
        _git(self.root, "commit", "-qm", "green", "--no-verify")
        code, out, _err = self.cli(["gate", "--mode", "ci", "--hook-json", "--no-rerun", "--root", str(self.root)])
        self.assertEqual(code, 0)
        self.assert_notes(json.loads(out)["systemMessage"])

    def test_ac_verify_engine_118_hook_blocked_carries_the_notes(self) -> None:
        (self.root / "other.py").write_text("X = 1\n")
        _git(self.root, "add", "other.py")
        code, out, _err = self.cli(["gate", "--mode", "precommit", "--hook-json", "--root", str(self.root)])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["decision"], "block")
        self.assert_notes(data["reason"])

    def test_ac_verify_engine_118_plain_cli_pass_and_blocked_carry_the_notes(self) -> None:
        code, out, _err = self.cli(["gate", "--mode", "precommit", "--root", str(self.root)])
        self.assertEqual(code, 0)
        self.assert_notes(out)
        (self.root / "other.py").write_text("X = 1\n")
        _git(self.root, "add", "other.py")
        code, _out, err = self.cli(["gate", "--mode", "precommit", "--root", str(self.root)])
        self.assertEqual(code, 1)
        self.assert_notes(err)
        _git(self.root, "reset", "-q", "other.py")
        _git(self.root, "commit", "-qm", "green", "--no-verify")
        code, out, _err = self.cli(["gate", "--mode", "ci", "--no-rerun", "--root", str(self.root)])
        self.assertEqual(code, 0)
        self.assert_notes(out)
        _git(self.root, "add", "other.py")
        _git(self.root, "commit", "-qm", "untested", "--no-verify")
        with mock.patch.dict(os.environ, {"VERIFY_BASE": _git(self.root, "rev-parse", "HEAD~2").strip()}):
            code, _out, err = self.cli(["gate", "--mode", "ci", "--no-rerun", "--root", str(self.root)])
        self.assertEqual(code, 1)
        self.assert_notes(err)

    def test_ac_verify_engine_118_hook_silent_when_nothing_to_say(self) -> None:
        _git(self.root, "commit", "-qm", "green", "--no-verify")
        code, out, _err = self.cli(["gate", "--mode", "stop", "--hook-json", "--root", str(self.root)])
        self.assertEqual(code, 0)
        self.assertEqual(out, "")  # nothing changed, nothing gated: no output at all


class ProposedTestsNamesTest(_Repo):
    def test_ac_verify_engine_120_duplicate_names_never_overwrite(self) -> None:
        items = [{"ac_id": "AC-calc-1", "filename": n, "content": c, "rationale": "r"}
                 for n, c in (("test_x.py", "one"), ("test_x_3.py", "two"), ("test_x.py", "three"),
                              ("test_x.py", "four"), ("../test_x.py", "five"))]
        res = review._write_proposed(self.root, "calc", items)
        names = [r["filename"] for r in res]
        self.assertEqual(len(set(names)), len(items), names)
        out_dir = self.root / ".verify" / "codex-proposed" / "calc"
        for r, item in zip(res, items):
            on_disk = (out_dir / r["filename"]).read_text(encoding="utf-8")
            self.assertEqual(on_disk, item["content"], r)
            import hashlib

            self.assertEqual(r["sha256"], hashlib.sha256(on_disk.encode()).hexdigest())
        # A later round never overwrites files already on disk either.
        again = review._write_proposed(self.root, "calc", [{"ac_id": "AC-calc-1", "filename": "test_x.py",
                                                             "content": "six", "rationale": "r"}])
        self.assertNotIn(again[0]["filename"], names)
        self.assertEqual((out_dir / "test_x.py").read_text(encoding="utf-8"), "one")
        self.assertEqual((out_dir / again[0]["filename"]).read_text(encoding="utf-8"), "six")
