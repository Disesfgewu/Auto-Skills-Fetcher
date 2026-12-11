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

from .claims import Claim, run_claims
from .config import classify, EXC_TEXT, load_config, match_any, safe_repr, safe_text, to_posix, VerifyConfig
from .boundary import bound, one_line, public_entry
from .hashing import _git_files, case_in_target, feature_hash, feature_hash_git, files_hash, git_listing, selects_feature
from .mutation import changed_lines, run_mutation
from .receipts import (
    status_notes,
    FeatureStatus,
    LockBusy,
    append_entry,
    compute_status,
    feature_lock,
    read_entries,
    read_verified_entries,
    verify_chain,
)
from .review import run_codex_review
from .ruling import rounds_from_entries
from .runner import (
    LOGS_DIR,
    Case,
    _is_pytest,
    _pytest_k,
    _run_logged,
    _sha256,
    parse_junit,
    run_tests,
    same_case,
)
from .selfcheck import selfcheck as _selfcheck
from .snapshot import SnapshotError, clean_worktree, git_env, snapshot_commit
from .spec import (
    _AC_DASH_RE,
    _AC_UNDERSCORE_RE,
    LegacyTarget,
    Spec,
    features_for_path,
    legacy_target,
    load_specs,
    normalize_ac,
)

_MAX_TESTS_TEXT = 60_000


# ---------------------------------------------------------------- helpers


def _err(msg: str, **extra: Any) -> dict:
    # One line, like every other failure exit (AC-115): newlines / U+2028 in
    # an exception's text never reach the CLI as extra lines.
    return bound({"ok": False, "error": one_line(msg), **extra})


def find_spec(root: Path, feature: str) -> Spec | None:
    for spec in load_specs(root):
        if spec.feature == feature:
            return spec
    return None


def _snapshot_files(root: Path, commit: str) -> set[str]:
    """Repo files of a snapshot commit (empty when it cannot be listed)."""
    try:
        return set(git_listing(Path(root), commit))
    except (OSError, RuntimeError, ValueError):
        return set()


def _snapshot(root: Path) -> str:
    return snapshot_commit(Path(root))


def legacy_targets(spec: Spec) -> dict[str, LegacyTarget]:
    """`{ac_id: LegacyTarget}` for legacy ACs whose text names a test file
    (`tests/x.py`, `tests/x.py::test_name` or `tests/x.py::Class::test_name`)."""
    out: dict[str, LegacyTarget] = {}
    for ac in spec.acs:
        t = legacy_target(ac)
        if t is not None:
            out[ac.id] = t
    return out


def legacy_files(spec: Spec) -> dict[str, str]:
    """`{ac_id: test file path}` for legacy ACs whose text names a test file."""
    return {aid: t.path for aid, t in legacy_targets(spec).items()}


def _target_matches(t: LegacyTarget, c: Case, fileset: set[str] | None = None) -> bool:
    return case_in_target(t, c, fileset)


def annotate_cases(spec: Spec, cases: list[Case], files: list[str] | None = None) -> list[Case]:
    """Add legacy AC ids to cases the legacy AC names: every case of its test
    file, or the one case of a `file::test` / `file::Class::test` token. A
    case is in the file only when its identity says so (`_class_part`):
    `files` (the repo files of the version that ran) lets a short classname
    count when it names one file unambiguously."""
    targets = legacy_targets(spec)
    fileset = None if files is None else {to_posix(f) for f in files}
    for c in cases:
        for ac, t in targets.items():
            if _target_matches(t, c, fileset):
                if ac not in c.ac_ids:
                    c.ac_ids.append(ac)
            elif ac in c.ac_ids:
                # The legacy target is the only way this AC can be satisfied:
                # an id the case got from its own name/classname (or any other
                # way) is dropped when the case is not in that file (AC-135).
                c.ac_ids.remove(ac)
    return cases


