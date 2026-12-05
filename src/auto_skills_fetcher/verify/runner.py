"""Run the project's test command (normally in a clean worktree) and parse JUnit.

A broken suite (command missing, crash, collection/syntax error, no JUnit
file, no test cases) is reported through `RunResult.error`; it is never the
same thing as a failing test, so it can never be recorded as a red light.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from .config import to_posix, VerifyConfig
from .hashing import case_identity, resolve_case_file
from .snapshot import SnapshotError, clean_worktree, snapshot_commit
from .spec import normalize_ac

LOGS_DIR = ".verify/logs"

Status = Literal["passed", "failed", "error", "skipped", "xpassed"]


@dataclass
class Case:
    name: str
    classname: str
    status: Status
    ac_ids: list[str] = field(default_factory=list)
    # Repo-relative POSIX path of the test file (JUnit `file`/`filepath`,
    # inherited from enclosing testsuites); None when absent (AC-132).
    file: str | None = None
    skipped_subtest: bool = False
    failed_phase: str | None = None

    def __post_init__(self) -> None:
        # Without pytest phase reports, JUnit <failure> represents a test
        # assertion. Structured reports may correct this provenance below.
        if self.status == "failed" and self.failed_phase is None:
            self.failed_phase = "call"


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


_FILE_ATTRS = ("file", "filepath")


def junit_file(value: str | None, base: Path | None = None) -> str | None:
    """A JUnit file location as a repo-relative POSIX path, or None when it is
    missing, empty, or outside the repository: absolute paths count only when
    they lie under `base` (the directory the tests ran in), and no `..`
    segment is accepted (AC-132)."""
    if not isinstance(value, str) or not value:
        return None
    if os.path.isabs(value):
        if base is None:
            return None
        rel = None
        for b in {Path(base), Path(base).resolve()}:
            try:
                rel = Path(value).relative_to(b)
                break
            except ValueError:
                continue
        if rel is None:
            return None
        value = rel.as_posix()
    parts = [p for p in to_posix(value).split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return "/".join(parts)


def _own_file(el: ET.Element, base: Path | None) -> tuple[bool, str | None]:
    for attr in _FILE_ATTRS:
        if attr in el.attrib:
            return True, junit_file(el.attrib[attr], base)
    return False, None


def parse_junit(path: Path, base: Path | None = None) -> list[Case]:
    """Every `<testcase>` in the file (any nesting of testsuites), with its
    file location: the testcase's own `file`/`filepath`, else the nearest
    enclosing element's (testsuite/testsuites), normalised by `junit_file`
    against `base`, the directory the tests ran in."""
    root = ET.parse(path).getroot()
    cases: list[Case] = []
    todo: list[tuple[ET.Element, str | None]] = [(root, None)]
    while todo:
        el, inherited = todo.pop()
        has, own = _own_file(el, base)
        file = own if has else inherited
        if el.tag != "testcase":
            todo.extend((child, file) for child in reversed(list(el)))
            continue
        name = el.get("name", "")
        classname = el.get("classname", "")
        tags = {child.tag for child in el}
        status: Status
        if "error" in tags:
            status = "error"
        elif "failure" in tags:
            status = "failed"
        elif "skipped" in tags:
            status = "skipped"
        else:
            status = "passed"
        cases.append(Case(name, classname, status, _ac_ids(classname, name), file))
    return cases


def same_case(recorded: Any, rerun: Any, fileset: set[str] | None = None) -> bool:
    """Whether a re-run case is the recorded test (AC-135): equal classname
    and name, and the same file. Only an OLD recorded case without `file`
    matches the same-named re-run case in any file; a recorded file must
    equal the re-run's file, or -- when the re-run has none -- its classname
    must name exactly that file among `fileset` (`resolve_case_file`)."""
    rf, rc, rn = case_identity(recorded)
    xf, xc, xn = case_identity(rerun)
    if rc != xc or rn != xn:
        return False
    if rf is None:
        return True
    return resolve_case_file(rerun, fileset) == to_posix(rf)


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


def selected_outcome(cases: list[Case], select: list[str] | None, exit_code: int) -> tuple[list[Case], int]:
    """Keep only the selected cases and the exit code they alone imply.

    `-k` is a substring match (ac_x_1 also runs ac_x_10), so an unselected
    collided case may fail the run: exit 1 with no selected failure is 0.
    Shared by test runs and mutation runs."""
    if not select:
        return cases, exit_code
    cases = [c for c in cases if _selected(c, select)]
    if cases and exit_code == 1 and not any(c.status in ("failed", "error") for c in cases):
        exit_code = 0
    return cases, exit_code


def _pytest_nodeid(case: Case, paths: set[str]) -> str | None:
    """Rebuild pytest's path::class::name from its JUnit case fields."""
    path = resolve_case_file(case, paths)
    if path is None:
        return None
    module = Path(path).with_suffix("").parts
    parts = case.classname.split(".")
    prefix = next((n for n in range(len(module), 0, -1)
                   if tuple(parts[:n]) == module[-n:]), None)
    if prefix is None:
        return None
    return "::".join((path, *parts[prefix:], case.name))


