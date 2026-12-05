"""SDD specs: `specs/<feature>.md` with frontmatter and `- [AC-<feature>-<n>]` lines."""
from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .config import match_any, safe_repr, safe_text, source_lines, yaml_mapping

FEATURE_RE = r"[a-z0-9]+(?:-[a-z0-9]+)*"

_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)
_AC_LINE_RE = re.compile(rf"^\s*[-*]\s+\[(AC-{FEATURE_RE}-\d+)\]\s*(.*?)\s*$")
_LEGACY_RE = re.compile(r"\s*\(legacy\)\s*$", re.I)


def legacy_marked(text: str) -> bool:
    """True when `text` ends with the legacy marker `(legacy)` (any case,
    spaces before or after): the one predicate the parser uses to make an AC
    legacy and spec import uses to refuse texts and titles (AC-130)."""
    return bool(_LEGACY_RE.search(text))


_TITLE_RE = re.compile(r"#\s+(.*?)\s*")

# `AC-x-n` (feature segments joined by '-') and `ac_x_n` (joined by '_').
# Lazy feature + "not followed by alnum" picks the first number that ends a token.
_AC_DASH_RE = re.compile(r"(?<![A-Za-z0-9])[Aa][Cc]-([a-z0-9]+(?:-[a-z0-9]+)*?)-(\d+)(?![A-Za-z0-9])")
_AC_UNDERSCORE_RE = re.compile(r"(?<![A-Za-z0-9])[Aa][Cc]_([a-z0-9]+(?:_[a-z0-9]+)*?)_(\d+)(?![A-Za-z0-9])")


@dataclass
class AC:
    id: str
    text: str
    legacy: bool = False


@dataclass
class Spec:
    feature: str
    paths: list[str] = field(default_factory=list)
    acs: list[AC] = field(default_factory=list)
    file: Path = Path()
    title: str = ""  # the first `# ` heading of the body (AC-130)

    @property
    def baseline(self) -> bool:
        """`paths: []` (e.g. init's `specs/legacy.md`): a baseline that is
        reported in status but never gates stop / pre-commit / CI."""
        return not self.paths


# Legacy AC test token: `tests/x.py` (whole file), `tests/x.py::test_name` or
# `tests/x.py::Class::test_name` (one JUnit case).
_CASE_SUFFIX = r"((?:::[A-Za-z_][\w\[\]-]*)*)"
_LEGACY_TOKEN_RE = re.compile(r"`?([\w./-]+\.[A-Za-z0-9]+)" + _CASE_SUFFIX + "`?")
_PLAIN_NAME_RE = re.compile(r"[\w./-]+\.[A-Za-z0-9]+")
# A name the plain token cannot carry (line breaks, backticks, spaces, edge
# whitespace, ...) is written as a JSON string inside backticks:
# `"tests/test_a\nb.py"` -- ASCII-only, so it stays on one AC line (AC-129).
_LEGACY_JSON_TOKEN_RE = re.compile(r'`("(?:[^"\\\x00-\x1f\x7f-\uffff]|\\.)*")' + _CASE_SUFFIX + "`")


def legacy_token(path: str) -> str:
    """The AC-line token for a legacy test file: the plain name when the plain
    token parses back to exactly it, otherwise a JSON string (AC-129)."""
    if _PLAIN_NAME_RE.fullmatch(path) and path.isascii():
        return path
    return json.dumps(path, ensure_ascii=True)


@dataclass(frozen=True)
class LegacyTarget:
    path: str
    cls: str | None = None
    name: str | None = None


def legacy_target(ac: AC) -> LegacyTarget | None:
    """The test file (and optionally the single case) a legacy AC names."""
    if not ac.legacy:
        return None
    m = _LEGACY_JSON_TOKEN_RE.search(ac.text)
    if m:
        try:
            name = json.loads(m.group(1))
        except ValueError:
            return None
        if not isinstance(name, str):  # pragma: no cover - the token is a JSON string by its regex
            return None
    else:
        m = _LEGACY_TOKEN_RE.search(ac.text)
        if not m:
            return None
        name = m.group(1)
    parts = [p for p in m.group(2).split("::") if p]
    if len(parts) >= 2:
        return LegacyTarget(name, ".".join(parts[:-1]), parts[-1])
    if len(parts) == 1:
        return LegacyTarget(name, None, parts[0])
    return LegacyTarget(name)


