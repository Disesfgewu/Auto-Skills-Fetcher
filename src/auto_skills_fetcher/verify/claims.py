"""Execute agent claims (G7 evidence contract) inside a clean worktree.

An agent only *states* a claim (`{ac_id, kind, spec}`); the verifier re-runs
it itself, in a detached worktree of a snapshot commit, never in the agent's
working directory. Every execution writes a log under `.verify/logs/` and the
result carries only the log path and its SHA-256, never the log text.
"""
from __future__ import annotations

import hashlib
import json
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

from .config import VerifyConfig
from .runner import LOGS_DIR, _is_pytest, _pytest_k, _run_logged, _selected, _sha256, parse_junit
from .snapshot import SnapshotError, clean_worktree, snapshot_commit

ClaimKind = Literal["test", "command", "http", "artifact", "ui"]
KINDS: tuple[str, ...] = ("test", "command", "http", "artifact", "ui")

DEFAULT_TIMEOUT_S = 600.0
UNSUPPORTED_UI = "unsupported: playwright 未安裝"


@dataclass
class Claim:
    ac_id: str
    kind: str
    spec: dict[str, Any] = field(default_factory=dict)


class _Fail(Exception):
    """Claim check failed; message is the result detail."""


# ---------------------------------------------------------------- logging


def _log_path(root: Path, claim: Claim) -> Path:
    logs = root / LOGS_DIR
    logs.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    tag = re.sub(r"[^A-Za-z0-9-]+", "_", f"{claim.ac_id}-{claim.kind}")[:60]
    return logs / f"{stamp}-claim-{tag}.log"


def _w(log: BinaryIO, text: str) -> None:
    log.write(text.encode("utf-8", "replace"))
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
        cases = parse_junit(junit)
    except Exception as exc:  # ParseError and friends
        raise _Fail(f"unparseable JUnit report: {exc}") from exc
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
        raise _Fail(f"cannot run command: {exc}") from exc
    stdout = proc.stdout.decode("utf-8", "replace")
    _w(log, "--- stdout\n" + stdout + "\n--- stderr\n"
       + proc.stderr.decode("utf-8", "replace") + f"\n[exit {proc.returncode}]\n")
    problems = []
    if proc.returncode != expect_exit:
        problems.append(f"exit {proc.returncode} != expected {expect_exit}")
    contains = spec.get("stdout_contains")
    if contains is not None and str(contains) not in stdout:
        problems.append(f"stdout does not contain {contains!r}")
    regex = spec.get("stdout_regex")
    if regex is not None and not re.search(str(regex), stdout):
        problems.append(f"stdout does not match /{regex}/")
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
    wait_s = float(spec.get("wait_s", 10))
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
                raise _Fail(f"cannot start server: {exc}") from exc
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
                raise _Fail(f"no response from {url} within {wait_s}s ({last_err})")
            time.sleep(0.2)

    text = payload.decode("utf-8", "replace")
    _w(log, f"{method} {url} -> {status}\n--- body\n{text[:65536]}\n")
    problems = []
    if status != expect_status:
        problems.append(f"status {status} != expected {expect_status}")
    contains = spec.get("body_contains")
    if contains is not None and str(contains) not in text:
        problems.append(f"body does not contain {contains!r}")
    if problems:
        raise _Fail("; ".join(problems))
    return f"{method} {url} -> {status}"


def _validate_schema(instance: Any, schema: dict) -> str | None:
    try:
        import jsonschema
    except ImportError:
        return "unsupported: jsonschema 未安裝"
    try:
        jsonschema.validate(instance, schema)
    except jsonschema.ValidationError as exc:
        return f"json_schema violation: {exc.message}"
    except jsonschema.SchemaError as exc:
        return f"invalid json_schema: {exc.message}"
    return None