def _apply_pytest_outcomes(cases: list[Case], path: Path, token: str | None = None) -> str | None:
    """Apply structured pytest reports to JUnit cases by exact nodeid."""
    try:
        lines = path.read_text(encoding="utf-8").split("\n")
        records = [json.loads(line) for line in lines if line]
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return "pytest outcomes unavailable or invalid: " + str(exc)
    if not records:
        return "pytest outcomes missing reports"
    if any(not isinstance(r, dict) or not isinstance(r.get("nodeid"), str)
           or not isinstance(r.get("file"), str)
           or r.get("when") not in ("setup", "call", "teardown")
           or r.get("outcome") not in ("passed", "failed", "skipped")
           or not isinstance(r.get("wasxfail"), bool)
           or ("subtest" in r and not isinstance(r["subtest"], bool))
           or (r.get("subtest") and (r["when"] != "call"
                                     or not isinstance(r.get("context"), str)
                                     or not isinstance(r.get("msg"), str))) for r in records):
        return "pytest outcomes contain invalid reports"
    paths = {r["file"] for r in records}
    by_id: dict[str, Case] = {}
    for case in cases:
        nodeid = _pytest_nodeid(case, paths)
        if nodeid is None or nodeid in by_id:
            return "pytest outcomes cannot identify a JUnit case"
        by_id[nodeid] = case
    phases: dict[str, dict[str, dict]] = {nodeid: {} for nodeid in by_id}
    subtests: dict[str, list[dict]] = {nodeid: [] for nodeid in by_id}
    for record in records:
        nodeid = record["nodeid"]
        if nodeid not in by_id:
            return "pytest outcome has no JUnit case: " + nodeid
        if token is not None and record.get("token") != token:
            return "pytest outcomes contain invalid reports"
        if record.get("subtest"):
            subtests[nodeid].append(record)
            continue
        phase = record["when"]
        previous = phases[nodeid].get(phase)
        if previous is not None:
            return "pytest outcomes contain duplicate phase reports: " + nodeid
        phases[nodeid][phase] = record
    for nodeid, case in by_id.items():
        reports = phases[nodeid]
        setup = reports.get("setup")
        call = reports.get("call")
        teardown = reports.get("teardown")
        if setup is None or teardown is None:
            return "pytest outcomes missing setup or teardown report: " + nodeid
        if (call is None) != (setup["outcome"] != "passed"):
            return "pytest outcomes call does not match setup: " + nodeid
        subtest_outcomes = {r["outcome"] for r in subtests[nodeid]}
        case.skipped_subtest = "skipped" in subtest_outcomes
        call_failed = call is not None and (call["outcome"] == "failed" or "failed" in subtest_outcomes)
        phase_error = setup["outcome"] == "failed" or teardown["outcome"] == "failed"
        phase_skipped = setup["outcome"] == "skipped" or (call is not None and call["outcome"] == "skipped")
        if phase_error:
            case.failed_phase = "setup" if setup["outcome"] == "failed" else "teardown"
        elif call_failed:
            case.failed_phase = "call"
        if case.status == "passed":
            if setup["outcome"] != "passed" or call["outcome"] != "passed" or teardown["outcome"] != "passed" or "failed" in subtest_outcomes:
                return "pytest outcomes disagree with passed JUnit case: " + nodeid
            if call["wasxfail"]:
                case.status = "xpassed"
        elif case.status == "skipped":
            if not (phase_skipped or case.skipped_subtest) or phase_error or call_failed:
                return "pytest outcomes disagree with skipped JUnit case: " + nodeid
        elif case.status == "failed" and (not call_failed or phase_error or phase_skipped):
            return "pytest outcomes disagree with failed JUnit case: " + nodeid
        elif case.status == "error" and not phase_error:
            return "pytest outcomes disagree with error JUnit case: " + nodeid
    return None


def _pytest_junit(path: Path) -> bool:
    """Recognise a pytest JUnit report even when the plugin output is absent."""
    root = ET.parse(path).getroot()
    return any(el.tag in ("testsuite", "testsuites") and el.get("name") == "pytest"
               for el in root.iter())


# ---------------------------------------------------------------- running


