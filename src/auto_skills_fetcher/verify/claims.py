"""Execute agent claims (G7 evidence contract) inside a clean worktree.

An agent only *states* a claim (`{ac_id, kind, spec}`); the verifier re-runs
it itself, in a detached worktree of a snapshot commit, never in the agent's
working directory. Every execution writes a log under `.verify/logs/` and the
result carries only the log path and its SHA-256, never the log text.
"""
from __future__ import annotations

import hashlib
import json
import math
import posixpath
import os
import re
import signal
import subprocess
import time
import urllib.error
import urllib.request
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Literal

from .config import EXC_TEXT, safe_repr, safe_text, SHORT_TEXT, VerifyConfig
from .boundary import BOUND, CLAIM_DETAIL, LINE_BOUND, bound, bound_limit, storable
from .runner import LOGS_DIR, _is_pytest, _pytest_k, _run_logged, _selected, _sha256, parse_junit
from .snapshot import SnapshotError, clean_worktree, snapshot_commit

ClaimKind = Literal["test", "command", "http", "artifact", "ui"]
KINDS: tuple[str, ...] = ("test", "command", "http", "artifact", "ui")

DEFAULT_TIMEOUT_S = 600.0
DEFAULT_WAIT_S = 10.0  # http/ui: how long to wait for the server or selector
MAX_SECONDS = 86_400  # upper bound for any claim duration
UNSUPPORTED_UI = "unsupported: playwright 未安裝"


@dataclass
class Claim:
    ac_id: str
    kind: str
    spec: dict[str, Any] = field(default_factory=dict)


class _Fail(Exception):
    """Claim check failed; message is the result detail (bounded at
    construction: every claim failure leaves the verifier bounded)."""

    def __init__(self, message: Any = "") -> None:
        super().__init__(bound_limit(message if isinstance(message, str) else safe_text(message), CLAIM_DETAIL))


# ---------------------------------------------------------------- logging


def _log_path(root: Path, claim: Claim) -> Path:
    logs = root / LOGS_DIR
    logs.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    # Never format untrusted values directly (a 10**5000 kind would raise).
    parts = [v if isinstance(v, str) else type(v).__name__ for v in (claim.ac_id, claim.kind)]
    tag = re.sub(r"[^A-Za-z0-9-]+", "_", "-".join(p[:60] for p in parts))[:60]
    return logs / (stamp + "-claim-" + tag + ".log")  # a path: tag is already [A-Za-z0-9_-]{,60}


def _w(log: BinaryIO, text: str) -> None:
    log.write(text.encode("utf-8", "surrogateescape"))
    log.flush()


