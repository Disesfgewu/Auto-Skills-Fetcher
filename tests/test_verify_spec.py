from __future__ import annotations

import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path

from auto_skills_fetcher.verify.config import (
    VerifyConfig,
    classify,
    load_config,
)
from auto_skills_fetcher.verify.hashing import files_hash, tree_hash
from auto_skills_fetcher.verify.spec import (
    AC,
    Spec,
    features_for_path,
    load_specs,
    normalize_ac,
)


SPEC_LOGIN = """---
feature: login
paths:
  - src/auth/**
  - src/app.py
---
# Login

Some prose. - [not an AC] here

- [AC-login-1] User can log in with valid password
- [AC-login-2] Wrong password is rejected (legacy)
-  [AC-login-3]   Lockout after 5 tries
"""


class TmpDirCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, rel: str, content: str = "") -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p


class SpecTests(TmpDirCase):
    def test_load_specs_parses_acs_paths_legacy(self) -> None:
        f = self.write("specs/login.md", SPEC_LOGIN)
        self.write("specs/user-auth.md", "---\nfeature: user-auth\npaths: [src/users/]\n---\n- [AC-user-auth-12] x\n")
        self.write("specs/README.txt", "- [AC-login-9] not a spec file")
        specs = load_specs(self.root)
        self.assertEqual([s.feature for s in specs], ["login", "user-auth"])
        login = specs[0]
        self.assertIsInstance(login, Spec)
        self.assertEqual(login.file, f)
        self.assertEqual(login.paths, ["src/auth/**", "src/app.py"])
        self.assertEqual(
            login.acs,
            [
                AC("AC-login-1", "User can log in with valid password", False),
                AC("AC-login-2", "Wrong password is rejected", True),
                AC("AC-login-3", "Lockout after 5 tries", False),
            ],
        )
        self.assertEqual(specs[1].acs, [AC("AC-user-auth-12", "x", False)])

    def test_load_specs_without_specs_dir_or_frontmatter(self) -> None:
        self.assertEqual(load_specs(self.root), [])
        self.write("specs/billing.md", "- [AC-billing-1] charge\n")
        specs = load_specs(self.root)
        self.assertEqual(specs[0].feature, "billing")
        self.assertEqual(specs[0].paths, [])
        self.assertEqual(specs[0].acs[0].id, "AC-billing-1")

    def test_normalize_ac_variants(self) -> None:
        self.assertEqual(normalize_ac("test_ac_login_1"), "AC-login-1")
        self.assertEqual(normalize_ac("[AC-user-auth-12] x"), "AC-user-auth-12")
        self.assertEqual(normalize_ac("test_ac_user_auth_12_rejects"), "AC-user-auth-12")
        self.assertEqual(normalize_ac("tests.test_x.Foo.test_ac_login_2"), "AC-login-2")
        self.assertEqual(normalize_ac("AC-login-1"), "AC-login-1")
        self.assertEqual(normalize_ac("renders [AC-v2-3] ok"), "AC-v2-3")
        self.assertIsNone(normalize_ac("test_login_works"))
        self.assertIsNone(normalize_ac("tractac_login"))
        self.assertIsNone(normalize_ac(""))

    def test_features_for_path(self) -> None:
        self.write("specs/login.md", SPEC_LOGIN)
        self.write("specs/user-auth.md", "---\nfeature: user-auth\npaths: [src/users/, src/auth/common.py]\n---\n")
        specs = load_specs(self.root)
        self.assertEqual(features_for_path(specs, "src/auth/x/y.py"), ["login"])
        self.assertEqual(features_for_path(specs, "src/auth/common.py"), ["login", "user-auth"])
        self.assertEqual(features_for_path(specs, "src/users/a.py"), ["user-auth"])
        self.assertEqual(features_for_path(specs, "src/app.py"), ["login"])
        self.assertEqual(features_for_path(specs, "src/other.py"), [])


