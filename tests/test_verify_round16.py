"""Codex round-16 fixes for verify-engine (AC-115 CLI boundary): one pure
normalizer per CLI command validated as a whole, whole-message print cap, and
one-line fail-closed exits; plus tests that pin last round's surviving
mutants (ac_ids count cap, log tag cap, required `tests`, hook JSON
ensure_ascii, spec_import argument types)."""
from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import boundary, claims, cli_verify, engine, gates, mcp_verify

SPEC = "---\nfeature: calc\npaths: [calc.py]\n---\n- [AC-calc-1] add adds\n"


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
        self._env = mock.patch.dict(os.environ, {"SKILLPACK_HOME": str(base / "home")})
        self._env.start()
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        (self.root / "specs").mkdir()
        (self.root / "specs" / "calc.md").write_text(SPEC)
        (self.root / ".verify").mkdir()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        def boom(*a, **k):
            raise AssertionError("nothing may run before the identifiers are validated")
        out, err = io.StringIO(), io.StringIO()
        patches = [mock.patch.object(cli_verify, "_root", side_effect=boom)]
        patches += [mock.patch.object(engine, n, side_effect=boom)
                    for n in ("red", "green", "check", "review", "selfcheck", "status")]
        patches += [mock.patch.object(mcp_verify, "submit_claim_impl", side_effect=boom)]
        for p in patches:
            p.start()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                try:
                    code = cli_verify.main(argv)
                except SystemExit as exc:  # argparse usage errors
                    code = exc.code
        finally:
            for p in patches:
                p.stop()
        return code, out.getvalue(), err.getvalue()


class CliNormalizationTest(_Repo):
    def test_ac_verify_engine_115_every_command_and_combination_validated_first(self) -> None:
        r = ["--root", str(self.root)]
        bad_ac = ["NOT_AN_AC", "AC-calc-1" + "9" * 300, ""]
        cases: list[tuple[list[str], str]] = []
        for bad in ("Bad", "a" * 200, "x/../y"):
            for cmd in ("red", "green", "check", "review", "selfcheck"):
                cases += [([cmd, bad, *r], "feature"), ([cmd, "--feature", bad, *r], "feature")]
            cases += [(["claim", bad, "--ac", "AC-calc-1", "--kind", "command", "--spec", "{}", *r], "feature"),
                      (["claim", "--feature", bad, "--ac", "AC-calc-1", "--kind", "command", "--spec", "{}", *r],
                       "feature"),
                      (["grant-round", bad, "--reason", "r", *r], "feature")]
        for ac in bad_ac:
            cases += [(["red", "--feature", "calc", ac, *r], "ac_ids"),
                      (["red", "calc", ac, *r], "ac_ids"),
                      (["red", "calc", "AC-calc-1", ac, *r], "ac_ids"),
                      (["red", "--feature", "calc", "AC-calc-1", ac, *r], "ac_ids"),
                      (["claim", "calc", "--ac", ac, "--kind", "command", "--spec", "{}", *r], "ac_id")]
        long_root = ["--root", "r" * 5000]
        for cmd in (["init"], ["status"], ["gate", "--mode", "stop"], ["green", "calc"], ["red", "calc"],
                    ["claim", "calc", "--ac", "AC-calc-1", "--kind", "command", "--spec", "{}"]):
            cases.append(([*cmd, *long_root], "root"))
        for argv, param in cases:
            code, out, err = self.run_cli(argv)
            self.assertEqual(code, 2, (argv[:4], param, err[:200]))
            self.assertIn(param, err, argv[:4])
            self.assertEqual(err.count("\n"), 1, argv[:4])  # one line

    def test_ac_verify_engine_115_normalizers_are_pure_and_complete(self) -> None:
        import argparse

        ns = argparse.Namespace(root=None, feature="AC-calc-1", feature_opt="calc", ac=["AC-calc-2"])
        self.assertEqual(cli_verify._norm_red(ns), {"root": None, "feature": "calc",
                                                    "ac_ids": ["AC-calc-1", "AC-calc-2"]})
        self.assertEqual(ns.ac, ["AC-calc-2"])  # the Namespace is not modified
        ns = argparse.Namespace(root="r", feature="calc", feature_opt=None, ac="AC-calc-1", kind="command")
        self.assertEqual(cli_verify._norm_claim(ns), {"root": "r", "feature": "calc", "ac_id": "AC-calc-1",
                                                      "kind": "command"})
        self.assertEqual(cli_verify._norm_gate(argparse.Namespace(root=None, mode="ci")), {"root": None, "mode": "ci"})
        code, _out, err = self.run_cli(["red", "calc", "--root", str(self.root)])
        self.assertIn("nothing may run", err)  # valid ids reach the command body (the patched _root)
        self.assertNotIn("ac_ids", err)


