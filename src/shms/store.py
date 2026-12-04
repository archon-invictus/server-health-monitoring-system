"""SQLite persistence.

Three tables: samples (history), states (what we last believed each metric was,
which is what makes hysteresis survive a restart) and alerts (the transitions).

Persisting the states table matters — without it, every restart would re-alert on
every currently-bad metric, which is exactly the flapping the hysteresis exists to
prevent.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

from shms.models import Sample, State

__all__ = ["Store"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL NOT NULL,
    host    TEXT NOT NULL,
    metrics TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_samples_ts ON samples(ts);

CREATE TABLE IF NOT EXISTS states (
    host    TEXT NOT NULL,
    metric  TEXT NOT NULL,
    state   TEXT NOT NULL,
    updated REAL NOT NULL,
    PRIMARY KEY (host, metric)
);

CREATE TABLE IF NOT EXISTS alerts (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       REAL NOT NULL,
    host     TEXT NOT NULL,
    metric   TEXT NOT NULL,
    state    TEXT NOT NULL,
    message  TEXT NOT NULL,
    evidence TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_alerts_ts ON alerts(ts);
"""


class Store:
    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- samples ------------------------------------------------------------

    def add_sample(self, sample: Sample) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO samples (ts, host, metrics) VALUES (?,?,?)",
                (sample.ts, sample.host, json.dumps(sample.metrics)),
            )
            self._conn.commit()
            return int(cursor.lastrowid)

    def recent_samples(self, limit: int = 100, host: str | None = None) -> list[Sample]:
        query = "SELECT * FROM samples"
        params: list = []
        if host:
            query += " WHERE host = ?"
            params.append(host)
        query += " ORDER BY ts DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [
            Sample(ts=row["ts"], host=row["host"], metrics=json.loads(row["metrics"]))
            for row in rows
        ]

    def latest_sample(self, host: str | None = None) -> Sample | None:
        samples = self.recent_samples(limit=1, host=host)
        return samples[0] if samples else None

    def count_samples(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0])

    # -- hysteresis state ---------------------------------------------------

    def get_states(self, host: str) -> dict[str, State]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT metric, state FROM states WHERE host = ?", (host,)
            ).fetchall()
        return {row["metric"]: State.parse(row["state"]) for row in rows}

    def set_states(self, host: str, states: dict[str, State], now: float | None = None) -> None:
        stamp = now if now is not None else time.time()
        with self._lock:
            self._conn.executemany(
                "INSERT INTO states (host, metric, state, updated) VALUES (?,?,?,?)"
                " ON CONFLICT(host, metric) DO UPDATE SET state=excluded.state,"
                " updated=excluded.updated",
                [(host, metric, state.label, stamp) for metric, state in states.items()],
            )
            self._conn.commit()

    # -- alerts -------------------------------------------------------------

    def add_alert(
        self,
        host: str,
        metric: str,
        state: State,
        message: str,
        evidence: str = "",
        now: float | None = None,
    ) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO alerts (ts, host, metric, state, message, evidence)"
                " VALUES (?,?,?,?,?,?)",
                (now if now is not None else time.time(), host, metric, state.label,
                 message, evidence),
            )
            self._conn.commit()
            return int(cursor.lastrowid)

    def list_alerts(self, limit: int = 50, host: str | None = None) -> list[dict]:
        query = "SELECT * FROM alerts"
        params: list = []
        if host:
            query += " WHERE host = ?"
            params.append(host)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def count_alerts(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0])