def _run_logged(cmd: list[str], cwd: Path, log, timeout: float | None,
                *, env: dict[str, str] | None = None) -> int:
    log.write(f"$ {' '.join(cmd)}\n  (cwd: {cwd})\n".encode("utf-8", "surrogateescape"))
    log.flush()
    try:
        proc = subprocess.run(
            cmd, cwd=cwd, stdout=log, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, timeout=timeout, env=env,
        )
        code = proc.returncode
    except FileNotFoundError as exc:
        log.write(f"command not found: {exc}\n".encode("utf-8", "surrogateescape"))
        code = 127
    except subprocess.TimeoutExpired:
        log.write(f"timed out after {timeout}s\n".encode("utf-8", "surrogateescape"))
        code = 124
    except OSError as exc:
        log.write(f"cannot run command: {exc}\n".encode("utf-8", "surrogateescape"))
        code = 126
    log.write(f"[exit {code}]\n".encode("utf-8", "surrogateescape"))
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
    commit: str | None = None,
) -> RunResult:
    """Run the tests in a clean worktree of `commit` (default: a snapshot of
    the working tree incl. untracked files); gates pass the version they gate
    (the index commit for pre-commit, HEAD for CI)."""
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
        snapshot = commit or snapshot_commit(root)
    except (SnapshotError, OSError) as exc:
        snap_error = f"snapshot failed: {exc}"

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    log_path = logs / f"{stamp}-{(snapshot or 'nosnap')[:8]}.log"

    with log_path.open("wb") as log, ExitStack() as stack:
        log.write(f"# verify run snapshot={snapshot or '-'} clean={clean}\n".encode("utf-8", "surrogateescape"))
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
            pytest_command = _is_pytest(cmd)
            if select and pytest_command:
                cmd += ["-k", _pytest_k(select)]
            outcomes_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="verify-pytest-")))
            outcomes = outcomes_dir / "outcomes.jsonl"
            plugin_name = "_asf_verify_outcomes_" + uuid.uuid4().hex
            token = uuid.uuid4().hex
            shutil.copyfile(Path(__file__).with_name("pytest_outcomes.py"),
                            outcomes_dir / (plugin_name + ".py"))
            plugin_path = cwd / (plugin_name + ".py")
            stack.callback(plugin_path.unlink, missing_ok=True)
            shutil.copyfile(Path(__file__).with_name("pytest_outcomes.py"), plugin_path)
            env = os.environ.copy()
            if clean or commit is not None:
                verifier_src = Path(__file__).resolve().parents[2]
                blocked = (root, verifier_src, Path(__file__).resolve().parent)
                kept_paths = []
                for entry in env.get("PYTHONPATH", "").split(os.pathsep):
                    if not entry:
                        continue
                    path = Path(entry)
                    # Relative entries can refer to the original checkout at the
                    # caller or to the child checkout after chdir.
                    resolved = ((path.resolve(), (root / path).resolve(), (cwd / path).resolve())
                                if not path.is_absolute() else (path.resolve(),))
                    if any(candidate.is_relative_to(base) for candidate in resolved for base in blocked):
                        continue
                    kept_paths.append(entry)
                env["PYTHONPATH"] = os.pathsep.join((*kept_paths, str(outcomes_dir)))
            else:
                env["PYTHONPATH"] = os.pathsep.join(filter(None, (env.get("PYTHONPATH", ""), str(outcomes_dir))))
            env["PYTEST_PLUGINS"] = ",".join(filter(None, (env.get("PYTEST_PLUGINS", ""), plugin_name)))
            env["AUTO_SKILLS_FETCHER_PYTEST_OUTCOMES"] = str(outcomes)
            env["AUTO_SKILLS_FETCHER_PYTEST_OUTCOMES_TOKEN"] = token
            env["AUTO_SKILLS_FETCHER_PYTEST_OUTCOMES_PLUGIN_DIR"] = str(outcomes_dir)
            exit_code = _run_logged(cmd, cwd, log, timeout, env=env)

            if pytest_command and exit_code not in (124, 126, 127) and not outcomes.exists():
                error = "pytest outcomes plugin could not be loaded (no outcomes report)"
            elif exit_code not in (0, 1):
                error = f"test command exited {exit_code} (broken suite, not a test failure)"
            elif not junit.is_file():
                error = f"no JUnit report at {cfg.junit_path}"
            else:
                kept = log_path.with_suffix(".junit.xml")
                shutil.copyfile(junit, kept)
                try:
                    cases = parse_junit(kept, cwd)
                except ET.ParseError as exc:
                    error = f"unparseable JUnit report: {exc}"
                if error is None:
                    if outcomes.exists() or _pytest_junit(kept):
                        error = _apply_pytest_outcomes(cases, outcomes, token)
                    cases, exit_code = selected_outcome(cases, select, exit_code)
                    if not cases:
                        error = "no test cases were reported"
                    elif exit_code == 0 and any(c.status in ("failed", "error") for c in cases):
                        error = "exit 0 but JUnit reports failures"
        if error:
            log.write(f"[verify error] {error}\n".encode("utf-8", "surrogateescape"))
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
