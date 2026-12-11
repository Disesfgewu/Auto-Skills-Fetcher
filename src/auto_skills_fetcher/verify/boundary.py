"""Input and output chokepoints for every public verify entry (AC-113 / AC-115).

* `public_entry(style, ids)` wraps a public function (MCP `*_impl`, CLI
  `cmd_*`, the engine functions they call, `gates.gate`). Before any other
  code runs it validates the identifier-like arguments named in `ids`
  (feature, ac ids, claim kind, gate mode, project root); afterwards it
  catches *any* exception and turns it into a bounded fail-closed result in
  the entry's own shape: `{"ok": False, "error": ...}` (style "result"),
  `(False, message)` (style "gate"; the message is a `FailClosed`), or exit
  code 2 with a line on stderr (style "cli"). A public entry never raises.
* `bound(value)` caps every string inside a result (recursively, keys too) at
  `BOUND` characters; `bound_text(text)` caps a multi-line message per line
  and in line count. Both never raise. Results, printed lines, hook JSON,
  receipt data, FeatureStatus gaps, selfcheck items, review findings and
  claim failures all pass through one of them, so a new call site that
  formats a long untrusted value is still bounded at the boundary.
"""
from __future__ import annotations

import functools
import inspect
import os
import re
import sys
from typing import Any, Callable

from .config import EXC_TEXT, safe_repr, safe_text, SHORT_TEXT

# ---- AC-115 output limits: (max characters, max lines or None) per message.
# One rule everywhere: a TOTAL character cap per message (any truncation
# marker included) plus, where listed, a line cap (any "more lines" notice
# included). specs/verify-engine.md quotes this table; a test checks they agree.
RESULT_STRING = (500, None)  # every string in a result returned by a public entry
CLAIM_DETAIL = (500, 20)  # a claim failure detail (_Fail / run_claims / execute_claim)
GATE_MESSAGE = (20000, 200)  # the message returned by gates.gate
CLI_MESSAGE = (2000, None)  # each value printed by the CLI (JSON output: per string, RESULT_STRING)
HOOK_STRING = (4000, 40)  # each string in the Stop-hook JSON
RECEIPT_STRING = (2000, None)  # every string stored in a receipt's data
STATUS_ITEM = (500, None)  # each FeatureStatus gap / summary item
SELFCHECK_DETAIL = (2000, 50)  # a selfcheck item's detail
REVIEW_STRING = (2000, None)  # every string of a normalized Codex finding
LIMITS: dict[str, tuple[int, int | None]] = {
    "result string": RESULT_STRING,
    "claim failure detail": CLAIM_DETAIL,
    "gate message": GATE_MESSAGE,
    "CLI printed message": CLI_MESSAGE,
    "Stop hook JSON string": HOOK_STRING,
    "receipt data string": RECEIPT_STRING,
    "FeatureStatus gap/summary": STATUS_ITEM,
    "selfcheck item detail": SELFCHECK_DETAIL,
    "review finding string": REVIEW_STRING,
}
BOUND = RESULT_STRING[0]
RECEIPT_BOUND = RECEIPT_STRING[0]
SUITE_BOUND = SELFCHECK_DETAIL[0]  # also the full-suite re-run excerpt in gate messages
LINE_BOUND = CLI_MESSAGE[0]
MAX_LINES = GATE_MESSAGE[1]
MAX_DEPTH = 32  # deeper result structures are summarized, not walked
MAX_FEATURE = 100
MAX_AC_ID = 200
MAX_ROOT = 4096
GATE_MODES = ("stop", "precommit", "ci")


# ---- non-UTF-8 names (AC-125). One policy:
#  * bytes are exact: a path becomes bytes only through `path_bytes`
#    (UTF-8 + surrogateescape, i.e. the original bytes; UTF-8 names encode
#    exactly as before, so existing hashes stay valid);
#  * text that is stored or shown (results, terminal, hook JSON, display
#    fields of receipts) is escaped reversibly by `display_text` -- every
#    undecodable byte appears as `\\xNN`;
#  * replayed receipt fields refuse such strings (`storable`): they could not
#    be stored and replayed byte-for-byte as JSON.


def path_bytes(path: str) -> bytes:
    """The exact bytes of a path that came from git or the filesystem."""
    return path.encode("utf-8", "surrogateescape")


