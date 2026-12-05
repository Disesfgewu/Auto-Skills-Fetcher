"""Three-layer blocking (spec §5.5 "三層阻擋", §6.1): Claude Code Stop hook,
git pre-commit, and CI; plus installing those hooks into a project.

* `stop`: only features touched by this agent session (files from the
  session transcript when available, else the dirty working tree), status
  computed against the working tree. After `MAX_STOP_BLOCKS` consecutive
  blocks of the same feature the hook lets the agent stop, but the feature
  stays red and the gaps are listed (§6.1-8).
* `precommit`: every feature touched by the staged diff, status computed
  against the *staged* content; plus untested impl changes and test
  weakening in the staged diff.
* `ci`: every feature touched by `<base>..HEAD`, status computed against
  HEAD's content; plus untested changes, weakening, and a clean full-suite
  re-run.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from . import state
from .config import classify, EXC_TEXT, load_config, safe_repr, safe_text, source_lines, VerifyConfig
from .boundary import LINE_BOUND, public_entry, SUITE_BOUND
from .hashing import feature_hash, feature_hash_git
from .receipts import compute_status, status_notes
from .selfcheck import _is_test_support, _check_weakening, changed_files, diff_files, untested_files
from .snapshot import git_env
from .spec import Spec, features_for_path, load_specs

Mode = Literal["stop", "precommit", "ci"]

SRC_DIR = Path(__file__).resolve().parents[2]
PACKAGE_ROOT = SRC_DIR.parent
CLI_MODULE = "auto_skills_fetcher.verify.cli_verify"
MARKER = "skillpack-verify"
STOP_MARK = f"{CLI_MODULE} gate --mode stop"
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}


# ---------------------------------------------------------------- git helpers


def _git(root: Path, *args: str, check: bool = True) -> str:
    from .snapshot import git_run

    code, out, err = git_run(root, *args)  # bytes, no newline translation (AC-125)
    if check and code != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {err.strip()}")
    return out if code == 0 else ""


def _has_head(root: Path) -> bool:
    from .snapshot import rev_exists

    return rev_exists(root, "HEAD^{commit}")  # a read failure raises (AC-122)


def _ci_base(root: Path) -> str | None:
    base = os.environ.get("VERIFY_BASE", "").strip()
    if base:
        return base
    from .snapshot import rev_exists

    ref = os.environ.get("GITHUB_BASE_REF", "").strip()
    if ref and rev_exists(root, f"origin/{ref}"):
        from .snapshot import git_run

        code, out, err = git_run(root, "merge-base", f"origin/{ref}", "HEAD")
        if code == 0 and out.strip():
            return out.strip()
        if not (code == 1 and not err.strip()):  # 1 = no common ancestor
            raise OSError(f"git merge-base failed (exit {code}): {' '.join(err.split())[:200]}")
    if not rev_exists(root, "HEAD~1"):
        return None  # the first commit: no parent, legitimately
    return _git(root, "rev-parse", "--verify", "-q", "HEAD~1").strip()


# ---------------------------------------------------------------- session files


def session_files_from_transcript(root: Path, transcript: Path) -> list[str] | None:
    """Repo-relative files this Claude Code session edited (Edit/Write/
    MultiEdit/NotebookEdit tool calls). None if the transcript is unreadable."""
    root = Path(root).resolve()
    try:
        lines = Path(transcript).read_text(encoding="utf-8").split("\n")  # JSONL: \n only
    except (OSError, UnicodeDecodeError):
        return None
    out: set[str] = set()
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        msg = obj.get("message") if isinstance(obj, dict) else None
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not (isinstance(block, dict) and block.get("type") == "tool_use"
                    and block.get("name") in _EDIT_TOOLS):
                continue
            inp = block.get("input") or {}
            fp = inp.get("file_path") or inp.get("notebook_path")
            if not fp:
                continue
            p = Path(fp)
            p = (p if p.is_absolute() else root / p).resolve()
            try:
                out.add(p.relative_to(root).as_posix())
            except ValueError:
                continue
    return sorted(out)


# ---------------------------------------------------------------- gate


def _feature_of_files(
    root: Path, specs: list[Spec], cfg: VerifyConfig, files: list[str], revs: tuple[str | None, ...],
) -> list[str]:
    from .engine import features_for_file

    feats: list[str] = []
    cache: dict = {}  # receipt cases per (feature, rev), read once per gate
    for rel in files:
        for f in features_for_file(root, specs, cfg, rel, revs, cache):
            if f not in feats:
                feats.append(f)
    return feats


_untested = untested_files  # the single shared predicate (AC-123)


def _initialized(root: Path, mode: Mode) -> bool:
    """Whether verify is set up, judged from the version being gated *and*
    the old one (pre-commit: index and HEAD; CI: HEAD and base) plus the
    working tree: each can only switch the gate on, so deleting `.verify`
    from any one of them (e.g. an unstaged `rm -r .verify`) cannot bypass it.
    An unreadable `.verify` (any OSError but FileNotFoundError) propagates."""
    from .snapshot import has_files_under

    try:
        if stat.S_ISDIR((root / ".verify").stat().st_mode):
            return True
        raise NotADirectoryError(f"{root / '.verify'} exists but is not a directory")
    except FileNotFoundError:
        pass
    if mode == "precommit":
        revs = ["", "HEAD"] if _has_head(root) else [""]
    elif mode == "ci":
        base = _ci_base(root)
        revs = ["HEAD", base] if base else ["HEAD"]
    else:
        revs = []
    return any(has_files_under(root, ".verify", r) for r in revs)


@public_entry("gate", ("root", "mode"))
def gate(
    root: Path,
    mode: Mode,
    *,
    session_files: list[str] | None = None,
    rerun_suite: bool | None = None,
) -> tuple[bool, str]:
    """Gate the requested version. Default precommit reruns staged tests or test
    support changes in a clean worktree; CI reruns by default. An explicit
    ``rerun_suite=False`` (``--no-rerun``) uses only best-effort static analysis:
    the clean rerun is the authority for disabled test outcomes."""
    root = Path(root).resolve()
    if mode not in ("stop", "precommit", "ci"):
        raise ValueError(f"unknown gate mode {safe_repr(mode)}")
    if not _initialized(root, mode):
        return True, "verify 尚未在此專案初始化（skillpack verify init），不阻擋"
    # Specs, config and receipts come from the version being gated: the
    # working tree for stop, the index for pre-commit, HEAD for CI -- never
    # the working tree in place of what is committed.
    rev: str | None = {"stop": None, "precommit": "", "ci": "HEAD"}[mode]
    cfg = load_config(root, rev)
    specs = load_specs(root, rev)
    by_name = {s.feature: s for s in specs}
    problems: list[str] = []

    # Content the receipts must match, per feature (spec §6.1-3): the working
    # tree for stop, the staged content for pre-commit, HEAD for CI.
    treeish: str | None
    if mode == "stop":
        dirty = changed_files(root)
        files = sorted(dirty) if session_files is None else sorted(set(session_files) & set(dirty))
        sel_revs: tuple[str | None, ...] = (None, "HEAD")  # working tree and HEAD
    elif mode == "precommit":
        base = "HEAD" if _has_head(root) else EMPTY_TREE
        dirty = diff_files(root, "--cached", base)  # exact names, per-file hunks (AC-137)
        files = sorted(dirty)
        treeish = None
        weak_revs = (base, "")  # base commit vs the staged blobs (`git show :path`)
        sel_revs = ("", base)
    else:
        base = _ci_base(root)
        dirty = diff_files(root, base or EMPTY_TREE, "HEAD")  # exact names, per-file hunks (AC-137)
        files = sorted(dirty)
        treeish = "HEAD"
        weak_revs = (base or EMPTY_TREE, "HEAD")
        sel_revs = ("HEAD", base or EMPTY_TREE)

    # A test file belongs to the features whose AC ids appear in the version
    # being gated *or* the old one (never the working tree in place of the
    # staged/committed blob). Baseline specs (`paths: []`) never gate.
    features = [f for f in _feature_of_files(root, specs, cfg, files, sel_revs) if not by_name[f].baseline]

    red_features: dict[str, list[str]] = {}
    notes: list[str] = []
    for f in features:
        spec = by_name[f]
        if mode == "stop":
            current = feature_hash(root, cfg, spec)
        else:
            current = feature_hash_git(root, cfg, spec, treeish, receipts_rev=rev)
        st = compute_status(root, spec, current, cfg.mutation_threshold, rev=rev)
        if st.green:
            if mode == "stop":
                state.reset_stop_block(root, f)
            if status_notes(st):  # recorded, non-blocking: one line, never a gap
                notes.append(f"- {f}：{'；'.join(status_notes(st))}")
            continue
        if mode == "stop":
            # Compact: one line per feature, no per-AC listing (that is
            # `verify status`'s job); `- feature：` prefix added below.
            red_features[f] = ["；".join([*st.summary, *status_notes(st)]) or "未全綠"]
            continue
        bad = [f"{a}={s}" for a, s in st.acs.items() if s != "pass"]
        # Recorded, non-blocking notes stay visible in every mode (AC-118).
        red_features[f] = ([f"AC：{', '.join(bad)}"] if bad else []) + st.gaps + status_notes(st)

    unreadable = [p for p, info in dirty.items() if info.get("undecodable") and classify(p, cfg) != "ignored"]
    if unreadable:
        problems.append("無法以 UTF-8 解碼或檔案過大，無法驗證變更：" + ", ".join(sorted(unreadable)))

    if mode in ("precommit", "ci"):
        untested = _untested(cfg, specs, dirty)
        if untested:
            problems.append("未受測變更（不屬於任何 spec 的 paths）：" + ", ".join(untested))
        # Whole-file AST counts from the versions being gated, never the working tree.
        should_rerun = (rerun_suite if rerun_suite is not None else
                        mode == "ci" or mode == "precommit" and any(
                            classify(path, cfg) == "test" or _is_test_support(path)
                            for path in dirty))
        if should_rerun:
            from .runner import run_tests
            from .snapshot import index_commit

            # Re-run exactly what is gated: the index for pre-commit, HEAD for
            # CI -- never a snapshot of the (possibly different) working tree.
            try:
                commit = index_commit(root) if mode == "precommit" else _git(
                    root, "rev-parse", "--verify", "HEAD^{commit}").strip()
            except (OSError, RuntimeError) as exc:
                commit = ""
                problems.append(f"無法取得要重跑的版本：{safe_text(exc, EXC_TEXT)}")
            res = run_tests(root, cfg, clean=True, commit=commit) if commit else None
        else:
            res = None
        weak = _check_weakening(cfg, dirty, root, weak_revs[0], weak_revs[1],
                                cases=res.cases if res is not None else None)
        if not weak["ok"]:
            problems.append("測試被弱化：" + weak["detail"].replace("\n", "；"))
        if res is not None:
            failing = [f"{c.classname}.{c.name}" for c in res.cases if c.status in ("failed", "error")]
            if res.error or res.exit_code != 0 or failing:
                problems.append("乾淨環境重跑完整測試未通過：" + safe_text(res.error or ", ".join(failing[:10]) or f"exit {safe_text(res.exit_code)}", SUITE_BOUND))

    released: list[str] = []
    if mode == "stop":
        for f in list(red_features):
            if state.bump_stop_block(root, f) > state.MAX_STOP_BLOCKS:
                released.append(f)
                state.reset_stop_block(root, f)

    blocking = {f: g for f, g in red_features.items() if f not in released}
    lines: list[str] = []
    for f, gaps in red_features.items():
        tag = "（已連續被擋 3 次，放行；feature 仍為紅燈，請使用者處理）" if f in released else ""
        if mode == "stop":
            lines.append(f"- {f}：{gaps[0]}{safe_text(tag)}")
            continue
        lines.append(f"- feature {f} 未全綠{safe_text(tag)}：")
        lines += [f"    · {g}" for g in gaps]
    lines += [f"- {p}" for p in problems]

    ok = not blocking and not problems
    if ok and not lines:
        scope = ", ".join(features) if features else "（沒有變更的 feature）"
        return True, "\n".join([f"verify gate ({safe_text(mode, LINE_BOUND)})：通過 {scope}", *notes])
    head = f"verify gate ({mode})：{'通過（有缺口，交給使用者）' if ok else '擋下'}"
    hint = {
        "stop": "請補齊缺口（逐條 AC 見 skillpack verify status）：skillpack verify red/green/selfcheck/review <feature>，或用 verify MCP 工具。",
        "precommit": "請先讓收據對應要 commit 的內容（verify green/selfcheck/review 後再 git add）。",
        "ci": "收據必須對應 PR head；請在本機重跑 verify 流程並提交收據。",
    }[mode]
    return ok, "\n".join([head, *lines, *notes, hint])  # green features' notes on every exit


# ---------------------------------------------------------------- install


def _py_cmd(*args: str) -> str:
    env = f"PYTHONPATH={shlex.quote(str(SRC_DIR))}"
    return " ".join([env, shlex.quote(sys.executable), "-m", CLI_MODULE, *args])


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _hooks_dir(root: Path) -> Path:
    p = Path(_git(root, "rev-parse", "--git-path", "hooks").strip())
    return p if p.is_absolute() else root / p


_CHAINED_RE = re.compile(r'^chained="\$hook_dir/(pre-commit\.bak(?:\.[A-Za-z0-9_.-]+)?)"$', re.M)


def _install_precommit(root: Path) -> str:
    hooks = _hooks_dir(root)
    hooks.mkdir(parents=True, exist_ok=True)
    hook = hooks / "pre-commit"
    note = ""
    chained = "pre-commit.bak"
    current = hook.read_text(encoding="utf-8", errors="replace") if hook.exists() else None
    if current is not None and MARKER not in current:
        bak = hooks / "pre-commit.bak"
        if bak.exists():
            bak = hooks / f"pre-commit.bak.{_stamp()}"
            note = f"（原有 pre-commit.bak 保留，舊 hook 另存 {bak.name}）"
        shutil.move(str(hook), str(bak))
        chained = bak.name  # chain the hook being replaced, not an older backup
        note = note or f"（原有 hook 已備份為 {bak.name} 並串接執行）"
    elif current is not None:
        m = _CHAINED_RE.search(current)  # re-install: keep chaining the same backup
        if m:
            chained = m.group(1)
    py = f"PYTHONPATH={shlex.quote(str(SRC_DIR))}${{PYTHONPATH:+:$PYTHONPATH}}"
    script = f"""#!/bin/sh
