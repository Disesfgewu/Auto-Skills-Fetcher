"""Pure signal computation for the trend radar (spec §8.3).

No I/O here: everything takes plain values or ``Snapshot`` objects and returns
numbers, labels and Taiwan Traditional Chinese explanations.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Sequence

from .store import Snapshot, TrendScore

NEW_MAX_DAYS = 30
YOUNG_MAX_DAYS = 180
MIN_COHORT = 5
# Below this many samples a "99th percentile" is meaningless (it would always flag
# the single largest value), so the ratio check is skipped.
MIN_PERCENTILE_SAMPLES = 20
BURST_STARS_D7 = 200
SUSPICIOUS_HOT_FACTOR = 0.5
SUSPICIOUS_RISING_PENALTY = 1.0
MIN_ACCEL = 0.01  # keeps log(a) finite when stars_d7 == 0
# Younger than this with fork-estimated deltas: the 7d and 30d numbers come from the
# same handful of forks, so their ratio ("acceleration") is meaningless.
COLD_START_DAYS = 14


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Deltas from snapshots
# ---------------------------------------------------------------------------
def delta(snaps: Sequence[Snapshot], field: str, days: float, now: datetime | None = None) -> float | None:
    """Change of ``field`` over the last ``days`` days.

    The latest snapshot is the current value; the value at ``now - days`` is
    linearly interpolated between the two snapshots bracketing it. Returns
    ``None`` (never 0) when there is no snapshot at or before ``now - days``
    (cold start / not enough history) or none after it (stale: nothing observed in the window).
    """
    if not snaps:
        return None
    ordered = sorted(snaps, key=lambda s: _aware(s.ts))
    latest = ordered[-1]
    ref = _aware(now) if now is not None else _aware(latest.ts)
    target = ref - timedelta(days=days)
    if _aware(ordered[0].ts) > target or _aware(latest.ts) <= target:
        # no history that old, or nothing observed inside the window (stale data)
        return None
    before = None
    after = None
    for snap in ordered:
        ts = _aware(snap.ts)
        if ts <= target:
            before = snap
        elif after is None:
            after = snap
    assert before is not None
    before_val = float(getattr(before, field))
    if after is None or _aware(before.ts) == target:
        past = before_val
    else:
        t0 = _aware(before.ts)
        t1 = _aware(after.ts)
        frac = (target - t0).total_seconds() / (t1 - t0).total_seconds()
        past = before_val + frac * (float(getattr(after, field)) - before_val)
    return float(getattr(latest, field)) - past


def fork_window_counts(fork_created_ats: Iterable[datetime], now: datetime) -> dict[str, int]:
    """Number of forks created in the last 7 and 30 days (cold-start signal)."""
    now = _aware(now)
    d7 = d30 = 0
    for created in fork_created_ats:
        age = now - _aware(created)  # a fork "from the future" (clock skew) is brand new
        if age <= timedelta(days=7):
            d7 += 1
        if age <= timedelta(days=30):
            d30 += 1
    return {"d7": d7, "d30": d30}


def estimate_star_delta(forks_d: int, stars: int, forks: int) -> float:
    """Estimated star delta = new forks in window × the repo's stars/forks ratio.

    Capped at the repo's total stars: ``forks_count`` can lag the fork listing (or forks get
    deleted), making ``forks_d > forks`` and the raw estimate larger than the repo itself.
    """
    return min(float(forks_d) * (float(stars) / max(int(forks), 1)), float(stars))


# ---------------------------------------------------------------------------
# Signals and scores
# ---------------------------------------------------------------------------
@dataclass
class RepoSignals:
    repo: str
    age_days: int
    stars: int
    forks: int
    stars_d7: float | None
    stars_d30: float | None
    stars_estimated: bool
    forks_d7: int
    forks_d30: int
    commits_4w: int
    hn_points: int
    lists_count: int
    newly_listed: bool
    skill_last_commit_days: dict[str, int] = field(default_factory=dict)
    forks_truncated: bool = False


def cohort(age_days: float) -> str:
    if age_days <= NEW_MAX_DAYS:
        return "new"
    if age_days <= YOUNG_MAX_DAYS:
        return "young"
    return "mature"


def _nz(value: float | None) -> float:
    return max(float(value or 0.0), 0.0)


def hot_score(s: RepoSignals) -> float:
    return (
        1.0 * math.log1p(_nz(s.stars_d7))
        + 0.6 * math.log1p(_nz(s.forks_d7))
        + 0.3 * math.log1p(_nz(s.commits_4w))
        + 0.4 * math.log1p(_nz(s.hn_points))
    )


def _window(age_days: float, days: int) -> float:
    """A ``days`` window clipped to the repo's age (at least one day)."""
    return float(max(min(float(age_days), float(days)), 1.0))


