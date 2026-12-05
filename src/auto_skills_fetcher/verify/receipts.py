"""Hash-chained verification receipts and per-feature status.

Storage
-------
`.verify/receipts/<feature>.jsonl`, one JSON object per line::

    {"seq": int, "ts": str, "kind": str, "data": dict, "prev": str, "hash": str}

* `seq` starts at 1 and increases by 1 per line.
* `ts` is an ISO-8601 UTC timestamp.
* `prev` is the previous line's `hash` (`"0" * 64` for the first line).
* `hash = sha256(canonical_json(entry without "hash"))`, where canonical JSON
  is `json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False)`.

Only `append_entry` in this module writes receipts (G7). MCP tools and the CLI
must never write here directly.

Entry kinds and their `data` fields
-----------------------------------
`append_entry` rejects an entry whose `data` lacks any field listed below
(extra fields are allowed and kept). AC ids are `AC-<feature>-<n>`; this
module re-normalizes them with `spec.normalize_ac` anyway.

A JUnit *case* is ``{"name": str, "classname": str, "status": str,
"ac_ids": [str]}`` where `status` is one of `"passed"`, `"failed"`,
`"error"`, `"skipped"`.

`red` -- the system ran the AC tests and they failed (as required)::

    ac_ids:          [str]   ACs this red run is evidence for
    test_files_hash: str     hashing.files_hash over the test files
    impl_hash:       str     hash over the implementation (non-test) files
    snapshot:        str     snapshot commit the clean worktree was built from
    log_sha256:      str     SHA-256 of the run log in .verify/logs/
    cases:           [case]

`green` -- the system ran the tests and they passed::

    cases:           [case]
    test_files_hash: str     must equal the red entry's value for each AC
    tree_hash:       str     hashing.tree_hash at the time of the run
    snapshot:        str
    log_sha256:      str

`mutation` -- mutation testing result::

    score:       float | None   killed / total in [0, 1]; None if nothing ran
    total:       int
    killed:      int
    survived:    int
    unsupported: [str]          files skipped because the language is unsupported
    tree_hash:   str
    (extra) excluded / excluded_mutants: `# verify: no-mutate` sites skipped

`selfcheck` -- the deterministic self-check (spec §5.5)::

    ok:        bool
    items:     [{"name": str, "ok": bool, "detail": str}]
    tree_hash: str

`review` -- one Codex review round::

    verdict:      "pass" | "blocked"
    blocking:     [any]   non-empty means blocked, whatever `verdict` says
    non_blocking: [any]
    round:        int
    tree_hash:    str

`claim` -- the system reproduced an agent claim for one AC::

    ac_id:      str
    kind:       str     "test" | "command" | "http" | "ui" | "artifact"
    ok:         bool
    detail:     str
    log_sha256: str

`override` -- verifier/user decision about tampering::

    tampered: bool   True: a spot re-check disagreed with the receipts
    reason:   str

`ruling` -- user-only decision from `verify grant-round` (TTY + code)::

    action:        str   "grant-round": one more Codex review round
    reason:        str
    rounds_before: int   review rounds used when the round was granted
    Each `grant-round` since the last passing review adds one allowed Codex
    review round (`ruling.review_rounds`); never affects AC states or `green`.

Status rules (`compute_status`)
-------------------------------
Per AC, first match wins:

1. Broken chain, or the latest `override` has `tampered: True` -> `tampered`.
2. Latest `review` has non-empty `blocking` -> `review-blocked` (all ACs).
3. No case in any red/green entry maps to the AC -> `no-test`.
4. Non-legacy AC with no red entry listing it in `ac_ids`, or the latest such
   red's `test_files_hash` differs from the latest green's -> `no-red`.
5. No green entry, the latest green has no case for the AC, any of its cases
   there is not `passed`, or the latest claim for the AC has `ok: False`
   -> `fail`.
6. Otherwise `pass`.

The feature is green only if every AC is `pass`, the latest selfcheck is ok,
the latest mutation score is >= threshold, the latest review passed, and the
latest green/mutation/selfcheck/review entries all carry `current_tree_hash`.

`tree_hash` (all kinds) is the *per-feature* hash `hashing.feature_hash`:
the feature's `paths` files, the test files holding its recorded cases, and
`.verify/config.yaml` -- so an unrelated edit does not stale the feature.
A spec with `paths: []` is a baseline (`FeatureStatus.baseline`): reported,
but it never gates stop / pre-commit / CI.
Every unmet condition adds one Traditional Chinese line to `gaps`.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Literal

from .config import EXC_TEXT, safe_repr, safe_text
from .boundary import RECEIPT_STRING, STATUS_ITEM, bound, bound_limit, json_equal, storable
from .spec import FEATURE_RE, Spec, normalize_ac

try:  # POSIX advisory lock so concurrent appends cannot fork the chain.
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

GENESIS = "0" * 64

KINDS: dict[str, tuple[str, ...]] = {
    "red": ("ac_ids", "test_files_hash", "impl_hash", "snapshot", "log_sha256", "cases"),
    "green": ("cases", "test_files_hash", "tree_hash", "snapshot", "log_sha256"),
    "mutation": ("score", "total", "killed", "survived", "unsupported", "tree_hash"),
    "selfcheck": ("ok", "items", "tree_hash"),
    "review": ("verdict", "blocking", "non_blocking", "round", "tree_hash"),
    "claim": ("ac_id", "kind", "ok", "detail", "log_sha256"),
    "override": ("tampered", "reason"),
    "ruling": ("action", "reason", "rounds_before"),
}

ACState = Literal["pass", "fail", "no-test", "no-red", "tampered", "review-blocked"]


class BoundedItems(list):
    """A list of message strings, each capped at STATUS_ITEM on insertion."""

    def __init__(self, items: Any = ()) -> None:
        super().__init__(bound_limit(i, STATUS_ITEM) for i in items)

    def append(self, item: Any) -> None:
        super().append(bound_limit(item, STATUS_ITEM))

    def extend(self, items: Any) -> None:
        super().extend(bound_limit(i, STATUS_ITEM) for i in items)

    def insert(self, index: Any, item: Any) -> None:
        super().insert(index, bound_limit(item, STATUS_ITEM))

    def __setitem__(self, index: Any, item: Any) -> None:
        if isinstance(index, slice):
            super().__setitem__(index, [bound_limit(i, STATUS_ITEM) for i in item])
        else:
            super().__setitem__(index, bound_limit(item, STATUS_ITEM))

    def __iadd__(self, items: Any) -> "BoundedItems":
        self.extend(items)
        return self


@dataclass
class FeatureStatus:
    feature: str
    acs: dict[str, ACState] = field(default_factory=dict)
    green: bool = False
    gaps: list[str] = field(default_factory=lambda: BoundedItems())
    tree_hash: str | None = None
    mutation_score: float | None = None
    review: str | None = None  # "pass" | "blocked" | "missing"
    baseline: bool = False  # spec `paths: []`: shown, never gates stop/precommit/ci
    # Latest review's `test-gap` findings: recorded, shown, never blocking.
    test_gaps: int = 0
    # Latest review's `hardening` findings: recorded, shown, never blocking (by default).
    hardening: int = 0
    # One short label per unmet condition (no per-AC listing), e.g.
    # "Codex 審查擋下 3 項", "需重跑：綠燈、突變": the compact stop-gate line.
    summary: list[str] = field(default_factory=lambda: BoundedItems())

    def __setattr__(self, name: str, value: Any) -> None:
        # gaps / summary are bounded wherever they are built or replaced, so
        # every return path of compute_status (early ones included) is covered.
        if name in ("gaps", "summary") and not isinstance(value, BoundedItems):
            value = BoundedItems(value)
        object.__setattr__(self, name, value)


# ---------------------------------------------------------------- chain


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def entry_hash(body: dict) -> str:
    """SHA-256 of the canonical JSON of an entry without its `hash` field."""
    body = {k: v for k, v in body.items() if k != "hash"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def _receipt_path(root: Path, feature: str) -> Path:
    if not isinstance(feature, str) or not re.fullmatch(FEATURE_RE, feature):
        raise ValueError(f"invalid feature name {safe_repr(feature)} (allowed: [a-z0-9-]+)")
    return Path(root) / ".verify" / "receipts" / (feature + ".jsonl")  # verbatim: a path, not display text (AC-128)


def _parse_text(text: str) -> list[dict]:
    """Parse every line; raises ValueError on any malformed line (including
    JSON nested too deeply to parse)."""
    out: list[dict] = []
    for line in text.split("\n"):  # never str.splitlines(): see config.source_lines
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except RecursionError:
            raise ValueError("receipt line is nested too deeply") from None
        if not isinstance(entry, dict):
            raise ValueError("receipt line is not an object")
        out.append(entry)
    return out


# ---------------------------------------------------------------- shape checks
# Every entry (and the `data` fields each kind requires) must have the types
# below; anything else is a malformed (tampered) receipt. Checked by both
# `append_entry` (never write one) and `_chain_ok` (never trust one).

_ENTRY_FIELDS = {"seq", "ts", "kind", "data", "prev", "hash"}
_HEX64_RE = re.compile(r"[0-9a-f]{64}")


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_str_list(v: Any) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def _is_cases(v: Any) -> bool:
    return isinstance(v, list) and all(
        isinstance(c, dict) and isinstance(c.get("status"), str) and _is_str_list(c.get("ac_ids", []))
        and isinstance(c.get("name", ""), str) and isinstance(c.get("classname", ""), str)
        and ("file" not in c or isinstance(c["file"], str))
        for c in v
    )


def _is_score(v: Any) -> bool:
    """None, or a number in [0, 1]. Type first; ints are compared exactly
    (`math.isfinite(10**400)` would raise OverflowError)."""
    if v is None:
        return True
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    if isinstance(v, int):
        return 0 <= v <= 1
    return math.isfinite(v) and 0 <= v <= 1


def _is_count(v: Any) -> bool:
    return _is_int(v) and v >= 0


_DATA_TYPES: dict[str, dict[str, Any]] = {
    "red": {"ac_ids": _is_str_list, "test_files_hash": str, "impl_hash": str, "snapshot": str,
            "log_sha256": str, "cases": _is_cases},
    "green": {"cases": _is_cases, "test_files_hash": str, "tree_hash": str, "snapshot": str, "log_sha256": str},
    "mutation": {"score": _is_score, "total": _is_count, "killed": _is_count, "survived": _is_count,
                 "unsupported": _is_str_list, "tree_hash": str},
    "selfcheck": {"ok": bool, "items": list, "tree_hash": str},
    "review": {"verdict": str, "blocking": list, "non_blocking": list, "round": _is_int, "tree_hash": str},
    "claim": {"ac_id": str, "kind": str, "ok": bool, "detail": str, "log_sha256": str},
    "override": {"tampered": bool, "reason": str},
    "ruling": {"action": str, "reason": str, "rounds_before": _is_count},
}


# Fields re-run or compared by `verify check` / selfcheck: never truncated.
REPLAYED_FIELDS: dict[str, tuple[str, ...]] = {
    "claim": ("claim", "ac_id", "kind"),
    "green": ("cases",),
    "red": ("cases", "ac_ids"),
}


def data_problems(kind: str, data: Any) -> list[str]:
    """Why `data` is not a well-formed `kind` entry ([] when it is)."""
    if not isinstance(kind, str) or kind not in KINDS:
        return [f"unknown receipt kind {safe_repr(kind)}"]
    if not isinstance(data, dict):
        return ["receipt data must be a dict"]
    out = [f"missing field {k}" for k in KINDS[kind] if k not in data]
    for k, want in _DATA_TYPES[kind].items():
        if k not in data:
            continue
        v = data[k]
        ok = (isinstance(v, want) and not (want is not bool and isinstance(v, bool))) if isinstance(want, type) \
            else want(v)
        if not ok:
            out.append(f"field {k} has the wrong type: {type(v).__name__}")
    if kind == "mutation" and not out and data["killed"] + data["survived"] > data["total"]:
        out.append("mutation killed + survived exceeds total")
    return out


def _entry_ok(e: Any, seq: int, prev: str) -> bool:
    if not isinstance(e, dict) or set(e) != _ENTRY_FIELDS:
        return False
    if not _is_int(e["seq"]) or e["seq"] != seq or not isinstance(e["ts"], str):
        return False
    if not isinstance(e["prev"], str) or e["prev"] != prev:
        return False
    if not isinstance(e["hash"], str) or not _HEX64_RE.fullmatch(e["hash"]):
        return False
    if data_problems(e["kind"], e["data"]):
        return False
    return e["hash"] == entry_hash(e)


def append_entry(root: Path, feature: str, kind: str, data: dict) -> dict:
    """Append one hash-chained entry and return it (the only receipt writer)."""
    path = _receipt_path(root, feature)
    if not isinstance(kind, str) or kind not in KINDS:
        raise ValueError(f"unknown receipt kind {safe_repr(kind)}; allowed: {', '.join(KINDS)}")
    if not isinstance(data, dict):
        raise ValueError("receipt data must be a dict")
    missing = [k for k in KINDS[kind] if k not in data]
    if missing:
        raise ValueError(f"{safe_text(kind)} entry missing fields: {', '.join(missing)}")
    # Replayed evidence (claim specs, test case names, AC ids) is stored
    # exactly as given or not at all -- checked BEFORE the JSON round trip,
    # which would itself rewrite e.g. non-string keys (AC-121).
    for name in REPLAYED_FIELDS.get(kind, ()):
        why = storable(data[name]) if name in data else None
        if why:
            raise ValueError(f"{safe_text(kind)} entry field {safe_text(name)} cannot be stored faithfully ({safe_text(why)})")
    original = {name: data[name] for name in REPLAYED_FIELDS.get(kind, ()) if name in data}
    # Round-trip through JSON so the stored and hashed forms are identical.
    try:
        data = json.loads(canonical_json(data))
    except (TypeError, RecursionError, ValueError) as exc:
        raise ValueError(f"{safe_text(kind)} entry data is not JSON-serializable: {safe_text(exc, EXC_TEXT)}") from None
    replayed = {name: data[name] for name in REPLAYED_FIELDS.get(kind, ()) if name in data}
    # Final guard: what will be stored equals what was passed in, type-strictly.
    for name, value in replayed.items():
        if not json_equal(value, original[name]):
            raise ValueError(f"{safe_text(kind)} entry field {safe_text(name)} would not be stored exactly as given")
    # Display-only fields are bounded (AC-115); replayed ones are stored as is.
    data = {**bound({k: v for k, v in data.items() if k not in replayed}, RECEIPT_STRING[0]), **replayed}
    problems = data_problems(kind, data)
    if problems:
        raise ValueError(f"{safe_text(kind)} entry is malformed: {'; '.join(problems)}")

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.seek(0)
            prev, seq = GENESIS, 1
            lines = [ln for ln in fh.read().split("\n") if ln.strip()]
            if lines:
                try:
                    last = json.loads(lines[-1])
                    prev = str(last.get("hash", GENESIS))
                    seq = int(last.get("seq", len(lines))) + 1
                except (ValueError, TypeError, AttributeError):
                    # Corrupt tail: keep appending; verify_chain stays False.
                    prev, seq = GENESIS, len(lines) + 1
            entry: dict[str, Any] = {
                "seq": seq,
                "ts": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                "kind": kind,
                "data": data,
                "prev": prev,
            }
            entry["hash"] = entry_hash(entry)
            fh.seek(0, os.SEEK_END)
            fh.write(canonical_json(entry) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    return entry


def read_entries(root: Path, feature: str, rev: str | None = None) -> list[dict]:
    """All entries in file order, from the working tree (`rev=None`), the
    index (`rev=""`) or a tree-ish. [] only when the receipt file does not
    exist there: any other read failure (e.g. PermissionError) raises OSError
    -- an unreadable receipt file is never an empty one.

    Raises ValueError if a line is not valid JSON (use `verify_chain` to test).
    """
    path = _receipt_path(root, feature)
    from .snapshot import read_text_at

    text = read_text_at(Path(root), path.relative_to(Path(root)).as_posix(), rev)
    return [] if text is None else _parse_text(text)


def _chain_ok(entries: Any) -> bool:
    """Every entry well-formed (`_entry_ok`), `seq` 1..n, `prev` links and
    hashes match. Never raises: any malformed structure is False."""
    try:
        if not isinstance(entries, list):
            return False
        prev = GENESIS
        for i, e in enumerate(entries, start=1):
            if not _entry_ok(e, i, prev):
                return False
            prev = e["hash"]
        return True
    except (TypeError, ValueError, AttributeError, KeyError, RecursionError, OverflowError):
        return False


def verify_chain(root: Path, feature: str, rev: str | None = None) -> bool:
    """True iff every line parses, every entry is well-formed, `seq` runs
    1..n, `prev` links and hashes match. Never raises for bad content; an
    unreadable file (OSError) is False too.

    A missing receipt file is an empty (valid) chain. Note: dropping trailing
    lines cannot be detected from the file alone.
    """
    try:
        entries = read_entries(root, feature, rev)
    except (ValueError, OSError, RecursionError):
        return False
    return _chain_ok(entries)


def read_verified_entries(root: Path, feature: str, rev: str | None = None) -> list[dict]:
    """`read_entries`, but only from an intact, well-formed hash chain: raises
    ValueError when the chain is broken or malformed (an edited entry that
    still parses), OSError when the file cannot be read, so nothing derived
    from receipts (e.g. Codex review rounds) trusts a tampered file."""
    entries = read_entries(root, feature, rev)
    if not _chain_ok(entries):
        raise ValueError("收據雜湊鏈不完整或格式錯誤（已遭修改）")
    return entries


# ---------------------------------------------------------------- feature lock

LOCKS_DIR = ".verify/logs/locks"  # under logs/: git-ignored and never snapshotted


class LockBusy(RuntimeError):
    """Another verify process holds the feature's lock."""


