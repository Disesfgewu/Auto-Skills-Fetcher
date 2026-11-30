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
from .config import VerifyConfig, classify, load_config
from .receipts import compute_status
from .selfcheck import _check_weakening, changed_files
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
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


# ---------------------------------------------------------------- git helpers


def _git(root: Path, *args: str, check: bool = True) -> str:
    cp = subprocess.run(["git", *args], cwd=root, env=git_env(), capture_output=True, text=True,
                        errors="replace")
    if check and cp.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {cp.stderr.strip()}")
    return cp.stdout if cp.returncode == 0 else ""


def _has_head(root: Path) -> bool:
    return subprocess.run(["git", "rev-parse", "--verify", "-q", "HEAD^{commit}"], cwd=root,
                          env=git_env(), capture_output=True).returncode == 0


def git_content_hash(root: Path, cfg: VerifyConfig, treeish: str | None) -> str:
    """`hashing.tree_hash` computed from git objects instead of the working
    tree: the index (`treeish=None`, i.e. what is about to be committed) or a
    tree-ish such as HEAD."""
    root = Path(root)
    entries: list[tuple[str, str]] = []  # (path, blob sha)
    if treeish is None:
        raw = _git(root, "ls-files", "-s", "-z")
        for rec in filter(None, raw.split("\0")):
            meta, path = rec.split("\t", 1)
            mode, sha, _stage = meta.split()
            if mode != "160000":
                entries.append((path, sha))
    else:
        raw = _git(root, "ls-tree", "-r", "-z", treeish)
        for rec in filter(None, raw.split("\0")):
            meta, path = rec.split("\t", 1)
            mode, typ, sha = meta.split()
            if typ == "blob":
                entries.append((path, sha))
    entries = sorted({(p, s) for p, s in entries if classify(p, cfg) != "ignored"})
    h = hashlib.sha256()
    if not entries:
        return h.hexdigest()
    proc = subprocess.run(["git", "cat-file", "--batch"], cwd=root, env=git_env(),
                          input="".join(f"{s}\n" for _, s in entries).encode(), capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(f"git cat-file failed: {proc.stderr.decode(errors='replace')}")
    buf, pos = proc.stdout, 0
    for path, _sha in entries:
        nl = buf.index(b"\n", pos)
        header = buf[pos:nl].split()
        size = int(header[2])
        content = buf[nl + 1: nl + 1 + size]
        pos = nl + 1 + size + 1
        h.update(f"{path}\0{hashlib.sha256(content).hexdigest()}\n".encode("utf-8"))
    return h.hexdigest()


def _parse_diff(text: str) -> dict[str, dict[str, Any]]:
    """`git diff -U0` -> selfcheck's `{path: {status, added, removed}}`."""
    out: dict[str, dict[str, Any]] = {}
    cur: dict[str, Any] | None = None
    old: str | None = None
    n = 0
    for line in text.splitlines():
        if line.startswith("diff --git "):
            cur, old = None, None
            continue
        if line.startswith("--- ") and cur is None:
            p = line[4:].strip()
            old = None if p == "/dev/null" else p[2:] if p[:2] in ("a/", "b/") else p
            continue
        if line.startswith("+++ ") and cur is None:
            p = line[4:].strip()
            new = None if p == "/dev/null" else p[2:] if p[:2] in ("a/", "b/") else p
            path = new or old
            if path is None:
                continue
            st = "deleted" if new is None else ("added" if old is None else "modified")
            cur = out.setdefault(path, {"status": st, "added": [], "removed": []})
            continue
        if cur is None:
            continue
        m = _HUNK_RE.match(line)
        if m:
            n = int(m.group(1))
        elif line.startswith("+"):
            cur["added"].append((n, line[1:]))
            n += 1
        elif line.startswith("-"):
            cur["removed"].append(line[1:])
    return out


def _ci_base(root: Path) -> str | None:
    base = os.environ.get("VERIFY_BASE", "").strip()
    if base:
        return base
    ref = os.environ.get("GITHUB_BASE_REF", "").strip()
    if ref:
        mb = _git(root, "merge-base", f"origin/{ref}", "HEAD", check=False).strip()
        if mb:
            return mb
    parent = _git(root, "rev-parse", "--verify", "-q", "HEAD~1", check=False).strip()
    return parent or None


# ---------------------------------------------------------------- session files


def session_files_from_transcript(root: Path, transcript: Path) -> list[str] | None:
    """Repo-relative files this Claude Code session edited (Edit/Write/
    MultiEdit/NotebookEdit tool calls). None if the transcript is unreadable."""
    root = Path(root).resolve()
    try:
        lines = Path(transcript).read_text(encoding="utf-8").splitlines()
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


def _feature_of_files(root: Path, specs: list[Spec], cfg: VerifyConfig, files: list[str]) -> list[str]:
    from .engine import features_for_file

    feats: list[str] = []
    for rel in files:
        for f in features_for_file(root, specs, cfg, rel):
            if f not in feats:
                feats.append(f)
    return feats


def _untested(cfg: VerifyConfig, specs: list[Spec], diff: dict[str, dict]) -> list[str]:
    return [p for p, info in sorted(diff.items())
            if info["status"] != "deleted" and classify(p, cfg) == "impl" and not features_for_path(specs, p)]


def gate(
    root: Path,
    mode: Mode,
    *,
    session_files: list[str] | None = None,
    rerun_suite: bool | None = None,
) -> tuple[bool, str]:
    root = Path(root).resolve()
    if mode not in ("stop", "precommit", "ci"):
        raise ValueError(f"unknown gate mode {mode!r}")
    if not (root / ".verify").is_dir():
        return True, "verify 尚未在此專案初始化（skillpack verify init），不阻擋"
    cfg = load_config(root)
    specs = load_specs(root)
    by_name = {s.feature: s for s in specs}
    problems: list[str] = []

    if mode == "stop":
        dirty = changed_files(root)
        files = sorted(dirty) if session_files is None else sorted(set(session_files) & set(dirty))
        current = None
    elif mode == "precommit":
        base = "HEAD" if _has_head(root) else EMPTY_TREE
        diff_text = _git(root, "diff", "--cached", "-U0", "--no-color", "--no-ext-diff", "--no-renames", base, "--")
        dirty = _parse_diff(diff_text)
        files = sorted(dirty)
        current = git_content_hash(root, cfg, None)
    else:
        base = _ci_base(root)
        diff_text = _git(root, "diff", "-U0", "--no-color", "--no-ext-diff", "--no-renames",
                         base or EMPTY_TREE, "HEAD", "--")
        dirty = _parse_diff(diff_text)
        files = sorted(dirty)
        current = git_content_hash(root, cfg, "HEAD")

    features = _feature_of_files(root, specs, cfg, files)
    if current is None:
        from .hashing import tree_hash

        current = tree_hash(root, cfg)

    red_features: dict[str, list[str]] = {}
    for f in features:
        spec = by_name[f]
        st = compute_status(root, spec, current, cfg.mutation_threshold)
        if st.green:
            if mode == "stop":
                state.reset_stop_block(root, f)
            continue
        bad = [f"{a}={s}" for a, s in st.acs.items() if s != "pass"]
        red_features[f] = ([f"AC：{', '.join(bad)}"] if bad else []) + st.gaps

    if mode in ("precommit", "ci"):
        untested = _untested(cfg, specs, dirty)
        if untested:
            problems.append("未受測變更（不屬於任何 spec 的 paths）：" + ", ".join(untested))
        weak = _check_weakening(cfg, dirty)
        if not weak["ok"]:
            problems.append("測試被弱化：" + weak["detail"].replace("\n", "；"))
        if rerun_suite if rerun_suite is not None else mode == "ci":
            from .runner import run_tests

            res = run_tests(root, cfg, clean=True)
            failing = [f"{c.classname}.{c.name}" for c in res.cases if c.status in ("failed", "error")]
            if res.error or res.exit_code != 0 or failing:
                problems.append("乾淨環境重跑完整測試未通過：" + (res.error or ", ".join(failing[:10]) or f"exit {res.exit_code}"))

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
        lines.append(f"- feature {f} 未全綠{tag}：")
        lines += [f"    · {g}" for g in gaps]
    lines += [f"- {p}" for p in problems]

    ok = not blocking and not problems
    if ok and not lines:
        scope = ", ".join(features) if features else "（沒有變更的 feature）"
        return True, f"verify gate ({mode})：通過 {scope}"
    head = f"verify gate ({mode})：{'通過（有缺口，交給使用者）' if ok else '擋下'}"
    hint = {
        "stop": "請補齊缺口：skillpack verify red/green/selfcheck/review <feature>，或用 verify MCP 工具。",
        "precommit": "請先讓收據對應要 commit 的內容（verify green/selfcheck/review 後再 git add）。",
        "ci": "收據必須對應 PR head；請在本機重跑 verify 流程並提交收據。",
    }[mode]
    return ok, "\n".join([head, *lines, hint])


# ---------------------------------------------------------------- install


def _py_cmd(*args: str) -> str:
    env = f"PYTHONPATH={shlex.quote(str(SRC_DIR))}"
    return " ".join([env, shlex.quote(sys.executable), "-m", CLI_MODULE, *args])


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _hooks_dir(root: Path) -> Path:
    p = Path(_git(root, "rev-parse", "--git-path", "hooks").strip())
    return p if p.is_absolute() else root / p


def _install_precommit(root: Path) -> str:
    hooks = _hooks_dir(root)
    hooks.mkdir(parents=True, exist_ok=True)
    hook = hooks / "pre-commit"
    note = ""
    if hook.exists() and MARKER not in hook.read_text(encoding="utf-8", errors="replace"):
        bak = hooks / "pre-commit.bak"
        if bak.exists():
            bak = hooks / f"pre-commit.bak.{_stamp()}"
            note = f"（原有 pre-commit.bak 保留，舊 hook 另存 {bak.name}）"
        shutil.move(str(hook), str(bak))
        note = note or f"（原有 hook 已備份為 {bak.name} 並串接執行）"
    py = f"PYTHONPATH={shlex.quote(str(SRC_DIR))}${{PYTHONPATH:+:$PYTHONPATH}}"
    script = f"""#!/bin/sh
# {MARKER}: managed pre-commit hook (re-run `skillpack verify init` to refresh)
hook_dir=$(dirname "$0")
if [ -x "$hook_dir/pre-commit.bak" ]; then
  "$hook_dir/pre-commit.bak" "$@" || exit $?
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
            raise ValueError(f"{path} is not a JSON object; not modified")
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"{path}: 'hooks' is not an object; not modified")
    stop = hooks.setdefault("Stop", [])
    if not isinstance(stop, list):
        raise ValueError(f"{path}: 'hooks.Stop' is not a list; not modified")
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
        return f"Claude Code Stop hook：{path}（已是最新）"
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
    return f"Claude Code Stop hook：{path}{backup}"


def _pip_spec() -> str:
    url = _git(PACKAGE_ROOT, "remote", "get-url", "origin", check=False).strip() if (PACKAGE_ROOT / ".git").exists() else ""
    if url.startswith("git@github.com:"):
        url = "https://github.com/" + url[len("git@github.com:"):]
    return f"git+{url}" if url.startswith("http") else "auto-skills-fetcher"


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


def _branch(root: Path) -> str:
    b = _git(root, "symbolic-ref", "--short", "-q", "HEAD", check=False).strip()
    return b or "main"


def _install_workflow(root: Path) -> str:
    path = root / ".github" / "workflows" / "verify.yml"
    text = WORKFLOW.format(marker=MARKER, branch=_branch(root), pip_spec=_pip_spec(), module=CLI_MODULE)
    note = ""
    if path.is_file():
        old = path.read_text(encoding="utf-8")
        if old == text:
            return f"CI workflow：{path}（已是最新）"
        if MARKER not in old:
            bak = path.with_name(f"verify.yml.bak-{_stamp()}")
            bak.write_text(old, encoding="utf-8")
            note = f"（原檔備份為 {bak.name}）"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return f"CI workflow：{path}{note}"


def _install_codeowners(root: Path) -> str:
    path = root / ".github" / "CODEOWNERS"
    name = _git(root, "config", "user.name", check=False).strip()
    owner = "@" + (re.sub(r"[^A-Za-z0-9_.-]", "", name) or "OWNER")
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    want = ["/.verify/config.yaml", "/.github/workflows/verify.yml"]
    existing = {ln.split()[0] for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")}
    add = [w for w in want if w not in existing]
    if not add:
        return f"CODEOWNERS：{path}（已包含驗證設定）"
    block = f"\n# {MARKER}: verifier config and CI gate must be reviewed by the owner — 請把 {owner} 改成實際的 GitHub 帳號或團隊\n"
    block += "".join(f"{w} {owner}\n" for w in add)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text((text.rstrip("\n") + "\n" if text.strip() else "") + block.lstrip("\n"), encoding="utf-8")
    return f"CODEOWNERS：{path}（擁有者暫填 {owner}，請改成實際帳號）"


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
        f"  gh api -X PUT repos/{repo}/branches/{_branch(root)}/protection --input - <<'EOF'\n"
        f"  {body}\n  EOF"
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
