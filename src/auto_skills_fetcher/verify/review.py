"""Codex third-party review (spec §5.5, plan Task E).

Codex runs read-only, returns JSON constrained by ``REVIEW_SCHEMA``; anything
unparseable or a missing/failed codex yields ``verdict: "missing"`` (never pass).
Codex never writes receipts: this module only returns a dict for the engine.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

from .config import EXC_TEXT, safe_repr, safe_text, source_lines
from .boundary import REVIEW_STRING, bound, path_bytes

_ISSUE = {
    "type": "object",
    "additionalProperties": False,
    "required": ["kind", "file", "line", "issue", "why"],
    "properties": {
        # defect: the CURRENT implementation violates an AC / crashes / corrupts
        # data (reproduced). test-gap: behaviour verified correct, but the AC's
        # tests would not catch some wrong implementation.
        # hardening: only reachable with malformed/contrived input or an
        # environment fault, consequence limited to a worse error (see prompt).
        "kind": {"type": "string", "enum": ["defect", "test-gap", "hardening"]},
        "file": {"type": "string"},
        "line": {"type": ["integer", "null"]},
        "issue": {"type": "string"},
        "why": {"type": "string"},
    },
}

REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["verdict", "blocking", "non_blocking", "proposed_tests", "disputes_resolved"],
    "properties": {
        "verdict": {"type": "string", "enum": ["pass", "blocked"]},
        "blocking": {"type": "array", "items": _ISSUE},
        "non_blocking": {"type": "array", "items": _ISSUE},
        "proposed_tests": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["ac_id", "filename", "content", "rationale"],
                "properties": {
                    "ac_id": {"type": "string"},
                    "filename": {"type": "string"},
                    "content": {"type": "string"},
                    "rationale": {"type": "string"},
                },
            },
        },
        "disputes_resolved": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "accepted", "why"],
                "properties": {
                    "id": {"type": "string"},
                    "accepted": {"type": "boolean"},
                    "why": {"type": "string"},
                },
            },
        },
    },
}

_MAX_SECTION = 60_000


def _clip(text: str) -> str:
    text = text or ""
    if len(text) <= _MAX_SECTION:
        return text
    return text[:_MAX_SECTION] + f"\n…（已截斷，原長 {len(text)} 字元；請直接讀取工作目錄中的檔案）"


HARDENING_DEFINITION = (
    "`hardening`: the problem is only reachable with malformed, contrived, or hostile-by-construction input "
    "or an environment fault (e.g. NUL bytes in argv, invalid schema types, unreadable paths, multi-line error "
    "text), AND its consequence is limited to a worse error message, an uncaught exception / non-zero exit, or "
    "work done before the rejection. It is NOT hardening (it stays `defect`) if it can make any gate report "
    "pass/green when it should not, lose or corrupt receipts/user data, weaken the hash chain or the review "
    "itself, execute something unintended, or misbehave on ordinary valid input."
)


def build_prompt(
    spec_text: str,
    diff: str,
    tests: str,
    status_summary: str,
    prior_disputes: list[dict],
) -> str:
    disputes = json.dumps(prior_disputes or [], ensure_ascii=False, indent=2)
    return f"""你是獨立的第三方程式碼審查者。開發者是另一個 AI agent，它的任何說法都不算證據。
你只能讀取工作目錄（唯讀沙箱），不得修改任何檔案。

## 審查規則（嚴格遵守）