class ConfigTests(TmpDirCase):
    def test_classify_order(self) -> None:
        cfg = VerifyConfig(
            test_command=["x"],
            test_globs=["tests/**", "test_*.py"],
            impl_globs=["**/*.py"],
        )
        # ignore wins over test and impl
        self.assertEqual(classify("docs/tests/test_a.py", cfg), "ignored")
        self.assertEqual(classify("tests/README.md", cfg), "ignored")
        self.assertEqual(classify(".verify/junit.xml", cfg), "ignored")
        self.assertEqual(classify("specs/login.md", cfg), "ignored")
        # test wins over impl
        self.assertEqual(classify("tests/test_a.py", cfg), "test")
        self.assertEqual(classify("pkg/sub/test_b.py", cfg), "test")
        self.assertEqual(classify("tests/helpers/data.json", cfg), "test")
        # impl
        self.assertEqual(classify("src/pkg/mod.py", cfg), "impl")
        self.assertEqual(classify("setup.py", cfg), "impl")
        # nothing matches
        self.assertEqual(classify("Makefile", cfg), "ignored")

    def test_detect_pytest_config(self) -> None:
        self.write("pyproject.toml", "[project]\nname='x'\n")
        cfg = load_config(self.root)
        self.assertEqual(cfg.test_command, ["python3", "-m", "pytest", "-q", "--junitxml=.verify/junit.xml"])
        self.assertEqual(cfg.test_globs, ["tests/**", "test_*.py", "*_test.py"])
        self.assertEqual(cfg.impl_globs, ["**/*.py"])
        self.assertEqual(cfg.junit_path, ".verify/junit.xml")
        self.assertEqual(cfg.ignore, ["docs/**", "*.md", ".verify/**", "specs/**"])
        self.assertEqual(cfg.lint_commands, [])
        self.assertEqual(cfg.mutation_threshold, 0.8)
        self.assertIsNone(cfg.codex_model)
        self.assertIsNone(cfg.install_command)

    def test_detect_js_jest_go_cargo(self) -> None:
        self.write("package.json", '{"devDependencies": {"vitest": "1"}}')
        self.assertEqual(load_config(self.root).test_command[:3], ["npx", "vitest", "run"])
        self.write("package.json", '{"devDependencies": {"jest": "29"}}')
        cfg = load_config(self.root)
        self.assertIn("jest", cfg.test_command)
        self.assertNotIn("vitest", cfg.test_command)
        self.assertEqual(cfg.test_globs, ["**/*.test.*", "**/*.spec.*", "tests/**"])
        (self.root / "package.json").unlink()
        self.write("go.mod", "module x\n")
        self.assertEqual(load_config(self.root).test_command, ["gotestsum", "--junitfile", ".verify/junit.xml"])
        (self.root / "go.mod").unlink()
        self.write("Cargo.toml", "[package]\n")
        self.assertEqual(load_config(self.root).test_command, ["cargo", "nextest", "run", "--profile", "ci"])

    def test_config_yaml_overrides(self) -> None:
        self.write("pyproject.toml", "")
        self.write(
            ".verify/config.yaml",
            "test_command: make test\n"
            "install_command: [pip, install, -e, .]\n"
            "lint_commands: ['ruff check .', [mypy, src]]\n"
            "mutation:\n  threshold: 0.9\n"
            "codex:\n  model: gpt-x\n",
        )
        cfg = load_config(self.root)
        self.assertEqual(cfg.test_command, ["make", "test"])
        self.assertEqual(cfg.install_command, ["pip", "install", "-e", "."])
        self.assertEqual(cfg.lint_commands, [["ruff", "check", "."], ["mypy", "src"]])
        self.assertEqual(cfg.mutation_threshold, 0.9)
        self.assertEqual(cfg.codex_model, "gpt-x")
        # not overridden -> still auto-detected
        self.assertEqual(cfg.impl_globs, ["**/*.py"])


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


class HashingTests(TmpDirCase):
    def test_tree_hash_ignores_verify_dir_and_is_order_independent(self) -> None:
        cfg = VerifyConfig(test_command=["x"], test_globs=["tests/**"], impl_globs=["**/*.py"])
        self.write("src/a.py", "a = 1\n")
        self.write("tests/test_a.py", "assert True\n")
        h1 = tree_hash(self.root, cfg, ["src/a.py", "tests/test_a.py"])
        h2 = tree_hash(self.root, cfg, ["tests/test_a.py", "src/a.py", ".verify/junit.xml"])
        self.assertEqual(h1, h2)
        # changes under .verify / docs do not matter
        self.write(".verify/junit.xml", "<x/>")
        self.write("docs/x.md", "doc")
        self.assertEqual(h1, tree_hash(self.root, cfg, ["src/a.py", "tests/test_a.py", ".verify/junit.xml", "docs/x.md"]))
        # content change matters
        self.write("src/a.py", "a = 2\n")
        self.assertNotEqual(h1, tree_hash(self.root, cfg, ["src/a.py", "tests/test_a.py"]))

        # explicit algorithm check
        self.write("src/a.py", "a = 1\n")
        expected = hashlib.sha256()
        for rel in ["src/a.py", "tests/test_a.py"]:
            digest = hashlib.sha256((self.root / rel).read_bytes()).hexdigest()
            expected.update(f"{rel}\0{digest}\n".encode())
        self.assertEqual(h1, expected.hexdigest())
        self.assertEqual(files_hash(self.root, ["tests/test_a.py", "src/a.py"]), expected.hexdigest())

    def test_tree_hash_uses_git_ls_files_including_untracked(self) -> None:
        _git(self.root, "init", "-q")
        cfg = VerifyConfig(test_command=["x"], test_globs=["tests/**"], impl_globs=["**/*.py"])
        self.write(".gitignore", "build/\n")
        self.write("src/a.py", "a = 1\n")
        self.write("build/out.py", "junk")
        self.write(".verify/junit.xml", "<x/>")
        h_untracked = tree_hash(self.root, cfg)
        self.assertEqual(h_untracked, tree_hash(self.root, cfg, [".gitignore", "src/a.py"]))
        self.write("tests/test_new.py", "new\n")  # untracked new test must be included
        self.assertNotEqual(h_untracked, tree_hash(self.root, cfg))

    def test_files_hash_only_listed_files(self) -> None:
        self.write("a.py", "1")
        self.write("b.py", "2")
        self.assertEqual(files_hash(self.root, ["a.py"]), files_hash(self.root, ["a.py"]))
        self.assertNotEqual(files_hash(self.root, ["a.py"]), files_hash(self.root, ["a.py", "b.py"]))


if __name__ == "__main__":
    unittest.main()