def _run_artifact(spec: dict, workdir: Path, log: BinaryIO) -> str:
    rel = spec.get("path")
    if not rel:
        raise _Fail("artifact claim needs a 'path'")
    target = (workdir / str(rel)).resolve()
    if Path(str(rel)).is_absolute() or not _is_inside(target, workdir.resolve()):
        raise _Fail(f"artifact path escapes the worktree: {rel}")
    if not target.is_file():
        _w(log, f"missing artifact {rel}\n")
        raise _Fail(f"artifact not found: {rel}")
    content = target.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    _w(log, f"artifact {rel} size={len(content)} sha256={digest}\n")
    problems = []
    want = spec.get("sha256")
    if want is not None and str(want).lower() != digest:
        problems.append(f"sha256 {digest} != expected {want}")
    contains = spec.get("contains")
    if contains is not None and str(contains) not in content.decode("utf-8", "replace"):
        problems.append(f"content does not contain {contains!r}")
    schema = spec.get("json_schema")
    if schema is not None:
        try:
            instance = json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            problems.append(f"not valid JSON: {exc}")
        else:
            err = _validate_schema(instance, schema)
            if err:
                problems.append(err)
    if problems:
        _w(log, "\n".join(problems) + "\n")
        raise _Fail("; ".join(problems))
    return f"artifact {rel} checks passed (sha256 {digest[:12]})"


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
    timeout_ms = int(float(spec.get("wait_s", 10)) * 1000)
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
                    raise _Fail(f"cannot open {url}: {exc}") from exc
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
                    raise _Fail(f"unknown ui step action {action!r}")
            except _Fail:
                raise
            except Exception as exc:
                raise _Fail(f"step {i} ({action}) failed: {exc}") from exc
        try:
            page.wait_for_selector(str(selector), timeout=timeout_ms)
        except Exception as exc:
            raise _Fail(f"selector {selector!r} not found: {exc}") from exc
        _w(log, f"assert_selector {selector} found\n")
    return f"selector {selector} found"


# ---------------------------------------------------------------- public API


def execute_claim(root: Path, cfg: VerifyConfig, claim: Claim, workdir: Path) -> dict:
    """Run one claim in `workdir` (a clean worktree); returns
    `{ac_id, kind, ok, detail, log_path, log_sha256}` (+ `unsupported` for ui
    without playwright)."""
    root = Path(root).resolve()
    workdir = Path(workdir).resolve()
    log_path = _log_path(root, claim)
    timeout = float(claim.spec.get("timeout_s", DEFAULT_TIMEOUT_S)) if isinstance(claim.spec, dict) else DEFAULT_TIMEOUT_S
    result: dict[str, Any] = {"ac_id": claim.ac_id, "kind": claim.kind}
    with log_path.open("wb") as log:
        _w(log, f"# claim {claim.ac_id} kind={claim.kind}\n# spec {json.dumps(claim.spec, ensure_ascii=False, default=str)}\n# workdir {workdir}\n")
        try:
            refusal = _worktree_ok(root, workdir)
            if refusal:
                raise _Fail(refusal)
            if not isinstance(claim.spec, dict):
                raise _Fail("claim spec must be a mapping")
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
                raise _Fail(f"unknown claim kind {claim.kind!r} (allowed: {', '.join(KINDS)})")
            result.update(ok=True, detail=detail)
        except _Unsupported as exc:
            result.update(ok=False, detail=str(exc), unsupported=True)
        except _Fail as exc:
            result.update(ok=False, detail=str(exc))
        except Exception as exc:  # never let a claim crash the verifier
            result.update(ok=False, detail=f"verifier error: {type(exc).__name__}: {exc}")
        _w(log, f"[claim {'ok' if result['ok'] else 'FAILED'}] {result['detail']}\n")
    result["log_path"] = str(log_path)
    result["log_sha256"] = _sha256(log_path)
    return result


def run_claims(
    root: Path, cfg: VerifyConfig, claims: list[Claim], *, commit: str | None = None
) -> list[dict]:
    """Snapshot (or use `commit`), check it out in one clean worktree, run
    `install_command` once, then execute every claim there in order."""
    root = Path(root).resolve()
    if not claims:
        return []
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
        return [_setup_failure(root, c, f"clean worktree failed: {exc}") for c in claims]


def _setup_failure(root: Path, claim: Claim, why: str) -> dict:
    log_path = _log_path(root, claim)
    with log_path.open("wb") as log:
        _w(log, f"# claim {claim.ac_id} kind={claim.kind}\n[claim FAILED] {why}\n")
    return {
        "ac_id": claim.ac_id, "kind": claim.kind, "ok": False, "detail": why,
        "log_path": str(log_path), "log_sha256": _sha256(log_path),
    }