def normalize_ac(s: str) -> str | None:
    """Find the first `AC-x-n` / `ac_x_n` in `s` and return it as `AC-x-n`."""
    if not s:
        return None
    best: tuple[int, str] | None = None
    for rx, sep in ((_AC_DASH_RE, "-"), (_AC_UNDERSCORE_RE, "_")):
        m = rx.search(s)
        if m and (best is None or m.start() < best[0]):
            feature = m.group(1).replace(sep, "-")
            best = (m.start(), f"AC-{feature}-{m.group(2)}")
    return best[1] if best else None


def _parse_spec(path: Path, text: str | None = None) -> Spec:
    if text is None:
        text = path.read_text(encoding="utf-8")
    meta: dict = {}
    body = text
    m = _FRONTMATTER_RE.match(text)
    if m:
        meta = yaml_mapping(m.group(1), f"{safe_text(path)} frontmatter")
        body = text[m.end():]

    if "feature" in meta and (type(meta["feature"]) is not str or not meta["feature"]):
        raise ValueError(f"{safe_text(path)}: feature must be a non-empty string: {safe_repr(meta['feature'])}")
    feature = meta.get("feature") or path.stem
    if not re.fullmatch(FEATURE_RE, feature):
        raise ValueError(f"{safe_text(path)}: invalid feature name {safe_repr(feature)} (allowed: [a-z0-9-]+)")
    # Absent or an explicit [] = a baseline; any other falsy or non-list value
    # (null, false, 0, '', a mapping, non-string items) is an error -- a typo
    # must never turn a gated feature into a baseline (AC-126).
    raw_paths = meta.get("paths", [])
    if type(raw_paths) is str and raw_paths:
        raw_paths = [raw_paths]
    if type(raw_paths) is not list or any(type(p) is not str or not p for p in raw_paths):
        raise ValueError(f"{safe_text(path)}: paths must be a list of non-empty strings: {safe_repr(raw_paths)}")
    paths = list(raw_paths)

    acs: list[AC] = []
    title = ""
    for line in source_lines(body):
        tm = None if title else _TITLE_RE.fullmatch(line)
        if tm:
            title = tm.group(1)
        lm = _AC_LINE_RE.match(line)
        if not lm:
            continue
        desc = lm.group(2)
        legacy = legacy_marked(desc)
        if legacy:
            desc = _LEGACY_RE.sub("", desc)
        acs.append(AC(id=lm.group(1), text=desc, legacy=legacy))
    return Spec(feature=feature, paths=paths, acs=acs, file=path, title=title)


def load_specs(root: Path, rev: str | None = None) -> list[Spec]:
    """Parse every `specs/*.md`, sorted by file name: from the working tree
    (`rev=None`), the index (`rev=""`, what pre-commit gates) or a tree-ish
    (CI gates HEAD). Only a missing `specs/` means "no specs": an unreadable
    directory or spec file raises (OSError), never reads as empty."""
    root = Path(root)
    if rev is not None:
        from .snapshot import list_files_at, read_text_at

        out = []
        for rel in list_files_at(root, "specs", rev):
            text = read_text_at(root, rel, rev) if rel.endswith(".md") else None
            if text is not None:
                out.append(_parse_spec(root / rel, text))
        return out
    spec_dir = root / "specs"
    try:
        names = sorted(os.listdir(spec_dir))
    except FileNotFoundError:
        return []  # NotADirectoryError and every other OSError propagate
    out = []
    for name in names:
        if not name.endswith(".md"):
            continue
        path = spec_dir / name
        if not stat.S_ISREG(path.stat().st_mode):  # stat errors propagate
            continue
        out.append(_parse_spec(path))
    return out


def features_for_path(specs: list[Spec], relpath: str) -> list[str]:
    """Features whose `paths` globs cover `relpath` (in spec order, unique)."""
    out: list[str] = []
    for spec in specs:
        if spec.feature in out:
            continue
        for p in spec.paths:
            # A plain directory name (no glob chars) covers everything below it.
            pats = [p]
            if not any(ch in p for ch in "*?[") and not p.endswith("/"):
                pats.append(p.rstrip("/") + "/**")
            if match_any(relpath, pats):
                out.append(spec.feature)
                break
    return out