def _is_inside(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _worktree_ok(root: Path, workdir: Path) -> str | None:
    """Reason to refuse `workdir`, or None. Claims must never run in the
    agent's working directory, only in a verifier-made worktree."""
    if not workdir.is_dir():
        return f"workdir does not exist: {workdir}"
    if workdir == root or _is_inside(root, workdir):
        return "refused: claims must run in a clean worktree, not the agent working directory"
    if not _is_inside(workdir, root / ".verify" / "worktrees") and not (workdir / ".git").is_file():
        return "refused: workdir is not a verifier clean worktree"
    return None


# ---------------------------------------------------------------- kinds


def _run_test(cfg: VerifyConfig, spec: dict, workdir: Path, log: BinaryIO, timeout: float) -> str:
    tests = [str(t) for t in (spec.get("tests") or [])]
    if not tests:
        raise _Fail("test claim needs a non-empty 'tests' list")
    if not cfg.test_command:
        raise _Fail("no test_command configured")
    junit = Path(cfg.junit_path)
    junit = junit if junit.is_absolute() else workdir / junit
    junit.parent.mkdir(parents=True, exist_ok=True)
    junit.unlink(missing_ok=True)
    cmd = list(cfg.test_command)
    if _is_pytest(cmd):
        cmd += ["-k", _pytest_k(tests)]
    code = _run_logged(cmd, workdir, log, timeout)
    if code not in (0, 1):
        raise _Fail(f"test command exited {code} (broken suite)")
    if not junit.is_file():
        raise _Fail(f"no JUnit report at {cfg.junit_path}")
    try:
        cases = parse_junit(junit, workdir)
    except Exception as exc:  # ParseError and friends
        raise _Fail(f"unparseable JUnit report: {safe_text(exc, EXC_TEXT)}") from exc
    _w(log, junit.read_text(encoding="utf-8", errors="replace") + "\n")
    missing = [t for t in tests if not any(_selected(c, [t]) for c in cases)]
    if missing:
        raise _Fail(f"no matching test case for: {', '.join(missing)}")
    chosen = [c for c in cases if _selected(c, tests)]
    bad = [f"{c.classname}.{c.name}={c.status}" for c in chosen if c.status != "passed"]
    if bad:
        raise _Fail("not passed: " + ", ".join(bad))
    return f"{len(chosen)} test case(s) passed"


def _run_command(spec: dict, workdir: Path, log: BinaryIO, timeout: float) -> str:
    argv = spec.get("argv")
    if not isinstance(argv, list) or not argv:
        raise _Fail("command claim needs a non-empty 'argv' list")
    argv = [str(a) for a in argv]
    expect_exit = int(spec.get("expect_exit", 0))
    _w(log, f"$ {' '.join(argv)}\n  (cwd: {workdir})\n")
    try:
        proc = subprocess.run(
            argv, cwd=workdir, capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout,
        )
    except FileNotFoundError as exc:
        _w(log, f"command not found: {exc}\n")
        raise _Fail(f"command not found: {argv[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        _w(log, f"timed out after {timeout}s\n")
        raise _Fail(f"timed out after {timeout}s") from exc
    except OSError as exc:
        _w(log, f"cannot run command: {exc}\n")
        raise _Fail(f"cannot run command: {safe_text(exc, EXC_TEXT)}") from exc
    stdout = proc.stdout.decode("utf-8", "replace")
    _w(log, "--- stdout\n" + stdout + "\n--- stderr\n"
       + proc.stderr.decode("utf-8", "replace") + f"\n[exit {proc.returncode}]\n")
    problems = []
    if proc.returncode != expect_exit:
        problems.append(f"exit {proc.returncode} != expected {expect_exit}")
    contains = spec.get("stdout_contains")
    if contains is not None and str(contains) not in stdout:
        problems.append(f"stdout does not contain {safe_repr(contains)}")
    regex = spec.get("stdout_regex")
    if regex is not None and not re.search(str(regex), stdout):
        problems.append(f"stdout does not match /{safe_text(regex)}/")
    if problems:
        raise _Fail("; ".join(problems))
    return f"exit {proc.returncode}, stdout checks passed"


def _kill_group(proc: subprocess.Popen, log: BinaryIO) -> None:
    if proc.poll() is not None:
        return
    for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            break
        try:
            proc.wait(timeout=wait)
            break
        except subprocess.TimeoutExpired:
            continue
    _w(log, f"[server stopped, exit {proc.poll()}]\n")


def _http_once(url: str, method: str, body: bytes | None, timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:  # a real response with an error status
        try:
            return exc.code, exc.read() or b""
        finally:
            exc.close()


def _run_http(spec: dict, workdir: Path, log: BinaryIO) -> str:
    url = spec.get("url")
    if not url or not str(url).startswith(("http://", "https://")):
        raise _Fail("http claim needs an http(s) 'url'")
    method = str(spec.get("method") or "GET").upper()
    body = spec.get("body")
    if body is not None and not isinstance(body, (bytes, str)):
        body = json.dumps(body)
    data = body.encode() if isinstance(body, str) else body
    expect_status = int(spec.get("expect_status", 200))
    wait_s = _seconds(spec, "wait_s", DEFAULT_WAIT_S)
    start = spec.get("start")

    with ExitStack() as stack:
        proc = None
        if start:
            argv = [str(a) for a in start]
            _w(log, f"$ {' '.join(argv)} &\n  (cwd: {workdir})\n")
            try:
                proc = subprocess.Popen(
                    argv, cwd=workdir, stdout=log, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, start_new_session=True,
                )
            except OSError as exc:
                raise _Fail(f"cannot start server: {safe_text(exc, EXC_TEXT)}") from exc
            stack.callback(_kill_group, proc, log)

        deadline = time.monotonic() + wait_s
        last_err = "no attempt"
        while True:
            if proc is not None and proc.poll() is not None:
                raise _Fail(f"server exited early with {proc.returncode}")
            try:
                status, payload = _http_once(str(url), method, data, timeout=max(1.0, wait_s))
                break
            except (urllib.error.URLError, OSError) as exc:
                last_err = str(getattr(exc, "reason", exc))
            if time.monotonic() >= deadline:
                _w(log, f"[no response from {url} within {wait_s}s: {last_err}]\n")
                raise _Fail(f"no response from {safe_text(url)} within {wait_s}s ({last_err})")
            time.sleep(0.2)

    text = payload.decode("utf-8", "replace")
    _w(log, f"{method} {url} -> {status}\n--- body\n{text[:65536]}\n")
    problems = []
    if status != expect_status:
        problems.append(f"status {safe_text(status)} != expected {expect_status}")
    contains = spec.get("body_contains")
    if contains is not None and str(contains) not in text:
        problems.append(f"body does not contain {safe_repr(contains)}")
    if problems:
        raise _Fail("; ".join(problems))
    return f"{method} {safe_text(url, LINE_BOUND)} -> {safe_text(status, LINE_BOUND)}"


def _validate_schema(instance: Any, schema: dict) -> str | None:
    try:
        import jsonschema
    except ImportError:
        return "unsupported: jsonschema 未安裝"
    try:
        jsonschema.validate(instance, schema)
    except jsonschema.ValidationError as exc:
        return f"json_schema violation: {safe_text(exc.message, LINE_BOUND)}"
    except jsonschema.SchemaError as exc:
        return f"invalid json_schema: {safe_text(exc.message, LINE_BOUND)}"
    return None


def _run_artifact(spec: dict, workdir: Path, log: BinaryIO) -> str:
    rel = spec.get("path")
    if not rel:
        raise _Fail("artifact claim needs a 'path'")
    target = (workdir / str(rel)).resolve()
    if Path(str(rel)).is_absolute() or not _is_inside(target, workdir.resolve()):
        raise _Fail(f"artifact path escapes the worktree: {safe_text(rel)}")
    if not target.is_file():
        _w(log, f"missing artifact {rel}\n")
        raise _Fail(f"artifact not found: {safe_text(rel)}")
    content = target.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    _w(log, f"artifact {rel} size={len(content)} sha256={digest}\n")
    problems = []
    want = spec.get("sha256")
    if want is not None and str(want).lower() != digest:
        problems.append(f"sha256 {digest} != expected {safe_text(want)}")
    contains = spec.get("contains")
    if contains is not None and str(contains) not in content.decode("utf-8", "replace"):
        problems.append(f"content does not contain {safe_repr(contains)}")
    schema = spec.get("json_schema")
    if schema is not None:
        try:
            instance = json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            problems.append(f"not valid JSON: {safe_text(exc, EXC_TEXT)}")
        else:
            err = _validate_schema(instance, schema)
            if err:
                problems.append(err)
    if problems:
        _w(log, "\n".join(problems) + "\n")
        raise _Fail("; ".join(problems))
    return f"artifact {safe_text(rel, LINE_BOUND)} checks passed (sha256 {digest[:12]})"


class _Unsupported(_Fail):
    pass


def _run_ui(spec: dict, workdir: Path, log: BinaryIO) -> str:
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except ImportError as exc:
        _w(log, UNSUPPORTED_UI + "\n")
        raise _Unsupported(UNSUPPORTED_UI) from exc
    url = spec.get("url")
    selector = spec.get("assert_selector")
    if not url or not selector:
        raise _Fail("ui claim needs 'url' and 'assert_selector'")
    timeout_ms = int(_seconds(spec, "wait_s", DEFAULT_WAIT_S) * 1000)
    with ExitStack() as stack:
        start = spec.get("start")
        if start:
            argv = [str(a) for a in start]
            _w(log, f"$ {' '.join(argv)} &\n")
            proc = subprocess.Popen(
                argv, cwd=workdir, stdout=log, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, start_new_session=True,
            )
            stack.callback(_kill_group, proc, log)
        pw = stack.enter_context(sync_playwright())
        browser = pw.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page()
        deadline = time.monotonic() + timeout_ms / 1000
        while True:
            try:
                page.goto(str(url), timeout=timeout_ms)
                break
            except Exception as exc:  # server may still be starting
                if time.monotonic() >= deadline:
                    raise _Fail(f"cannot open {safe_text(url)}: {safe_text(exc, EXC_TEXT)}") from exc
                time.sleep(0.3)
        for i, step in enumerate(spec.get("steps") or []):
            action = str(step.get("action", ""))
            sel = step.get("selector")
            _w(log, f"step {i}: {action} {sel or ''}\n")
            try:
                if action == "click":
                    page.click(sel, timeout=timeout_ms)
                elif action == "fill":
                    page.fill(sel, str(step.get("value", "")), timeout=timeout_ms)
                elif action == "goto":
                    page.goto(str(step.get("url")), timeout=timeout_ms)
                elif action == "press":
                    page.press(sel, str(step.get("key", "Enter")), timeout=timeout_ms)
                elif action == "wait":
                    page.wait_for_selector(sel, timeout=timeout_ms)
                else:
                    raise _Fail(f"unknown ui step action {safe_repr(action)}")
            except _Fail:
                raise
            except Exception as exc:
                raise _Fail(f"step {i} ({safe_text(action)}) failed: {safe_text(exc, EXC_TEXT)}") from exc
        try:
            page.wait_for_selector(str(selector), timeout=timeout_ms)
        except Exception as exc:
            raise _Fail(f"selector {safe_repr(selector)} not found: {safe_text(exc, EXC_TEXT)}") from exc
        _w(log, f"assert_selector {selector} found\n")
    return f"selector {safe_text(selector, LINE_BOUND)} found"


def _seconds(spec: Any, key: str, default: float) -> float:
    """A duration from a claim spec: a finite, non-negative number (not bool,
    not 10**400, not NaN/inf); anything else fails the claim, never crashes."""
    value = spec.get(key, default) if isinstance(spec, dict) else default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _Fail(f"claim {safe_text(key)} must be a number of seconds: {safe_repr(value)}")
    if isinstance(value, int):
        if not 0 <= value <= MAX_SECONDS:
            raise _Fail(f"claim {safe_text(key)} out of range (0..86400): {safe_repr(value)}")
        return float(value)
    if not math.isfinite(value) or not 0 <= value <= MAX_SECONDS:
        raise _Fail(f"claim {safe_text(key)} out of range (0..86400): {safe_repr(value)}")
    return value


# Per UI step action: (required string params, optional string params) --
# exactly what `_run_ui` reads for that action.
_UI_STEP_PARAMS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "click": (("selector",), ()),
    "fill": (("selector", "value"), ()),
    "goto": (("url",), ()),
    "press": (("selector",), ("key",)),
    "wait": (("selector",), ()),
}
_UI_ACTIONS = set(_UI_STEP_PARAMS)
MAX_REGEX_LEN = 1000
# Cross-kind parameters, validated for every kind before the per-kind checks.
COMMON_PARAMS = ("timeout_s", "wait_s")
# The parameters each claim kind actually reads (anything else is rejected).
SPEC_KEYS: dict[str, frozenset[str]] = {
    "test": frozenset({"tests", "timeout_s"}),
    "command": frozenset({"argv", "expect_exit", "stdout_contains", "stdout_regex", "timeout_s"}),
    "http": frozenset({"url", "method", "body", "expect_status", "wait_s", "start", "body_contains", "timeout_s"}),
    "artifact": frozenset({"path", "sha256", "contains", "json_schema", "timeout_s"}),
    "ui": frozenset({"url", "assert_selector", "wait_s", "start", "steps", "timeout_s"}),
}


def _unsafe_path(value: Any) -> str | None:
    """Why `value` is not a safe worktree-relative path, or None: a non-empty
    string, no NUL, not absolute (POSIX, drive or UNC), no `..` component, and
    still inside the worktree after normalization."""
    if not isinstance(value, str) or not value:
        return "must be a non-empty string"
    if "\0" in value:
        return "must not contain NUL"
    norm = value.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        return "must be a relative path inside the worktree"
    if ".." in norm.split("/"):
        return "must not contain a '..' component"
    collapsed = posixpath.normpath(norm)
    if collapsed in (".", "") or collapsed.startswith("../") or collapsed == "..":
        return "must name a file inside the worktree"
    return None


_HTTP_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")


def _validate_spec(kind: str, spec: dict) -> None:
    """Check every parameter of a claim *before* any dependency check or
    action, for every kind; a bad one fails the claim with its name."""

    def bad(key: str, why: str) -> _Fail:
        return _Fail(f"claim parameter {safe_repr(key)} {safe_text(why)}: {safe_repr(spec.get(key))}")

    def opt_str(key: str) -> None:
        if key in spec and not isinstance(spec[key], str):
            raise bad(key, "must be a string")

    def str_list(key: str, required: bool) -> None:
        if key not in spec and not required:
            return
        v = spec.get(key)
        if not isinstance(v, list) or not v or not all(isinstance(a, str) and a for a in v):
            raise bad(key, "must be a non-empty list of non-empty strings")
        if any("\0" in a for a in v):  # a process argument can never hold NUL
            raise bad(key, "must not contain NUL characters")

    def http_url(key: str) -> None:
        v = spec.get(key)
        if not isinstance(v, str) or not v.startswith(("http://", "https://")):
            raise bad(key, "must be an http(s) URL")

    def opt_int(key: str, lo: int, hi: int) -> None:
        if key in spec:
            v = spec[key]
            if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
                raise bad(key, f"must be an integer in {lo}..{hi}")

    # Common parameters first, for every kind, then the per-kind allowlist:
    # a key a kind does not use is rejected, so nothing slips through unchecked.
    for key in COMMON_PARAMS:
        if key in spec:
            _seconds(spec, key, DEFAULT_TIMEOUT_S)
    allowed = SPEC_KEYS[kind]
    for key in spec:
        if not isinstance(key, str) or key not in allowed:
            raise _Fail(f"claim parameter {safe_repr(key)} is not used by {safe_text(kind)} claims "
                        f"(allowed: {', '.join(sorted(allowed))})")
    if kind == "test":
        str_list("tests", required=True)
    elif kind == "command":
        str_list("argv", required=True)
        opt_int("expect_exit", -255, 255)
        opt_str("stdout_contains")
        opt_str("stdout_regex")
        if "stdout_regex" in spec:
            if len(spec["stdout_regex"]) > MAX_REGEX_LEN:
                raise bad("stdout_regex", f"is longer than {MAX_REGEX_LEN} characters")
            try:
                re.compile(spec["stdout_regex"])
            except (re.error, RecursionError, OverflowError, MemoryError, ValueError) as exc:
                raise bad("stdout_regex", f"is not a usable regex ({safe_text(type(exc).__name__)})") from None
    elif kind == "http":
        http_url("url")
        opt_str("method")  # type first, then membership
        if "method" in spec and spec["method"].upper() not in _HTTP_METHODS:
            raise bad("method", f"must be one of {', '.join(_HTTP_METHODS)}")
        opt_int("expect_status", 100, 599)
        _seconds(spec, "wait_s", DEFAULT_WAIT_S)
        str_list("start", required=False)
        opt_str("body_contains")
    elif kind == "artifact":
        why = _unsafe_path(spec.get("path"))
        if why:
            raise bad("path", why)
        opt_str("sha256")
        opt_str("contains")
        if "json_schema" in spec:
            schema = spec["json_schema"]
            if not isinstance(schema, dict):
                raise bad("json_schema", "must be an object")
            try:
                import jsonschema
            except ImportError:  # checked (as unsupported) when the claim runs
                jsonschema = None
            if jsonschema is not None:
                try:
                    jsonschema.validators.validator_for(schema).check_schema(schema)
                except Exception as exc:  # SchemaError and anything a broken schema raises
                    raise bad("json_schema", f"is not a valid JSON Schema ({safe_text(getattr(exc, 'message', exc), SHORT_TEXT)})") from None
    elif kind == "ui":
        http_url("url")
        if not isinstance(spec.get("assert_selector"), str) or not spec["assert_selector"]:
            raise bad("assert_selector", "must be a non-empty string")
        _seconds(spec, "wait_s", DEFAULT_WAIT_S)
        str_list("start", required=False)
        steps = spec.get("steps", [])
        if not isinstance(steps, list):
            raise bad("steps", "must be a list")
        for i, step in enumerate(steps):
            if not isinstance(step, dict):
                raise _Fail(f"claim parameter 'steps[{i}]' must be an object: {safe_repr(step)}")
            action = step.get("action")
            # Type before membership: an unhashable action must not raise TypeError.
            if not isinstance(action, str) or action not in _UI_STEP_PARAMS:
                raise _Fail(f"claim parameter 'steps[{i}].action' must be one of {sorted(_UI_ACTIONS)}: {safe_repr(action)}")
            required, optional = _UI_STEP_PARAMS[action]
            for key in required:
                if not isinstance(step.get(key), str) or (key != "value" and not step[key]):
                    raise _Fail(f"claim parameter 'steps[{i}].{safe_text(key)}' is required for {safe_repr(action)} "
                                f"and must be a {safe_text('string' if key == 'value' else 'non-empty string')}: "
                                f"{safe_repr(step.get(key))}")
            for key in optional:
                if key in step and (not isinstance(step[key], str) or not step[key]):
                    raise _Fail(f"claim parameter 'steps[{i}].{safe_text(key)}' must be a non-empty string: {safe_repr(step[key])}")
            if action == "goto" and not step["url"].startswith(("http://", "https://")):
                raise _Fail(f"claim parameter 'steps[{i}].url' must be an http(s) URL: {safe_repr(step['url'])}")
    # Last, for every kind: the spec is replayed from the receipt, so it must
    # be storable exactly as validated -- the receipt writer's own check (AC-121).
    for key, value in spec.items():
        why = storable(value)
        if why:
            raise bad(key, f"cannot be stored faithfully in the receipt ({safe_text(why)})")


# ---------------------------------------------------------------- public API


def execute_claim(root: Path, cfg: VerifyConfig, claim: Claim, workdir: Path) -> dict:
    """Run one claim in `workdir` (a clean worktree); returns
    `{ac_id, kind, ok, detail, log_path, log_sha256}` (+ `unsupported` for ui
    without playwright)."""
    root = Path(root).resolve()
    workdir = Path(workdir).resolve()
    log_path = _log_path(root, claim)
    result: dict[str, Any] = {"ac_id": claim.ac_id, "kind": claim.kind}
    with log_path.open("wb") as log:
        _w(log, f"# claim {claim.ac_id} kind={claim.kind}\n# spec {json.dumps(claim.spec, ensure_ascii=False, default=str)}\n# workdir {workdir}\n")
        try:
            refusal = _worktree_ok(root, workdir)
            if refusal:
                raise _Fail(refusal)
            if not isinstance(claim.spec, dict):
                raise _Fail("claim spec must be a mapping")
            if not isinstance(claim.kind, str) or claim.kind not in KINDS:  # type before membership
                raise _Fail(f"claim parameter 'kind' must be one of {', '.join(KINDS)}: {safe_repr(claim.kind)}")
            _validate_spec(claim.kind, claim.spec)  # all parameters, before anything runs
            timeout = _seconds(claim.spec, "timeout_s", DEFAULT_TIMEOUT_S)
            if claim.kind == "test":
                detail = _run_test(cfg, claim.spec, workdir, log, timeout)
            elif claim.kind == "command":
                detail = _run_command(claim.spec, workdir, log, timeout)
            elif claim.kind == "http":
                detail = _run_http(claim.spec, workdir, log)
            elif claim.kind == "artifact":
                detail = _run_artifact(claim.spec, workdir, log)
            elif claim.kind == "ui":
                detail = _run_ui(claim.spec, workdir, log)
            else:
                raise _Fail(f"unknown claim kind {safe_repr(claim.kind)} (allowed: {', '.join(KINDS)})")
            result.update(ok=True, detail=detail)
        except _Unsupported as exc:
            result.update(ok=False, detail=str(exc), unsupported=True)
        except _Fail as exc:
            result.update(ok=False, detail=str(exc))
        except Exception as exc:  # never let a claim crash the verifier
            result.update(ok=False, detail=f"verifier error: {type(exc).__name__}: {safe_text(exc, EXC_TEXT)}")
        # One constructor-level cap for every claim detail (AC-115: CLAIM_DETAIL).
        result["detail"] = bound_limit(result["detail"], CLAIM_DETAIL)
        _w(log, f"[claim {'ok' if result['ok'] else 'FAILED'}] {result['detail']}\n")
    result["log_path"] = str(log_path)
    result["log_sha256"] = _sha256(log_path)
    return result


MAX_AC_ID_LEN = 200
MAX_FEATURE_LEN = 100


def _check_ids(ac_id: Any, feature: Any = None, *, check_feature: bool = False) -> None:
    from .spec import FEATURE_RE, normalize_ac

    if not isinstance(ac_id, str) or not ac_id or len(ac_id) > MAX_AC_ID_LEN or normalize_ac(ac_id) is None:
        raise _Fail(f"claim parameter 'ac_id' must be an AC id such as AC-x-1 "
                    f"(string, at most {MAX_AC_ID_LEN} characters): {safe_repr(ac_id)}")
    if check_feature and (not isinstance(feature, str) or not feature or len(feature) > MAX_FEATURE_LEN
                          or not re.fullmatch(FEATURE_RE, feature)):
        raise _Fail(f"claim parameter 'feature' must be a feature name ([a-z0-9-]+, at most "
                    f"{MAX_FEATURE_LEN} characters): {safe_repr(feature)}")


_UNSET: Any = object()  # "no feature parameter" -- distinct from an explicit None


def validate_claim(claim: Claim, *, feature: Any = _UNSET) -> str | None:
    """Why `claim` is invalid (naming the parameter), or None. Pure: no
    snapshot, worktree, install or any other side effect -- every public entry
    calls this first. Never raises: an unexpected exception while validating
    (deep nesting, absurd sizes, a bug) is itself an invalid claim."""
    try:
        return _validate_claim(claim, feature)
    except BaseException as exc:  # noqa: BLE001 - fail closed, never crash the caller
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        try:
            ac = safe_repr(getattr(claim, "ac_id", None))
        except Exception:  # pragma: no cover - paranoid
            ac = "?"
        return f"claim {ac} 參數驗證失敗：{safe_text(type(exc).__name__, LINE_BOUND)}（主張未執行）"


def _checked(claim: Claim) -> str | None:
    """`validate_claim`, with a crash of the validator itself treated as an
    invalid claim (belt and braces for the public entries)."""
    try:
        return validate_claim(claim)
    except Exception as exc:  # pragma: no cover - validate_claim never raises
        return f"claim 參數驗證失敗：{safe_text(type(exc).__name__, LINE_BOUND)}（主張未執行）"


def _validate_claim(claim: Claim, feature: Any = _UNSET) -> str | None:
    try:
        _check_ids(claim.ac_id, feature, check_feature=feature is not _UNSET)
        if not isinstance(claim.kind, str) or claim.kind not in KINDS:  # type before membership
            raise _Fail(f"claim parameter 'kind' must be one of {', '.join(KINDS)}: {safe_repr(claim.kind)}")
        if not isinstance(claim.spec, dict):
            raise _Fail(f"claim parameter 'spec' must be an object: {safe_repr(claim.spec)}")
        _validate_spec(claim.kind, claim.spec)
    except _Fail as exc:
        return str(exc)
    return None


def run_claims(
    root: Path, cfg: VerifyConfig, claims: list[Claim], *, commit: str | None = None
) -> list[dict]:
    """Validate every claim first (no side effects); invalid ones fail with a
    parameter-named detail and never reach a snapshot, worktree or
    `install_command`. The valid ones run in one clean worktree of `commit`
    (default: a snapshot), after `install_command` once, in order."""
    if not claims:
        return []
    try:
        root = Path(root).resolve()  # an OSError here is a not-run result, never an escape
        errors = [_checked(c) for c in claims]
        results: list[dict | None] = [
            _setup_failure(root, c, err) if err else None for c, err in zip(claims, errors)
        ]
    except Exception as exc:  # fail closed: nothing has been executed yet
        why = f"主張無法處理，未執行：{safe_text(exc, SHORT_TEXT)}"
        return [{"ac_id": safe_text(getattr(c, "ac_id", "?")), "kind": safe_text(getattr(c, "kind", "?")),
                 "ok": False, "detail": bound_limit(why, CLAIM_DETAIL), "log_path": "", "log_sha256": ""}
                for c in claims]
    valid = [c for c, err in zip(claims, errors) if err is None]
    if valid:
        ran = iter(_run_valid_claims(root, cfg, valid, commit))
        results = [r if r is not None else next(ran) for r in results]
    return results  # type: ignore[return-value]


def _run_valid_claims(root: Path, cfg: VerifyConfig, claims: list[Claim], commit: str | None) -> list[dict]:
    try:
        sha = commit or snapshot_commit(root)
        with clean_worktree(root, sha) as wt:
            if cfg.install_command:
                install_log = root / LOGS_DIR / f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}-claims-install.log"
                install_log.parent.mkdir(parents=True, exist_ok=True)
                with install_log.open("wb") as log:
                    code = _run_logged(cfg.install_command, wt, log, DEFAULT_TIMEOUT_S)
                if code != 0:
                    return [_setup_failure(root, c, f"install_command exited {code}") for c in claims]
            return [execute_claim(root, cfg, c, wt) for c in claims]
    except (SnapshotError, OSError) as exc:
        return [_setup_failure(root, c, f"clean worktree failed: {safe_text(exc, EXC_TEXT)}") for c in claims]


def _setup_failure(root: Path, claim: Claim, why: str) -> dict:
    log_path = _log_path(root, claim)
    with log_path.open("wb") as log:
        _w(log, f"# claim {safe_repr(claim.ac_id)} kind={safe_repr(claim.kind)}\n[claim FAILED] {why}\n")
    return {
        "ac_id": claim.ac_id if isinstance(claim.ac_id, str) else safe_repr(claim.ac_id),
        "kind": claim.kind if isinstance(claim.kind, str) else safe_repr(claim.kind),
        "ok": False, "detail": bound_limit(why, CLAIM_DETAIL),
        "log_path": str(log_path), "log_sha256": _sha256(log_path),
    }