1. **預設判定為不通過**：只有在你確認規格中每一條 AC 都有正確的實作時，verdict 才能是 "pass"；否則一律 "blocked"。
2. **找不到證據就列為 blocking**：某條 AC 若找不到對應的實作或測試、測試只是空殼（沒有 assert、永遠通過、被 skip）、或測試沒有真正驗證 AC 的敘述，就列為 blocking，並在 why 寫明缺少什麼證據。
3. **只列真正會出錯的問題**：blocking 只放會造成錯誤行為、違反 AC、資料遺失、安全漏洞或測試失效的問題。不挑小毛病：命名、風格、排版、註解、可讀性等一律不要列出。
3a. **每個問題都要標 kind**：`defect` 表示你重現或確認了「目前的實作」違反 AC、會崩潰或會損壞資料；`test-gap` 表示你已經檢查過目前的行為是正確的，只是這條 AC 的測試抓不到某種錯誤的實作（測試可以更嚴格）。只有在你確實檢查過目前行為正確時才能用 `test-gap`；不確定時一律標 `defect`。`test-gap` 只會被記錄、不會擋下（測試強度另由突變測試把關）。不論放在 blocking 或 non_blocking，系統都依 kind 判定：任何 `defect`（或沒有標 kind）都會擋下，non_blocking 只應放 `test-gap`。
3b. **`hardening`（強韌度）**：符合下列定義的問題標 `hardening`，只會被記錄、不會擋下。定義原文：

{HARDENING_DEFINITION}

4. **每一條 AC 都要提出對抗性測試**：針對每一條 AC 至少提出一個 proposed_tests，專門攻擊邊界條件、錯誤輸入、反例或容易被敷衍的地方。測試名稱要包含 AC 編號（例如 test_ac_login_1_xxx），filename 只能是單純檔名，content 是完整可執行的測試檔。
5. **裁決先前的爭議**：下方「先前爭議」是開發者對上一輪 blocking 的反駁。逐條判斷，在 disputes_resolved 填入 id、accepted（反駁成立為 true）與理由。反駁沒有可重現的證據就不成立。
6. 有任何 blocking 時 verdict 必須是 "blocked"。
7. 每個問題都要給 file 與 line（無法定位時 line 填 null）。
8. 最後只輸出符合指定 JSON schema 的 JSON，不要輸出其他文字。

## 規格（SDD，含所有 AC）

{_clip(spec_text)}

## 系統執行狀態摘要（由驗證器產生，可信）

{_clip(status_summary) or "（無）"}

## 本次變更 diff

```diff
{_clip(diff) or "（無 diff，請直接檢查工作目錄）"}
```

## 對應測試

{_clip(tests) or "（未提供，請自行在工作目錄中找出對應測試）"}

## 先前爭議（請逐條裁決）