@contextmanager
def feature_lock(root: Path, feature: str) -> Iterator[None]:
    """Exclusive, non-blocking per-feature lock (POSIX `flock` on
    `.verify/logs/locks/<feature>.lock`) serializing read-check-append
    sequences on a feature's receipts, e.g. a review round's eligibility check
    through its `review` append, or a grant-round re-check through its
    `ruling` append. Raises `LockBusy` at once when it is held elsewhere."""
    _receipt_path(root, feature)  # validates the feature name
    d = Path(root) / LOCKS_DIR
    d.mkdir(parents=True, exist_ok=True)
    with open(d / f"{feature}.lock", "a+", encoding="utf-8") as fh:
        if fcntl is not None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise LockBusy(f"{safe_text(feature)} 的收據正被另一個 verify 程序使用") from None
        yield  # closing the file releases the lock


# ---------------------------------------------------------------- status


def _latest(entries: list[dict], kind: str) -> dict | None:
    for e in reversed(entries):
        if e.get("kind") == kind:
            return e.get("data") or {}
    return None


def _norm_ids(ids: Any) -> set[str]:
    out: set[str] = set()
    for raw in ids or []:
        n = normalize_ac(str(raw))
        if n:
            out.add(n)
    return out


def _cases_for(data: dict | None, ac_id: str) -> list[dict]:
    if not data:
        return []
    return [c for c in data.get("cases") or [] if isinstance(c, dict) and ac_id in _norm_ids(c.get("ac_ids"))]