# {MARKER}: managed pre-commit hook (re-run `skillpack verify init` to refresh)
hook_dir=$(dirname "$0")
chained="$hook_dir/{chained}"
if [ -x "$chained" ]; then
  "$chained" "$@" || exit $?
fi
{py} exec {shlex.quote(sys.executable)} -m {CLI_MODULE} gate --mode precommit
"""
    hook.write_text(script, encoding="utf-8")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return f"pre-commit hook：{hook}{note}"


def _install_claude_stop(root: Path) -> str:
    path = root / ".claude" / "settings.json"
    before = path.read_text(encoding="utf-8") if path.is_file() else None
    data: dict[str, Any] = {}
    if before is not None and before.strip():
        data = json.loads(before)
        if not isinstance(data, dict):
            raise ValueError(f"{safe_text(path)} is not a JSON object; not modified")
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"{safe_text(path)}: 'hooks' is not an object; not modified")
    stop = hooks.setdefault("Stop", [])
    if not isinstance(stop, list):
        raise ValueError(f"{safe_text(path)}: 'hooks.Stop' is not a list; not modified")
    cmd = _py_cmd("gate", "--mode", "stop", "--hook-json")
    ours = {"type": "command", "command": cmd, "timeout": 120}
    found = False
    for entry in stop:
        for h in (entry.get("hooks") or []) if isinstance(entry, dict) else []:
            if isinstance(h, dict) and STOP_MARK in str(h.get("command", "")):
                if not found:
                    h.update(ours)
                    found = True
    if not found:
        stop.append({"hooks": [ours]})
    after = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if before == after:
        return f"Claude Code Stop hook：{safe_text(path, LINE_BOUND)}（已是最新）"
    backup = ""
    if before is not None:
        bak = path.with_name(f"settings.json.bak-{_stamp()}")
        n = 1
        while bak.exists():
            bak = path.with_name(f"settings.json.bak-{_stamp()}-{n}")
            n += 1
        bak.write_text(before, encoding="utf-8")
        backup = f"（備份：{bak.name}）"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("settings.json.skillpack-tmp")
    tmp.write_text(after, encoding="utf-8")
    os.replace(tmp, path)
    return f"Claude Code Stop hook：{safe_text(path, LINE_BOUND)}{backup}"


def _pip_spec() -> str:
    url = _git(PACKAGE_ROOT, "remote", "get-url", "origin", check=False).strip() if (PACKAGE_ROOT / ".git").exists() else ""
    if url.startswith("git@github.com:"):
        url = "https://github.com/" + url[len("git@github.com:"):]
    return f"git+{safe_text(url, LINE_BOUND)}" if url.startswith("http") else "auto-skills-fetcher"


WORKFLOW = """# {marker}: managed workflow (re-run `skillpack verify init` to refresh)
# Re-runs the full suite in a clean worktree and checks that the committed
# receipts (.verify/receipts) are intact, all-pass, reviewed and match HEAD.
name: verify
on:
  pull_request:
  push:
    branches: [{branch}]
