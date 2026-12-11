"""MCP bundle `verify` (installed as `skillpack-verify`).

Agents can only *state* specs and claims or *ask* the verifier to run things.
There is deliberately no tool that writes a receipt or a pass: every receipt
comes from `engine`, which records what the system itself ran (G7).

Project root: the `project_root` argument of each tool, else the server's
working directory (resolved to its git top level).
"""
from __future__ import annotations

import re
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

import yaml

from . import engine
from .claims import KINDS as CLAIM_KINDS
from .boundary import InvalidInput, LINE_BOUND, public_entry
from .config import EXC_TEXT, safe_repr, safe_text
from .init import git_toplevel
from .spec import _parse_spec, FEATURE_RE, legacy_marked, legacy_target

_CLAIM_KEYS = {"ac_id", "kind", "spec", "how_to_reproduce", "expected"}


def _claim_call_ids(call: dict) -> dict:
    """ALL identifiers of a submit_claim call, the ones nested in the claim
    payload included -- validated by public_entry before anything runs."""
    claim = call.get("claim")
    if not isinstance(claim, dict):
        raise InvalidInput("參數 'claim' 必須是物件 {ac_id, kind, spec}；不接受自由文字")
    named = {k: call[k] for k in ("root", "project_root", "feature") if k in call}
    named["ac_id"] = claim.get("ac_id")
    named["kind"] = claim.get("kind")
    return named


def _log(msg: str) -> None:
    print(f"[skillpack-verify] {msg}", file=sys.stderr, flush=True)


def resolve_root(project_root: str | Path | None = None) -> Path:
    base = Path(project_root).expanduser() if project_root else Path.cwd()
    base = base.resolve()
    return git_toplevel(base) or base


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_jsonable(v) for v in obj]
    return obj


# ---------------------------------------------------------------- impls


def _spec_text(feature: str, paths: list[str], ids: list[str], texts: list[str], title: str) -> str:
    """The spec file spec_import writes; paths go through YAML (quoted as
    needed, never wrapped), every other value verbatim (AC-130)."""
    front = yaml.safe_dump({"feature": feature, "paths": paths}, sort_keys=False, allow_unicode=True,
                           width=float("inf"))
    lines = ["---", front.rstrip("\n"), "---", "# " + title, ""]
    lines += ["- [" + aid + "] " + t for aid, t in zip(ids, texts)]  # verbatim data (AC-128)
    return "\n".join(lines) + "\n"


def _round_trip_problems(spec: Any, feature: str, paths: list[str], ids: list[str], texts: list[str],
                         title: str) -> list[str]:
    """Why the parsed spec differs from what was asked for (empty = exact).
    Everything the parser derives is compared: feature, paths, title, AC ids,
    texts, legacy flags -- an import can never create a legacy AC (AC-130)."""
    problems = []
    if spec.feature != feature:
        problems.append("feature 讀回不同")
    if spec.paths != paths:
        bad = [i for i, p in enumerate(paths, start=1) if p not in spec.paths]
        problems.append(f"paths 讀回不同（第 {', '.join(map(str, bad)) or '?'} 項）")
    if spec.title != title:
        problems.append("title 讀回不同（開頭或結尾不可有空白）")
    if [a.id for a in spec.acs] != ids:
        problems.append("AC 編號讀回不同")
    for i, (ac, t) in enumerate(zip(spec.acs, texts), start=1):
        if ac.legacy or legacy_target(ac) is not None:
            problems.append(f"第 {i} 條 AC 以 (legacy) 結尾，會被讀成 legacy AC；匯入不能建立 legacy AC")
        elif ac.text != t:
            problems.append(f"第 {i} 條 AC 讀回不同（開頭或結尾不可有空白）")
    return problems


