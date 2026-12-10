"""Zero-dependency SQLite persistent telemetry store and Slack/Discord webhook alerts."""

import json
import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional
import urllib.request


DEFAULT_DB_PATH = os.path.join(os.path.expanduser("~"), ".routezero", "telemetry.db")


class TelemetryStore:
    """SQLite-backed persistent ledger for RouteZero routing and shadow-mode savings."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = db_path or os.environ.get("ROUTEZERO_DB_PATH") or DEFAULT_DB_PATH
        if self.db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(self.db_path))
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, timeout=10.0, check_same_thread=False)
        if self.db_path != ':memory:':
            self._conn.execute('PRAGMA journal_mode=WAL;')
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    client_id TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    model_used TEXT NOT NULL,
                    routed_model TEXT NOT NULL,
                    baseline_model TEXT NOT NULL,
                    tier INTEGER NOT NULL,
                    cache_hit INTEGER NOT NULL,
                    breaker_tripped INTEGER NOT NULL,
                    failover_used INTEGER NOT NULL,
                    redacted_secrets INTEGER NOT NULL,
                    actual_usd REAL NOT NULL,
                    baseline_usd REAL NOT NULL,
                    saved_usd REAL NOT NULL,
                    overhead_ms REAL NOT NULL
                )
                """
            )

    def record(
        self,
        *,
        client_id: str,
        mode: str,
        model_used: str,
        routed_model: str,
        baseline_model: str,
        tier: int,
        cache_hit: bool,
        breaker_tripped: bool,
        failover_used: bool,
        redacted_secrets: int,
        actual_usd: float,
        baseline_usd: float,
        saved_usd: float,
        overhead_ms: float,
        ts: Optional[float] = None,
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO events (
                    ts, client_id, mode, model_used, routed_model, baseline_model,
                    tier, cache_hit, breaker_tripped, failover_used, redacted_secrets,
                    actual_usd, baseline_usd, saved_usd, overhead_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    time.time() if ts is None else ts,
                    client_id,
                    mode,
                    model_used,
                    routed_model,
                    baseline_model,
                    int(tier),
                    int(cache_hit),
                    int(breaker_tripped),
                    int(failover_used),
                    int(redacted_secrets),
                    float(actual_usd),
                    float(baseline_usd),
                    float(saved_usd),
                    float(overhead_ms),
                ),
            )

    def summarize(self, days: int = 7) -> Dict[str, Any]:
        cutoff = time.time() - (days * 86400.0)
        with self._lock:
            return self._summarize_locked(days)

    def _summarize_locked(self, days: int) -> Dict[str, Any]:
        cutoff = time.time() - (days * 86400.0)
        cur = self._conn.execute(
            """
            SELECT
                COUNT(*),
                COALESCE(SUM(cache_hit), 0),
                COALESCE(SUM(breaker_tripped), 0),
                COALESCE(SUM(failover_used), 0),
                COALESCE(SUM(redacted_secrets), 0),
                COALESCE(SUM(actual_usd), 0.0),
                COALESCE(SUM(baseline_usd), 0.0),
                COALESCE(SUM(saved_usd), 0.0),
                COALESCE(AVG(overhead_ms), 0.0)
            FROM events
            WHERE ts >= ?
            """,
            (cutoff,),
        )
        row = cur.fetchone() or (0, 0, 0, 0, 0, 0.0, 0.0, 0.0, 0.0)
        total, hits, trips, failovers, secrets, actual, baseline, saved, avg_ms = row
        savings_pct = (saved / baseline * 100.0) if baseline > 0 else 0.0

        by_client_cur = self._conn.execute(
            """
            SELECT client_id, COUNT(*), COALESCE(SUM(actual_usd), 0.0), COALESCE(SUM(saved_usd), 0.0)
            FROM events
            WHERE ts >= ?
            GROUP BY client_id
            ORDER BY SUM(saved_usd) DESC
            LIMIT 10
            """,
            (cutoff,),
        )
        by_client: List[Dict[str, Any]] = [
            {"client_id": r[0], "requests": r[1], "actual_usd": round(r[2], 6), "saved_usd": round(r[3], 6)}
            for r in by_client_cur.fetchall()
        ]
        return {
            "days": days,
            "total_requests": int(total),
            "cache_hits": int(hits),
            "breaker_blocks": int(trips),
            "failovers": int(failovers),
            "secrets_redacted": int(secrets),
            "actual_usd": round(float(actual), 6),
            "baseline_usd": round(float(baseline), 6),
            "saved_usd": round(float(saved), 6),
            "savings_pct": round(float(savings_pct), 2),
            "avg_overhead_ms": round(float(avg_ms), 3),
            "by_client": by_client,
        }

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def send_webhook_alert(webhook_url: Optional[str], title: str, details: Dict[str, Any]) -> bool:
    """Send a Slack/Discord-compatible JSON webhook alert with strict timeout and error isolation."""
    if not webhook_url or not webhook_url.startswith("https://"):
        return False
    text = f"⚡ RouteZero Alert: {title} | " + ", ".join(f"{k}={v}" for k, v in details.items())
    # Compatible with both Slack (`text`) and Discord (`content`)
    payload = json.dumps({"text": text, "content": text}).encode("utf-8")
    try:
        req = urllib.request.Request(
            webhook_url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False
