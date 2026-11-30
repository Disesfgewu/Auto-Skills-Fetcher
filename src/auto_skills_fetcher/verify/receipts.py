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
Every unmet condition adds one Traditional Chinese line to `gaps`.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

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
}

ACState = Literal["pass", "fail", "no-test", "no-red", "tampered", "review-blocked"]


@dataclass
class FeatureStatus:
    feature: str
    acs: dict[str, ACState] = field(default_factory=dict)
    green: bool = False
    gaps: list[str] = field(default_factory=list)
    tree_hash: str | None = None
    mutation_score: float | None = None
    review: str | None = None  # "pass" | "blocked" | "missing"


# ---------------------------------------------------------------- chain


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def entry_hash(body: dict) -> str:
    """SHA-256 of the canonical JSON of an entry without its `hash` field."""
    body = {k: v for k, v in body.items() if k != "hash"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def _receipt_path(root: Path, feature: str) -> Path:
    if not isinstance(feature, str) or not re.fullmatch(FEATURE_RE, feature):
        raise ValueError(f"invalid feature name {feature!r} (allowed: [a-z0-9-]+)")
    return Path(root) / ".verify" / "receipts" / f"{feature}.jsonl"


def _parse_lines(path: Path) -> list[dict]:
    """Parse every line; raises ValueError on any malformed line."""
    out: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        if not isinstance(entry, dict):
            raise ValueError("receipt line is not an object")
        out.append(entry)
    return out


def append_entry(root: Path, feature: str, kind: str, data: dict) -> dict:
    """Append one hash-chained entry and return it (the only receipt writer)."""
    path = _receipt_path(root, feature)
    if kind not in KINDS:
        raise ValueError(f"unknown receipt kind {kind!r}; allowed: {', '.join(KINDS)}")
    if not isinstance(data, dict):
        raise ValueError("receipt data must be a dict")
    missing = [k for k in KINDS[kind] if k not in data]
    if missing:
        raise ValueError(f"{kind} entry missing fields: {', '.join(missing)}")
    # Round-trip through JSON so the stored and hashed forms are identical.
    data = json.loads(canonical_json(data))

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.seek(0)
            prev, seq = GENESIS, 1
            lines = [ln for ln in fh.read().splitlines() if ln.strip()]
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


def read_entries(root: Path, feature: str) -> list[dict]:
    """All entries in file order; [] if there is no receipt file.

    Raises ValueError if a line is not valid JSON (use `verify_chain` to test).
    """
    path = _receipt_path(root, feature)
    if not path.exists():
        return []
    return _parse_lines(path)


def verify_chain(root: Path, feature: str) -> bool:
    """True iff every line parses, `seq` runs 1..n, `prev` links and hashes match.

    A missing receipt file is an empty (valid) chain. Note: dropping trailing
    lines cannot be detected from the file alone.
    """
    try:
        entries = read_entries(root, feature)
    except (ValueError, OSError):
        return False
    prev = GENESIS
    for i, e in enumerate(entries, start=1):
        if set(e) != {"seq", "ts", "kind", "data", "prev", "hash"}:
            return False
        if e["seq"] != i or e["prev"] != prev or e["kind"] not in KINDS:
            return False
        if not isinstance(e["data"], dict) or e["hash"] != entry_hash(e):
            return False
        prev = e["hash"]
    return True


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


def compute_status(root: Path, spec: Spec, current_tree_hash: str, threshold: float = 0.8) -> FeatureStatus:
    feature = spec.feature
    ac_ids = [ac.id for ac in spec.acs]
    status = FeatureStatus(feature=feature)

    if not verify_chain(root, feature):
        status.acs = {a: "tampered" for a in ac_ids}
        status.gaps.append("收據雜湊鏈不完整，可能遭到竄改；所有 AC 視為 tampered")
        return status

    entries = read_entries(root, feature)
    reds = [e["data"] for e in entries if e["kind"] == "red"]
    greens = [e["data"] for e in entries if e["kind"] == "green"]
    green = greens[-1] if greens else None
    mutation = _latest(entries, "mutation")
    selfcheck = _latest(entries, "selfcheck")
    review = _latest(entries, "review")
    override = _latest(entries, "override")

    status.tree_hash = green.get("tree_hash") if green else None
    if mutation is not None and isinstance(mutation.get("score"), (int, float)):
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

    for ac in spec.acs:
        aid = ac.id
        if tampered:
            state: ACState = "tampered"
        elif blocked:
            state = "review-blocked"
        elif not any(_cases_for(d, aid) for d in reds + greens):
            state = "no-test"
            status.gaps.append(f"{aid}：沒有任何測試對應這條 AC")
        else:
            red = next((r for r in reversed(reds) if aid in _norm_ids(r.get("ac_ids"))), None)
            if not ac.legacy and red is None:
                state = "no-red"
                status.gaps.append(f"{aid}：沒有紅燈紀錄，無法證明測試曾經失敗")
            elif not ac.legacy and green is not None and red.get("test_files_hash") != green.get("test_files_hash"):
                state = "no-red"
                status.gaps.append(f"{aid}：測試檔在紅燈後被修改，需要重新走紅燈")
            else:
                cases = _cases_for(green, aid)
                claim = latest_claim.get(aid)
                if green is None:
                    state = "fail"
                    status.gaps.append(f"{aid}：還沒有綠燈紀錄")
                elif not cases:
                    state = "fail"
                    status.gaps.append(f"{aid}：最新的綠燈紀錄中沒有這條 AC 的測試")
                elif any(c.get("status") != "passed" for c in cases):
                    state = "fail"
                    bad = ", ".join(str(c.get("name")) for c in cases if c.get("status") != "passed")
                    status.gaps.append(f"{aid}：最新綠燈紀錄中有測試未通過（{bad}）")
                elif claim is not None and claim.get("ok") is not True:
                    state = "fail"
                    status.gaps.append(f"{aid}：系統重現主張失敗（{claim.get('kind')}）")
                else:
                    state = "pass"
        status.acs[aid] = state

    if tampered:
        reason = override.get("reason") or ""
        status.gaps.append(f"抽查重驗與收據不符，視為遭到竄改：{reason}".rstrip("："))
    if blocked:
        status.gaps.append(f"Codex 審查有 {len(review['blocking'])} 項阻擋問題未解決")

    # Feature-level conditions.
    if not ac_ids:
        status.gaps.append("規格中沒有任何 AC")
    if selfcheck is None:
        status.gaps.append("缺少自我檢查紀錄")
    elif selfcheck.get("ok") is not True:
        failed = [str(i.get("name")) for i in selfcheck.get("items") or [] if isinstance(i, dict) and not i.get("ok")]
        status.gaps.append("自我檢查未通過" + (f"：{', '.join(failed)}" if failed else ""))

    if mutation is None:
        status.gaps.append("缺少突變測試紀錄")
    elif status.mutation_score is None:
        status.gaps.append("突變測試沒有產生分數（可能是不支援的語言），不算通過")
    elif status.mutation_score < threshold:
        status.gaps.append(f"突變分數 {status.mutation_score:.0%} 低於門檻 {threshold:.0%}")

    if review is None:
        status.gaps.append("缺少 Codex 審查紀錄")
    elif status.review == "blocked" and not blocked:
        status.gaps.append("Codex 審查未通過")

    for label, data in (("綠燈", green), ("突變測試", mutation), ("自我檢查", selfcheck), ("Codex 審查", review)):
        if data is not None and data.get("tree_hash") != current_tree_hash:
            status.gaps.append(f"{label}紀錄的樹雜湊與目前程式碼不符，需要重新執行")

    status.green = bool(ac_ids) and all(s == "pass" for s in status.acs.values()) and not status.gaps
    return status