def display_text(text: str) -> str:
    """`text` with undecodable bytes (lone surrogates) shown as `\\xNN`;
    valid UTF-8 text is returned unchanged. Never raises."""
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace") \
            .encode("utf-8", "backslashreplace").decode("utf-8")
    except Exception:
        return "<unprintable text>"


def bound(value: Any, limit: int = BOUND, _depth: int = 0) -> Any:
    """`value` with every string (dict keys included) cut to `limit`
    characters; containers are rebuilt, other scalars returned as is.
    Never raises."""
    try:
        if isinstance(value, str):
            value = display_text(value)
            return value if len(value) <= limit else value[: max(limit - 1, 0)] + "…"
        if value is None or isinstance(value, (bool, float)):
            return value
        if isinstance(value, int):
            return value if value.bit_length() <= 256 else "an out-of-range integer"
        if _depth >= MAX_DEPTH:
            return safe_text(value, limit)
        if isinstance(value, dict):
            return {bound(k, limit, _depth + 1): bound(v, limit, _depth + 1) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            items = [bound(v, limit, _depth + 1) for v in value]
            return items if isinstance(value, list) else tuple(items)
        if isinstance(value, os.PathLike):
            return bound(os.fspath(value), limit, _depth + 1)
        return value if _plain_object(value) else safe_text(value, limit)
    except Exception:
        return "<unboundable value>"


STORE_MAX_DEPTH = 64  # nesting of a replayed value (claim spec, test cases)
STORE_MAX_DIGITS = 1000  # decimal digits of an integer in a replayed value


def storable(value: Any, _depth: int = 0) -> str | None:
    """Why `value` cannot be stored in a receipt EXACTLY as is (None when it
    can): replayed evidence is never passed through `bound`, so everything
    `bound` or a JSON round trip would change is rejected instead -- strings
    or keys over RECEIPT_STRING, non-string keys, integers over
    STORE_MAX_DIGITS digits, non-finite floats, nesting deeper than
    STORE_MAX_DEPTH, and any non-JSON type. Never raises."""
    import math

    try:
        if _depth > STORE_MAX_DEPTH:
            return f"nested deeper than {STORE_MAX_DEPTH} levels"
        # Exact JSON types only (no subclasses, tuples, sets, bytes): anything
        # else would come back from the JSON round trip as something else.
        t = type(value)
        if value is None or t is bool:
            return None
        if t is str:
            if len(value) > RECEIPT_STRING[0]:
                return f"a string is longer than {RECEIPT_STRING[0]} characters"
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                return "a string is not valid UTF-8 (e.g. a non-UTF-8 file name)"
            return None
        if t is int:
            return None if value.bit_length() <= STORE_MAX_DIGITS * 3.33 and len(str(abs(value))) <= STORE_MAX_DIGITS \
                else f"an integer has more than {STORE_MAX_DIGITS} digits"
        if t is float:
            return None if math.isfinite(value) else "a number is not finite (NaN/inf)"
        if t is list:
            for v in value:
                why = storable(v, _depth + 1)
                if why:
                    return why
            return None
        if t is dict:
            for k, v in value.items():
                if type(k) is not str:
                    return "an object key is not a string"
                why = storable(k, _depth + 1)
                if why:
                    return why
                if len(k) > RECEIPT_STRING[0]:
                    return f"an object key is longer than {RECEIPT_STRING[0]} characters"
                why = storable(v, _depth + 1)
                if why:
                    return why
            return None
        return f"a value of type {type(value).__name__} is not JSON"
    except Exception as exc:  # e.g. the int->str digit limit
        return f"cannot be checked ({type(exc).__name__})"


def json_equal(a: Any, b: Any) -> bool:
    """Type-strict equality of JSON values (tuple != list, True != 1, 1 != 1.0)."""
    if type(a) is not type(b):
        return False
    if type(a) is dict:
        return a.keys() == b.keys() and all(json_equal(a[k], b[k]) for k in a)
    if type(a) is list:
        return len(a) == len(b) and all(json_equal(x, y) for x, y in zip(a, b))
    return a == b


def _plain_object(value: Any) -> bool:
    """Dataclass-like objects (e.g. FeatureStatus) are bounded where built."""
    return hasattr(value, "__dataclass_fields__")


def bound_text(text: Any, max_chars: int = LINE_BOUND, max_lines: int | None = None) -> str:
    """`text` capped at `max_chars` characters in TOTAL (the trailing "…"
    included) and at most `max_lines` lines (a final "more lines" notice
    included). Never raises."""
    try:
        if not isinstance(text, str):
            text = safe_text(text, max_chars)
        text = display_text(text)
        lines = text.split("\n")
        if max_lines is not None and len(lines) > max_lines:
            hidden = len(lines) - (max_lines - 1)
            lines = lines[: max_lines - 1] + [f"…（還有 {hidden} 行未顯示）"]
        out = "\n".join(lines)
        if len(out) > max_chars:
            out = out[: max(max_chars - 1, 0)] + "…" if max_chars > 0 else ""
        return out
    except Exception:
        return "<unboundable message>"[: max(max_chars, 0)]


def bound_limit(text: Any, limit: tuple[int, int | None]) -> str:
    """`bound_text` with a (max_chars, max_lines) row of the limits table."""
    return bound_text(text, limit[0], limit[1])


class FailClosed(str):
    """A gate message produced by the fail-closed path (an error, not a verdict)."""


class InvalidInput(ValueError):
    pass


# ---------------------------------------------------------------- identifier rules


def _check_feature(v: Any) -> None:
    from .spec import FEATURE_RE

    if not isinstance(v, str) or not v or len(v) > MAX_FEATURE or not re.fullmatch(FEATURE_RE, v):
        raise InvalidInput(f"參數 'feature' 必須是 feature 名稱（[a-z0-9-]+，最多 {MAX_FEATURE} 字元）：{safe_repr(v)}")


def _check_ac_id(v: Any, name: str = "ac_id") -> None:
    from .spec import normalize_ac

    if not isinstance(v, str) or not v or len(v) > MAX_AC_ID or normalize_ac(v) is None:
        raise InvalidInput(f"參數 '{name}' 必須是 AC 編號（例如 AC-x-1，最多 {MAX_AC_ID} 字元）：{safe_repr(v)}")


def _check_ac_ids(v: Any) -> None:
    if v is None:
        return
    if not isinstance(v, (list, tuple)) or len(v) > 1000:
        raise InvalidInput(f"參數 'ac_ids' 必須是 AC 編號清單：{safe_repr(v)}")
    for item in v:
        _check_ac_id(item, "ac_ids")


def _check_kind(v: Any) -> None:
    from .claims import KINDS

    if not isinstance(v, str) or v not in KINDS:  # type before membership
        raise InvalidInput(f"參數 'kind' 必須是 {', '.join(KINDS)} 之一：{safe_repr(v)}")


def _check_mode(v: Any) -> None:
    if not isinstance(v, str) or v not in GATE_MODES:
        raise InvalidInput(f"參數 'mode' 必須是 {', '.join(GATE_MODES)} 之一：{safe_repr(v)}")


def _check_root(v: Any) -> None:
    if v is None:
        return
    if isinstance(v, os.PathLike):
        v = os.fspath(v)
    if not isinstance(v, str) or not v or len(v) > MAX_ROOT or "\0" in v:
        raise InvalidInput(f"參數 'root' 必須是專案路徑（最多 {MAX_ROOT} 字元）：{safe_repr(v)}")


CHECKS: dict[str, Callable[[Any], None]] = {
    "feature": _check_feature,
    "ac_id": _check_ac_id,
    "ac_ids": _check_ac_ids,
    "kind": _check_kind,
    "mode": _check_mode,
    "root": _check_root,
    "project_root": _check_root,
}


def check_ids(**named: Any) -> None:
    """Validate identifier-like values by name (raises InvalidInput)."""
    for name, value in named.items():
        CHECKS[name](value)


# ---------------------------------------------------------------- decorator


_WS_RE = re.compile(r"\s+")  # every Unicode whitespace, line breaks (\n, \r, \x85, \u2028 ...) included


def one_line(text: Any) -> str:
    """`text` with every run of whitespace / line breaks collapsed to one space."""
    return _WS_RE.sub(" ", text if isinstance(text, str) else safe_text(text)).strip()


def hook_json(obj: dict) -> None:
    """The ONE writer of Stop-hook JSON (verdicts and failures alike): one
    JSON line; its strings are bounded first (a cut would corrupt the JSON)."""
    import json

    sys.stdout.write(json.dumps({k: bound_limit(v, HOOK_STRING) if isinstance(v, str) else v
                                 for k, v in obj.items()}, ensure_ascii=False) + "\n")


def hook_block(reason: str) -> int:
    """A Stop-hook verdict that blocks; exit code 0 (Claude Code reads stdout)."""
    hook_json({"decision": "block", "reason": reason})
    return 0


def fail_exit(style: str, message: Any, mode: Any = None, ns: Any = None, code: int = 2):
    """The ONE failure-exit builder per style (AC-115). Every fail-closed exit
    carries ONE line, whatever the error text holds:
    "result" -> {"ok": False, "error"}; "gate" -> (False, FailClosed);
    "cli" -> one stderr line and exit `code` (default 2), or, for a
    `--hook-json` command, a block decision on stdout and exit 0."""
    message = one_line(message)
    if style == "gate":
        label = mode if isinstance(mode, str) and mode in GATE_MODES else "?"
        return False, FailClosed(bound_limit(f"verify gate ({label})：無法判斷，擋下（{message}）", GATE_MESSAGE))
    if style == "cli":
        if getattr(ns, "hook_json", False) is True:  # a Stop hook blocks (fail closed), exit 0
            return hook_block(one_line(f"verify gate：無法判斷，擋下（{message}）"))
        sys.stderr.write(bound_limit(f"錯誤：{message}", CLI_MESSAGE) + "\n")
        return code
    return {"ok": False, "error": bound(message)}


_fail = fail_exit


def public_entry(style: str, ids: tuple[str, ...] = (), normalize: Callable[[Any], dict] | None = None) -> Callable:
    """Wrap a public entry: validate first, never raise, bound output.

    Styles "result"/"gate": the `ids` are read from the call's arguments by
    name. Style "cli": `normalize(namespace)` is the ONE pure function that
    turns the argparse Namespace into the command's final identifiers
    (feature, ac_ids, ac_id, kind, mode, root); that whole dict is validated
    and stored as `namespace.verify_args` -- the command body only consumes it."""

    def deco(fn: Callable) -> Callable:
        sig = inspect.signature(fn)

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any):
            mode = None
            ns = args[0] if style == "cli" and args else None
            try:
                if style == "cli":
                    named = dict(normalize(ns)) if normalize is not None else {}
                elif normalize is not None:  # nested identifiers (e.g. inside an MCP claim payload)
                    call = sig.bind_partial(*args, **kwargs)
                    call.apply_defaults()
                    named = dict(normalize(dict(call.arguments)))
                else:
                    bound_args = sig.bind_partial(*args, **kwargs).arguments
                    named = {k: bound_args[k] for k in ids if k in bound_args}
                mode = named.get("mode")
                check_ids(**{k: v for k, v in named.items() if k in CHECKS})
                if style == "cli":
                    ns.verify_args = named
            except InvalidInput as exc:
                return _fail(style, f"{safe_text(exc, EXC_TEXT)}（未執行也未記錄）", mode, ns)
            except Exception as exc:
                return _fail(style, f"參數無法驗證，未執行也未記錄：{safe_text(exc, SHORT_TEXT)}", mode, ns)
            try:
                result = fn(*args, **kwargs)
            except (KeyboardInterrupt, SystemExit):
                raise
            except BaseException as exc:  # fail closed: never a traceback
                return _fail(style, f"{safe_text(type(exc).__name__, LINE_BOUND)}: "
                                    f"{safe_text(str(exc) if _str_ok(exc) else '', SHORT_TEXT)}", mode, ns)
            return _bound_result(style, result)

        return wrapper

    return deco


def _str_ok(exc: BaseException) -> bool:
    try:
        str(exc)
        return True
    except Exception:
        return False


def _bound_result(style: str, result: Any) -> Any:
    try:
        if style == "gate" and isinstance(result, tuple) and len(result) == 2:
            ok, msg = result
            text = bound_limit(msg, GATE_MESSAGE)
            return bool(ok), (FailClosed(text) if isinstance(msg, FailClosed) else text)
        if style == "result":
            return bound(result)
        return result
    except Exception:  # pragma: no cover - bound never raises
        return _fail(style, "結果無法輸出")
