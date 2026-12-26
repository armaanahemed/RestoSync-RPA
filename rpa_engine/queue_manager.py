"""Durable SQLite task queue, 5-minute idempotency deduplication, and CSV audit export."""

from __future__ import annotations

import csv
import hashlib
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from rpa_engine import (
    AUDIT_LOGS_DIR,
    SCREENSHOTS_DIR,
    get_sqlite_db_path,
    normalize_item_name,
)

IDEMPOTENCY_BUCKET_SECONDS = 300  # 5 minutes

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS rpa_jobs (
    job_id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE NOT NULL,
    platform_name TEXT NOT NULL,
    execution_mode TEXT NOT NULL,
    item_name TEXT NOT NULL,
    action TEXT NOT NULL,
    new_price REAL,
    status TEXT NOT NULL,
    attempts INTEGER DEFAULT 0,
    error_type TEXT,
    error_message TEXT,
    external_ack_id TEXT,
    screenshot_path TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""

CSV_COLUMNS = [
    "job_id",
    "idempotency_key",
    "platform_name",
    "execution_mode",
    "item_name",
    "action",
    "new_price",
    "status",
    "attempts",
    "error_type",
    "error_message",
    "external_ack_id",
    "screenshot_path",
    "updated_at",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_idempotency_key(
    platform_name: str,
    item_name: str,
    action: str,
    new_price: Optional[float] = None,
    *,
    timestamp: Optional[float] = None,
    bucket_seconds: int = IDEMPOTENCY_BUCKET_SECONDS,
) -> str:
    """Compute SHA-256 idempotency key bucketed into 5-minute windows."""
    ts = time.time() if timestamp is None else timestamp
    bucket = int(ts // bucket_seconds)
    price_part = "" if new_price is None else f"{float(new_price):.2f}"
    raw = (
        f"{platform_name.strip().lower()}|"
        f"{normalize_item_name(item_name)}|"
        f"{action.strip().upper()}|"
        f"{price_part}|"
        f"{bucket}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class QueueManager:
    """SQLite-backed durable queue manager for the rpa_jobs table."""

    def __init__(self, db_path: Optional[Path | str] = None) -> None:
        self.db_path = Path(db_path) if db_path else get_sqlite_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        AUDIT_LOGS_DIR.mkdir(parents=True, exist_ok=True)
        SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        self.init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=10000;")
        return conn

    def init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            conn.commit()

    def enqueue_job(
        self,
        *,
        platform_name: str,
        execution_mode: str,
        item_name: str,
        action: str,
        new_price: Optional[float] = None,
        idempotency_key: Optional[str] = None,
        job_id: Optional[str] = None,
        status: str = "PENDING",
    ) -> tuple[dict[str, Any], bool]:
        """Insert a job if its 5-minute idempotency_key is not already present.

        Returns:
            (job_dict, created_bool) where created_bool is False when deduplicated.
        """
        key = idempotency_key or compute_idempotency_key(
            platform_name=platform_name,
            item_name=item_name,
            action=action,
            new_price=new_price,
        )
        jid = job_id or f"job-{uuid.uuid4().hex[:10]}"
        now = _utc_now_iso()

        with self._connect() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO rpa_jobs (
                        job_id, idempotency_key, platform_name, execution_mode,
                        item_name, action, new_price, status, attempts,
                        error_type, error_message, external_ack_id,
                        screenshot_path, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, NULL, NULL, NULL, ?)
                    """,
                    (
                        jid,
                        key,
                        platform_name.strip().lower(),
                        execution_mode.strip().upper(),
                        item_name.strip(),
                        action.strip().upper(),
                        float(new_price) if new_price is not None else None,
                        status.strip().upper(),
                        now,
                    ),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM rpa_jobs WHERE job_id = ?", (jid,)
                ).fetchone()
                return dict(row), True
            except sqlite3.IntegrityError:
                existing = conn.execute(
                    "SELECT * FROM rpa_jobs WHERE idempotency_key = ?", (key,)
                ).fetchone()
                if existing is None:
                    raise
                return dict(existing), False

    def update_job(
        self,
        job_id: str,
        *,
        status: Optional[str] = None,
        attempts: Optional[int] = None,
        error_type: Optional[str] = None,
        error_message: Optional[str] = None,
        external_ack_id: Optional[str] = None,
        screenshot_path: Optional[str] = None,
        clear_error: bool = False,
    ) -> dict[str, Any]:
        """Update mutable fields on a job record and bump updated_at."""
        fields: list[str] = ["updated_at = ?"]
        params: list[Any] = [_utc_now_iso()]

        if status is not None:
            fields.append("status = ?")
            params.append(status.strip().upper())
        if attempts is not None:
            fields.append("attempts = ?")
            params.append(int(attempts))
        if clear_error:
            fields.append("error_type = NULL")
            fields.append("error_message = NULL")
        else:
            if error_type is not None:
                fields.append("error_type = ?")
                params.append(error_type)
            if error_message is not None:
                fields.append("error_message = ?")
                params.append(error_message)
        if external_ack_id is not None:
            fields.append("external_ack_id = ?")
            params.append(external_ack_id)
        if screenshot_path is not None:
            fields.append("screenshot_path = ?")
            params.append(str(screenshot_path))

        params.append(job_id)
        sql = f"UPDATE rpa_jobs SET {', '.join(fields)} WHERE job_id = ?"
        with self._connect() as conn:
            conn.execute(sql, params)
            conn.commit()
            row = conn.execute(
                "SELECT * FROM rpa_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Job not found: {job_id}")
            return dict(row)

    def get_job(self, job_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM rpa_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            return dict(row) if row else None

    def list_jobs(
        self,
        *,
        limit: int = 200,
        status: Optional[str] = None,
        platform_name: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status.strip().upper())
        if platform_name:
            clauses.append("platform_name = ?")
            params.append(platform_name.strip().lower())

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT * FROM rpa_jobs {where} "
            "ORDER BY updated_at DESC, rowid DESC LIMIT ?"
        )
        params.append(int(limit))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def get_failed_jobs(self, *, include_business_errors: bool = False) -> list[dict[str, Any]]:
        statuses = (
            ("SYSTEM_ERROR", "BUSINESS_ERROR")
            if include_business_errors
            else ("SYSTEM_ERROR",)
        )
        placeholders = ",".join("?" for _ in statuses)
        sql = (
            f"SELECT * FROM rpa_jobs WHERE status IN ({placeholders}) "
            "ORDER BY updated_at DESC, rowid DESC"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, statuses).fetchall()
            return [dict(r) for r in rows]

    def get_latest_item_statuses(self) -> dict[str, dict[str, dict[str, Any]]]:
        """Return {normalized_item_name: {platform_name: latest_job_row}}."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM rpa_jobs ORDER BY updated_at DESC, rowid DESC"
            ).fetchall()
        result: dict[str, dict[str, dict[str, Any]]] = {}
        for r in rows:
            row = dict(r)
            item_key = normalize_item_name(row["item_name"])
            plat = row["platform_name"]
            bucket = result.setdefault(item_key, {})
            if plat not in bucket:
                bucket[plat] = row
        return result

    def clear_jobs(self) -> int:
        """Delete all rows from rpa_jobs (intended for test resets)."""
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM rpa_jobs")
            conn.commit()
            return cur.rowcount

    def export_csv(self, output_path: Optional[Path | str] = None) -> Path:
        """Export all rpa_jobs rows to a timestamped CSV under artifacts/audit_logs/."""
        AUDIT_LOGS_DIR.mkdir(parents=True, exist_ok=True)
        if output_path is None:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
            path = AUDIT_LOGS_DIR / f"rpa_audit_{stamp}.csv"
        else:
            path = Path(output_path)
            path.parent.mkdir(parents=True, exist_ok=True)

        rows = self.list_jobs(limit=10000)
        with path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
            writer.writeheader()
            for row in rows:
                writer.writerow({col: row.get(col) for col in CSV_COLUMNS})
        return path

    def get_latest_csv(self) -> Optional[Path]:
        AUDIT_LOGS_DIR.mkdir(parents=True, exist_ok=True)
        csvs = sorted(
            AUDIT_LOGS_DIR.glob("rpa_audit_*.csv"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        return csvs[0] if csvs else None


__all__ = [
    "IDEMPOTENCY_BUCKET_SECONDS",
    "SCHEMA_SQL",
    "CSV_COLUMNS",
    "compute_idempotency_key",
    "QueueManager",
]