jobs:
  verify:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: Install skillpack verifier
        env:
          SKILLPACK_PIP_SPEC: "{pip_spec}"
        run: |
          python -m pip install --upgrade pip
          python -m pip install "$SKILLPACK_PIP_SPEC" pytest
      - name: Install project (if it is a Python package)
        run: |
          if [ -f pyproject.toml ] || [ -f setup.py ]; then python -m pip install -e . || true; fi
      - name: Verify gate
        run: python -m {module} gate --mode ci
"""


def _default_branch(root: Path) -> str:
    """The remote's default branch (`refs/remotes/origin/HEAD`), else `main`.
    CI must gate pushes to the default branch, not whatever branch `init`
    happened to run on."""
    ref = _git(root, "symbolic-ref", "-q", "refs/remotes/origin/HEAD", check=False).strip()
    prefix = "refs/remotes/origin/"
    if ref.startswith(prefix) and ref[len(prefix):]:
        return ref[len(prefix):]
    return "main"


def _install_workflow(root: Path) -> str:
    path = root / ".github" / "workflows" / "verify.yml"
    text = WORKFLOW.format(marker=MARKER, branch=_default_branch(root), pip_spec=_pip_spec(), module=CLI_MODULE)
    note = ""
    if path.is_file():
        old = path.read_text(encoding="utf-8")
        if old == text:
            return f"CI workflow：{safe_text(path, LINE_BOUND)}（已是最新）"
        if MARKER not in old:
            bak = path.with_name(f"verify.yml.bak-{_stamp()}")
            bak.write_text(old, encoding="utf-8")
            note = f"（原檔備份為 {bak.name}）"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return f"CI workflow：{safe_text(path, LINE_BOUND)}{note}"


_GH_OWNER_RE = re.compile(r"github\.com[:/]+([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)/")


def _github_owner_from_url(url: str) -> str | None:
    """`@owner` from a GitHub remote URL (https, ssh, scp-like), else None."""
    m = _GH_OWNER_RE.search(url or "")
    return f"@{safe_text(m.group(1), LINE_BOUND)}" if m else None


def _fallback_codeowner(root: Path) -> str:
    """CODEOWNERS handle when `origin` is not a GitHub remote: a sanitized git
    user.name, else `@OWNER` (either way a placeholder the user must fix)."""
    name = _git(root, "config", "user.name", check=False).strip()
    return "@" + (re.sub(r"[^A-Za-z0-9_.-]", "", name) or "OWNER")


def _install_codeowners(root: Path) -> str:
    path = root / ".github" / "CODEOWNERS"
    from_remote = _github_owner_from_url(_git(root, "remote", "get-url", "origin", check=False).strip())
    owner = from_remote or _fallback_codeowner(root)
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    want = ["/.verify/config.yaml", "/.github/workflows/verify.yml"]
    existing = {ln.split()[0] for ln in source_lines(text) if ln.strip() and not ln.lstrip().startswith("#")}
    add = [w for w in want if w not in existing]
    if not add:
        return f"CODEOWNERS：{safe_text(path, LINE_BOUND)}（已包含驗證設定）"
    hint = "（擁有者取自 origin remote）" if from_remote else f" — 請把 {owner} 改成實際的 GitHub 帳號或團隊"
    block = f"\n# {MARKER}: verifier config and CI gate must be reviewed by the owner{hint}\n"
    block += "".join(f"{w} {owner}\n" for w in add)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text((text.rstrip("\n") + "\n" if text.strip() else "") + block.lstrip("\n"), encoding="utf-8")
    if from_remote:
        return f"CODEOWNERS：{safe_text(path, LINE_BOUND)}（擁有者 {owner}，取自 origin remote）"
    return f"CODEOWNERS：{safe_text(path, LINE_BOUND)}（擁有者暫填 {owner}，請改成實際帳號）"


def _protection_command(root: Path) -> str:
    url = _git(root, "remote", "get-url", "origin", check=False).strip()
    m = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?$", url)
    repo = f"{m.group(1)}/{m.group(2)}" if m else "OWNER/REPO"
    body = json.dumps({
        "required_status_checks": {"strict": True, "contexts": ["verify"]},
        "enforce_admins": True,
        "required_pull_request_reviews": {"require_code_owner_reviews": True},
        "restrictions": None,
    })
    return (
        "branch protection（只印出、不執行；確認後自行執行）：\n"
        f"  gh api -X PUT repos/{repo}/branches/{_default_branch(root)}/protection --input - <<'EOF'\n"
        f"  {safe_text(body, LINE_BOUND)}\n  EOF"
    )


def install(root: Path, agents: list[str] | tuple[str, ...] = ("claude",)) -> list[str]:
    """Install pre-commit, the Claude Code Stop hook (project settings), the CI
    workflow and CODEOWNERS; returns human-readable lines (incl. the printed,
    never executed, branch-protection command)."""
    root = Path(root).resolve()
    out = [_install_precommit(root)]
    for agent in agents:
        if agent == "claude":
            out.append(_install_claude_stop(root))
        else:
            out.append(f"{agent}：沒有可阻擋收尾的 hook，改由 pre-commit 與 CI 阻擋")
    out.append(_install_workflow(root))
    out.append(_install_codeowners(root))
    out.append(_protection_command(root))
    return out
