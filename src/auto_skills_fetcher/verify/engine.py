"""Verification flow orchestration: red -> green (+mutation) -> selfcheck ->
Codex review, spot re-checks, and status.

Every receipt is written through `receipts.append_entry` from results the
verifier produced itself (clean-worktree runs); nothing here accepts a
"pass" from a caller (G7).
"""
from __future__ import annotations

import random
import re
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import state
from .claims import Claim, run_claims
from .config import VerifyConfig, classify, load_config, match_any
from .hashing import _git_files, files_hash, tree_hash
from .mutation import changed_lines, run_mutation
from .receipts import (
    FeatureStatus,
    append_entry,
    compute_status,
    read_entries,
    verify_chain,
)
from .review import run_codex_review
from .runner import (
    LOGS_DIR,
    Case,
    _is_pytest,
    _pytest_k,
    _run_logged,
    _sha256,
    parse_junit,
    run_tests,
)
from .selfcheck import selfcheck as _selfcheck
from .snapshot import SnapshotError, clean_worktree, git_env, snapshot_commit
from .spec import _AC_DASH_RE, _AC_UNDERSCORE_RE, Spec, features_for_path, load_specs, normalize_ac

_LEGACY_PATH_RE = re.compile(r"`?([\w./-]+\.[A-Za-z0-9]+)`?")
_MAX_TESTS_TEXT = 60_000


# ---------------------------------------------------------------- helpers


def _err(msg: str, **extra: Any) -> dict:
    return {"ok": False, "error": msg, **extra}


def find_spec(root: Path, feature: str) -> Spec | None:
    for spec in load_specs(root):
        if spec.feature == feature:
            return spec
    return None


def _snapshot(root: Path) -> str:
    return snapshot_commit(Path(root))


def legacy_files(spec: Spec) -> dict[str, str]:
    """`{ac_id: test file path}` for legacy ACs whose text names a test file."""
    out: dict[str, str] = {}
    for ac in spec.acs:
        if not ac.legacy:
            continue
        m = _LEGACY_PATH_RE.search(ac.text)
        if m:
            out[ac.id] = m.group(1)
    return out


def _module_of(path: str) -> str:
    p = path.rsplit(".", 1)[0] if "." in Path(path).name else path
    return p.replace("/", ".").replace("\\", ".")


def annotate_cases(spec: Spec, cases: list[Case]) -> list[Case]:
    """Add legacy AC ids to cases that live in the legacy AC's test file
    (JUnit classname `tests.test_x` / `tests.test_x.Class`)."""
    mods = {ac: _module_of(path) for ac, path in legacy_files(spec).items()}
    for c in cases:
        for ac, mod in mods.items():
            if ac in c.ac_ids:
                continue
            cls = c.classname
            last = mod.rsplit(".", 1)[-1]
            if cls in (mod, last) or cls.startswith((mod + ".", last + ".")):
                c.ac_ids.append(ac)
    return cases


def _mentioned_acs(text: str) -> set[str]:
    out: set[str] = set()
    for m in _AC_DASH_RE.finditer(text):
        out.add(f"AC-{m.group(1)}-{m.group(2)}")
    for m in _AC_UNDERSCORE_RE.finditer(text):
        out.add(f"AC-{m.group(1).replace('_', '-')}-{m.group(2)}")
    return out


