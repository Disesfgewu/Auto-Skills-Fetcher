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
from .boundary import CLI_MESSAGE, LINE_BOUND, FailClosed, bound, bound_limit, fail_exit, hook_block, hook_json, public_entry
from .config import EXC_TEXT, safe_text, SHORT_TEXT

_builtin_print = print


def print(*values: Any, sep: str | None = " ", end: str | None = "\n", file: Any = None,  # noqa: A001
          flush: bool = False) -> None:
    """The CLI's one output chokepoint (AC-115): the WHOLE message -- every
    value joined by `sep`, then `end` -- is capped at CLI_MESSAGE characters;
    exactly one trailing newline (when `end` ends with one) is written outside
    the cap."""
    sep = " " if sep is None else str(sep)
    end = "\n" if end is None else str(end)
    message = sep.join(v if isinstance(v, str) else safe_text(v, LINE_BOUND) for v in values) + end
    newline = message.endswith("\n")
    if newline:
        message = message[:-1]
    out = file if file is not None else sys.stdout
    out.write(bound_limit(message, CLI_MESSAGE) + ("\n" if newline else ""))
    if flush:
        out.flush()


_hook_json = hook_json  # the single hook JSON writer lives in boundary.py


# ---------------------------------------------------------------- argument normalization
# ONE pure function per command turns the Namespace into the command's final
# identifiers; `public_entry` validates that whole dict before anything else
# runs and the command body reads only `args.verify_args`.


def _norm_root(args: argparse.Namespace) -> dict:
    return {"root": getattr(args, "root", None)}


def _norm_feature(args: argparse.Namespace) -> dict:
    return {**_norm_root(args), "feature": getattr(args, "feature_opt", None) or getattr(args, "feature", None)}


def _norm_red(args: argparse.Namespace) -> dict:
    acs = list(getattr(args, "ac", None) or [])
    if getattr(args, "feature_opt", None) and getattr(args, "feature", None) is not None:
        acs = [args.feature, *acs]  # `red --feature f AC-f-1`: the positional is an AC
    return {**_norm_feature(args), "ac_ids": acs}


def _norm_claim(args: argparse.Namespace) -> dict:
    return {**_norm_feature(args), "ac_id": getattr(args, "ac", None), "kind": getattr(args, "kind", None)}


def _norm_gate(args: argparse.Namespace) -> dict:
    return {**_norm_root(args), "mode": getattr(args, "mode", None)}


def _root(args: argparse.Namespace) -> Path:
    from .init import git_toplevel

    base = Path(args.verify_args["root"] or Path.cwd()).resolve()
    return git_toplevel(base) or base


def _feature(args: argparse.Namespace) -> str:
    """`<feature>` positional or `--feature <feature>` (same meaning)."""
    return args.verify_args["feature"]


def _print(obj: Any) -> None:
    # JSON output: every string is bounded (RESULT_STRING) and the document
    # is printed whole -- a per-message cut would corrupt the JSON.
    _builtin_print(json.dumps(bound(obj), indent=2, ensure_ascii=False, default=str))


def _result(res: dict, as_json: bool) -> int:
    if as_json:
        _print(res)
    else:
        if res.get("ok"):
            print("OK")
        if res.get("error"):
            print(f"錯誤：{safe_text(res['error'])}", file=sys.stderr)
        for k in ("seq", "ac_ids", "tree_hash", "log_path", "verdict", "round"):
            if res.get(k) not in (None, "", []):
                print(f"  {k}: {safe_text(res[k])}")
        m = res.get("mutation")
        if isinstance(m, dict):
            score = "—" if m.get("score") is None else f"{m['score']:.0%}"
            print(f"  mutation: {score} ({safe_text(m.get('killed'))}/{safe_text(m.get('total'))} killed)"
                  + (f" error: {safe_text(m['error'])}" if m.get("error") else ""))
            for s in m.get("survived_mutants") or []:
                print(f"    survived: {s}")
        for it in res.get("items") or []:
            print(f"  [{safe_text('ok' if it.get('ok') else 'NG')}] {safe_text(it.get('id'))}: {safe_text(str(it.get('detail', '')).splitlines()[0] if it.get('detail') else '')}")
        for b in res.get("blocking") or []:
            print(f"  blocking: {b}")
        for c in res.get("checked") or []:
            print(f"  [{safe_text(c.get('ok'))}] {safe_text(c.get('item'))}: {safe_text(c.get('detail'))}")
    return 0 if res.get("ok") else 1