def _review_state(review: dict | None) -> str:
    if review is None:
        return "missing"
    if review.get("blocking") or review.get("verdict") != "pass":
        return "blocked"
    return "pass"


def status_notes(st: FeatureStatus) -> list[str]:
    """Recorded, non-blocking review notes, one short phrase each."""
    notes = []
    if getattr(st, "test_gaps", 0):
        notes.append(f"測試可加強 {st.test_gaps} 項，不阻擋")
    if getattr(st, "hardening", 0):
        notes.append(f"強韌度可加強 {st.hardening} 項，不阻擋")
    return notes


def _repo_files(root: Path, rev: str | None) -> set[str]:
    """Repo files of the version being gated: the working tree (`rev=None`),
    the index (`rev=""`) or a tree-ish. Empty when they cannot be listed --
    then no case is located and the feature fails closed (AC-132)."""
    from .hashing import _git_files, _norm, git_listing

    try:
        files = _git_files(root) if rev is None else list(git_listing(root, None if rev == "" else rev))
    except (OSError, RuntimeError, ValueError):
        return set()
    return {_norm(f) for f in files}


def compute_status(
    root: Path, spec: Spec, current_tree_hash: str, threshold: float = 0.8, *, rev: str | None = None,
) -> FeatureStatus:
    """Status from the receipts in the working tree (`rev=None`), the index
    (`rev=""`, pre-commit) or a tree-ish (CI: HEAD)."""
    feature = spec.feature
    ac_ids = [ac.id for ac in spec.acs]
    status = FeatureStatus(feature=feature, baseline=not spec.paths)

    try:
        entries = read_verified_entries(root, feature, rev)
    except (OSError, ValueError, RecursionError) as exc:
        status.acs = {a: "tampered" for a in ac_ids}
        status.summary.append("收據遭竄改或無法讀取")
        if isinstance(exc, OSError):
            status.gaps.append(f"收據無法讀取（{safe_text(exc, EXC_TEXT)}）；所有 AC 視為 tampered")
        else:
            status.gaps.append("收據雜湊鏈不完整或格式錯誤，可能遭到竄改；所有 AC 視為 tampered")
        return status
    reds = [e["data"] for e in entries if e["kind"] == "red"]
    greens = [e["data"] for e in entries if e["kind"] == "green"]
    green = greens[-1] if greens else None
    mutation = _latest(entries, "mutation")
    selfcheck = _latest(entries, "selfcheck")
    review = _latest(entries, "review")
    override = _latest(entries, "override")

    status.tree_hash = green.get("tree_hash") if green else None
    # A score over zero evaluated mutants (old receipts said 1.0) is no score.
    if mutation is not None and isinstance(mutation.get("score"), (int, float)) and mutation.get("total"):
        status.mutation_score = float(mutation["score"])
    status.review = _review_state(review)

    latest_claim: dict[str, dict] = {}
    for e in entries:
        if e["kind"] == "claim":
            cid = normalize_ac(str(e["data"].get("ac_id", "")))
            if cid:
                latest_claim[cid] = e["data"]

    tampered = bool(override and override.get("tampered") is True)
    blocked = bool(review and review.get("blocking"))
    files: set[str] | None = None

    def repo_files() -> set[str]:
        nonlocal files
        if files is None:
            files = _repo_files(root, rev)
        return files

    def in_target(ac: Any, cases: list[dict]) -> list[dict]:
        """A legacy AC's cases that live in its named test file (shared
        identity, AC-135); every case for an AC without a legacy target."""
        from .hashing import case_in_target
        from .spec import legacy_target

        target = legacy_target(ac)
        if target is None:
            return cases
        return [c for c in cases if case_in_target(target, c, repo_files())]

    def unlocated(ac: Any, cases: list[dict]) -> list[dict]:
        """Cases whose test file is not among the repo files at `rev`. (A
        legacy AC's cases already identify its named file, `in_target`.)"""
        from .hashing import resolve_case_file

        return [c for c in cases if resolve_case_file(c, repo_files()) is None]

    for ac in spec.acs:
        aid = ac.id
        if tampered:
            state: ACState = "tampered"
        elif blocked:
            state = "review-blocked"
        elif not any(_cases_for(d, aid) for d in reds + greens):
            state = "no-test"
            status.gaps.append(f"{safe_text(aid)}：沒有任何測試對應這條 AC")
        else:
            red = next((r for r in reversed(reds) if aid in _norm_ids(r.get("ac_ids"))), None)
            if not ac.legacy and red is None:
                state = "no-red"
                status.gaps.append(f"{safe_text(aid)}：沒有紅燈紀錄，無法證明測試曾經失敗")
            elif not ac.legacy and green is not None and red.get("test_files_hash") != green.get("test_files_hash"):
                state = "no-red"
                status.gaps.append(f"{safe_text(aid)}：測試檔在紅燈後被修改，需要重新走紅燈")
            else:
                cases = in_target(ac, _cases_for(green, aid))
                claim = latest_claim.get(aid)
                if green is None:
                    state = "fail"
                    status.gaps.append(f"{safe_text(aid)}：還沒有綠燈紀錄")
                elif not cases:
                    state = "fail"
                    status.gaps.append(f"{safe_text(aid)}：最新的綠燈紀錄中沒有這條 AC 的測試")
                elif any(c.get("status") != "passed" for c in cases):
                    state = "fail"
                    bad = ", ".join(str(c.get("name")) for c in cases if c.get("status") != "passed")
                    status.gaps.append(f"{safe_text(aid)}：最新綠燈紀錄中有測試未通過（{bad}）")
                elif unlocated(ac, cases):
                    # The case's test file is not part of the feature hash, so
                    # editing it would go unnoticed: fail closed (AC-132).
                    state = "fail"
                    names = ", ".join(safe_text(c.get("name")) for c in unlocated(ac, cases))
                    status.gaps.append(f"{safe_text(aid)}：找不到測試 {names} 所在的測試檔（沒有可用的 file，"
                                       "classname 也無法唯一對到受檢版本中的一個檔案），測試檔內容沒有納入雜湊，不能算通過")
                elif claim is not None and claim.get("ok") is not True:
                    state = "fail"
                    status.gaps.append(f"{safe_text(aid)}：系統重現主張失敗（{safe_text(claim.get('kind'))}）")
                else:
                    state = "pass"
        status.acs[aid] = state

    if review is not None:
        findings = list(review.get("blocking") or []) + list(review.get("non_blocking") or [])
        status.test_gaps = sum(1 for i in findings if isinstance(i, dict) and i.get("kind") == "test-gap")
        status.hardening = sum(1 for i in findings if isinstance(i, dict) and i.get("kind") == "hardening")
    unmet = sum(1 for s in status.acs.values() if s in ("no-test", "no-red", "fail"))
    if tampered:
        reason = override.get("reason") or ""
        status.gaps.append(f"抽查重驗與收據不符，視為遭到竄改：{safe_text(reason)}".rstrip("："))
        status.summary.append("抽查重驗與收據不符（tampered）")
    if blocked:
        status.gaps.append(f"Codex 審查有 {len(review['blocking'])} 項阻擋問題未解決")
        status.summary.append(f"Codex 審查擋下 {len(review['blocking'])} 項")
    if unmet:
        status.summary.append(f"{unmet} 條 AC 未通過")

    # Feature-level conditions.
    def gap(text: str, short: str) -> None:
        status.gaps.append(text)
        status.summary.append(short)

    if not ac_ids:
        gap("規格中沒有任何 AC", "規格中沒有任何 AC")
    if selfcheck is None:
        gap("缺少自我檢查紀錄", "缺少自我檢查")
    elif selfcheck.get("ok") is not True:
        failed = [str(i.get("name")) for i in selfcheck.get("items") or [] if isinstance(i, dict) and not i.get("ok")]
        gap("自我檢查未通過" + (f"：{', '.join(failed)}" if failed else ""), "自我檢查未通過")

    if mutation is None:
        gap("缺少突變測試紀錄", "缺少突變測試")
    elif status.mutation_score is None:
        gap("突變測試沒有產生分數（可能是不支援的語言），不算通過", "突變測試沒有分數")
    elif status.mutation_score < threshold:
        gap(f"突變分數 {status.mutation_score:.0%} 低於門檻 {threshold:.0%}",
            f"突變分數 {status.mutation_score:.0%} 低於門檻 {threshold:.0%}")

    if review is None:
        gap("缺少 Codex 審查紀錄", "缺少 Codex 審查")
    elif status.review == "blocked" and not blocked:
        gap("Codex 審查未通過", "Codex 審查未通過")

    rerun: list[str] = []
    for label, short, data in (("綠燈", "綠燈", green), ("突變測試", "突變", mutation),
                               ("自我檢查", "自我檢查", selfcheck), ("Codex 審查", "Codex 審查", review)):
        if data is not None and data.get("tree_hash") != current_tree_hash:
            status.gaps.append(f"{label}紀錄的樹雜湊與目前程式碼不符，需要重新執行")
            rerun.append(short)
    if rerun:
        status.summary.append("需重跑：" + "、".join(rerun))

    status.green = bool(ac_ids) and all(s == "pass" for s in status.acs.values()) and not status.gaps
    return status