def acceleration(s: RepoSignals) -> float:
    """7-day star rate divided by the 30-day average rate.

    Both windows are clipped to the repo's age: a 20-day-old repo's "30-day"
    average is stars_d30 / 20, otherwise every young repo with all of its stars
    inside the last week would show the artificial 30/7 ≈ 4.3 multiple.
    """
    rate7 = _nz(s.stars_d7) / _window(s.age_days, 7)
    rate30 = _nz(s.stars_d30) / _window(s.age_days, 30)
    return rate7 / max(rate30, 0.1)


def is_cold_start(s: RepoSignals) -> bool:
    """Too young (and only fork-estimated) for a meaningful acceleration."""
    return bool(s.stars_estimated) and s.age_days < COLD_START_DAYS


def age_normalized_rate(s: RepoSignals) -> float:
    """Recent daily star rate: stars_d7 over min(age, 7) days."""
    return _nz(s.stars_d7) / _window(s.age_days, 7)


def _stats(values: Sequence[float]) -> tuple[float, float]:
    mean = sum(values) / len(values)
    var = sum((v - mean) ** 2 for v in values) / len(values)
    return mean, math.sqrt(var)


def _z(value: float, stats: tuple[float, float]) -> float:
    mean, std = stats
    if std <= 1e-12:
        return 0.0
    return (value - mean) / std


def rising_scores(signals: Sequence[RepoSignals], min_cohort: int = MIN_COHORT) -> dict[str, float]:
    """z(log1p(stars_d7)) + z(log(acceleration)), z computed within the age cohort.

    Cold-start repos (see ``is_cold_start``) replace the acceleration term with
    z(log1p(age-normalized daily rate)), and are left out of the acceleration
    statistics, since their acceleration is an artifact of the fork estimate.
    Cohorts with fewer than ``min_cohort`` samples use global statistics instead.
    Zero variance (or no samples) yields z = 0 (no division by zero).
    """
    if not signals:
        return {}
    cold = {s.repo for s in signals if is_cold_start(s)}
    feats = {
        s.repo: (
            math.log1p(_nz(s.stars_d7)),
            math.log(max(acceleration(s), MIN_ACCEL)),
            math.log1p(age_normalized_rate(s)),
        )
        for s in signals
    }

    def stats_for(repos: Sequence[str]) -> tuple[tuple[float, float], ...]:
        warm = [r for r in repos if r not in cold]
        return (
            _stats([feats[r][0] for r in repos]),
            _stats([feats[r][1] for r in warm]) if warm else (0.0, 0.0),
            _stats([feats[r][2] for r in repos]),
        )

    global_stats = stats_for(list(feats))
    groups: dict[str, list[str]] = {}
    for s in signals:
        groups.setdefault(cohort(s.age_days), []).append(s.repo)
    out: dict[str, float] = {}
    for repos in groups.values():
        stats = stats_for(repos) if len(repos) >= min_cohort else global_stats
        for r in repos:
            second = _z(feats[r][2], stats[2]) if r in cold else _z(feats[r][1], stats[1])
            out[r] = _z(feats[r][0], stats[0]) + second
    return out


# ---------------------------------------------------------------------------
# Anti star-farming
# ---------------------------------------------------------------------------
def star_fork_ratio(s: RepoSignals) -> float:
    return float(s.stars) / max(int(s.forks), 1)


def cohort_ratios(signals: Sequence[RepoSignals]) -> dict[str, list[float]]:
    """stars/forks ratios grouped by cohort, plus key ``"all"`` for the global pool."""
    out: dict[str, list[float]] = {"all": []}
    for s in signals:
        ratio = star_fork_ratio(s)
        out.setdefault(cohort(s.age_days), []).append(ratio)
        out["all"].append(ratio)
    return out


