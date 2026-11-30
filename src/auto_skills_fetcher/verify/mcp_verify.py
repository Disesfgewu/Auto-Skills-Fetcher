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

from . import engine
from .claims import KINDS as CLAIM_KINDS
from .init import git_toplevel
from .spec import FEATURE_RE

_CLAIM_KEYS = {"ac_id", "kind", "spec", "how_to_reproduce", "expected"}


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


def spec_import_impl(root: Path, feature: str, paths: list[str], acs: list[str], title: str = "") -> dict:
    if not isinstance(feature, str) or not re.fullmatch(FEATURE_RE, feature):
        return {"ok": False, "error": f"feature 名稱 {feature!r} 不合法（只能用 [a-z0-9-]）"}
    texts = [str(a).strip() for a in (acs or [])]
    texts = [re.sub(r"^\s*[-*]?\s*\[AC-[^\]]*\]\s*", "", t) for t in texts]
    if not texts or any(not t or "\n" in t for t in texts):
        return {"ok": False, "error": "acs 必須是非空、單行的可測試敘述清單"}
    if any(not isinstance(p, str) or not p.strip() or p.startswith("/") or ".." in Path(p).parts
           for p in paths or []):
        return {"ok": False, "error": "paths 必須是相對於專案的 glob，不可含 .. 或絕對路徑"}
    import yaml

    front = yaml.safe_dump({"feature": feature, "paths": [p.strip() for p in paths or []]},
                           sort_keys=False, allow_unicode=True)
    lines = ["---", front.rstrip("\n"), "---", f"# {title.strip() or feature}", ""]
    ids = []
    for i, t in enumerate(texts, start=1):
        aid = f"AC-{feature}-{i}"
        ids.append(aid)
        lines.append(f"- [{aid}] {t}")
    path = Path(root) / "specs" / f"{feature}.md"
    existed = path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"ok": True, "path": str(path), "ac_ids": ids, "replaced": existed}


def submit_claim_impl(root: Path, feature: str, claim: dict) -> dict:
    if not isinstance(claim, dict):
        return {"ok": False, "error": "claim 必須是物件 {ac_id, kind, spec}；不接受自由文字"}
    extra = set(claim) - _CLAIM_KEYS
    if extra:
        return {"ok": False, "error": f"claim 有不支援的欄位：{', '.join(sorted(extra))}"}
    kind = claim.get("kind")
    if kind not in CLAIM_KINDS:
        return {"ok": False, "error": f"kind 必須是 {', '.join(CLAIM_KINDS)} 之一（不接受自由文字證據）"}
    spec = claim.get("spec")
    if spec is None:
        spec = {}
        for key in ("how_to_reproduce", "expected"):
            part = claim.get(key)
            if part is not None and not isinstance(part, dict):
                return {"ok": False, "error": f"{key} 必須是物件（結構化），不接受自由文字"}
            spec.update(part or {})
    if not isinstance(spec, dict) or not spec:
        return {"ok": False, "error": "claim.spec 必須是非空物件"}
    return engine.submit_claim(root, feature, str(claim.get("ac_id", "")), kind, spec)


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
    def spec_import(feature: str, paths: list[str], acs: list[str], title: str = "",
                    project_root: str | None = None) -> dict:
        return spec_import_impl(root_of(project_root), feature, paths, acs, title)

    @server.tool(description="Submit a structured claim {ac_id, kind: test|command|http|artifact|ui, "
                             "spec}. The system runs it now in a clean worktree and records what it saw.")
    def submit_claim(feature: str, claim: dict, project_root: str | None = None) -> dict:
        return _jsonable(submit_claim_impl(root_of(project_root), feature, claim))

    @server.tool(description="Run the AC tests; accepted (and recorded) only if they fail for real "
                             "(a broken suite is never a red light).")
    def verify_red(feature: str, ac_ids: list[str] | None = None, project_root: str | None = None) -> dict:
        return _jsonable(engine.red(root_of(project_root), feature, ac_ids or []))

    @server.tool(description="Run the feature's AC tests in a clean worktree, record the result, "
                             "then run mutation testing on changed lines.")
    def verify_green(feature: str, project_root: str | None = None) -> dict:
        return _jsonable(engine.green(root_of(project_root), feature))

    @server.tool(description="Run the strict self-check (full suite, weakening, untested changes, "
                             "TODOs, lint, claims) and record it.")
    def verify_selfcheck(feature: str, project_root: str | None = None) -> dict:
        return _jsonable(engine.selfcheck(root_of(project_root), feature))

    @server.tool(description="Ask Codex (read-only) to review the feature; max 3 rounds. "
                             "Codex unavailable = review-missing (never a pass).")
    def request_review(feature: str, project_root: str | None = None) -> dict:
        return _jsonable(engine.review(root_of(project_root), feature))

    @server.tool(description="Per-feature status: AC states, green flag, gaps, mutation score, review.")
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