@public_entry("result", ("root", "feature"))
def spec_import_impl(root: Path, feature: str, paths: list[str], acs: list[str], title: str = "") -> dict:
    # `feature` was validated by public_entry ([a-z0-9-]+, length cap).
    if not isinstance(title, str) or not isinstance(paths, (list, tuple)) \
            or not isinstance(acs, (list, tuple, type(None))):
        return {"ok": False, "error": "title 必須是字串，paths 與 acs 必須是清單"}
    if any(not isinstance(a, str) for a in acs or []):
        return {"ok": False, "error": "acs 必須是字串清單"}
    texts = list(acs or [])
    # Forbidden characters are refused before anything else; nothing is
    # cleaned or rewritten -- what is accepted is written verbatim (AC-130).
    if not texts or any(not t.strip() or "\n" in t or "\r" in t for t in texts):
        return {"ok": False, "error": "acs 必須是非空、單行（不含 \\n、\\r）的可測試敘述清單"}
    if "\n" in title or "\r" in title:
        return {"ok": False, "error": "title 必須是單行文字（不含 \\n、\\r）"}
    # The legacy marker is refused in texts and title alike, before any write:
    # an import can never create (or look like) a legacy AC (AC-130).
    if any(legacy_marked(t) for t in texts):
        return {"ok": False, "error": "acs 不可以 (legacy) 結尾（任何大小寫）：匯入不能建立 legacy AC"}
    if legacy_marked(title):
        return {"ok": False, "error": "title 不可以 (legacy) 結尾（任何大小寫）：匯入不能建立 legacy AC"}
    if any(not isinstance(p, str) or not p.strip() or p.startswith("/") or ".." in Path(p).parts
           for p in paths or []):
        return {"ok": False, "error": "paths 必須是相對於專案的 glob，不可含 .. 或絕對路徑"}
    path = Path(root) / "specs" / f"{feature}.md"
    ids = [f"AC-{feature}-{i}" for i in range(1, len(texts) + 1)]
    try:
        text = _spec_text(feature, list(paths or []), ids, texts, title or feature)
        text.encode("utf-8")
        parsed = _parse_spec(path, text)
    except (ValueError, yaml.YAMLError) as exc:  # UnicodeEncodeError is a ValueError
        return {"ok": False, "error": f"規格無法寫成可讀回的文字，未寫入：{safe_text(exc, EXC_TEXT)}"}
    problems = _round_trip_problems(parsed, feature, list(paths or []), ids, texts, title or feature)
    if problems:
        return {"ok": False, "error": "規格讀回後會與輸入不同，未寫入：" + "；".join(problems)}
    existed = path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return {"ok": True, "path": str(path), "ac_ids": ids, "replaced": existed}


@public_entry("result", normalize=_claim_call_ids)
def submit_claim_impl(root: Path, feature: str, claim: dict) -> dict:
    """MCP entry: `public_entry` validates the ids and turns any error into a
    bounded failure; the claim itself is validated by engine.submit_claim."""
    if not isinstance(claim, dict):
        return {"ok": False, "error": "claim 必須是物件 {ac_id, kind, spec}；不接受自由文字"}
    extra = set(claim) - _CLAIM_KEYS
    if extra:
        return {"ok": False, "error": f"claim 有不支援的欄位：{safe_text(', '.join(sorted(map(safe_text, extra))))}"}
    kind = claim.get("kind")
    if kind not in CLAIM_KINDS:
        return {"ok": False, "error": f"kind 必須是 {', '.join(CLAIM_KINDS)} 之一（不接受自由文字證據）：{safe_repr(kind)}"}
    spec = claim.get("spec")
    if spec is None:
        spec = {}
        for key in ("how_to_reproduce", "expected"):
            part = claim.get(key)
            if part is not None and not isinstance(part, dict):
                return {"ok": False, "error": f"{safe_text(key, LINE_BOUND)} 必須是物件（結構化），不接受自由文字"}
            spec.update(part or {})
    if not isinstance(spec, dict) or not spec:
        return {"ok": False, "error": "claim.spec 必須是非空物件"}
    # Raw ac_id/feature/kind/spec go straight to the validator (engine.submit_claim).
    return engine.submit_claim(root, feature, claim.get("ac_id", ""), kind, spec)