def _percentile(values: Sequence[float], q: float) -> float:
    ordered = sorted(values)
    pos = (len(ordered) - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def suspicious(s: RepoSignals, cohort_ratios: dict[str, list[float]]) -> str | None:
    """Return a Traditional Chinese reason when the repo looks star-farmed, else None."""
    reasons: list[str] = []
    pool = cohort_ratios.get(cohort(s.age_days)) or []
    if len(pool) < MIN_COHORT:
        pool = cohort_ratios.get("all") or []
    if len(pool) >= MIN_PERCENTILE_SAMPLES:
        p99 = _percentile(pool, 0.99)
        ratio = star_fork_ratio(s)
        if ratio > p99:
            reasons.append(f"stars/forks 比例 {ratio:.1f}，高於同群第 99 百分位（{p99:.1f}）")
    stars_d7 = _nz(s.stars_d7)
    if stars_d7 > BURST_STARS_D7 and int(s.forks_d7) == 0 and int(s.commits_4w) == 0:
        est = "（估計）" if s.stars_estimated else ""
        reasons.append(f"7 天 +{stars_d7:.0f} stars{est}，但沒有新 fork，近 4 週也沒有 commit")
    if not reasons:
        return None
    return "可疑：" + "；".join(reasons)


# ---------------------------------------------------------------------------
# Labels and explanation
# ---------------------------------------------------------------------------
def _fmt_num(value: float) -> str:
    return f"{value:.0f}" if abs(value - round(value)) < 0.05 else f"{value:.1f}"


def label_and_explain(
    signals: RepoSignals,
    hot: float,
    rising: float,
    hot_cut: float,
    rising_cut: float,
    *,
    suspicious_reason: str | None = None,
    cohort_ratios: dict[str, list[float]] | None = None,
    now: datetime | None = None,
) -> TrendScore:
    """Assign labels (hot / rising / new / suspicious) and a one-line reason.

    ``suspicious_reason`` may be precomputed; otherwise ``suspicious`` is run
    with ``cohort_ratios`` (default: only the activity-burst rule applies).
    A suspicious repo has its scores lowered before the cut-offs are applied.
    """
    s = signals
    if suspicious_reason is None:
        suspicious_reason = suspicious(s, cohort_ratios or {})
    if suspicious_reason:
        hot = hot * SUSPICIOUS_HOT_FACTOR
        rising = rising - SUSPICIOUS_RISING_PENALTY

    labels: list[str] = []
    if hot >= hot_cut:
        labels.append("hot")
    if rising >= rising_cut and s.age_days < YOUNG_MAX_DAYS:
        labels.append("rising")
    if s.newly_listed:
        labels.append("new")
    if suspicious_reason:
        labels.append("suspicious")

    cold = is_cold_start(s)
    accel = None if cold else acceleration(s)
    est = "（估計）" if s.stars_estimated else ""
    # Fork list hit the pagination cap: counts (and estimates built on them) are lower bounds.
    ge = "≥" if s.forks_truncated else ""
    parts: list[str] = []
    if s.stars_d7 is None:
        parts.append("7 天 star 增量未知（快照不足）")
    else:
        text = f"7 天 {ge if s.stars_estimated else ''}+{_fmt_num(_nz(s.stars_d7))} stars{est}"
        if cold:
            text += f"，上線僅 {s.age_days} 天，尚無法計算加速度"
        elif s.stars_d30 is not None and _nz(s.stars_d30) > 0:
            text += f"，是 30 天平均的 {accel:.1f} 倍"
        parts.append(text)
    if s.forks_d7:
        parts.append(f"7 天新增 {ge}{s.forks_d7} 個 fork")
    if s.commits_4w:
        parts.append(f"近 4 週 {s.commits_4w} 次 commit")
    if s.hn_points:
        parts.append(f"HN {s.hn_points} 分")
    if s.newly_listed:
        parts.append(f"新被 {max(s.lists_count, 1)} 份 awesome list 收錄")
    elif s.lists_count:
        parts.append(f"已被 {s.lists_count} 份 awesome list 收錄")
    if s.skill_last_commit_days:
        name, days = min(s.skill_last_commit_days.items(), key=lambda kv: (kv[1], kv[0]))
        parts.append(f"最近更新的 skill：{name}（{days} 天前）")
    if suspicious_reason:
        parts.append(f"⚠️ {suspicious_reason}")

    url = f"https://github.com/{s.repo}"
    evidence = {
        "repo": s.repo,
        "url": url,
        "forks_url": f"{url}/forks",
        "cohort": cohort(s.age_days),
        "age_days": s.age_days,
        "stars": s.stars,
        "forks": s.forks,
        "stars_d7": s.stars_d7,
        "stars_d30": s.stars_d30,
        "stars_estimated": s.stars_estimated,
        "estimated": s.stars_estimated,
        "acceleration": None if accel is None else round(accel, 4),
        "cold_start": cold,
        "age_normalized_rate": round(age_normalized_rate(s), 4),
        "forks_truncated": bool(s.forks_truncated),
        "forks_d7": s.forks_d7,
        "forks_d30": s.forks_d30,
        "commits_4w": s.commits_4w,
        "hn_points": s.hn_points,
        "lists_count": s.lists_count,
        "newly_listed": s.newly_listed,
        "skill_last_commit_days": dict(s.skill_last_commit_days),
        "hot": hot,
        "rising": rising,
        "hot_cut": hot_cut,
        "rising_cut": rising_cut,
        "suspicious": suspicious_reason,
    }
    return TrendScore(
        repo=s.repo,
        hot=hot,
        rising=rising,
        labels=labels,
        reason="；".join(parts),
        evidence=evidence,
        estimated=s.stars_estimated,
        scanned_at=_aware(now) if now is not None else _utcnow(),
    )