def _replay_mismatches(recorded: list[Any], cases: list[Case], fileset: set[str] | None = None) -> list[str]:
    """Receipt cases whose re-run differs, matched by the shared case identity
    (`same_case`): every re-run case that is the same test must have the
    recorded status, and at least one must exist (AC-134)."""
    bad = []
    for c in recorded or []:
        if not isinstance(c, dict):
            continue
        same = [r for r in cases if same_case(c, r, fileset)]
        if not same or any(r.status != c.get("status") for r in same):
            got = ",".join(sorted({r.status for r in same})) or "不存在"
            bad.append(f"{safe_text(c.get('name'))}: 收據={safe_text(c.get('status'))} 重跑={safe_text(got)}")
    return bad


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
        except (FileNotFoundError, UnicodeDecodeError):
            continue  # gone, or not text; any other OSError propagates
        if _mentioned_acs(text) & ids:
            out.append(rel)
    return out


def file_versions(root: Path, rel: str, revs: tuple[str | None, ...]) -> list[str]:
    """Text of `rel` in each of `revs`: None = working tree, "" = the index
    (staged blob, `git show :rel`), else a revision. Versions that do not
    exist (added/deleted file) or are not UTF-8 are skipped; a version that
    cannot be read (permission, misshapen path, git failure) raises OSError --
    the gate must not silently lose the AC ids it holds."""
    from .snapshot import read_bytes_at, rev_exists

    out: list[str] = []
    for rev in revs:
        if rev and not rev_exists(Path(root), f"{rev}^{{tree}}"):
            continue  # definitely no such revision (e.g. HEAD before the first commit); errors raise
        data = read_bytes_at(Path(root), rel, rev)
        if data is None:
            continue
        try:
            out.append(data.decode("utf-8"))
        except UnicodeDecodeError:
            continue
    return out


def features_for_file(
    root: Path, specs: list[Spec], cfg: VerifyConfig, rel: str, revs: tuple[str | None, ...] = (None,),
    cache: dict | None = None,
) -> list[str]:
    """Features a changed file belongs to: spec `paths`, plus (for test files)
    features whose AC ids the file mentions or whose legacy AC names it. The
    AC ids are read from every version in `revs` (`file_versions`): gates pass
    the version being verified *and* the old one, so stripping an AC token
    from either cannot hide the file from its feature. Every file a feature
    hash covers selects that feature (`selects_feature`, the inverse of
    `feature_files`, with the receipts of each version in `revs`; AC-133)."""
    feats = list(features_for_path(specs, rel))
    for spec in specs:
        if spec.feature not in feats and selects_feature(root, cfg, spec, rel, revs, cache):
            feats.append(spec.feature)
    if classify(rel, cfg) == "test":
        mentioned: set[str] = set()
        for text in file_versions(root, rel, revs):
            mentioned |= _mentioned_acs(text)
        for spec in specs:
            if spec.feature in feats:
                continue
            if mentioned & {a.id for a in spec.acs} or rel in legacy_files(spec).values():
                feats.append(spec.feature)
    return feats


def _impl_files(root: Path, cfg: VerifyConfig) -> list[str]:
    return [f for f in _git_files(root) if classify(f, cfg) == "impl"]


def _case_dict(c: Case) -> dict:
    d = {"name": c.name, "classname": c.classname, "status": c.status, "ac_ids": list(c.ac_ids)}
    if c.file is not None:  # absent (not null) when unknown: old receipts keep their shape (AC-132)
        d["file"] = c.file
    return d


def _select_terms(spec: Spec, ids: list[str]) -> list[str]:
    """`run_tests` select terms: AC ids, plus legacy test file stems (or the
    test name of a per-test legacy token)."""
    leg = legacy_targets(spec)
    terms: list[str] = []
    for aid in ids:
        t = leg.get(aid)
        if t is None:
            terms.append(aid)
        elif t.name:
            terms.append(t.name)
        else:
            terms.append(Path(t.path).name.split(".")[0])
    return list(dict.fromkeys(terms))


# ---------------------------------------------------------------- red