# ---------------------------------------------------------------- handlers


@public_entry("cli", normalize=_norm_root)
def cmd_init(args: argparse.Namespace) -> int:
    from .init import InitError, init

    try:
        out = init(Path(args.verify_args["root"] or Path.cwd()), agents=args.agent or ["claude"])
    except InitError as exc:
        return fail_exit("cli", safe_text(exc, EXC_TEXT), ns=args, code=exc.exit_code)
    print(f"verify 已初始化：{out['root']}")
    for c in out["created"]:
        print(f"  建立 {safe_text(c)}")
    if out["legacy_tests"]:
        print(f"  匯入 {len(out['legacy_tests'])} 個既有測試檔為 legacy AC（specs/legacy.md）")
    for line in out["installed"]:
        print(f"  {line}")
    print(f"  專案已登錄到 {out['registry']}")
    return 0


@public_entry("cli", normalize=_norm_red)
def cmd_red(args: argparse.Namespace) -> int:
    return _result(engine.red(_root(args), _feature(args), args.verify_args["ac_ids"]), args.json)


@public_entry("cli", normalize=_norm_feature)
def cmd_green(args: argparse.Namespace) -> int:
    return _result(engine.green(_root(args), _feature(args), mutation=not args.no_mutation), args.json)


@public_entry("cli", normalize=_norm_feature)
def cmd_check(args: argparse.Namespace) -> int:
    return _result(engine.check(_root(args), _feature(args), args.sample), args.json)


@public_entry("cli", normalize=_norm_feature)
def cmd_review(args: argparse.Namespace) -> int:
    return _result(engine.review(_root(args), _feature(args)), args.json)


@public_entry("cli", normalize=_norm_feature)
def cmd_selfcheck(args: argparse.Namespace) -> int:
    return _result(engine.selfcheck(_root(args), _feature(args)), args.json)


@public_entry("cli", normalize=_norm_claim)
def cmd_claim(args: argparse.Namespace) -> int:
    from .mcp_verify import submit_claim_impl

    try:
        spec = json.loads(args.spec)
    except (ValueError, RecursionError) as exc:
        return fail_exit("cli", f"--spec 不是合法 JSON：{safe_text(exc, EXC_TEXT)}", ns=args)
    # submit_claim_impl is itself a public entry: it never raises.
    res = submit_claim_impl(_root(args), _feature(args), {"ac_id": args.verify_args["ac_id"], "kind": args.verify_args["kind"], "spec": spec})
    return _result(res, args.json)


@public_entry("cli", normalize=_norm_root)
def cmd_status(args: argparse.Namespace) -> int:
    root = _root(args)
    sts = engine.status(root)
    # Baseline specs (`paths: []`) are reported but never fail the status.
    code = 0 if all(s.green for s in sts if not s.baseline) else 1
    if args.json:
        _print([asdict(s) for s in sts])
        return code
    if not sts:
        print("沒有任何 spec（specs/*.md）")
        return code
    for s in sts:
        print(engine.summary_line(s, root.name))
        for aid, st in s.acs.items():
            print(f"    {safe_text(aid)}: {st}")
        for g in s.gaps:
            print(f"    · {g}")
    return code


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


