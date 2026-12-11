"""Local verifier counters in `.verify/state.json` (never part of receipts).

* `stop_blocks[feature]`: consecutive Stop-hook blocks (spec §6.1-8).

Codex review rounds are *not* kept here: they are derived from the receipts
(`ruling.review_rounds`). Old files with a `review_rounds` key still load; the
key is ignored.
"""
from __future__ import annotations

import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

try:  # POSIX advisory lock serializing read-modify-write of state.json.
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

STATE_FILE = ".verify/state.json"
STATE_LOCK = ".verify/logs/locks/state.lock"  # global (all features), git-ignored
MAX_STOP_BLOCKS = 3


def _path(root: Path) -> Path:
    return Path(root) / STATE_FILE


@contextmanager
def state_lock(root: Path) -> Iterator[None]:
    """Exclusive, *blocking* lock over the whole state file: concurrent gates
    (e.g. two Stop hooks) wait for each other instead of losing an update."""
    path = Path(root) / STATE_LOCK
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield  # closing the file releases the lock


def load_state(root: Path) -> dict[str, Any]:
    try:
        data = json.loads(_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("stop_blocks"), dict):
        data["stop_blocks"] = {}
    return data


def save_state(root: Path, state: dict[str, Any]) -> None:
    """Atomic write: a unique temp file in the same directory, then rename."""
    path = _path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _count(state: dict[str, Any], key: str, feature: str) -> int:
    try:
        n = int(state[key].get(feature, 0))
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(n, 0)


def _update(root: Path, key: str, feature: str, fn) -> int:
    """Read-modify-write one counter under `state_lock`."""
    with state_lock(root):
        state = load_state(root)
        value = fn(_count(state, key, feature))
        if value:
            state[key][feature] = value
        else:
            state[key].pop(feature, None)
        save_state(root, state)
    return value


def stop_blocks(root: Path, feature: str) -> int:
    return _count(load_state(root), "stop_blocks", feature)


def bump_stop_block(root: Path, feature: str) -> int:
    return _update(root, "stop_blocks", feature, lambda n: n + 1)


def reset_stop_block(root: Path, feature: str) -> None:
    _update(root, "stop_blocks", feature, lambda n: 0)
