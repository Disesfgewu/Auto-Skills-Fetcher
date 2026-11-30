"""Local verifier counters in `.verify/state.json` (never part of receipts).

* `stop_blocks[feature]`: consecutive Stop-hook blocks (spec §6.1-8).
* `review_rounds[feature]`: Codex review rounds used (max `MAX_REVIEW_ROUNDS`).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

STATE_FILE = ".verify/state.json"
MAX_STOP_BLOCKS = 3
MAX_REVIEW_ROUNDS = 3


def _path(root: Path) -> Path:
    return Path(root) / STATE_FILE


def load_state(root: Path) -> dict[str, Any]:
    try:
        data = json.loads(_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    for key in ("stop_blocks", "review_rounds"):
        if not isinstance(data.get(key), dict):
            data[key] = {}
    return data


def save_state(root: Path, state: dict[str, Any]) -> None:
    path = _path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _get(root: Path, key: str, feature: str) -> int:
    try:
        return int(load_state(root)[key].get(feature, 0))
    except (TypeError, ValueError):
        return 0


def _set(root: Path, key: str, feature: str, value: int) -> int:
    state = load_state(root)
    if value:
        state[key][feature] = value
    else:
        state[key].pop(feature, None)
    save_state(root, state)
    return value


def stop_blocks(root: Path, feature: str) -> int:
    return _get(root, "stop_blocks", feature)


def bump_stop_block(root: Path, feature: str) -> int:
    return _set(root, "stop_blocks", feature, stop_blocks(root, feature) + 1)


def reset_stop_block(root: Path, feature: str) -> None:
    _set(root, "stop_blocks", feature, 0)


def review_round(root: Path, feature: str) -> int:
    """Rounds already used for `feature`."""
    return _get(root, "review_rounds", feature)


def bump_review_round(root: Path, feature: str) -> int:
    """Consume one review round; returns the new round number (may exceed the max,
    callers must check against `MAX_REVIEW_ROUNDS` first)."""
    return _set(root, "review_rounds", feature, review_round(root, feature) + 1)


def reset_review_rounds(root: Path, feature: str) -> None:
    _set(root, "review_rounds", feature, 0)