@public_entry("result", ("root", "feature", "ac_ids"))
def red(root: Path, feature: str, ac_ids: list[str] | None = None) -> dict:
    """Run the AC tests; accept only when the run is not broken and every AC
    has at least one *failed* case. Writes a `red` receipt on acceptance."""
    root = Path(root).resolve()
    spec = find_spec(root, feature)
    if spec is None:
        return _err(f"找不到 feature {safe_repr(feature)} 的規格（specs/{safe_text(feature)}.md）")
    by_id = {a.id: a for a in spec.acs}
    ids: list[str] = []
    for raw in ac_ids or []:
        aid = normalize_ac(str(raw)) or str(raw)
        if aid not in by_id:
            return _err(f"{safe_text(aid)} 不在 {safe_text(feature)} 的規格中")
        if by_id[aid].legacy:
            return _err(f"{safe_text(aid)} 是 legacy AC，不需要紅燈（以突變測試證明有效）")
        ids.append(aid)
    if not ids:
        ids = [a.id for a in spec.acs if not a.legacy]
    if not ids:
        return _err(f"{safe_text(feature)} 沒有需要走紅燈的 AC")
    ids = list(dict.fromkeys(ids))

    cfg = load_config(root)
    files = _git_files(root)
    tf_hash = files_hash(root, feature_test_files(root, cfg, spec, files))
    impl_hash = files_hash(root, [f for f in files if classify(f, cfg) == "impl"])
    th = feature_hash(root, cfg, spec, files)
    res = run_tests(root, cfg, select=ids)
    if res.error:
        return _err(f"測試執行壞掉，不能當成紅燈：{safe_text(res.error)}", log_path=str(res.log_path),
                    log_sha256=res.log_sha256)
    cases = annotate_cases(spec, res.cases, _git_files(root))
    problems: list[str] = []
    for aid in ids:
        mine = [c for c in cases if aid in c.ac_ids]
        broken = [c.name for c in mine if c.status == "error" or
                  (c.status == "failed" and c.failed_phase != "call")]
        if not mine:
            problems.append(f"{safe_text(aid)}：沒有任何測試對應（測試名稱需含 {safe_text(aid)} 或 ac_{safe_text(aid[3:].replace('-', '_'))}）")
        elif broken:
            # An error (setup/collection/crash) is a broken test, not a red one,
            # even when another case of the AC failed properly.
            problems.append(f"{safe_text(aid)}：測試執行錯誤（{', '.join(broken)}），測試壞掉不能當成紅燈")
        elif not any(c.status == "failed" and c.failed_phase == "call" for c in mine):
            problems.append(f"{safe_text(aid)}：測試沒有失敗（{safe_text(', '.join(f'{safe_text(c.name)}={safe_text(c.status)}' for c in mine))}），不是紅燈")
    if problems:
        return _err("紅燈不成立：" + "；".join(problems), problems=problems,
                    log_path=str(res.log_path), log_sha256=res.log_sha256)
    data = {
        "ac_ids": ids,
        "test_files_hash": tf_hash,
        "impl_hash": impl_hash,
        "tree_hash": th,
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
    if not targets:
        # No changed lines (e.g. already committed): mutate the feature's whole
        # files -- the tests must still prove effective, and zero evaluated
        # mutants is never a score.
        for f in _impl_files(root, cfg):
            if spec.feature in features_for_path([spec], f):
                try:
                    n = len((root / f).read_bytes().splitlines())
                except FileNotFoundError:
                    continue  # any other OSError propagates
                if n:
                    targets[f] = set(range(1, n + 1))
    return targets


def run_feature_mutation(root: Path, cfg: VerifyConfig, spec: Spec, th: str) -> dict:
    targets = _mutation_targets(root, cfg, spec)
    select = _select_terms(spec, [a.id for a in spec.acs])
    m = run_mutation(root, cfg, targets, select, max_mutants=cfg.mutation_max_mutants)
    data = {
        # Zero evaluated mutants is never a score, whatever run_mutation said.
        "score": None if m.get("error") or not m.get("total") else m.get("score"),
        "total": int(m.get("total") or 0),
        "killed": int(m.get("killed") or 0),
        "survived": len(m.get("survived") or []),
        "survived_mutants": list(m.get("survived") or []),
        "unsupported": list(m.get("unsupported") or []),
        "excluded": len(m.get("excluded") or []),
        "excluded_mutants": list(m.get("excluded") or []),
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


@public_entry("result", ("root", "feature"))
def green(root: Path, feature: str, *, mutation: bool = True) -> dict:
    """Run all of the feature's AC tests in a clean worktree and record the
    result as a `green` entry; when every AC passed, run mutation testing and
    record a `mutation` entry."""
    root = Path(root).resolve()
    spec = find_spec(root, feature)
    if spec is None:
        return _err(f"找不到 feature {safe_repr(feature)} 的規格（specs/{safe_text(feature)}.md）")
    if not spec.acs:
        return _err(f"{safe_text(feature)} 的規格沒有任何 AC")
    cfg = load_config(root)
    files = _git_files(root)
    # A spec path that matches no file would hash as nothing and could never
    # go stale: refuse instead of silently hashing an empty set (AC-124).
    unmatched = [p for p in spec.paths if not any(features_for_path([Spec(spec.feature, [p])], f) for f in files)]
    if unmatched:
        return _err(f"{safe_text(feature)} 的 spec paths 沒有對應任何檔案：{safe_text(', '.join(unmatched))}")
    tf_hash = files_hash(root, feature_test_files(root, cfg, spec, files))
    ids = [a.id for a in spec.acs]
    res = run_tests(root, cfg, select=_select_terms(spec, ids))
    if res.error:
        return _err(f"測試執行壞掉：{safe_text(res.error)}", log_path=_rel(root, res.log_path), log_sha256=res.log_sha256)
    cases = [c for c in annotate_cases(spec, res.cases, _git_files(root)) if set(c.ac_ids) & set(ids)]
    per_ac = {aid: [c for c in cases if aid in c.ac_ids] for aid in ids}
    missing = [aid for aid, cs in per_ac.items() if not cs]
    failing = [aid for aid, cs in per_ac.items() if cs and any(c.status != "passed" for c in cs)]
    all_passed = not missing and not failing
    case_dicts = [_case_dict(c) for c in cases]
    # Per-feature hash of exactly what was tested (the snapshot commit).
    try:
        th = feature_hash_git(root, cfg, spec, res.snapshot, green_cases=case_dicts)
    except (RuntimeError, OSError, ValueError):
        th = feature_hash(root, cfg, spec, files, green_cases=case_dicts)
    data = {
        "cases": case_dicts,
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
        d = e.get("data")
        if not isinstance(d, dict):
            continue
        claim = d.get("claim")
        key = (normalize_ac(str(d.get("ac_id", ""))), str(d.get("kind")),
               _json.dumps(claim.get("spec") if isinstance(claim, dict) else None, sort_keys=True, default=str))
        latest[key] = d
    return list(latest.values())


@public_entry("result", ("root", "feature", "ac_id", "kind"))
def submit_claim(root: Path, feature: str, ac_id: str, kind: str, spec: dict) -> dict:
    """Execute a claim in a clean worktree, then record what the system saw."""
    from .claims import validate_claim

    # The raw inputs go to the validator and nowhere else first: feature,
    # ac_id, kind and every spec parameter are checked before any lookup,
    # message formatting, snapshot, worktree, install or receipt. Anything
    # unexpected before execution is an invalid claim (fail closed).
    try:
        invalid = validate_claim(Claim(ac_id, kind, spec), feature=feature)
    except Exception as exc:  # pragma: no cover - validate_claim never raises
        invalid = f"參數驗證失敗：{type(exc).__name__}"
    if invalid:
        return _err(f"主張參數不合法，未執行也未記錄：{invalid}")
    try:
        root = Path(root).resolve()
        fs = find_spec(root, feature)
        if fs is None:
            return _err(f"找不到 feature {safe_repr(feature)} 的規格，未執行也未記錄")
        aid = normalize_ac(ac_id) or ac_id
        if aid not in {a.id for a in fs.acs}:
            return _err(f"{safe_text(aid)} 不在 {safe_text(feature)} 的規格中，未執行也未記錄")
        cfg = load_config(root)
    except Exception as exc:
        return _err(f"主張無法處理，未執行也未記錄：{safe_text(exc, EXC_TEXT)}")
    try:
        snap = _snapshot(root)
    except (SnapshotError, OSError) as exc:
        return _err(f"無法建立快照：{safe_text(exc, EXC_TEXT)}")
    res = run_claims(root, cfg, [Claim(aid, kind, spec)], commit=snap)[0]
    data = {
        "ac_id": aid, "kind": kind, "ok": res.get("ok") is True, "detail": str(res.get("detail", "")),
        "log_sha256": res.get("log_sha256", ""), "log_path": _rel(root, res.get("log_path")),
        "snapshot": snap, "claim": {"kind": kind, "spec": spec},
        "tree_hash": feature_hash(root, cfg, fs),
    }
    if res.get("unsupported"):
        data["unsupported"] = True
    entry = append_entry(root, feature, "claim", data)
    return {**{k: v for k, v in data.items() if k != "claim"}, "seq": entry["seq"]}


# ---------------------------------------------------------------- selfcheck


@public_entry("result", ("root", "feature"))
def selfcheck(root: Path, feature: str) -> dict:
    root = Path(root).resolve()
    spec = find_spec(root, feature)
    if spec is None:
        return _err(f"找不到 feature {safe_repr(feature)} 的規格")
    cfg = load_config(root)
    th = feature_hash(root, cfg, spec)
    try:
        entries = read_entries(root, feature)
    except ValueError:
        entries = []  # corrupt receipts: status is `tampered` anyway
    except OSError as exc:
        return _err(f"{safe_text(feature)} 的收據無法讀取，拒絕自我檢查（{safe_text(exc, EXC_TEXT)}）")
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
        from .snapshot import git_run

        code, out, _err = git_run(root, *args)
        return out if code in (0, 1) else ""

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


@public_entry("result", ("root", "feature"))
def review(
    root: Path,
    feature: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict:
    """One Codex review round. Rounds are unlimited unless `codex.max_rounds`
    is configured; then the cap plus user-granted rounds since the last passing
    review bound them, all counted from receipts with an intact hash chain. The
    feature lock is held from the eligibility check through the `review`
    append, so concurrent reviews (or a grant-round) cannot overrun the cap: a
    second one is refused. A missing or failed Codex records nothing and is
    never a pass."""
    root = Path(root).resolve()
    spec = find_spec(root, feature)
    if spec is None:
        return _err(f"找不到 feature {safe_repr(feature)} 的規格")
    try:
        cfg = load_config(root)
    except ValueError as exc:
        return _err(f"設定檔錯誤：{safe_text(exc, EXC_TEXT)}")
    try:
        with feature_lock(root, feature):
            return _review_locked(root, feature, spec, cfg, runner)
    except LockBusy:
        return _err(f"{safe_text(feature)} 正在進行另一個 Codex 審查或裁決，拒絕同時審查（請等它結束後再試）")
    except OSError as exc:  # the lock file itself cannot be created/opened
        return _err(f"{safe_text(feature)} 的檔案鎖無法取得，拒絕審查（{safe_text(exc, EXC_TEXT)}）")


def _review_locked(
    root: Path, feature: str, spec: Spec, cfg: VerifyConfig, runner: Callable[..., subprocess.CompletedProcess],
) -> dict:
    # Rounds come only from the hash-chained receipts (see ruling.py).
    try:
        entries = read_verified_entries(root, feature)
    except (OSError, ValueError) as exc:
        return _err(f"{safe_text(feature)} 的收據無法讀取或雜湊鏈不完整，無法判斷審查輪數，拒絕審查（{safe_text(exc, EXC_TEXT)}）")
    used, allowed = rounds_from_entries(entries, cfg.review_max_rounds)
    if allowed is not None and used >= allowed:
        return _err(
            f"{safe_text(feature)} 已用完 {used}/{allowed} 輪 Codex 審查（上限由 .verify/config.yaml 的 codex.max_rounds 設定），"
            f"仍有 blocking 問題；請使用者檢視雙方論點後，在自己的終端機執行 "
            f"`skillpack verify grant-round {safe_text(feature)}` 裁決", rounds=used,
        )
    prior = []
    for e in entries:
        if e.get("kind") == "review":
            d = e["data"]
            for i, b in enumerate(d.get("blocking") or [], start=1):
                prior.append({"id": f"r{safe_text(d.get('round'))}-b{i}", **(b if isinstance(b, dict) else {"issue": str(b)})})
    tests_text = ""
    for rel in feature_test_files(root, cfg, spec):
        try:
            tests_text += f"\n=== {rel} ===\n" + (root / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
    tests_text = tests_text[:_MAX_TESTS_TEXT]
    th = feature_hash(root, cfg, spec)
    st = compute_status(root, spec, th, cfg.mutation_threshold)
    r = run_codex_review(
        root, spec, runner=runner, round_no=used + 1, tree_hash=th,
        diff=_diff_with_untracked(root, cfg), tests=tests_text,
        status_summary=_status_summary(st), prior_disputes=prior, model=cfg.codex_model,
        block_on_test_gaps=cfg.review_block_on_test_gaps,
        block_on_hardening=cfg.review_block_on_hardening,
    )
    if r.get("verdict") not in ("pass", "blocked"):
        return {"ok": False, **r}
    r["round"] = used + 1
    entry = append_entry(root, feature, "review", r)
    return {"ok": r["verdict"] == "pass" and not r.get("blocking"), "seq": entry["seq"], **r}


# ---------------------------------------------------------------- check


def _commit_exists(root: Path, sha: str) -> bool:
    if not sha:
        return False
    from .snapshot import git_run

    return git_run(root, "cat-file", "-e", f"{sha}^{{commit}}")[0] == 0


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
                            cases = parse_junit(junit, wt)
                        except ET.ParseError as exc:
                            error = f"unparseable JUnit: {exc}"
        except (SnapshotError, OSError) as exc:
            error = f"worktree failed: {exc}"
        if error:
            log.write(f"[verify error] {error}\n".encode("utf-8", "surrogateescape"))
    return error, cases, _rel(root, log_path) or str(log_path), _sha256(log_path)


@public_entry("result", ("root", "feature"))
def check(root: Path, feature: str, sample: int | None = None, *, seed: int | None = None) -> dict:
    """Re-run recorded claims and the latest green run at their recorded
    snapshot commits (optionally a random sample). Any disagreement with the
    receipts appends an `override {tampered: true}` entry."""
    root = Path(root).resolve()
    spec = find_spec(root, feature)
    if spec is None:
        return _err(f"找不到 feature {safe_repr(feature)} 的規格")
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
            snap_files = _snapshot_files(root, snap)
            bad = _replay_mismatches(d.get("cases") or [], annotate_cases(spec, cases, list(snap_files)), snap_files)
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
                mismatches.append(f"{label}：收據 ok={safe_text(d.get('ok'))}，重跑 ok={safe_text(res.get('ok'))}（{safe_text(res.get('detail'))}）")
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
    files = _git_files(root)
    return [compute_status(root, s, feature_hash(root, cfg, s, files), cfg.mutation_threshold) for s in specs]


def status_json(root: Path) -> list[dict]:
    return [asdict(s) for s in status(root)]


def summary_line(st: FeatureStatus, project: str = "") -> str:
    acs = list(st.acs.values())
    npass = sum(1 for s in acs if s == "pass")
    head = f"{project} / {st.feature}" if project else st.feature
    if getattr(st, "baseline", False):
        head += "   基準（不阻擋）"
    if st.green:
        parts = [f"{head}   ✅ 已驗證", f"{npass}/{len(acs)} 條 AC 由系統在乾淨環境重現"]
    else:
        parts = [f"{head}   ❌ 未通過", f"AC {npass}/{len(acs)} pass"]
    parts.append(f"突變分數 {st.mutation_score:.0%}" if st.mutation_score is not None else "突變分數 —")
    parts.append({"pass": "Codex 審查通過", "blocked": "Codex 審查擋下"}.get(st.review or "", "缺少 Codex 審查"))
    parts += status_notes(st)
    return " · ".join(parts)
