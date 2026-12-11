"""Codex round-15 (verify-engine AC-115): one table-driven test of every row
of the output limits table. The table comes from `boundary.LIMITS` and must
equal the table quoted in specs/verify-engine.md, so they cannot drift."""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import boundary, claims, cli_verify, engine, gates, mcp_verify, receipts, review, selfcheck
from auto_skills_fetcher.verify.boundary import LIMITS, bound_limit
from auto_skills_fetcher.verify.config import load_config
from auto_skills_fetcher.verify.receipts import FeatureStatus, append_entry, compute_status, read_entries
from auto_skills_fetcher.verify.spec import load_specs

SPEC_FILE = Path(__file__).resolve().parents[1] / "specs" / "verify-engine.md"
CALC_SPEC = "---\nfeature: calc\npaths: [calc.py]\n---\n- [AC-calc-1] add adds\n"
BIG = "\n".join(f"{i:03d} " + "q" * 300 for i in range(250))  # 250 lines, ~76k chars


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True,
                          check=True).stdout


def spec_table() -> dict[str, tuple[int, int | None]]:
    rows = {}
    for line in SPEC_FILE.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^\s*\| (.+?) \| (\d+) \| (\d+|—) \|\s*$", line)
        if m:
            rows[m.group(1)] = (int(m.group(2)), None if m.group(3) == "—" else int(m.group(3)))
    return rows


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
        (self.root / "specs" / "calc.md").write_text(CALC_SPEC)
        (self.root / ".verify").mkdir()
        (self.root / ".verify" / ".gitignore").write_text("logs/\nworktrees/\nstate.json\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "init")

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    # -------------------------------------------- real code paths, one list per table row
    def outputs(self, row: str) -> list[str]:
        root = self.root
        if row == "result string":
            outs = [engine._err(BIG)["error"]]
            with mock.patch.object(engine, "status", side_effect=OSError(BIG)):
                outs.append(mcp_verify.status_impl(root)["error"])
            with mock.patch.object(engine, "find_spec", side_effect=RuntimeError(BIG)):
                outs.append(engine.green(root, "calc")["error"])
            return outs
        if row == "claim failure detail":
            wt = root / ".verify" / "worktrees" / "w"
            wt.mkdir(parents=True, exist_ok=True)
            cfg = load_config(root)
            outs = [str(claims._Fail(BIG))]
            with mock.patch.object(claims, "_run_command", side_effect=RuntimeError(BIG)):
                outs.append(claims.execute_claim(root, cfg, claims.Claim("AC-calc-1", "command", {"argv": ["t"]}),
                                                 wt)["detail"])
            with mock.patch.object(claims, "_run_command", side_effect=claims._Fail(BIG)):
                outs.append(claims.execute_claim(root, cfg, claims.Claim("AC-calc-1", "command", {"argv": ["t"]}),
                                                 wt)["detail"])
            with mock.patch.object(claims, "snapshot_commit", side_effect=claims.SnapshotError(BIG)):
                outs.append(claims.run_claims(root, cfg, [claims.Claim("AC-calc-1", "command", {"argv": ["t"]})])
                            [0]["detail"])
            return outs
        if row == "gate message":
            with mock.patch.object(gates, "load_config", side_effect=ValueError(BIG)):
                return [gates.gate(root, "stop")[1]]
        if row == "CLI printed message":
            outs = []
            for args, kw in (((BIG,), {}), (("a" * 2000, "b" * 2000), {}), ((BIG, BIG), {"sep": BIG, "end": BIG + "\n"}),
                             (("c" * 3000,), {"end": ""})):
                out = io.StringIO()
                with redirect_stdout(out):
                    cli_verify.print(*args, **kw)
                text = out.getvalue()
                if kw.get("end", "\n").endswith("\n"):
                    self.assertTrue(text.endswith("\n") and not text.endswith("\n\n"))  # one newline, outside the cap
                    text = text[:-1]
                outs.append(text)
            err = io.StringIO()  # the CLI's fail-closed exit: one line on stderr
            with mock.patch.object(engine, "green", side_effect=RuntimeError(BIG + "\u2028\x85\r\n")), \
                    redirect_stderr(err), redirect_stdout(io.StringIO()):
                code = cli_verify.main(["green", "calc", "--root", str(root)])
            self.assertEqual(code, 2)
            self.assertEqual(err.getvalue().count("\n"), 1)
            outs.append(err.getvalue()[:-1])
            return outs
        if row == "Stop hook JSON string":
            out = io.StringIO()
            with redirect_stdout(out):
                cli_verify._hook_json({"decision": "block", "reason": BIG})
            return [json.loads(out.getvalue())["reason"]]
        if row == "receipt data string":
            append_entry(root, "calc", "override", {"tampered": False, "reason": BIG, "note": [BIG]})
            data = read_entries(root, "calc")[-1]["data"]
            return [data["reason"], data["note"][0]]
        if row == "FeatureStatus gap/summary":
            spec = load_specs(root)[0]
            with mock.patch.object(receipts, "read_verified_entries", side_effect=OSError(BIG)):
                st = compute_status(root, spec, "h")  # early-return path
            outs = list(st.gaps) + list(st.summary)
            direct = FeatureStatus(feature="x", gaps=[BIG], summary=[BIG])
            direct.gaps.append(BIG)
            direct.gaps.extend([BIG])
            direct.gaps.insert(0, BIG)
            direct.gaps += [BIG]
            direct.gaps[0] = BIG
            direct.summary = [BIG]
            return outs + list(direct.gaps) + list(direct.summary)
        if row == "selfcheck item detail":
            return [selfcheck._item("x", False, BIG)["detail"]]
        if row == "review finding string":
            r = review._normalize({"verdict": "blocked", "non_blocking": [],
                                   "blocking": [{"kind": "defect", "file": BIG, "line": 1, "issue": BIG, "why": BIG}]},
                                  root, "calc", 1, "h")
            return [r["blocking"][0][k] for k in ("file", "issue", "why")]
        raise AssertionError(f"no code path for row {row!r}")


class LimitsTableTest(_Repo):
    def test_ac_verify_engine_115_spec_table_equals_boundary_limits(self) -> None:
        self.assertEqual(spec_table(), LIMITS)

    def test_ac_verify_engine_115_every_row_bounded_on_its_real_paths(self) -> None:
        for row, (max_chars, max_lines) in LIMITS.items():
            outs = self.outputs(row)
            self.assertTrue(outs, row)
            for text in outs:
                self.assertIsInstance(text, str, row)
                self.assertLessEqual(len(text), max_chars, (row, len(text)))
                if max_lines is not None:
                    self.assertLessEqual(len(text.split("\n")), max_lines, row)

    def test_ac_verify_engine_115_exact_cap_boundaries_for_every_row(self) -> None:
        for row, limit in LIMITS.items():
            max_chars, max_lines = limit
            exact = "a" * max_chars
            self.assertEqual(bound_limit(exact, limit), exact, row)  # exactly at the cap: unchanged
            over = bound_limit(exact + "a", limit)  # cap + 1
            self.assertEqual(len(over), max_chars, row)
            self.assertTrue(over.endswith("…"), row)
            many = bound_limit(BIG, limit)
            self.assertLessEqual(len(many), max_chars, row)
            if max_lines is not None:
                at = "\n".join(["l"] * max_lines)
                self.assertEqual(bound_limit(at, limit), at, row)  # exactly max_lines: unchanged
                one_more = bound_limit("\n".join(["l"] * (max_lines + 1)), limit)
                self.assertEqual(len(one_more.split("\n")), max_lines, row)  # notice included
                self.assertIn("還有 2 行未顯示", one_more, row)
                self.assertLessEqual(len(many.split("\n")), max_lines, row)


if __name__ == "__main__":
    unittest.main()