```json
{disputes}
```
"""


def _missing(error: str, round_no: int, tree: str | None) -> dict:
    return {
        "verdict": "missing",
        "error": bound(error),
        "blocking": [],
        "non_blocking": [],
        "proposed_tests": [],
        "disputes_resolved": [],
        "round": round_no,
        "tree_hash": tree,
    }


def _fallback_tree_hash(root: Path) -> str:
    try:
        from .snapshot import git_run

        code, listed, _err = git_run(root, "ls-files", "-z", "-co", "--exclude-standard")
        if code != 0:
            raise subprocess.CalledProcessError(code, "git ls-files")
        out = [f for f in listed.split("\0") if f]
    except (OSError, subprocess.CalledProcessError):
        out = [str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()]
    h = hashlib.sha256()
    for rel in sorted(out):
        if rel.startswith((".verify/", ".git/")) or rel.endswith(".md") or rel.startswith(("docs/", "specs/")):
            continue
        p = root / rel
        if p.is_file():
            h.update(path_bytes(rel) + b"\0" + hashlib.sha256(p.read_bytes()).hexdigest().encode() + b"\n")
    return h.hexdigest()


def _tree_hash(root: Path) -> str:
    try:  # Task A modules; fall back if not present yet
        from .config import load_config
        from .hashing import tree_hash

        return tree_hash(root, load_config(root))
    except Exception:
        return _fallback_tree_hash(root)


def _git(root: Path, *args: str) -> str:
    from .snapshot import git_run

    try:
        code, out, _err = git_run(root, *args)
        return out if code == 0 else ""
    except OSError:
        return ""


def _parse_output(text: str) -> dict | None:
    text = (text or "").strip()
    if not text:
        return None
    candidates = [text]
    fence = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidates += list(reversed(fence))
    lines = source_lines(text)
    if lines:
        candidates.append(lines[-1])
    start = text.find("{")
    if start != -1:
        candidates.append(text[start : text.rfind("}") + 1])
    for c in candidates:
        try:
            data = json.loads(c)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return None


NON_DEFECT_KINDS = ("test-gap", "hardening")


def _kind(value: Any) -> str:
    """`test-gap` / `hardening` only when Codex said exactly that; anything
    else (missing, unknown, malformed) is a `defect` -- doubt must block."""
    return value if isinstance(value, str) and value in NON_DEFECT_KINDS else "defect"


def _issues(raw: Any) -> list[dict]:
    out = []
    # A non-list value that is present (e.g. a bare string) is one issue.
    items = raw if isinstance(raw, list) else [] if raw in (None, "") else [raw]
    for it in items:
        if not isinstance(it, dict):
            # Malformed but present: keep it (a dropped blocking item could
            # turn a block into a pass).
            out.append({"kind": "defect", "file": "", "line": None, "issue": str(it), "why": "malformed codex issue"})
            continue
        line = it.get("line")
        out.append({
            "kind": _kind(it.get("kind")),
            "file": str(it.get("file") or ""),
            "line": line if isinstance(line, int) and not isinstance(line, bool) else None,
            "issue": str(it.get("issue") or ""),
            "why": str(it.get("why") or ""),
        })
    return out


def _safe_name(name: str, ac_id: str, idx: int) -> str:
    base = Path(str(name or "").replace("\\", "/")).name
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base).lstrip(".")
    if not base:
        base = f"test_{re.sub(r'[^a-z0-9]+', '_', ac_id.lower()).strip('_') or 'proposed'}_{idx}.py"
    return base


def _write_proposed(root: Path, feature: str, raw: Any) -> list[dict]:
    out_dir = root / ".verify" / "codex-proposed" / feature
    result: list[dict] = []
    items = [t for t in (raw if isinstance(raw, list) else []) if isinstance(t, dict)]
    if items:
        out_dir.mkdir(parents=True, exist_ok=True)
    used: set[str] = set()
    for i, t in enumerate(items, 1):
        ac_id = str(t.get("ac_id") or "")
        base = _safe_name(str(t.get("filename") or ""), ac_id, i)
        stem, dot, ext = base.rpartition(".")
        name, n = base, i
        # Re-check every candidate against this batch AND the files already on
        # disk: a renamed proposal never overwrites another one (AC-120).
        while name in used or os.path.lexists(out_dir / name):
            name = f"{stem or base}_{n}{dot}{ext}" if dot else f"{base}_{n}"
            n += 1
        used.add(name)
        path = out_dir / name
        content = str(t.get("content") or "")
        with open(path, "x", encoding="utf-8") as fh:  # exclusive create: never overwrite
            fh.write(content)
        result.append({
            "ac_id": ac_id,
            "filename": name,
            "path": str(path),
            "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "rationale": str(t.get("rationale") or ""),
        })
    return result


def _normalize(
    data: dict, root: Path, feature: str, round_no: int, tree: str, block_on_test_gaps: bool = False,
    block_on_hardening: bool = False,
) -> dict:
    verdict = data.get("verdict")
    if verdict not in ("pass", "blocked"):
        return _missing(f"invalid verdict from codex: {safe_repr(verdict)}", round_no, tree)
    for key in ("blocking", "non_blocking"):
        # The schema requires both lists: missing / null / '' is malformed output,
        # never "no findings" (AC-126); a present but wrong value is a defect below.
        if data.get(key) is None or data.get(key) == "":
            return _missing(f"codex output has no {safe_text(key)} list", round_no, tree)
    raw_blocking = bound(_issues(data.get("blocking")), REVIEW_STRING[0])
    raw_non_blocking = bound(_issues(data.get("non_blocking")), REVIEW_STRING[0])
    findings = raw_blocking + raw_non_blocking
    # 【使用者】2026-12-01: every finding is classified by its kind, whichever
    # list Codex put it in. Any defect (missing/unknown kind included) blocks;
    # only test gaps may be non-blocking (unless block_on_test_gaps).
    blocking_kinds = {"defect"} | ({"test-gap"} if block_on_test_gaps else set()) \
        | ({"hardening"} if block_on_hardening else set())
    blocks = [f["kind"] in blocking_kinds for f in findings]
    blocking = [f for f, b in zip(findings, blocks) if b]
    non_blocking = [f for f, b in zip(findings, blocks) if not b]
    # The verdict comes only from the classified findings, never from Codex's
    # verdict string or the list an item was put in. The one exception: a
    # "blocked" with no findings at all is malformed and stays blocked
    # (recorded as a defect so it is visible), never a silent pass.
    if not findings and verdict == "blocked":
        blocking = [{"kind": "defect", "file": "", "line": None,
                     "issue": "Codex 回傳 blocked 但沒有列出任何問題（格式不符）",
                     "why": "malformed codex output: blocked without findings"}]
    verdict = "blocked" if blocking else "pass"
    disputes = []
    for d in data.get("disputes_resolved") or []:
        if isinstance(d, dict):
            disputes.append({"id": str(d.get("id") or ""), "accepted": d.get("accepted") is True, "why": str(d.get("why") or "")})
    return {
        "verdict": verdict,
        "blocking": blocking,
        "non_blocking": non_blocking,
        "test_gaps": sum(1 for i in blocking + non_blocking if i.get("kind") == "test-gap"),
        "hardening": sum(1 for i in blocking + non_blocking if i.get("kind") == "hardening"),
        "proposed_tests": _write_proposed(root, feature, data.get("proposed_tests")),
        "disputes_resolved": disputes,
        "round": round_no,
        "tree_hash": tree,
    }


def run_codex_review(
    root: Path,
    spec: Any,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    round_no: int,
    diff: str | None = None,
    tests: str | None = None,
    status_summary: str = "",
    prior_disputes: list[dict] | None = None,
    base: str = "HEAD",
    model: str | None = None,
    timeout: int = 1800,
    tree_hash: str | None = None,
    block_on_test_gaps: bool = False,
    block_on_hardening: bool = False,
) -> dict:
    """Run ``codex exec`` read-only with an output schema; ``spec`` is duck-typed
    (needs ``.feature``, ``.acs`` with ``.id``/``.text``, ``.file``)."""
    root = Path(root)
    tree = tree_hash or _tree_hash(root)
    spec_file = Path(spec.file)
    try:
        spec_text = spec_file.read_text(encoding="utf-8")
    except OSError:
        spec_text = ""
    ac_lines = "\n".join(f"- [{a.id}] {a.text}" for a in spec.acs)
    spec_text = f"feature: {spec.feature}\n\n所有 AC：\n{ac_lines}\n\n規格原文：\n{spec_text}"
    if diff is None:
        diff = _git(root, "diff", base) + _git(root, "diff", "--cached", base)
    prompt = build_prompt(spec_text, diff, tests or "", status_summary, prior_disputes or [])

    with tempfile.TemporaryDirectory(prefix="verify-review-") as td:
        schema_path = Path(td) / "schema.json"
        out_path = Path(td) / "last.json"
        schema_path.write_text(json.dumps(REVIEW_SCHEMA), encoding="utf-8")
        cmd = ["codex", "exec", "--sandbox", "read-only", "--skip-git-repo-check", "-C", str(root),
               "--output-schema", str(schema_path), "-o", str(out_path)]
        if model:
            cmd += ["-m", model]
        cmd.append("-")
        try:
            cp = runner(cmd, input=prompt, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:  # FileNotFoundError, TimeoutExpired
            return _missing(f"codex unavailable: {safe_text(exc, EXC_TEXT)}", round_no, tree)
        if cp.returncode != 0:
            err = (cp.stderr or cp.stdout or "").strip()[-2000:]
            return _missing(f"codex exited {cp.returncode}: {err}", round_no, tree)
        text = out_path.read_text(encoding="utf-8") if out_path.is_file() else ""
        data = _parse_output(text) or _parse_output(cp.stdout or "")
    if data is None:
        return _missing("codex output is not parseable JSON", round_no, tree)
    return _normalize(data, root, spec.feature, round_no, tree, block_on_test_gaps, block_on_hardening)
