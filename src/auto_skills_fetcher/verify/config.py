"""Project verification config (`.verify/config.yaml`) with auto-detection."""
from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml

DEFAULT_JUNIT = ".verify/junit.xml"
DEFAULT_IGNORE = ["docs/**", "*.md", ".verify/**", "specs/**"]


@dataclass
class VerifyConfig:
    test_command: list[str] = field(default_factory=list)
    junit_path: str = DEFAULT_JUNIT
    install_command: list[str] | None = None
    test_globs: list[str] = field(default_factory=list)
    impl_globs: list[str] = field(default_factory=list)
    ignore: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE))
    lint_commands: list[list[str]] = field(default_factory=list)
    mutation_threshold: float = 0.8
    codex_model: str | None = None


# ---------------------------------------------------------------- glob matching


@lru_cache(maxsize=512)
def _glob_regex(pattern: str) -> re.Pattern[str]:
    """Translate a glob with `**` support into a regex over '/'-separated paths.

    `*` and `?` never cross '/', `**/` matches zero or more directories, and a
    trailing `/**` (or bare `**`) matches anything below.
    """
    i, n, out = 0, len(pattern), []
    while i < n:
        c = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            j = pattern.find("]", i + 1)
            if j == -1:
                out.append(re.escape(c))
                i += 1
            else:
                body = pattern[i + 1 : j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append(f"[{body}]")
                i = j + 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("".join(out) + r"\Z")


def match_glob(relpath: str, pattern: str) -> bool:
    """fnmatch-style match with `**`. Patterns without '/' match the basename
    at any depth (gitignore-like); a trailing '/' means "this directory"."""
    rel = relpath.replace("\\", "/")
    if rel.startswith("./"):
        rel = rel[2:]
    pat = pattern.replace("\\", "/")
    if pat.startswith("./"):
        pat = pat[2:]
    if pat.endswith("/"):
        pat = pat + "**"
    if "/" not in pat:
        return bool(_glob_regex(pat).match(rel.rsplit("/", 1)[-1])) or bool(_glob_regex(pat).match(rel))
    return bool(_glob_regex(pat).match(rel))


def match_any(relpath: str, patterns: list[str]) -> bool:
    return any(match_glob(relpath, p) for p in patterns)


def classify(relpath: str, cfg: VerifyConfig) -> Literal["test", "impl", "ignored"]:
    """Order: ignore -> test -> impl; anything unmatched is ignored."""
    if match_any(relpath, cfg.ignore):
        return "ignored"
    if match_any(relpath, cfg.test_globs):
        return "test"
    if match_any(relpath, cfg.impl_globs):
        return "impl"
    return "ignored"


# ---------------------------------------------------------------- detection


def _detect(root: Path) -> dict[str, Any]:
    if (root / "pyproject.toml").exists() or (root / "setup.py").exists():
        return {
            "test_command": ["python3", "-m", "pytest", "-q", f"--junitxml={DEFAULT_JUNIT}"],
            "test_globs": ["tests/**", "test_*.py", "*_test.py"],
            "impl_globs": ["**/*.py"],
        }
    pkg = root / "package.json"
    if pkg.exists():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError):
            data = {}
        dev = data.get("devDependencies") or {}
        if isinstance(dev, dict) and "jest" in dev:
            # jest-junit reads its output path from the environment.
            cmd = [
                "env", f"JEST_JUNIT_OUTPUT_FILE={DEFAULT_JUNIT}",
                "npx", "jest", "--ci", "--reporters=default", "--reporters=jest-junit",
            ]
        else:
            cmd = ["npx", "vitest", "run", "--reporter=junit", f"--outputFile={DEFAULT_JUNIT}"]
        return {
            "test_command": cmd,
            "test_globs": ["**/*.test.*", "**/*.spec.*", "tests/**"],
            "impl_globs": ["**/*.js", "**/*.jsx", "**/*.ts", "**/*.tsx", "**/*.mjs", "**/*.cjs"],
        }
    if (root / "go.mod").exists():
        return {
            "test_command": ["gotestsum", "--junitfile", DEFAULT_JUNIT],
            "test_globs": ["**/*_test.go"],
            "impl_globs": ["**/*.go"],
        }
    if (root / "Cargo.toml").exists():
        return {
            "test_command": ["cargo", "nextest", "run", "--profile", "ci"],
            # nextest writes JUnit under target/nextest/<profile>/ (needs
            # [profile.ci.junit] path = "junit.xml" in .config/nextest.toml).
            "junit_path": "target/nextest/ci/junit.xml",
            "test_globs": ["tests/**"],
            "impl_globs": ["**/*.rs"],
        }
    return {}


def _as_cmd(value: Any) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return shlex.split(value)
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    raise ValueError(f"invalid command in .verify/config.yaml: {value!r}")


def _as_str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    raise ValueError(f"expected a list of strings in .verify/config.yaml: {value!r}")


def load_config(root: Path) -> VerifyConfig:
    """Read `.verify/config.yaml`; fields not given are auto-detected."""
    root = Path(root)
    raw: dict[str, Any] = {}
    cfg_file = root / ".verify" / "config.yaml"
    if cfg_file.exists():
        loaded = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
        if not isinstance(loaded, dict):
            raise ValueError(f"{cfg_file}: top level must be a mapping")
        raw = loaded

    values: dict[str, Any] = _detect(root)

    if "test_command" in raw:
        values["test_command"] = _as_cmd(raw["test_command"]) or []
    if "junit_path" in raw:
        values["junit_path"] = str(raw["junit_path"])
    if "install_command" in raw:
        values["install_command"] = _as_cmd(raw["install_command"])
    for key in ("test_globs", "impl_globs", "ignore"):
        if key in raw:
            values[key] = _as_str_list(raw[key])
    if "lint_commands" in raw:
        values["lint_commands"] = [_as_cmd(c) for c in (raw["lint_commands"] or [])]

    mutation = raw.get("mutation")
    if isinstance(mutation, dict) and "threshold" in mutation:
        values["mutation_threshold"] = float(mutation["threshold"])
    if "mutation_threshold" in raw:
        values["mutation_threshold"] = float(raw["mutation_threshold"])

    codex = raw.get("codex")
    if isinstance(codex, dict) and "model" in codex:
        values["codex_model"] = codex["model"]
    if "codex_model" in raw:
        values["codex_model"] = raw["codex_model"]
    if values.get("codex_model") is not None:
        values["codex_model"] = str(values["codex_model"])

    return VerifyConfig(**values)
