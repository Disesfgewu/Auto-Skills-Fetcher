"""SQLite tables for the trend radar.

Shares the registry's sqlite file; every table is prefixed ``trend_`` and created
with ``IF NOT EXISTS`` so it coexists with ``SkillRegistry``'s schema.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TREND_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS trend_snapshots (
  repo TEXT NOT NULL,
  ts TEXT NOT NULL,
  stars INTEGER NOT NULL,
  forks INTEGER NOT NULL,
  watchers INTEGER NOT NULL,
  open_issues INTEGER NOT NULL,
  pushed_at TEXT,
  PRIMARY KEY (repo, ts)
);

CREATE TABLE IF NOT EXISTS trend_scores (
  repo TEXT PRIMARY KEY,
  hot REAL NOT NULL,
  rising REAL NOT NULL,
  labels_json TEXT NOT NULL,
  reason TEXT NOT NULL,
  evidence_json TEXT NOT NULL,
  estimated INTEGER NOT NULL,
  scanned_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trend_list_membership (
  list_repo TEXT NOT NULL,
  repo TEXT NOT NULL,
  first_seen TEXT NOT NULL,
  PRIMARY KEY (list_repo, repo)
);

CREATE INDEX IF NOT EXISTS idx_trend_list_membership_repo ON trend_list_membership(repo);
"""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _to_iso(ts: datetime) -> str:
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc).isoformat()


def _from_iso(raw: str) -> datetime:
    value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


@dataclass(frozen=True)
class Snapshot:
    repo: str
    ts: datetime
    stars: int
    forks: int
    watchers: int
    open_issues: int
    pushed_at: str | None


@dataclass
class TrendScore:
    repo: str
    hot: float
    rising: float
    labels: list[str]
    reason: str
    evidence: dict[str, Any] = field(default_factory=dict)
    estimated: bool = False
    scanned_at: datetime = field(default_factory=_utcnow)


_ORDER_BY = {
    None: "hot",
    "hot": "hot",
    "rising": "rising",
}


class TrendStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.executescript(TREND_SCHEMA_SQL)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # -- snapshots -------------------------------------------------------
    def record_snapshot(
        self,
        repo: str,
        stars: int,
        forks: int,
        watchers: int,
        open_issues: int,
        pushed_at: str | None,
        ts: datetime | None = None,
    ) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO trend_snapshots "
            "(repo, ts, stars, forks, watchers, open_issues, pushed_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (repo, _to_iso(ts or _utcnow()), int(stars), int(forks), int(watchers), int(open_issues), pushed_at),
        )
        self.conn.commit()

    def snapshots(self, repo: str) -> list[Snapshot]:
        rows = self.conn.execute(
            "SELECT repo, ts, stars, forks, watchers, open_issues, pushed_at "
            "FROM trend_snapshots WHERE repo = ?",
            (repo,),
        ).fetchall()
        snaps = [Snapshot(r[0], _from_iso(r[1]), r[2], r[3], r[4], r[5], r[6]) for r in rows]
        snaps.sort(key=lambda s: s.ts)
        return snaps

    # -- scores ----------------------------------------------------------
    def upsert_score(self, score: TrendScore) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO trend_scores "
            "(repo, hot, rising, labels_json, reason, evidence_json, estimated, scanned_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                score.repo,
                float(score.hot),
                float(score.rising),
                json.dumps(list(score.labels), ensure_ascii=False),
                score.reason,
                json.dumps(score.evidence, ensure_ascii=False, sort_keys=True, default=str),
                1 if score.estimated else 0,
                _to_iso(score.scanned_at),
            ),
        )
        self.conn.commit()

    def top(self, label: str | None, limit: int) -> list[TrendScore]:
        if limit <= 0:
            return []
        order = _ORDER_BY.get(label, "hot")
        rows = self.conn.execute(
            "SELECT repo, hot, rising, labels_json, reason, evidence_json, estimated, scanned_at "
            f"FROM trend_scores ORDER BY {order} DESC, repo ASC"
        ).fetchall()
        out: list[TrendScore] = []
        for r in rows:
            labels = json.loads(r[3])
            if label is not None and label not in labels:
                continue
            out.append(
                TrendScore(
                    repo=r[0],
                    hot=r[1],
                    rising=r[2],
                    labels=labels,
                    reason=r[4],
                    evidence=json.loads(r[5]),
                    estimated=bool(r[6]),
                    scanned_at=_from_iso(r[7]),
                )
            )
            if len(out) >= limit:
                break
        return out

    # -- awesome-list membership ----------------------------------------
    def record_list_membership(self, list_repo: str, repo: str, first_seen: datetime) -> None:
        """Record that ``repo`` appears in ``list_repo``; keeps the earliest first_seen."""
        iso = _to_iso(first_seen)
        row = self.conn.execute(
            "SELECT first_seen FROM trend_list_membership WHERE list_repo = ? AND repo = ?",
            (list_repo, repo),
        ).fetchone()
        if row is None:
            self.conn.execute(
                "INSERT INTO trend_list_membership (list_repo, repo, first_seen) VALUES (?, ?, ?)",
                (list_repo, repo, iso),
            )
        elif _from_iso(row[0]) > _from_iso(iso):
            self.conn.execute(
                "UPDATE trend_list_membership SET first_seen = ? WHERE list_repo = ? AND repo = ?",
                (iso, list_repo, repo),
            )
        self.conn.commit()

    def lists_for(self, repo: str) -> list[tuple[str, datetime]]:
        rows = self.conn.execute(
            "SELECT list_repo, first_seen FROM trend_list_membership WHERE repo = ? ORDER BY list_repo",
            (repo,),
        ).fetchall()
        return [(r[0], _from_iso(r[1])) for r in rows]