class FailOneLineTest(_Repo):
    def test_ac_verify_engine_115_every_fail_exit_is_one_line(self) -> None:
        nasty = "first\nsecond\r\nthird fourth\x85fifth\x0bsixth seventh"
        with mock.patch.object(engine, "green", side_effect=RuntimeError(nasty)):
            err = io.StringIO()
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                code = cli_verify.main(["green", "calc", "--root", str(self.root)])
        self.assertEqual(code, 2)
        self.assertEqual(err.getvalue().count("\n"), 1)
        self.assertIn("first second third fourth fifth sixth seventh", err.getvalue())
        with mock.patch.object(gates, "load_config", side_effect=ValueError(nasty)):
            ok, msg = gates.gate(self.root, "stop")
        self.assertFalse(ok)
        self.assertNotRegex(msg, r"[\n\r \x85]")
        out = io.StringIO()
        import argparse

        ns = argparse.Namespace(root=str(self.root), mode=nasty, hook_json=True, no_rerun=True)
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = cli_verify.cmd_gate(ns)
        self.assertEqual(code, 0)
        reason = json.loads(out.getvalue())["reason"]
        self.assertNotRegex(reason, r"[\n\r \x85]")
        self.assertEqual(boundary.one_line(" a \n\n b c "), "a b c")


# ---------------------------------------------------------------- pinned survivors


class SurvivorPinsTest(_Repo):
    def test_ac_verify_engine_115_ac_ids_count_cap_is_1000(self) -> None:
        boundary.check_ids(ac_ids=["AC-calc-1"] * 1000)
        with self.assertRaises(boundary.InvalidInput):
            boundary.check_ids(ac_ids=["AC-calc-1"] * 1001)

    def test_ac_verify_engine_115_log_tag_is_capped_at_60(self) -> None:
        path = claims._log_path(self.root, claims.Claim("AC-" + "a" * 100 + "-1", "command"))
        tag = path.name.split("-claim-", 1)[1][: -len(".log")]
        self.assertEqual(len(tag), 60)

    def test_ac_verify_engine_113_test_claim_requires_tests(self) -> None:
        err = claims.validate_claim(claims.Claim("AC-calc-1", "test", {}))
        self.assertIsNotNone(err)
        self.assertIn("tests", err)

    def test_ac_verify_engine_115_hook_json_keeps_unicode(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            cli_verify._hook_json({"decision": "block", "reason": "擋下"})
        self.assertIn("擋下", out.getvalue())
        self.assertNotIn("\\u", out.getvalue())

    def test_ac_verify_engine_115_spec_import_argument_types(self) -> None:
        for kwargs in ({"paths": "calc.py", "acs": ["a"]}, {"paths": ["calc.py"], "acs": "a"},
                       {"paths": ["calc.py"], "acs": ["a"], "title": 5}, {"paths": ["calc.py"], "acs": [5]}):
            res = mcp_verify.spec_import_impl(self.root, "newf", **kwargs)
            self.assertIs(res["ok"], False, kwargs)
        self.assertFalse((self.root / "specs" / "newf.md").exists())
        res = mcp_verify.spec_import_impl(self.root, "newf", ["calc.py"], ["works"], "T")
        self.assertIs(res["ok"], True, res)


if __name__ == "__main__":
    unittest.main()
