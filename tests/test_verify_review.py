from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from dataclasses import dataclass, field
from pathlib import Path

from auto_skills_fetcher.verify import review


@dataclass
class StubAC:
    id: str
    text: str
    legacy: bool = False


@dataclass
class StubSpec:
    feature: str
    acs: list
    file: Path
    paths: list = field(default_factory=list)


def _make_spec(root: Path) -> StubSpec:
    specs = root / "specs"
    specs.mkdir(parents=True, exist_ok=True)
    f = specs / "login.md"
    f.write_text(
        "---\nfeature: login\npaths: [src/login.py]\n---\n"
        "- [AC-login-1] 密碼錯誤時回傳 401\n"
        "- [AC-login-2] 成功登入回傳 token\n",
        encoding="utf-8",
    )
    acs = [
        StubAC("AC-login-1", "密碼錯誤時回傳 401"),
        StubAC("AC-login-2", "成功登入回傳 token"),
    ]
    return StubSpec(feature="login", acs=acs, file=f, paths=["src/login.py"])


class FakeCodex:
    """Fake runner: records the codex call and writes the -o output file."""

    def __init__(self, payload: dict | None = None, rc: int = 0, missing: bool = False):
        self.payload = payload
        self.rc = rc
        self.missing = missing
        self.calls: list[list[str]] = []
        self.inputs: list[str | None] = []
        self.schema_seen: dict | None = None

    def __call__(self, cmd, **kwargs):
        cmd = list(cmd)
        self.calls.append(cmd)
        self.inputs.append(kwargs.get("input"))
        if self.missing:
            raise FileNotFoundError("codex")
        if "--output-schema" in cmd:
            self.schema_seen = json.loads(
                Path(cmd[cmd.index("--output-schema") + 1]).read_text(encoding="utf-8")
            )
        if self.rc == 0 and self.payload is not None:
            out = Path(cmd[cmd.index("-o") + 1])
            out.write_text(json.dumps(self.payload, ensure_ascii=False), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, self.rc, stdout="", stderr="" if self.rc == 0 else "auth error")


class ReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.spec = _make_spec(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_parses_schema_output_and_writes_proposed_tests(self) -> None:
        payload = {
            "verdict": "blocked",
            "blocking": [{"file": "src/login.py", "line": 3, "issue": "未檢查密碼", "why": "任何密碼都能登入"}],
            "non_blocking": [],
            "proposed_tests": [
                {
                    "ac_id": "AC-login-1",
                    "filename": "test_ac_login_1_adversarial.py",
                    "content": "def test_ac_login_1_wrong_pw():\n    assert False\n",
                    "rationale": "錯誤密碼必須 401",
                },
                {
                    "ac_id": "AC-login-2",
                    "filename": "../../escape.py",
                    "content": "x = 1\n",
                    "rationale": "路徑穿越必須被擋",
                },
            ],
            "disputes_resolved": [{"id": "d1", "accepted": False, "why": "證據不足"}],
        }
        fake = FakeCodex(payload)
        result = review.run_codex_review(
            self.root, self.spec, runner=fake, round_no=2, diff="DIFF", tests="TESTS", status_summary="S"
        )

        self.assertEqual(len(fake.calls), 1)
        cmd = fake.calls[0]
        self.assertEqual(cmd[:2], ["codex", "exec"])
        for flag in ("--skip-git-repo-check", "--output-schema", "-o"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")
        self.assertEqual(cmd[cmd.index("-C") + 1], str(self.root))
        self.assertEqual(cmd[-1], "-")
        self.assertIn("AC-login-1", fake.inputs[0])
        self.assertEqual(fake.schema_seen, review.REVIEW_SCHEMA)

        self.assertEqual(result["verdict"], "blocked")
        self.assertEqual(result["round"], 2)
        self.assertIsInstance(result["tree_hash"], str)
        self.assertTrue(result["tree_hash"])
        self.assertEqual(result["blocking"][0]["line"], 3)
        self.assertEqual(result["disputes_resolved"][0]["accepted"], False)

        out_dir = self.root / ".verify" / "codex-proposed" / "login"
        written = out_dir / "test_ac_login_1_adversarial.py"
        self.assertTrue(written.is_file())
        self.assertIn("test_ac_login_1_wrong_pw", written.read_text(encoding="utf-8"))
        # path traversal is neutralised: file stays inside out_dir
        self.assertFalse((self.root / "escape.py").exists())
        self.assertTrue((out_dir / "escape.py").is_file())
        self.assertEqual(len(result["proposed_tests"]), 2)
        for t in result["proposed_tests"]:
            self.assertTrue(Path(t["path"]).resolve().is_relative_to(out_dir.resolve()))

    def test_missing_codex_returns_missing(self) -> None:
        r1 = review.run_codex_review(self.root, self.spec, runner=FakeCodex(missing=True), round_no=1)
        self.assertEqual(r1["verdict"], "missing")
        self.assertIn("error", r1)
        self.assertEqual(r1["round"], 1)

        r2 = review.run_codex_review(self.root, self.spec, runner=FakeCodex(rc=1), round_no=1)
        self.assertEqual(r2["verdict"], "missing")
        self.assertIn("auth error", r2["error"])

        # exit 0 but unparseable output is also missing, never pass
        class Garbage(FakeCodex):
            def __call__(self, cmd, **kwargs):
                cp = super().__call__(cmd, **kwargs)
                Path(cmd[cmd.index("-o") + 1]).write_text("not json at all", encoding="utf-8")
                return cp

        r3 = review.run_codex_review(self.root, self.spec, runner=Garbage(), round_no=1)
        self.assertEqual(r3["verdict"], "missing")

        # invalid verdict value is not trusted
        r4 = review.run_codex_review(
            self.root, self.spec, runner=FakeCodex({"verdict": "lgtm", "blocking": []}), round_no=1
        )
        self.assertEqual(r4["verdict"], "missing")

    def test_pass_with_blocking_is_downgraded_to_blocked(self) -> None:
        payload = {
            "verdict": "pass",
            "blocking": [{"file": "a.py", "line": 1, "issue": "x", "why": "y"}],
            "non_blocking": [],
            "proposed_tests": [],
            "disputes_resolved": [],
        }
        r = review.run_codex_review(self.root, self.spec, runner=FakeCodex(payload), round_no=1)
        self.assertEqual(r["verdict"], "blocked")

    def test_ac_verify_engine_85_malformed_blocking_is_kept_and_blocks(self) -> None:
        for blocking in (["bug in x"], "bug in x", [{"issue": "a"}, 42]):
            with self.subTest(blocking=blocking):
                payload = {"verdict": "pass", "blocking": blocking, "non_blocking": [],
                           "proposed_tests": [], "disputes_resolved": []}
                r = review.run_codex_review(self.root, self.spec, runner=FakeCodex(payload), round_no=1)
                self.assertEqual(r["verdict"], "blocked")
                self.assertTrue(r["blocking"])
                self.assertTrue(all(b["issue"] for b in r["blocking"]), r["blocking"])

    def test_prompt_contains_strict_rules_and_all_acs(self) -> None:
        spec_text = self.spec.file.read_text(encoding="utf-8")
        prompt = review.build_prompt(
            spec_text,
            "diff --git a/x b/x",
            "def test_ac_login_1(): ...",
            "AC-login-1: pass",
            [{"id": "d1", "claim": "這條 blocking 是誤判", "evidence": "見 test_x"}],
        )
        for ac in ("AC-login-1", "AC-login-2"):
            self.assertIn(ac, prompt)
        # strictness rules, in Traditional Chinese
        for phrase in ("預設", "不通過", "blocking", "證據", "小毛病", "對抗性測試", "每一條 AC"):
            self.assertIn(phrase, prompt)
        self.assertIn("d1", prompt)
        self.assertIn("這條 blocking 是誤判", prompt)
        self.assertIn("diff --git a/x b/x", prompt)


if __name__ == "__main__":
    unittest.main()
