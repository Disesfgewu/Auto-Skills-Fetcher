"""`skillpack verify ...` commands.

`register(subparsers)` adds the `verify` command group to the main CLI;
`python -m auto_skills_fetcher.verify.cli_verify <cmd> ...` runs the same
commands standalone (hooks and CI use this form so they work regardless of
how skillpack is installed).

Exit codes: 0 ok, 1 not ok / blocked, 2 usage or setup error. Exception:
`gate --mode stop --hook-json` always exits 0 and prints the Claude Code
Stop-hook decision JSON (`{"decision": "block", "reason": ...}`) on stdout
when it blocks.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from . import engine


def _root(args: argparse.Namespace) -> Path:
    from .init import git_toplevel

    base = Path(getattr(args, "root", None) or Path.cwd()).resolve()
    return git_toplevel(base) or base


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def _result(res: dict, as_json: bool) -> int:
    if as_json:
        _print(res)
    else:
        if res.get("ok"):
            print("OK")
        if res.get("error"):
            print(f"錯誤：{res['error']}", file=sys.stderr)
        for k in ("seq", "ac_ids", "tree_hash", "log_path", "verdict", "round"):
            if res.get(k) not in (None, "", []):
                print(f"  {k}: {res[k]}")
        m = res.get("mutation")
        if isinstance(m, dict):
            score = "—" if m.get("score") is None else f"{m['score']:.0%}"
            print(f"  mutation: {score} ({m.get('killed')}/{m.get('total')} killed)"
                  + (f" error: {m['error']}" if m.get("error") else ""))
            for s in m.get("survived_mutants") or []:
                print(f"    survived: {s}")
        for it in res.get("items") or []:
            print(f"  [{'ok' if it.get('ok') else 'NG'}] {it.get('id')}: {str(it.get('detail', '')).splitlines()[0] if it.get('detail') else ''}")
        for b in res.get("blocking") or []:
            print(f"  blocking: {b}")
        for c in res.get("checked") or []:
            print(f"  [{c.get('ok')}] {c.get('item')}: {c.get('detail')}")
    return 0 if res.get("ok") else 1


# ---------------------------------------------------------------- handlers


def cmd_init(args: argparse.Namespace) -> int:
    from .init import InitError, init

    try:
        out = init(Path(args.root or Path.cwd()), agents=args.agent or ["claude"])
    except InitError as exc:
        print(f"錯誤：{exc}", file=sys.stderr)
        return exc.exit_code
    print(f"verify 已初始化：{out['root']}")
    for c in out["created"]:
        print(f"  建立 {c}")
    if out["legacy_tests"]:
        print(f"  匯入 {len(out['legacy_tests'])} 個既有測試檔為 legacy AC（specs/legacy.md）")
    for line in out["installed"]:
        print(f"  {line}")
    print(f"  專案已登錄到 {out['registry']}")
    return 0


def cmd_red(args: argparse.Namespace) -> int:
    return _result(engine.red(_root(args), args.feature, args.ac or []), args.json)


def cmd_green(args: argparse.Namespace) -> int:
    return _result(engine.green(_root(args), args.feature, mutation=not args.no_mutation), args.json)


def cmd_check(args: argparse.Namespace) -> int:
    return _result(engine.check(_root(args), args.feature, args.sample), args.json)


def cmd_review(args: argparse.Namespace) -> int:
    return _result(engine.review(_root(args), args.feature), args.json)


def cmd_selfcheck(args: argparse.Namespace) -> int:
    return _result(engine.selfcheck(_root(args), args.feature), args.json)


def cmd_claim(args: argparse.Namespace) -> int:
    from .mcp_verify import submit_claim_impl

    try:
        spec = json.loads(args.spec)
    except ValueError as exc:
        print(f"錯誤：--spec 不是合法 JSON：{exc}", file=sys.stderr)
        return 2
    return _result(submit_claim_impl(_root(args), args.feature,
                                     {"ac_id": args.ac, "kind": args.kind, "spec": spec}), args.json)


def cmd_status(args: argparse.Namespace) -> int:
    root = _root(args)
    sts = engine.status(root)
    if args.json:
        _print([asdict(s) for s in sts])
        return 0
    if not sts:
        print("沒有任何 spec（specs/*.md）")
        return 0
    for s in sts:
        print(engine.summary_line(s, root.name))
        for aid, st in s.acs.items():
            print(f"    {aid}: {st}")
        for g in s.gaps:
            print(f"    · {g}")
    return 0 if all(s.green for s in sts) else 1


def _read_hook_input() -> dict:
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        raw = sys.stdin.read()
    except (OSError, ValueError):
        return {}
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def cmd_gate(args: argparse.Namespace) -> int:
    from .gates import gate, session_files_from_transcript
    from .init import git_toplevel

    if args.hook_json:
        # A Claude Code hook must never wedge the agent on our own bugs.
        try:
            hook = _read_hook_input()
            base = Path(args.root or hook.get("cwd") or Path.cwd()).resolve()
            root = git_toplevel(base) or base
            session = None
            if args.mode == "stop" and hook.get("transcript_path"):
                session = session_files_from_transcript(root, Path(hook["transcript_path"]))
            ok, msg = gate(root, args.mode, session_files=session,
                           rerun_suite=False if args.no_rerun else None)
        except Exception as exc:  # pragma: no cover - defensive
            print(f"[skillpack-verify] gate error (not blocking): {exc}", file=sys.stderr)
            return 0
        if not ok:
            print(json.dumps({"decision": "block", "reason": msg}, ensure_ascii=False))
        elif "缺口" in msg or "未全綠" in msg:
            print(json.dumps({"systemMessage": msg}, ensure_ascii=False))
        return 0
    ok, msg = gate(_root(args), args.mode, rerun_suite=False if args.no_rerun else None)
    print(msg, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


# ---------------------------------------------------------------- parser


def add_verify_commands(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="verify_command", metavar="<command>")
    sub.required = True

    def common(p: argparse.ArgumentParser, json_flag: bool = True) -> argparse.ArgumentParser:
        p.add_argument("--root", default=None, help="project root (default: current git repo)")
        if json_flag:
            p.add_argument("--json", action="store_true", help="machine-readable output")
        return p

    p = common(sub.add_parser("init", help="set up .verify/, specs/, hooks, CI; register project"), False)
    p.add_argument("--agent", action="append", choices=["claude", "codex", "agy", "gemini"],
                   help="agents to install a stop hook for (default: claude)")
    p.set_defaults(verify_func=cmd_init)

    p = common(sub.add_parser("red", help="run AC tests; record red only if they really fail"))
    p.add_argument("feature")
    p.add_argument("ac", nargs="*", help="AC ids (default: all non-legacy ACs)")
    p.set_defaults(verify_func=cmd_red)

    p = common(sub.add_parser("green", help="run AC tests in a clean worktree + mutation testing"))
    p.add_argument("feature")
    p.add_argument("--no-mutation", action="store_true")
    p.set_defaults(verify_func=cmd_green)

    p = common(sub.add_parser("check", help="re-run recorded claims/green at their snapshots"))
    p.add_argument("feature")
    p.add_argument("--sample", type=int, default=None, help="random sample size (default: all)")
    p.set_defaults(verify_func=cmd_check)

    p = common(sub.add_parser("review", help="Codex review round (max 3)"))
    p.add_argument("feature")
    p.set_defaults(verify_func=cmd_review)

    p = common(sub.add_parser("selfcheck", help="strict deterministic self-check"))
    p.add_argument("feature")
    p.set_defaults(verify_func=cmd_selfcheck)

    p = common(sub.add_parser("status", help="per-feature receipt status"))
    p.set_defaults(verify_func=cmd_status)

    p = common(sub.add_parser("gate", help="blocking gate for stop hook / pre-commit / CI"), False)
    p.add_argument("--mode", required=True, choices=["stop", "precommit", "ci"])
    p.add_argument("--hook-json", action="store_true",
                   help="Claude Code hook mode: read hook JSON on stdin, print decision JSON, exit 0")
    p.add_argument("--no-rerun", action="store_true", help="ci: skip the clean full-suite re-run")
    p.set_defaults(verify_func=cmd_gate)

    p = common(sub.add_parser("claim", help="submit a structured claim; the system runs it and records the result"))
    p.add_argument("feature")
    p.add_argument("--ac", required=True)
    p.add_argument("--kind", required=True, choices=["test", "command", "http", "artifact", "ui"])
    p.add_argument("--spec", required=True, help="claim spec as JSON")
    p.set_defaults(verify_func=cmd_claim)


def run(args: argparse.Namespace) -> int:
    return int(args.verify_func(args))


def register(subparsers: Any) -> argparse.ArgumentParser:
    """Hook for the main CLI: `register(subparsers)` adds `skillpack verify ...`;
    the main dispatcher calls `args.func(args)`."""
    p = subparsers.add_parser("verify", help="TDD+SDD verification receipts (red/green/review/gates)")
    add_verify_commands(p)
    p.set_defaults(func=run)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="skillpack verify", description="TDD+SDD verification receipts")
    add_verify_commands(parser)
    args = parser.parse_args(argv)
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