@public_entry("cli", normalize=_norm_gate)
def cmd_gate(args: argparse.Namespace) -> int:
    from .gates import gate, session_files_from_transcript
    from .init import git_toplevel

    if args.hook_json:
        # Fail closed: a gate that cannot decide (unreadable receipts/specs,
        # bad config, git failure, our own bug) blocks, with a compact reason.
        try:
            hook = _read_hook_input()
            base = Path(args.verify_args["root"] or hook.get("cwd") or Path.cwd()).resolve()
            root = git_toplevel(base) or base
            session = None
            if args.verify_args["mode"] == "stop" and hook.get("transcript_path"):
                session = session_files_from_transcript(root, Path(hook["transcript_path"]))
            ok, msg = gate(root, args.verify_args["mode"], session_files=session,
                           rerun_suite=False if args.no_rerun else None)
        except Exception as exc:  # the single failure builder (one line, block, exit 0)
            return fail_exit("cli", safe_text(exc, SHORT_TEXT), args.verify_args["mode"], ns=args)
        if not ok:
            return hook_block(msg)
        # Anything beyond the one-line "通過 …" header (gaps, released features,
        # non-blocking test-gap / hardening notes) reaches the user (AC-118).
        if "\n" in msg or "缺口" in msg or "未全綠" in msg:
            _hook_json({"systemMessage": msg})
        return 0
    ok, msg = gate(_root(args), args.verify_args["mode"], rerun_suite=False if args.no_rerun else None)
    if isinstance(msg, FailClosed):  # fail closed: pre-commit/CI must not pass on an error
        return fail_exit("cli", msg, args.verify_args["mode"], ns=args)
    print(msg, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


@public_entry("cli", normalize=_norm_feature)
def cmd_grant_round(args: argparse.Namespace) -> int:
    from .ruling import grant_round

    return grant_round(_root(args), _feature(args), reason=args.reason)


# ---------------------------------------------------------------- parser


def add_verify_commands(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="verify_command", metavar="<command>")
    sub.required = True

    def common(p: argparse.ArgumentParser, json_flag: bool = True) -> argparse.ArgumentParser:
        p.add_argument("--root", default=None, help="project root (default: current git repo)")
        if json_flag:
            p.add_argument("--json", action="store_true", help="machine-readable output")
        return p

    def feature_arg(p: argparse.ArgumentParser) -> None:
        p.add_argument("feature", nargs="?", default=None)
        p.add_argument("--feature", dest="feature_opt", default=None, metavar="FEATURE",
                       help="feature name (same as the positional argument)")

    p = common(sub.add_parser("init", help="set up .verify/, specs/, hooks, CI; register project"), False)
    p.add_argument("--agent", action="append", choices=["claude", "codex", "agy", "gemini"],
                   help="agents to install a stop hook for (default: claude)")
    p.set_defaults(verify_func=cmd_init)

    p = common(sub.add_parser("red", help="run AC tests; record red only if they really fail"))
    feature_arg(p)
    p.add_argument("ac", nargs="*", help="AC ids (default: all non-legacy ACs)")
    p.set_defaults(verify_func=cmd_red)

    p = common(sub.add_parser("green", help="run AC tests in a clean worktree + mutation testing"))
    feature_arg(p)
    p.add_argument("--no-mutation", action="store_true")
    p.set_defaults(verify_func=cmd_green)

    p = common(sub.add_parser("check", help="re-run recorded claims/green at their snapshots"))
    feature_arg(p)
    p.add_argument("--sample", type=int, default=None, help="random sample size (default: all)")
    p.set_defaults(verify_func=cmd_check)

    p = common(sub.add_parser("review", help="Codex review round (max 3)"))
    feature_arg(p)
    p.set_defaults(verify_func=cmd_review)

    p = common(sub.add_parser("grant-round", help="USER ONLY: after the configured codex.max_rounds cap, allow one more (needs a TTY)"), False)
    feature_arg(p)
    p.add_argument("--reason", required=True, help="why another round is justified")
    p.set_defaults(verify_func=cmd_grant_round)

    p = common(sub.add_parser("selfcheck", help="strict deterministic self-check"))
    feature_arg(p)
    p.set_defaults(verify_func=cmd_selfcheck)

    p = common(sub.add_parser("status", help="per-feature receipt status"))
    p.set_defaults(verify_func=cmd_status)

    p = common(sub.add_parser("gate", help="blocking gate for stop hook / pre-commit / CI"), False)
    p.add_argument("--mode", required=True, choices=["stop", "precommit", "ci"])
    p.add_argument("--hook-json", action="store_true",
                   help="Claude Code hook mode: read hook JSON on stdin, print decision JSON, exit 0")
    p.add_argument("--no-rerun", action="store_true", help="use best-effort static checks only; disable the clean suite re-run")
    p.set_defaults(verify_func=cmd_gate)

    p = common(sub.add_parser("claim", help="submit a structured claim; the system runs it and records the result"))
    feature_arg(p)
    p.add_argument("--ac", required=True)
    p.add_argument("--kind", required=True, choices=["test", "command", "http", "artifact", "ui"])
    p.add_argument("--spec", required=True, help="claim spec as JSON")
    p.set_defaults(verify_func=cmd_claim)


def run(args: argparse.Namespace) -> int:
    if hasattr(args, "feature_opt") and not (args.feature_opt or args.feature):
        raise SystemExit(fail_exit("cli", "需要 feature（位置參數或 --feature）", ns=args))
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
