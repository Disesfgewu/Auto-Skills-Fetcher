"""Run the project's test command (normally in a clean worktree) and parse JUnit.

A broken suite (command missing, crash, collection/syntax error, no JUnit
file, no test cases) is reported through `RunResult.error`; it is never the
same thing as a failing test, so it can never be recorded as a red light.
"""
from __future__ import annotations

import hashlib
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from .config import VerifyConfig
from .snapshot import SnapshotError, clean_worktree, snapshot_commit
from .spec import normalize_ac

LOGS_DIR = ".verify/logs"

Status = Literal["passed", "failed", "error", "skipped"]


@dataclass
class Case:
    name: str
    classname: str
    status: Status
    ac_ids: list[str] = field(default_factory=list)


@dataclass
class RunResult:
    exit_code: int
    cases: list[Case]
    log_path: Path
    log_sha256: str
    error: str | None
    snapshot: str
    duration_s: float


# ---------------------------------------------------------------- JUnit


def _ac_ids(classname: str, name: str) -> list[str]:
    out: list[str] = []
    for s in (name, classname, f"{classname}.{name}"):
        ac = normalize_ac(s)
        if ac and ac not in out:
            out.append(ac)
    return out


def parse_junit(path: Path) -> list[Case]:
    """Every `<testcase>` in the file (any nesting of testsuites)."""
    root = ET.parse(path).getroot()
    cases: list[Case] = []
    for tc in root.iter("testcase"):
        name = tc.get("name", "")
        classname = tc.get("classname", "")
        tags = {child.tag for child in tc}
        status: Status
        if "error" in tags:
            status = "error"
        elif "failure" in tags:
            status = "failed"
        elif "skipped" in tags:
            status = "skipped"
        else:
            status = "passed"
        cases.append(Case(name, classname, status, _ac_ids(classname, name)))
    return cases


def cases_for_ac(result: RunResult, ac_id: str) -> list[Case]:
    want = normalize_ac(ac_id) or ac_id
    return [c for c in result.cases if want in c.ac_ids]


# ---------------------------------------------------------------- selection


def _is_pytest(cmd: list[str]) -> bool:
    return any(Path(part).name in ("pytest", "py.test") for part in cmd)


def _pytest_k(select: list[str]) -> str:
    terms: list[str] = []
    for s in select:
        ac = normalize_ac(s)
        # Python identifiers can't hold '-', so AC ids appear as ac_x_n in names.
        term = ("ac_" + ac[3:].replace("-", "_")) if ac else s
        if term not in terms:
            terms.append(term)
    return " or ".join(terms)


def _selected(case: Case, select: list[str]) -> bool:
    full = f"{case.classname}.{case.name}".lower()
    for s in select:
        ac = normalize_ac(s)
        if ac and ac in case.ac_ids:
            return True
        if not ac and s.lower() in full:
            return True
    return False


# ---------------------------------------------------------------- running


def _run_logged(cmd: list[str], cwd: Path, log, timeout: float | None) -> int:
    log.write(f"$ {' '.join(cmd)}\n  (cwd: {cwd})\n".encode())
    log.flush()
    try:
        proc = subprocess.run(
            cmd, cwd=cwd, stdout=log, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, timeout=timeout,
        )
        code = proc.returncode
    except FileNotFoundError as exc:
        log.write(f"command not found: {exc}\n".encode())
        code = 127
    except subprocess.TimeoutExpired:
        log.write(f"timed out after {timeout}s\n".encode())
        code = 124
    except OSError as exc:
        log.write(f"cannot run command: {exc}\n".encode())
        code = 126
    log.write(f"[exit {code}]\n".encode())
    log.flush()
    return code


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def run_tests(
    root: Path,
    cfg: VerifyConfig,
    *,
    select: list[str] | None = None,
    clean: bool = True,
    timeout: float | None = None,
) -> RunResult:
    root = Path(root).resolve()
    logs = root / LOGS_DIR
    logs.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    error: str | None = None
    exit_code = -1
    cases: list[Case] = []

    snapshot = ""
    snap_error: str | None = None
    try:
        snapshot = snapshot_commit(root)
    except (SnapshotError, OSError) as exc:
        snap_error = f"snapshot failed: {exc}"

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    log_path = logs / f"{stamp}-{(snapshot or 'nosnap')[:8]}.log"

    with log_path.open("wb") as log, ExitStack() as stack:
        log.write(f"# verify run snapshot={snapshot or '-'} clean={clean}\n".encode())
        cwd = root
        if clean and snap_error:
            error = snap_error
        elif clean:
            try:
                cwd = stack.enter_context(clean_worktree(root, snapshot))
            except (SnapshotError, OSError) as exc:
                error = f"worktree failed: {exc}"

        if error is None and not cfg.test_command:
            error = "no test_command configured"

        if error is None and clean and cfg.install_command:
            code = _run_logged(cfg.install_command, cwd, log, timeout)
            if code != 0:
                error = f"install_command exited {code}"

        if error is None:
            junit = Path(cfg.junit_path)
            junit = junit if junit.is_absolute() else cwd / junit
            junit.parent.mkdir(parents=True, exist_ok=True)
            junit.unlink(missing_ok=True)

            cmd = list(cfg.test_command)
            if select and _is_pytest(cmd):
                cmd += ["-k", _pytest_k(select)]
            exit_code = _run_logged(cmd, cwd, log, timeout)

            if exit_code not in (0, 1):
                error = f"test command exited {exit_code} (broken suite, not a test failure)"
            elif not junit.is_file():
                error = f"no JUnit report at {cfg.junit_path}"
            else:
                kept = log_path.with_suffix(".junit.xml")
                shutil.copyfile(junit, kept)
                try:
                    cases = parse_junit(kept)
                except ET.ParseError as exc:
                    error = f"unparseable JUnit report: {exc}"
                if error is None:
                    if select:
                        cases = [c for c in cases if _selected(c, select)]
                    if not cases:
                        error = "no test cases were reported"
                    elif exit_code == 0 and any(c.status in ("failed", "error") for c in cases):
                        error = "exit 0 but JUnit reports failures"
        if error:
            log.write(f"[verify error] {error}\n".encode())
    # Worktree is gone here (ExitStack closed) and the log is complete.
    if error:
        cases = []
    return RunResult(
        exit_code=exit_code,
        cases=cases,
        log_path=log_path,
        log_sha256=_sha256(log_path),
        error=error,
        snapshot=snapshot,
        duration_s=time.monotonic() - started,
    )
