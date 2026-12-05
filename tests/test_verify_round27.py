"""Codex round-27 fix for verify-engine (AC-125): non-UTF-8 file names are
hashed with their exact bytes; where text must be stored or shown they are
escaped reversibly (display) or refused (replayed receipt fields)."""
from __future__ import annotations

import io
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from auto_skills_fetcher.verify import boundary, cli_verify, engine, gates, selfcheck
from auto_skills_fetcher.verify.config import load_config
from auto_skills_fetcher.verify.hashing import feature_hash_git, files_hash, git_blobs_hash, git_listing
from auto_skills_fetcher.verify.receipts import append_entry, read_entries
from auto_skills_fetcher.verify.spec import features_for_path, load_specs

RAW = b"bad\xff.py"
NAME = os.fsdecode(RAW)  # 'bad\udcff.py' on POSIX
SPEC = "---\nfeature: calc\npaths: ['bad*.py', calc.py]\n---\n- [AC-calc-1] x\n"


def _git(root: Path, *args) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, check=True).stdout.decode()


class NonUtf8NameTest(unittest.TestCase):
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
        self.base = _git(self.root, "rev-parse", "HEAD").strip()
        # APFS refuses non-UTF-8 names on disk: the git version is built from a
        # blob + index entry, exactly as git would hold it.
        blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=self.root, input=b"X = 1\n",
                              capture_output=True, check=True).stdout.decode().strip()
        subprocess.run([b"git", b"update-index", b"--add", b"--cacheinfo", b"100644," + blob.encode() + b"," + RAW],
                       cwd=self.root, check=True)
        self.blob = blob

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def test_ac_verify_engine_125_non_utf8_name_hashes_and_gates(self) -> None:
        spec = load_specs(self.root)[0]
        self.assertEqual(features_for_path([spec], NAME), ["calc"])
        self.assertIn(NAME, git_listing(self.root, None))
        # The git-version hash uses the exact name bytes and equals the
        # working-tree algorithm over the same content.
        g = git_blobs_hash(self.root, [(NAME, self.blob)])
        real = Path.read_bytes

        def read_bytes(p):
            return b"X = 1\n" if p.name == NAME else real(p)

        with mock.patch.object(Path, "read_bytes", read_bytes):
            w = files_hash(self.root, [NAME])
        self.assertEqual(g, w)
        self.assertNotEqual(git_blobs_hash(self.root, [("bad.py", self.blob)]), g)
        cfg = load_config(self.root)
        before = feature_hash_git(self.root, cfg, spec, "HEAD")
        self.assertNotEqual(feature_hash_git(self.root, cfg, spec, None), before)  # the staged name counts
        # UTF-8 names hash byte-identically to before (existing receipts stay valid).
        import hashlib

        expect = hashlib.sha256()
        expect.update(f"calc.py\0{hashlib.sha256((self.root / 'calc.py').read_bytes()).hexdigest()}\n".encode())
        self.assertEqual(files_hash(self.root, ["calc.py"]), expect.hexdigest())
        # Gates: no uncaught exception, never "pass while skipping the file".
        ok, msg = gates.gate(self.root, "precommit")
        self.assertFalse(ok, msg)
        self.assertIn("feature calc", msg)
        msg.encode("utf-8")  # valid UTF-8 text
        _git(self.root, "commit", "-qm", "non-utf8", "--no-verify")
        with mock.patch.dict(os.environ, {"VERIFY_BASE": self.base}):
            ok, msg = gates.gate(self.root, "ci", rerun_suite=False)
        self.assertFalse(ok, msg)
        self.assertIn("feature calc", msg)
        ok, msg = gates.gate(self.root, "stop")
        self.assertIsInstance(ok, bool)
        msg.encode("utf-8")  # every gate message is valid UTF-8

    def test_ac_verify_engine_125_status_green_selfcheck_and_receipts(self) -> None:
        _git(self.root, "commit", "-qm", "non-utf8", "--no-verify")
        res = engine.green(self.root, "calc", mutation=False)
        self.assertIsInstance(res, dict)
        res = engine.selfcheck(self.root, "calc")
        self.assertIsInstance(res, dict)
        for s in [str(v) for v in res.values()]:
            s.encode("utf-8")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli_verify.main(["status", "--root", str(self.root)])
        self.assertIn(code, (0, 1))
        # Display fields are escaped reversibly; replayed fields refuse the name.
        append_entry(self.root, "calc", "override", {"tampered": False, "reason": f"file {NAME}"})
        stored = read_entries(self.root, "calc")[-1]["data"]["reason"]
        self.assertEqual(stored, "file bad\\xff.py")
        self.assertEqual(boundary.display_text(NAME).encode(), b"bad\\xff.py")
        with self.assertRaises(ValueError):
            append_entry(self.root, "calc", "claim", {"ac_id": "AC-calc-1", "kind": "artifact", "ok": True,
                                                      "detail": "d", "log_sha256": "l",
                                                      "claim": {"kind": "artifact", "spec": {"path": NAME}}})
        self.assertIsNotNone(boundary.storable({"path": NAME}))
        self.assertEqual(boundary.path_bytes(NAME), RAW)
        self.assertEqual(boundary.path_bytes("café.py"), "café.py".encode("utf-8"))


if __name__ == "__main__":
    unittest.main()
