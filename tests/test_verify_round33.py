"""Codex round-33 fix for verify-engine: a test file is an importer of a
module only when one of its imports resolves to exactly that module --
relative imports against the test file's own package directory and level,
absolute imports against every possible import root (AC-131)."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from auto_skills_fetcher.verify.config import load_config
from auto_skills_fetcher.verify.mutation import importing_tests

CALC = "src/pkg/calc.py"
INIT = "src/pkg/__init__.py"

# (target, test file, source, imports the target?)
TABLE = [
    # relative, resolved against the test file's own directory and level
    (CALC, "src/pkg/test_a.py", "from . import calc", True),
    (CALC, "src/pkg/test_a.py", "from . import (other, calc)", True),
    (CALC, "src/pkg/test_a.py", "from .calc import x", True),
    (CALC, "src/pkg/sub/test_a.py", "from .. import calc", True),
    (CALC, "src/pkg/sub/test_a.py", "from ..calc import x", True),
    (CALC, "src/pkg/sub/test_a.py", "from ...pkg.calc import x", True),
    (CALC, "src/pkg/sub/test_a.py", "from ...pkg import calc", True),
    (CALC, "src/test_a.py", "from .pkg.calc import x", True),
    (CALC, "src/test_a.py", "from .pkg import calc", True),
    (CALC, "src/pkg/test_a.py", "from .other.calc import x", False),
    (CALC, "src/pkg/test_a.py", "from .other import calc", False),
    (CALC, "src/pkg/test_a.py", "from .calc.sub import x", False),
    (CALC, "src/pkg/test_a.py", "from .. import calc", False),
    (CALC, "src/pkg/test_a.py", "from ..calc import x", False),
    (CALC, "src/pkg/test_a.py", "from .... import calc", False),
    (CALC, "src/pkg/sub/test_a.py", "from . import calc", False),
    (CALC, "src/pkg/sub/test_a.py", "from .calc import x", False),
    (CALC, "src/pkg2/test_a.py", "from . import calc", False),
    (CALC, "src/pkg2/test_a.py", "from .calc import x", False),
    (CALC, "src/pkg2/test_a.py", "from ..pkg2 import calc", False),
    (CALC, "tests/test_a.py", "from . import calc", False),
    (CALC, "tests/test_a.py", "from .calc import x", False),
    (CALC, "tests/test_a.py", "from .pkg import calc", False),
    (CALC, "tests/test_a.py", "from .. import calc", False),
    # absolute, against every possible import root (repo root, src/, src/pkg/)
    (CALC, "tests/test_a.py", "import pkg.calc", True),
    (CALC, "tests/test_a.py", "import pkg.calc as c", True),
    (CALC, "tests/test_a.py", "import os, pkg.calc", True),
    (CALC, "tests/test_a.py", "from pkg import calc", True),
    (CALC, "tests/test_a.py", "from pkg import calc as c", True),
    (CALC, "tests/test_a.py", "from pkg.calc import x", True),
    (CALC, "tests/test_a.py", "import src.pkg.calc", True),
    (CALC, "tests/test_a.py", "from src.pkg import calc", True),
    (CALC, "tests/test_a.py", "from src import pkg", False),
    (CALC, "tests/test_a.py", "import calc", True),
    (CALC, "tests/test_a.py", "import other.calc", False),
    (CALC, "tests/test_a.py", "from other import calc", False),
    (CALC, "tests/test_a.py", "from other.calc import x", False),
    (CALC, "tests/test_a.py", "import pkg2.calc", False),
    (CALC, "tests/test_a.py", "from pkg2 import calc", False),
    (CALC, "tests/test_a.py", "from pkg import other", False),
    (CALC, "tests/test_a.py", "from pkg.calc.sub import x", False),
    (CALC, "tests/test_a.py", "import pkg.calc.sub", False),
    (CALC, "tests/test_a.py", "import pkg", False),
    (CALC, "tests/test_a.py", "import calculus", False),
    (CALC, "tests/test_a.py", "import x.src.pkg.calc", False),
    # a package's __init__: imported when the package itself is the module
    (INIT, "tests/test_a.py", "import pkg", True),
    (INIT, "tests/test_a.py", "import pkg as p", True),
    (INIT, "tests/test_a.py", "from pkg import x", True),
    (INIT, "tests/test_a.py", "from src import pkg", True),
    (INIT, "src/pkg/test_a.py", "from . import x", True),
    (INIT, "src/pkg/sub/test_a.py", "from .. import x", True),
    (INIT, "src/test_a.py", "from .pkg import x", True),
    (INIT, "src/test_a.py", "from . import pkg", True),
    (INIT, "tests/test_a.py", "import pkg2", False),
    (INIT, "tests/test_a.py", "import other.pkg", False),
    (INIT, "tests/test_a.py", "from other import pkg", False),
    (INIT, "src/pkg2/test_a.py", "from . import x", False),
    (INIT, "src/pkg/sub/test_a.py", "from . import x", False),
    (INIT, "tests/test_a.py", "from . import pkg", False),
]


class ImportResolutionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "proj"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        (self.root / "pyproject.toml").write_text("[project]\nname = 'p'\nversion = '0'\n")
        self.cfg = load_config(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_ac_verify_engine_131_imports_resolve_to_exact_modules(self) -> None:
        wrong = []
        for target, test_file, source, expected in TABLE:
            path = self.root / test_file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source + "\n")
            got = importing_tests(self.root, self.cfg, target, files=[test_file]) == [test_file]
            if got != expected:
                wrong.append((target, test_file, source, expected))
        self.assertEqual(wrong, [])

    def test_ac_verify_engine_131_codex_counterexample(self) -> None:
        (self.root / "src" / "pkg").mkdir(parents=True)
        (self.root / "src" / "pkg" / "test_other.py").write_text("from .other.calc import x\n")
        self.assertEqual(importing_tests(self.root, self.cfg, CALC, files=["src/pkg/test_other.py"]), [])


if __name__ == "__main__":
    unittest.main()