def feature_test_files(root: Path, cfg: VerifyConfig, spec: Spec, files: list[str] | None = None) -> list[str]:
    """Test files that hold this feature's AC tests (mention an AC id, or are a
    legacy AC's file). Used for `test_files_hash` (red vs green)."""
    root = Path(root)
    ids = {ac.id for ac in spec.acs}
    legacy = set(legacy_files(spec).values())
    out: list[str] = []
    for rel in sorted(files if files is not None else _git_files(root)):
        if classify(rel, cfg) != "test":
            continue
        if rel in legacy:
            out.append(rel)
            continue
        try:
            text = (root / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if _mentioned_acs(text) & ids:
            out.append(rel)
    return out


def features_for_file(root: Path, specs: list[Spec], cfg: VerifyConfig, rel: str) -> list[str]:
    """Features a changed file belongs to: spec `paths`, plus (for test files)
    features whose AC ids the file mentions or whose legacy AC names it."""
    feats = list(features_for_path(specs, rel))
    if classify(rel, cfg) == "test":
        try:
            mentioned = _mentioned_acs((Path(root) / rel).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            mentioned = set()
        for spec in specs:
            if spec.feature in feats:
                continue
            if mentioned & {a.id for a in spec.acs} or rel in legacy_files(spec).values():
                feats.append(spec.feature)
    return feats


def _impl_files(root: Path, cfg: VerifyConfig) -> list[str]:
    return [f for f in _git_files(root) if classify(f, cfg) == "impl"]


def _case_dict(c: Case) -> dict:
    return {"name": c.name, "classname": c.classname, "status": c.status, "ac_ids": list(c.ac_ids)}


def _select_terms(spec: Spec, ids: list[str]) -> list[str]:
    """`run_tests` select terms: AC ids, plus legacy test file stems."""
    leg = legacy_files(spec)
    terms: list[str] = []
    for aid in ids:
        if aid in leg:
            stem = Path(leg[aid]).name.split(".")[0]
            terms.append(stem)
        else:
            terms.append(aid)
    return list(dict.fromkeys(terms))


# ---------------------------------------------------------------- red


def red(root: Path, feature: str, ac_ids: list[str] | None = None) -> dict:
    """Run the AC tests; accept only when the run is not broken and every AC
    has at least one *failed* case. Writes a `red` receipt on acceptance."""
    root = Path(root).resolve()
    spec = find_spec(root, feature)
    if spec is None:
        return _err(f"找不到 feature {feature!r} 的規格（specs/{feature}.md）")
    by_id = {a.id: a for a in spec.acs}
    ids: list[str] = []
    for raw in ac_ids or []:
        aid = normalize_ac(str(raw)) or str(raw)
        if aid not in by_id:
            return _err(f"{aid} 不在 {feature} 的規格中")
        if by_id[aid].legacy:
            return _err(f"{aid} 是 legacy AC，不需要紅燈（以突變測試證明有效）")
        ids.append(aid)
    if not ids:
        ids = [a.id for a in spec.acs if not a.legacy]
    if not ids:
        return _err(f"{feature} 沒有需要走紅燈的 AC")
    ids = list(dict.fromkeys(ids))

    cfg = load_config(root)
    files = _git_files(root)
    tf_hash = files_hash(root, feature_test_files(root, cfg, spec, files))
    impl_hash = files_hash(root, [f for f in files if classify(f, cfg) == "impl"])
    res = run_tests(root, cfg, select=ids)
    if res.error:
        return _err(f"測試執行壞掉，不能當成紅燈：{res.error}", log_path=str(res.log_path),
                    log_sha256=res.log_sha256)
    cases = annotate_cases(spec, res.cases)
    problems: list[str] = []
    for aid in ids:
        mine = [c for c in cases if aid in c.ac_ids]
        if not mine:
            problems.append(f"{aid}：沒有任何測試對應（測試名稱需含 {aid} 或 ac_{aid[3:].replace('-', '_')}）")
        elif not any(c.status == "failed" for c in mine):
            problems.append(f"{aid}：測試沒有失敗（{', '.join(f'{c.name}={c.status}' for c in mine)}），不是紅燈")
    if problems:
        return _err("紅燈不成立：" + "；".join(problems), problems=problems,
                    log_path=str(res.log_path), log_sha256=res.log_sha256)
    data = {
        "ac_ids": ids,
        "test_files_hash": tf_hash,
        "impl_hash": impl_hash,
        "snapshot": res.snapshot,
        "log_sha256": res.log_sha256,
        "log_path": str(res.log_path.relative_to(root)) if res.log_path.is_relative_to(root) else str(res.log_path),
        "cases": [_case_dict(c) for c in cases if set(c.ac_ids) & set(ids)],
    }
    entry = append_entry(root, feature, "red", data)
    return {"ok": True, "seq": entry["seq"], "ac_ids": ids, "cases": data["cases"],
            "log_path": data["log_path"], "log_sha256": res.log_sha256}


# ---------------------------------------------------------------- green


def _mutation_targets(root: Path, cfg: VerifyConfig, spec: Spec) -> dict[str, set[int]]:
    try:
        changed = changed_lines(root)
    except (SnapshotError, OSError):
        changed = {}
    targets = {
        f: lines for f, lines in changed.items()
        if classify(f, cfg) == "impl" and spec.feature in features_for_path([spec], f)
    }
    if not targets and any(a.legacy for a in spec.acs):
        # Legacy ACs must prove their tests effective even without a diff.
        for f in _impl_files(root, cfg):
            if spec.feature in features_for_path([spec], f):
                try:
                    n = len((root / f).read_bytes().splitlines())
                except OSError:
                    continue
                if n:
                    targets[f] = set(range(1, n + 1))
    return targets


def run_feature_mutation(root: Path, cfg: VerifyConfig, spec: Spec, th: str) -> dict:
    targets = _mutation_targets(root, cfg, spec)
    select = _select_terms(spec, [a.id for a in spec.acs])
    m = run_mutation(root, cfg, targets, select)
    data = {
        "score": None if m.get("error") else m.get("score"),
        "total": int(m.get("total") or 0),
        "killed": int(m.get("killed") or 0),
        "survived": len(m.get("survived") or []),
        "survived_mutants": list(m.get("survived") or []),
        "unsupported": list(m.get("unsupported") or []),
        "tree_hash": th,
        "error": m.get("error"),
        "files": sorted(targets),
        "log_sha256": m.get("log_sha256"),
        "log_path": _rel(root, m.get("log_path")),
    }
    append_entry(root, spec.feature, "mutation", data)
    return data


def _rel(root: Path, p: Any) -> str | None:
    if not p:
        return None
    path = Path(p)
    try:
        return str(path.resolve().relative_to(Path(root).resolve()))
    except ValueError:
        return str(path)


def green(root: Path, feature: str, *, mutation: bool = True) -> dict:
    """Run all of the feature's AC tests in a clean worktree and record the
    result as a `green` entry; when every AC passed, run mutation testing and
    record a `mutation` entry."""
    root = Path(root).resolve()
    spec = find_spec(root, feature)
    if spec is None:
        return _err(f"找不到 feature {feature!r} 的規格（specs/{feature}.md）")
    if not spec.acs:
        return _err(f"{feature} 的規格沒有任何 AC")
    cfg = load_config(root)
    files = _git_files(root)
    th = tree_hash(root, cfg, files)
    tf_hash = files_hash(root, feature_test_files(root, cfg, spec, files))
    ids = [a.id for a in spec.acs]
    res = run_tests(root, cfg, select=_select_terms(spec, ids))
    if res.error:
        return _err(f"測試執行壞掉：{res.error}", log_path=_rel(root, res.log_path), log_sha256=res.log_sha256)
    cases = [c for c in annotate_cases(spec, res.cases) if set(c.ac_ids) & set(ids)]
    per_ac = {aid: [c for c in cases if aid in c.ac_ids] for aid in ids}
    missing = [aid for aid, cs in per_ac.items() if not cs]
    failing = [aid for aid, cs in per_ac.items() if cs and any(c.status != "passed" for c in cs)]
    all_passed = not missing and not failing
    data = {
        "cases": [_case_dict(c) for c in cases],
        "test_files_hash": tf_hash,
        "tree_hash": th,
        "snapshot": res.snapshot,
        "log_sha256": res.log_sha256,
        "log_path": _rel(root, res.log_path),
        "all_passed": all_passed,
    }
    entry = append_entry(root, feature, "green", data)
    out: dict[str, Any] = {
        "ok": all_passed, "seq": entry["seq"], "tree_hash": th, "missing": missing, "failing": failing,
        "log_path": data["log_path"], "log_sha256": res.log_sha256, "mutation": None,
    }
    if not all_passed:
        out["error"] = "；".join(
            [f"{a}：沒有對應測試" for a in missing] + [f"{a}：測試未通過" for a in failing]
        )
        return out
    if mutation:
        m = run_feature_mutation(root, cfg, spec, th)
        out["mutation"] = m
        if m["score"] is None:
            out["ok"] = False
            out["error"] = f"突變測試沒有產生分數：{m.get('error') or '不支援的語言'}"
        elif m["score"] < cfg.mutation_threshold:
            out["ok"] = False
            out["error"] = f"突變分數 {m['score']:.0%} 低於門檻 {cfg.mutation_threshold:.0%}"
    return out


# ---------------------------------------------------------------- claims


def latest_claims(entries: list[dict]) -> list[dict]:
    """Latest claim record per (ac_id, kind, claim spec)."""
    import json as _json

    latest: dict[tuple, dict] = {}
    for e in entries:
        if e.get("kind") != "claim":
            continue
        d = e.get("data") or {}
        key = (normalize_ac(str(d.get("ac_id", ""))), d.get("kind"),
               _json.dumps((d.get("claim") or {}).get("spec"), sort_keys=True, default=str))
        latest[key] = d
    return list(latest.values())


def submit_claim(root: Path, feature: str, ac_id: str, kind: str, spec: dict) -> dict:
    """Execute a claim in a clean worktree, then record what the system saw."""
    root = Path(root).resolve()
    fs = find_spec(root, feature)
    if fs is None:
        return _err(f"找不到 feature {feature!r} 的規格")
    aid = normalize_ac(str(ac_id)) or str(ac_id)
    if aid not in {a.id for a in fs.acs}:
        return _err(f"{aid} 不在 {feature} 的規格中")
    from .claims import KINDS as CLAIM_KINDS

    if kind not in CLAIM_KINDS:
        return _err(f"不支援的主張種類 {kind!r}；只接受 {', '.join(CLAIM_KINDS)}（不接受自由文字證據）")
    if not isinstance(spec, dict):
        return _err("claim spec 必須是物件")
    cfg = load_config(root)
    try:
        snap = _snapshot(root)
    except (SnapshotError, OSError) as exc:
        return _err(f"無法建立快照：{exc}")
    res = run_claims(root, cfg, [Claim(aid, kind, spec)], commit=snap)[0]
    data = {
        "ac_id": aid, "kind": kind, "ok": res.get("ok") is True, "detail": str(res.get("detail", "")),
        "log_sha256": res.get("log_sha256", ""), "log_path": _rel(root, res.get("log_path")),
        "snapshot": snap, "claim": {"kind": kind, "spec": spec},
    }
    if res.get("unsupported"):
        data["unsupported"] = True
    entry = append_entry(root, feature, "claim", data)
    return {**{k: v for k, v in data.items() if k != "claim"}, "seq": entry["seq"]}


# ---------------------------------------------------------------- selfcheck


def selfcheck(root: Path, feature: str) -> dict:
    root = Path(root).resolve()
    spec = find_spec(root, feature)
    if spec is None:
        return _err(f"找不到 feature {feature!r} 的規格")
    cfg = load_config(root)
    th = tree_hash(root, cfg)
    try:
        entries = read_entries(root, feature)
    except ValueError:
        entries = []
    claims = [{"ac_id": d.get("ac_id"), "kind": d.get("kind"), "ok": d.get("ok"), "detail": d.get("detail")}
              for d in latest_claims(entries)]
    res = _selfcheck(root, cfg, load_specs(root), claim_results=claims)
    items = []
    for it in res["items"]:
        item = {**it, "name": it.get("id")}
        if "log_path" in item:
            item["log_path"] = _rel(root, item["log_path"])
        items.append(item)
    data = {"ok": bool(res["ok"]), "items": items, "tree_hash": th}
    entry = append_entry(root, feature, "selfcheck", data)
    return {"ok": data["ok"], "items": items, "tree_hash": th, "seq": entry["seq"]}


# ---------------------------------------------------------------- review


def _diff_with_untracked(root: Path, cfg: VerifyConfig, base: str = "HEAD") -> str:
    def git(*args: str) -> str:
        cp = subprocess.run(["git", *args], cwd=root, env=git_env(), capture_output=True, text=True,
                            errors="replace")
        return cp.stdout if cp.returncode in (0, 1) else ""

    out = git("diff", "--no-color", "--no-ext-diff", base, "--")
    for rel in filter(None, git("ls-files", "-z", "-o", "--exclude-standard").split("\0")):
        if classify(rel, cfg) == "ignored" and not rel.startswith("specs/"):
            continue
        out += git("diff", "--no-color", "--no-index", "--", "/dev/null", rel)
    return out


def _status_summary(st: FeatureStatus) -> str:
    lines = [f"feature {st.feature}: {'green' if st.green else 'not green'}"]
    lines += [f"- {aid}: {s}" for aid, s in st.acs.items()]
    if st.mutation_score is not None:
        lines.append(f"mutation score: {st.mutation_score:.2f}")
    lines += [f"gap: {g}" for g in st.gaps]
    return "\n".join(lines)


def review(
    root: Path,
    feature: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict:
    """One Codex review round (max `state.MAX_REVIEW_ROUNDS`). A missing or
    failed Codex records nothing and is never a pass."""
    root = Path(root).resolve()
    spec = find_spec(root, feature)
    if spec is None:
        return _err(f"找不到 feature {feature!r} 的規格")
    used = state.review_round(root, feature)
    if used >= state.MAX_REVIEW_ROUNDS:
        return _err(
            f"{feature} 已用完 {state.MAX_REVIEW_ROUNDS} 輪 Codex 審查，仍有 blocking 問題；"
            "請使用者在控制台檢視雙方論點並裁決", rounds=used,
        )
    cfg = load_config(root)
    try:
        entries = read_entries(root, feature)
    except ValueError:
        entries = []
    prior = []
    for e in entries:
        if e.get("kind") == "review":
            d = e["data"]
            for i, b in enumerate(d.get("blocking") or [], start=1):
                prior.append({"id": f"r{d.get('round')}-b{i}", **(b if isinstance(b, dict) else {"issue": str(b)})})
    tests_text = ""
    for rel in feature_test_files(root, cfg, spec):
        try:
            tests_text += f"\n=== {rel} ===\n" + (root / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
    tests_text = tests_text[:_MAX_TESTS_TEXT]
    th = tree_hash(root, cfg)
    st = compute_status(root, spec, th, cfg.mutation_threshold)
    r = run_codex_review(
        root, spec, runner=runner, round_no=used + 1,
        diff=_diff_with_untracked(root, cfg), tests=tests_text,
        status_summary=_status_summary(st), prior_disputes=prior, model=cfg.codex_model,
    )
    if r.get("verdict") not in ("pass", "blocked"):
        return {"ok": False, **r}
    rnd = state.bump_review_round(root, feature)
    r["round"] = rnd
    entry = append_entry(root, feature, "review", r)
    if r["verdict"] == "pass" and not r.get("blocking"):
        state.reset_review_rounds(root, feature)
    return {"ok": r["verdict"] == "pass" and not r.get("blocking"), "seq": entry["seq"], **r}


# ---------------------------------------------------------------- check


def _commit_exists(root: Path, sha: str) -> bool:
    if not sha:
        return False
    cp = subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=root, env=git_env(),
                        capture_output=True)
    return cp.returncode == 0


def _rerun_at(root: Path, cfg: VerifyConfig, commit: str, select: list[str]) -> tuple[str | None, list[Case], str, str]:
    """Run the test command in a clean worktree of `commit` (not the current
    tree); returns (error, cases, log_path, log_sha256)."""
    logs = root / LOGS_DIR
    logs.mkdir(parents=True, exist_ok=True)
    log_path = logs / f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}-{commit[:8]}-check.log"
    error: str | None = None
    cases: list[Case] = []
    with log_path.open("wb") as log:
        try:
            with clean_worktree(root, commit) as wt:
                if cfg.install_command and _run_logged(cfg.install_command, wt, log, None) != 0:
                    error = "install_command failed"
                else:
                    junit = Path(cfg.junit_path)
                    junit = junit if junit.is_absolute() else wt / junit
                    junit.parent.mkdir(parents=True, exist_ok=True)
                    junit.unlink(missing_ok=True)
                    cmd = list(cfg.test_command)
                    if select and _is_pytest(cmd):
                        cmd += ["-k", _pytest_k(select)]
                    code = _run_logged(cmd, wt, log, None)
                    if code not in (0, 1) or not junit.is_file():
                        error = f"test command exited {code}"
                    else:
                        try:
                            cases = parse_junit(junit)
                        except ET.ParseError as exc:
                            error = f"unparseable JUnit: {exc}"
        except (SnapshotError, OSError) as exc:
            error = f"worktree failed: {exc}"
        if error:
            log.write(f"[verify error] {error}\n".encode())
    return error, cases, _rel(root, log_path) or str(log_path), _sha256(log_path)


def check(root: Path, feature: str, sample: int | None = None, *, seed: int | None = None) -> dict:
    """Re-run recorded claims and the latest green run at their recorded
    snapshot commits (optionally a random sample). Any disagreement with the
    receipts appends an `override {tampered: true}` entry."""
    root = Path(root).resolve()
    spec = find_spec(root, feature)
    if spec is None:
        return _err(f"找不到 feature {feature!r} 的規格")
    if not verify_chain(root, feature):
        return {"ok": False, "tampered": True, "error": "收據雜湊鏈不完整（已遭修改）", "checked": []}
    cfg = load_config(root)
    entries = read_entries(root, feature)
    items: list[tuple[str, dict]] = []
    greens = [e["data"] for e in entries if e["kind"] == "green"]
    if greens:
        items.append(("green", greens[-1]))
    items += [("claim", d) for d in latest_claims(entries) if isinstance(d.get("claim"), dict)]
    if sample is not None and 0 < sample < len(items):
        items = random.Random(seed).sample(items, sample)

    checked: list[dict] = []
    mismatches: list[str] = []
    for kind, d in items:
        if kind == "green":
            snap = str(d.get("snapshot") or "")
            if not _commit_exists(root, snap):
                checked.append({"item": "green", "ok": None, "detail": f"快照 {snap[:8]} 已不存在，無法重驗"})
                continue
            ids = [a.id for a in spec.acs]
            error, cases, log_path, log_sha = _rerun_at(root, cfg, snap, _select_terms(spec, ids))
            if error:
                mismatches.append(f"綠燈重跑失敗：{error}")
                checked.append({"item": "green", "ok": False, "detail": error, "log_path": log_path})
                continue
            got = {(c.classname, c.name): c.status for c in annotate_cases(spec, cases)}
            bad = []
            for c in d.get("cases") or []:
                key = (c.get("classname"), c.get("name"))
                if got.get(key) != c.get("status"):
                    bad.append(f"{c.get('name')}: 收據={c.get('status')} 重跑={got.get(key, '不存在')}")
            if bad:
                mismatches.append("綠燈紀錄與重跑結果不符：" + "；".join(bad))
            checked.append({"item": "green", "ok": not bad, "detail": "；".join(bad) or "與收據一致",
                            "log_path": log_path, "log_sha256": log_sha})
        else:
            c = d["claim"]
            snap = str(d.get("snapshot") or "")
            commit = snap if _commit_exists(root, snap) else None
            res = run_claims(root, cfg, [Claim(str(d.get("ac_id")), str(c.get("kind")), c.get("spec") or {})],
                             commit=commit)[0]
            same = (res.get("ok") is True) == (d.get("ok") is True)
            label = f"claim {d.get('ac_id')}/{c.get('kind')}"
            if not same:
                mismatches.append(f"{label}：收據 ok={d.get('ok')}，重跑 ok={res.get('ok')}（{res.get('detail')}）")
            checked.append({"item": label, "ok": same, "detail": res.get("detail"),
                            "log_path": _rel(root, res.get("log_path"))})
    if mismatches:
        append_entry(root, feature, "override", {"tampered": True, "reason": "；".join(mismatches)[:2000],
                                                 "source": "verify check"})
    return {"ok": not mismatches, "tampered": bool(mismatches), "checked": checked, "mismatches": mismatches}


# ---------------------------------------------------------------- status


def status(root: Path) -> list[FeatureStatus]:
    root = Path(root).resolve()
    specs = load_specs(root)
    if not specs:
        return []
    cfg = load_config(root)
    th = tree_hash(root, cfg)
    return [compute_status(root, s, th, cfg.mutation_threshold) for s in specs]


def status_json(root: Path) -> list[dict]:
    return [asdict(s) for s in status(root)]


def summary_line(st: FeatureStatus, project: str = "") -> str:
    acs = list(st.acs.values())
    npass = sum(1 for s in acs if s == "pass")
    head = f"{project} / {st.feature}" if project else st.feature
    if st.green:
        parts = [f"{head}   ✅ 已驗證", f"{npass}/{len(acs)} 條 AC 由系統在乾淨環境重現"]
    else:
        parts = [f"{head}   ❌ 未通過", f"AC {npass}/{len(acs)} pass"]
    parts.append(f"突變分數 {st.mutation_score:.0%}" if st.mutation_score is not None else "突變分數 —")
    parts.append({"pass": "Codex 審查通過", "blocked": "Codex 審查擋下"}.get(st.review or "", "缺少 Codex 審查"))
    return " · ".join(parts)
