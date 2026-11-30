"""SDD specs: `specs/<feature>.md` with frontmatter and `- [AC-<feature>-<n>]` lines."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .config import match_any

FEATURE_RE = r"[a-z0-9]+(?:-[a-z0-9]+)*"

_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)
_AC_LINE_RE = re.compile(rf"^\s*[-*]\s+\[(AC-{FEATURE_RE}-\d+)\]\s*(.*?)\s*$")
_LEGACY_RE = re.compile(r"\s*\(legacy\)\s*$", re.I)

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


def _parse_spec(path: Path) -> Spec:
    text = path.read_text(encoding="utf-8")
    meta: dict = {}
    body = text
    m = _FRONTMATTER_RE.match(text)
    if m:
        loaded = yaml.safe_load(m.group(1)) or {}
        if not isinstance(loaded, dict):
            raise ValueError(f"{path}: frontmatter must be a mapping")
        meta = loaded
        body = text[m.end():]

    feature = str(meta.get("feature") or path.stem)
    if not re.fullmatch(FEATURE_RE, feature):
        raise ValueError(f"{path}: invalid feature name {feature!r} (allowed: [a-z0-9-]+)")
    raw_paths = meta.get("paths") or []
    if isinstance(raw_paths, str):
        raw_paths = [raw_paths]
    paths = [str(p) for p in raw_paths]

    acs: list[AC] = []
    for line in body.splitlines():
        lm = _AC_LINE_RE.match(line)
        if not lm:
            continue
        desc = lm.group(2)
        legacy = bool(_LEGACY_RE.search(desc))
        if legacy:
            desc = _LEGACY_RE.sub("", desc)
        acs.append(AC(id=lm.group(1), text=desc, legacy=legacy))
    return Spec(feature=feature, paths=paths, acs=acs, file=path)


def load_specs(root: Path) -> list[Spec]:
    """Parse every `specs/*.md` under `root`, sorted by file name."""
    spec_dir = Path(root) / "specs"
    if not spec_dir.is_dir():
        return []
    return [_parse_spec(p) for p in sorted(spec_dir.glob("*.md")) if p.is_file()]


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
