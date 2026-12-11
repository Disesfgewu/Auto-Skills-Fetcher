"""User-only rulings: grant one more Codex review round after the cap.

Codex review rounds are unlimited by default; a cap exists only when
`.verify/config.yaml` sets `codex.max_rounds`. Review rounds live only in the
hash-chained receipts (single source of truth): since the feature's last
passing review (verdict pass, no blocking), rounds used = `review` entries,
rounds allowed = the cap + `ruling` entries with action `grant-round` (None
when there is no cap). `.verify/state.json` holds no round count.

Rounds are only derived from an intact hash chain (`read_verified_entries`):
an edited-but-parseable receipt file is refused, never counted.

`grant_round` refuses unless both stdin and stdout are terminals, then shows a
one-time confirmation code that must be typed back. Agent shells have no TTY,
so an agent cannot run this on the user's behalf. After the code is typed, the
receipts are re-read and re-verified under the feature lock (shared with
`engine.review`), eligibility is checked again, and the `ruling` append
happens in that same critical section, so two terminals cannot both grant. A
granted round is a single receipt append; it never marks anything as passing
(trust root stays re-execution).
"""
from __future__ import annotations

import secrets
import sys
from pathlib import Path
from typing import Callable, TextIO

from .config import load_config
from .receipts import LockBusy, append_entry, feature_lock, read_entries, read_verified_entries
from .spec import load_specs

_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I


def make_code() -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(6))


def _passing_review(data: dict) -> bool:
    return data.get("verdict") == "pass" and not data.get("blocking")


def rounds_from_entries(entries: list[dict], base: int | None) -> tuple[int, int | None]:
    """(used, allowed) review rounds since the last passing review. `base` is
    the configured cap; None means unlimited (allowed stays None)."""
    used, allowed = 0, base
    for e in entries:
        data = e.get("data")
        if not isinstance(data, dict):
            continue
        if e.get("kind") == "review":
            if _passing_review(data):
                used, allowed = 0, base
            else:
                used += 1
        elif e.get("kind") == "ruling" and data.get("action") == "grant-round" and allowed is not None:
            allowed += 1
    return used, allowed


def review_rounds(root: Path, feature: str, base: int | None) -> tuple[int, int | None]:
    """(used, allowed) for `feature` from its receipts; raises ValueError when
    the receipts cannot be read or their hash chain is broken (callers must
    refuse, not assume zero)."""
    return rounds_from_entries(read_verified_entries(Path(root), feature), base)


def _last_blocking(entries: list[dict]) -> list:
    for e in reversed(entries):
        if e.get("kind") == "review":
            return list(e["data"].get("blocking") or [])
    return []


def _ruling_recorded(root: Path, feature: str, entry: dict, start: int) -> bool:
    """Whether our `ruling` landed: any matching entry appended after the
    `start` entries that existed before the append (another process may have
    appended after ours before the error was handled)."""
    try:
        entries = read_entries(root, feature)
    except (OSError, ValueError):
        return False  # verify: no-mutate (None is falsy too: equivalent for the caller)
    return any(e.get("kind") == "ruling" and e.get("data") == entry for e in entries[start:])


def _fmt(item: object) -> str:
    if isinstance(item, dict):
        where = item.get("file") or ""
        return f"{item.get('issue', item)}" + (f"（{where}）" if where else "")
    return str(item)


def grant_round(
    root: Path,
    feature: str,
    *,
    reason: str,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    make_code: Callable[[], str] = make_code,
) -> int:
    """0 granted, 1 refused/declined, 2 not interactive or unknown feature."""
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    root = Path(root).resolve()
    if not (stdin.isatty() and stdout.isatty()):
        print("錯誤：grant-round 只能由使用者在互動式終端機執行（agent 無法代為裁決）", file=stdout)
        return 2
    if not any(s.feature == feature for s in load_specs(root)):
        print(f"錯誤：找不到 feature {feature!r} 的規格", file=stdout)
        return 2
    try:
        cap = load_config(root).review_max_rounds
    except ValueError as exc:
        print(f"錯誤：設定檔錯誤，拒絕裁決（{exc}）", file=stdout)
        return 1
    if cap is None:
        print(
            f"{feature}：沒有設定 Codex 審查輪數上限（.verify/config.yaml 的 codex.max_rounds），"
            "審查會自動進行到通過為止，不需要裁決",
            file=stdout,
        )
        return 1
    try:
        entries = read_verified_entries(root, feature)
    except (OSError, ValueError) as exc:
        print(f"錯誤：{feature} 的收據無法讀取或雜湊鏈不完整，無法判斷審查輪數，拒絕裁決（{exc}）", file=stdout)
        return 1
    used, allowed = rounds_from_entries(entries, cap)
    if used < allowed:
        print(f"{feature} 只用了 {used}/{allowed} 輪 Codex 審查，不需要裁決", file=stdout)
        return 1

    print(f"{feature}：Codex 審查 {used}/{allowed} 輪已用完。最近一輪的阻擋項目：", file=stdout)
    blocking = _last_blocking(entries)
    for i, b in enumerate(blocking, start=1):
        print(f"  {i}. {_fmt(b)}", file=stdout)
    if not blocking:
        print("  （沒有紀錄）", file=stdout)
    print(f"理由：{reason}", file=stdout)
    print("同意後只會多給一輪 Codex 審查，不會直接算通過。", file=stdout)
    code = make_code()
    print(f"確認碼：{code}　請輸入確認碼後按 Enter：", file=stdout, end="", flush=True)
    typed = stdin.readline().strip().upper()
    if typed != code:
        print("\n確認碼不符，未做任何變更", file=stdout)
        return 1
    try:
        with feature_lock(root, feature):
            return _grant_locked(root, feature, cap, reason, stdout)
    except LockBusy:
        print(f"\n錯誤：{feature} 正在進行 Codex 審查或另一個裁決，未做任何變更，請稍後再試", file=stdout)
        return 1
    except OSError as exc:  # the lock file itself cannot be created/opened
        print(f"\n錯誤：{feature} 的檔案鎖無法取得，未做任何變更（{exc}）", file=stdout)
        return 1


def _grant_locked(root: Path, feature: str, cap: int, reason: str, stdout: TextIO) -> int:
    """Re-check and append inside the feature lock: the receipts may have
    changed while the user was typing the code (another terminal granted, or
    a review ran)."""
    try:
        entries = read_verified_entries(root, feature)
    except (OSError, ValueError) as exc:
        print(f"\n錯誤：{feature} 的收據無法讀取或雜湊鏈不完整，未做任何變更（{exc}）", file=stdout)
        return 1
    used, allowed = rounds_from_entries(entries, cap)
    if used < allowed:
        print(f"\n{feature} 在確認期間輪數已變更（{used}/{allowed}），不需要裁決，未做任何變更", file=stdout)
        return 1
    # One write: the ruling receipt *is* the extra round.
    entry = {"action": "grant-round", "reason": reason, "rounds_before": used}
    try:
        append_entry(root, feature, "ruling", entry)
    except (OSError, ValueError) as exc:
        # The write may have landed before the error (e.g. fsync failed):
        # the receipts decide whether the grant happened.
        if not _ruling_recorded(root, feature, entry, len(entries)):
            print(f"\n錯誤：無法寫入裁決紀錄，未做任何變更（{exc}）", file=stdout)
            return 1
        print(f"\n警告：寫入裁決紀錄時發生錯誤，但紀錄已完整寫入（{exc}）", file=stdout)
    print(f"已核准：{feature} 可再執行一輪 `skillpack verify review {feature}`", file=stdout)
    return 0