@public_entry("result", ("root",))
def status_impl(root: Path) -> dict:
    sts = engine.status(root)
    return {
        "root": str(root),
        "features": [asdict(s) for s in sts],
        "summary": [engine.summary_line(s, Path(root).name) for s in sts],
    }


# ---------------------------------------------------------------- server


def build_server(default_root: Path | None = None):
    from mcp.server.mcpserver import MCPServer

    def root_of(project_root: str | None) -> Path:
        return resolve_root(project_root) if project_root else resolve_root(default_root)

    server = MCPServer(
        name="skillpack-verify",
        instructions=(
            "TDD+SDD verifier. Write specs with spec_import, write tests named with the AC id "
            "(e.g. test_ac_login_1), then verify_red (tests must fail), implement, verify_green "
            "(runs tests + mutation in a clean worktree), verify_selfcheck, request_review (Codex). "
            "Use submit_claim for non-test evidence; the system re-runs it. You cannot write "
            "receipts or mark anything as passed yourself. verify_status shows remaining gaps."
        ),
    )

    @server.tool(description="Write specs/<feature>.md: frontmatter {feature, paths} and one "
                             "`- [AC-<feature>-<n>] <text>` line per acceptance criterion.")
    @public_entry("result", ("project_root", "feature"))
    def spec_import(feature: str, paths: list[str], acs: list[str], title: str = "",
                    project_root: str | None = None) -> dict:
        return spec_import_impl(root_of(project_root), feature, paths, acs, title)

    @server.tool(description="Submit a structured claim {ac_id, kind: test|command|http|artifact|ui, "
                             "spec}. The system runs it now in a clean worktree and records what it saw.")
    @public_entry("result", normalize=_claim_call_ids)
    def submit_claim(feature: str, claim: dict, project_root: str | None = None) -> dict:
        return _jsonable(submit_claim_impl(root_of(project_root), feature, claim))

    @server.tool(description="Run the AC tests; accepted (and recorded) only if they fail for real "
                             "(a broken suite is never a red light).")
    @public_entry("result", ("project_root", "feature", "ac_ids"))
    def verify_red(feature: str, ac_ids: list[str] | None = None, project_root: str | None = None) -> dict:
        return _jsonable(engine.red(root_of(project_root), feature, ac_ids or []))

    @server.tool(description="Run the feature's AC tests in a clean worktree, record the result, "
                             "then run mutation testing on changed lines.")
    @public_entry("result", ("project_root", "feature"))
    def verify_green(feature: str, project_root: str | None = None) -> dict:
        return _jsonable(engine.green(root_of(project_root), feature))

    @server.tool(description="Run the strict self-check (full suite, weakening, untested changes, "
                             "TODOs, lint, claims) and record it.")
    @public_entry("result", ("project_root", "feature"))
    def verify_selfcheck(feature: str, project_root: str | None = None) -> dict:
        return _jsonable(engine.selfcheck(root_of(project_root), feature))

    @server.tool(description="Ask Codex (read-only) to review the feature; rounds are unlimited unless "
                             "codex.max_rounds is set in .verify/config.yaml. "
                             "Codex unavailable = review-missing (never a pass).")
    @public_entry("result", ("project_root", "feature"))
    def request_review(feature: str, project_root: str | None = None) -> dict:
        return _jsonable(engine.review(root_of(project_root), feature))

    @server.tool(description="Per-feature status: AC states, green flag, gaps, mutation score, review.")
    @public_entry("result", ("project_root",))
    def verify_status(project_root: str | None = None) -> dict:
        return _jsonable(status_impl(root_of(project_root)))

    return server


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="skillpack-verify-mcp", description="Serve the verify bundle over MCP stdio.")
    parser.add_argument("--root", default=None, help="project root (default: server cwd)")
    args = parser.parse_args(argv)
    root = resolve_root(args.root)
    _log(f"serving verify tools for {root} over stdio")
    build_server(root if args.root else None).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
