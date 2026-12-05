"""Project verification config (`.verify/config.yaml`) with auto-detection."""
from __future__ import annotations

import fnmatch
import json
import math
import os
import re
import reprlib
import shlex
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml

DEFAULT_JUNIT = ".verify/junit.xml"
# Keys whose explicit `null` is meaningful (no install step, Codex default
# model, unlimited review rounds); null anywhere else is a config error.
NULLABLE_KEYS = frozenset({"install_command", "codex_model", "codex.model", "codex.max_rounds"})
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
    mutation_max_mutants: int = 30
    codex_model: str | None = None
    # Codex review round cap (`codex.max_rounds`); None = unlimited.
    review_max_rounds: int | None = None
    # `codex.block_on_test_gaps`: False (default) = only `defect` findings block a
    # review; `test-gap` findings are recorded but never block. True = old behaviour.
    review_block_on_test_gaps: bool = False
    # `codex.block_on_hardening`: False (default) = `hardening` findings are
    # recorded but never block (【使用者】2026-12-02). True = they block too.
    review_block_on_hardening: bool = False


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
            out.append(r"(?:[\s\S]*/)?")  # newline-safe: '.' would stop at '\n' (AC-127)
            i += 3
        elif pattern.startswith("**", i):
            out.append(r"[\s\S]*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            j = _class_end(pattern, i)
            if j == -1:
                out.append(re.escape(c))
                i += 1
            else:
                out.append(_class_regex(pattern[i : j + 1]))
                i = j + 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile(r"\A" + "".join(out) + r"\Z")  # \Z: no match before a trailing newline


def _class_end(pattern: str, i: int) -> int:
    """Index of the ']' closing the class opened at `pattern[i]`, by fnmatch's
    rules (a ']' right after '[' or '[!' is a member), or -1 (AC-128)."""
    j = i + 1
    if pattern.startswith("!", j):
        j += 1
    if pattern.startswith("]", j):
        j += 1
    return pattern.find("]", j)


_FNMATCH_WRAP_RE = re.compile(r"\(\?s:(.*)\)\\[Zz]", re.S)


def _class_regex(token: str) -> str:
    """Regex for one `[...]` class token, translated by fnmatch itself so
    ranges, negation and escapes keep fnmatch semantics. The token is used
    verbatim: patterns are data, never passed through a display helper
    (`safe_text` truncates; AC-128)."""
    m = _FNMATCH_WRAP_RE.fullmatch(fnmatch.translate(token))
    if not m:  # pragma: no cover - fnmatch.translate's wrapper is stable on 3.10-3.14
        raise ValueError("unsupported fnmatch.translate output")
    return "(?s:" + m.group(1) + ")"


def to_posix(path: str) -> str:
    """Repo paths use '/'. Only the platform's OWN separator is rewritten: on
    POSIX a backslash is a legal filename character and stays (AC-124)."""
    return path.replace(os.sep, "/") if os.sep != "/" else path


def match_glob(relpath: str, pattern: str) -> bool:
    """fnmatch-style match with `**`. Patterns without '/' match the basename
    at any depth (gitignore-like); a trailing '/' means "this directory"."""
    rel = to_posix(relpath)
    if rel.startswith("./"):
        rel = rel[2:]
    pat = to_posix(pattern)
    if pat.startswith("./"):
        pat = pat[2:]
    if pat.endswith("/"):
        pat = pat + "**"
    if "/" not in pat:
        return bool(_glob_regex(pat).match(rel.rsplit("/", 1)[-1])) or bool(_glob_regex(pat).match(rel))
    return bool(_glob_regex(pat).match(rel))


_REPR = reprlib.Repr(maxlevel=3, maxdict=4, maxlist=4, maxtuple=4, maxset=4, maxfrozenset=4,
                     maxdeque=4, maxarray=4, maxlong=60, maxstring=90, maxother=90)


EXC_TEXT = 500  # characters of an exception's text inside a message
SHORT_TEXT = 300  # characters of an exception's text inside a one-line failure


def safe_repr(value: Any, limit: int = 80) -> str:
    """repr() for error messages about untrusted values that never raises:
    huge ints (repr would hit the int->str digit limit) are described,
    unprintable/too-deep values are named by type, and the result is
    truncated to `limit` characters."""
    try:
        if isinstance(value, int) and not isinstance(value, bool) and value.bit_length() > 256:
            return "an out-of-range integer"
        # Bounded work: depth, container items and string lengths are capped
        # before formatting, so a huge/deep value costs nothing to describe.
        text = _REPR.repr(value)
    except Exception:  # RecursionError, ValueError (digit limit), broken __repr__ ...
        try:
            type_name = type(value).__name__
        except Exception:  # pragma: no cover - paranoid
            type_name = "object"
        return f"<unprintable {type_name}>"
    return text if len(text) <= limit else text[: limit - 1] + "…"


def safe_text(value: Any, limit: int = 200) -> str:
    """Plain text of an untrusted value for a user-facing message: strings
    are truncated to `limit` characters (no quotes added), anything else goes
    through `safe_repr`. Never raises."""
    try:
        if isinstance(value, BaseException):
            value = f"{type(value).__name__}: {value}" if str(value) else type(value).__name__
        if isinstance(value, str):
            return value if len(value) <= limit else value[: max(limit - 1, 0)] + "…"
        if isinstance(value, bool) or value is None or isinstance(value, float):
            return str(value)
        if isinstance(value, int) and value.bit_length() <= 256:
            return str(value)
    except Exception:
        pass
    return safe_repr(value, limit)


_NEWLINE_RE = re.compile(r"\r\n|\r|\n")


def source_lines(text: str) -> list[str]:
    """Lines as Python/git count them (\\n, \\r\\n, \\r only). Unlike
    `str.splitlines()` this never splits on U+0085, U+2028/2029, \\x0b, \\x0c
    or \\x1c-\\x1e, which may appear inside source text, JSON strings or
    diff content; line numbers stay aligned with `ast` and git."""
    lines = _NEWLINE_RE.split(text)
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def git_lines(text: str) -> list[str]:
    """Lines of git/machine output split on \\n only (git counts lines that
    way; a lone \\r or U+2028 inside a line is content)."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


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


def _detect(root: Path, rev: str | None = None) -> dict[str, Any]:
    """Defaults from the project files in the same version the config is read
    from (`rev`: None = working tree, "" = index, else a tree-ish)."""
    from .snapshot import read_bytes_at

    def has(name: str) -> bool:
        return read_bytes_at(root, name, rev) is not None

    if has("pyproject.toml") or has("setup.py"):
        return {
            "test_command": ["python3", "-m", "pytest", "-q", f"--junitxml={DEFAULT_JUNIT}"],
            "test_globs": ["tests/**", "test_*.py", "*_test.py"],
            "impl_globs": ["**/*.py"],
        }
    pkg = read_bytes_at(root, "package.json", rev)
    if pkg is not None:
        try:
            data = json.loads(pkg.decode("utf-8")) or {}
        except ValueError:
            data = {}
        if not isinstance(data, dict):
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
    if has("go.mod"):
        return {
            "test_command": ["gotestsum", "--junitfile", DEFAULT_JUNIT],
            "test_globs": ["**/*_test.go"],
            "impl_globs": ["**/*.go"],
        }
    if has("Cargo.toml"):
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
    raise ValueError(f"invalid command in .verify/config.yaml: {safe_repr(value)}")


def _as_str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    raise ValueError(f"expected a list of strings in .verify/config.yaml: {safe_repr(value)}")


def _as_max_rounds(value: Any) -> int | None:
    """`codex.max_rounds`: null/missing = no cap, else a positive int."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"codex.max_rounds in .verify/config.yaml must be a positive integer or null: {safe_repr(value)}")
    return value


def _as_threshold(value: Any) -> float:
    """`mutation.threshold`: a finite number in [0, 1] (NaN would compare
    false against every score and let any score pass)."""
    ok = not isinstance(value, bool) and isinstance(value, (int, float)) and (
        0 <= value <= 1 if isinstance(value, int) else math.isfinite(value) and 0 <= value <= 1)
    if not ok:  # ints compared exactly: float(10**400) would overflow
        raise ValueError(f"mutation.threshold in .verify/config.yaml must be a number in [0, 1]: {safe_repr(value)}")
    return float(value)


def _as_max_mutants(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"mutation.max_mutants in .verify/config.yaml must be a positive integer: {safe_repr(value)}")
    return value


def _as_junit_path(value: Any) -> str:
    """A path relative to (and inside) the run's worktree: an absolute or
    `..` path would be shared by concurrent runs and read another run's report."""
    text = str(value).replace("\\", "/")
    if not text or text.startswith("/") or re.match(r"^[A-Za-z]:", text) or ".." in text.split("/"):
        raise ValueError(f"junit_path in .verify/config.yaml must be a relative path inside the project: {safe_repr(value)}")
    return text


def yaml_mapping(text: str, what: str) -> dict:
    """A YAML document that must be a mapping (AC-126). Only a genuinely
    empty document (nothing but whitespace and comments) means "no settings";
    an explicit top-level null, false, 0, [], '' or any other non-mapping is a
    ValueError -- never silently the defaults."""
    # Emptiness is decided by the YAML parser itself, never by splitting the
    # text ourselves: YAML also breaks lines at U+0085 / U+2028 / U+2029.
    try:
        docs = list(yaml.compose_all(text, Loader=yaml.SafeLoader))
    except yaml.YAMLError as exc:  # malformed YAML is a config error, one line
        raise ValueError(f"{what}: invalid YAML ({safe_text(' '.join(str(exc).split()), SHORT_TEXT)})") from None
    if not docs:
        return {}  # no document at all: only whitespace, comments, a BOM
    if len(docs) > 1:
        raise ValueError(f"{what}: must be a single YAML document, got {len(docs)}")
    root = docs[0]
    if isinstance(root, yaml.ScalarNode) and root.tag == "tag:yaml.org,2002:null" and root.value == "":
        return {}  # a bare `---` with no content
    loaded = yaml.safe_load(text)
    if type(loaded) is not dict:
        raise ValueError(f"{what}: top level must be a mapping, got {safe_repr(loaded)}")
    return loaded


def load_config(root: Path, rev: str | None = None) -> VerifyConfig:
    """Read `.verify/config.yaml` from the working tree (`rev=None`), the
    index (`rev=""`) or a tree-ish; fields not given are auto-detected. Only a
    missing file means "defaults": an unreadable one raises ValueError."""
    root = Path(root)
    raw: dict[str, Any] = {}
    cfg_file = root / ".verify" / "config.yaml"
    from .snapshot import read_text_at

    try:
        text = read_text_at(root, ".verify/config.yaml", rev)
    except OSError as exc:
        raise ValueError(f"{cfg_file}: cannot read ({safe_text(exc, EXC_TEXT)})") from exc
    if text is not None:
        raw = yaml_mapping(text, str(cfg_file))

    try:
        values: dict[str, Any] = _detect(root, rev)
    except OSError as exc:
        raise ValueError(f"cannot read project files for auto-detection ({safe_text(exc, EXC_TEXT)})") from exc

    # Explicit null is an error except for keys documented as nullable.
    for key, val in raw.items():
        if val is None and key not in NULLABLE_KEYS:
            raise ValueError(f"{safe_text(key)} in .verify/config.yaml must not be null")
    for section in ("mutation", "codex"):
        sub = raw.get(section)
        if section in raw and not isinstance(sub, dict):
            raise ValueError(f"{section} in .verify/config.yaml must be a mapping: {safe_repr(sub)}")
        for key, val in (sub or {}).items():
            if val is None and f"{section}.{key}" not in NULLABLE_KEYS:
                raise ValueError(f"{section}.{safe_text(key)} in .verify/config.yaml must not be null")

    if "test_command" in raw:
        values["test_command"] = _as_cmd(raw["test_command"]) or []
    if "junit_path" in raw:
        values["junit_path"] = _as_junit_path(raw["junit_path"])
    if "install_command" in raw:
        values["install_command"] = _as_cmd(raw["install_command"])
    for key in ("test_globs", "impl_globs", "ignore"):
        if key in raw:
            values[key] = _as_str_list(raw[key])
    if "lint_commands" in raw:
        lints = raw["lint_commands"]
        if not isinstance(lints, list) or any(c is None for c in lints):
            raise ValueError(f"lint_commands in .verify/config.yaml must be a list of commands: {safe_repr(lints)}")
        values["lint_commands"] = [_as_cmd(c) for c in lints]

    mutation = raw.get("mutation")
    if isinstance(mutation, dict) and "threshold" in mutation:
        values["mutation_threshold"] = _as_threshold(mutation["threshold"])
    if isinstance(mutation, dict) and "max_mutants" in mutation:
        values["mutation_max_mutants"] = _as_max_mutants(mutation["max_mutants"])
    if "mutation_threshold" in raw:
        values["mutation_threshold"] = _as_threshold(raw["mutation_threshold"])

    codex = raw.get("codex")
    if isinstance(codex, dict) and "model" in codex:
        values["codex_model"] = codex["model"]
    if isinstance(codex, dict) and "max_rounds" in codex:
        values["review_max_rounds"] = _as_max_rounds(codex["max_rounds"])
    if isinstance(codex, dict) and "block_on_test_gaps" in codex:
        flag = codex["block_on_test_gaps"]
        if not isinstance(flag, bool):  # null included: only an absent key means the default
            raise ValueError(f"codex.block_on_test_gaps in .verify/config.yaml must be true or false: {safe_repr(flag)}")
        values["review_block_on_test_gaps"] = flag
    if isinstance(codex, dict) and "block_on_hardening" in codex:
        flag = codex["block_on_hardening"]
        if not isinstance(flag, bool):  # null included: only an absent key means the default
            raise ValueError(f"codex.block_on_hardening in .verify/config.yaml must be true or false: {safe_repr(flag)}")
        values["review_block_on_hardening"] = flag
    if "codex_model" in raw:
        values["codex_model"] = raw["codex_model"]
    if values.get("codex_model") is not None:
        values["codex_model"] = str(values["codex_model"])

    return VerifyConfig(**values)
