"""
The single shared source of truth for job data.

Both app.py (HTTP) and grpc_server.py (gRPC), in every replica, import this
module and go through the same SQLite file. In Assignment 3 that file lives on
a Docker volume mounted into all three replicas (JOB_DB_PATH=/data/jobs.db),
so a job created through replica A is immediately visible to B and C.

What changed from Assignment 2 (all of it is about being safe with SEVERAL
processes, not just two):

  * Writes use BEGIN IMMEDIATE, so SQLite itself serialises them across
    processes and containers. A threading.Lock only protects one process.
  * create_job() re-checks the Idempotency-Key INSIDE that write transaction,
    so two replicas racing on the same key still create exactly one job.
  * claim_job() lets only ONE replica's background worker take a pending job.
  * Rate-limit hits are stored here too, so the limit is the same no matter
    which replica receives the request.
  * WAL mode: readers (GET /jobs/<id>) are not blocked by a writer.
"""

import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager

DB_PATH = os.environ.get("JOB_DB_PATH", "jobs.db")
_db_lock = threading.Lock()  # cheap in-process pre-serialisation; SQLite does the cross-process part


def get_connection():
    # isolation_level=None -> autocommit; transactions are opened explicitly.
    conn = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def _write_txn():
    """One write transaction that holds the database write lock from the start."""
    with _db_lock:
        conn = get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()


def init_db():
    conn = get_connection()
    try:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            pass  # another replica is switching modes at the same moment; it will finish
        conn.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                customer TEXT NOT NULL,
                items TEXT NOT NULL,
                status TEXT NOT NULL,
                file TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS idempotency_keys (
                idempotency_key TEXT PRIMARY KEY,
                job_id TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS rate_limit_hits (
                client TEXT NOT NULL,
                ts REAL NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_rate_limit_client_ts ON rate_limit_hits (client, ts)")
    finally:
        conn.close()


def ping():
    """Cheap liveness check used by /healthz."""
    conn = get_connection()
    try:
        conn.execute("SELECT 1").fetchone()
        return True
    finally:
        conn.close()


def validate_job_payload(data):
    """Returns an error message string if invalid, else None.
    Shared by both the HTTP endpoint and the gRPC handler."""
    if not isinstance(data, dict):
        return "Request body must be a JSON object."
    if "customer" not in data or not isinstance(data["customer"], str) or not data["customer"].strip():
        return "Field 'customer' is required and must be a non-empty string."
    if "items" not in data or not isinstance(data["items"], list) or len(data["items"]) == 0:
        return "Field 'items' is required and must be a non-empty list."
    for item in data["items"]:
        if not isinstance(item, dict):
            return "Each item must be an object with 'name', 'qty', and 'price'."
        if "name" not in item or not isinstance(item["name"], str) or not item["name"].strip():
            return "Each item needs a non-empty 'name'."
        if "qty" not in item or not isinstance(item["qty"], (int, float)) or item["qty"] <= 0:
            return "Each item needs a positive numeric 'qty'."
        if "price" not in item or not isinstance(item["price"], (int, float)) or item["price"] < 0:
            return "Each item needs a non-negative numeric 'price'."
    return None


def _existing_for_key(conn, idempotency_key):
    row = conn.execute(
        "SELECT j.job_id, j.status FROM idempotency_keys k JOIN jobs j ON j.job_id = k.job_id "
        "WHERE k.idempotency_key = ?",
        (idempotency_key,)
    ).fetchone()
    return (row["job_id"], row["status"]) if row else None


def create_job(customer, items, idempotency_key=None):
    """
    Creates a job, or returns the existing one if idempotency_key was already
    used. Returns (job_id, status, is_replay).

    Duplicate prevention across replicas: the key is looked up once WITHOUT a
    write lock (fast path -- a replay never has to wait for writers), and again
    INSIDE the BEGIN IMMEDIATE transaction before inserting. Two replicas racing
    on the same new key therefore cannot both insert it.
    """
    if idempotency_key:
        conn = get_connection()
        try:
            found = _existing_for_key(conn, idempotency_key)
        finally:
            conn.close()
        if found:
            return found[0], found[1], True

    with _write_txn() as conn:
        if idempotency_key:
            found = _existing_for_key(conn, idempotency_key)
            if found:
                return found[0], found[1], True

        job_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO jobs (job_id, customer, items, status, file) VALUES (?, ?, ?, ?, ?)",
            (job_id, customer, json.dumps(items), "pending", None)
        )
        if idempotency_key:
            conn.execute(
                "INSERT INTO idempotency_keys (idempotency_key, job_id) VALUES (?, ?)",
                (idempotency_key, job_id)
            )
        return job_id, "pending", False


def get_job(job_id):
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return {
        "job_id": row["job_id"],
        "customer": row["customer"],
        "items": json.loads(row["items"]),
        "status": row["status"],
        "file": row["file"]
    }


def get_pending_jobs():
    conn = get_connection()
    try:
        rows = conn.execute("SELECT * FROM jobs WHERE status = 'pending'").fetchall()
    finally:
        conn.close()
    return [
        {"job_id": r["job_id"], "customer": r["customer"], "items": json.loads(r["items"])}
        for r in rows
    ]


def claim_job(job_id):
    """
    Atomically move a job pending -> in_progress. Returns True for exactly ONE
    caller. Every replica runs a background worker that looks at the same
    pending list, so without this a job would be processed (and its invoice
    generated) up to three times.
    """
    with _write_txn() as conn:
        cur = conn.execute(
            "UPDATE jobs SET status = 'in_progress' WHERE job_id = ? AND status = 'pending'",
            (job_id,)
        )
        return cur.rowcount == 1


def update_job_status(job_id, status, file=None):
    with _write_txn() as conn:
        if file is not None:
            conn.execute("UPDATE jobs SET status = ?, file = ? WHERE job_id = ?", (status, file, job_id))
        else:
            conn.execute("UPDATE jobs SET status = ? WHERE job_id = ?", (status, job_id))


def count_jobs_in_progress():
    """True current count of pending+in_progress jobs across ALL replicas."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT COUNT(*) as cnt FROM jobs WHERE status IN ('pending', 'in_progress')"
        ).fetchone()
        return row["cnt"]
    finally:
        conn.close()


def check_rate_limit(client_key, max_requests, window_seconds):
    """
    Sliding-window rate limit shared by every replica (the hits are rows in the
    shared database, not a per-process dict). Returns (allowed, retry_after_s).
    """
    now = time.time()
    with _write_txn() as conn:
        conn.execute("DELETE FROM rate_limit_hits WHERE ts <= ?", (now - window_seconds,))
        rows = conn.execute(
            "SELECT ts FROM rate_limit_hits WHERE client = ? ORDER BY ts", (client_key,)
        ).fetchall()
        if len(rows) >= max_requests:
            retry_after = int(window_seconds - (now - rows[0]["ts"])) + 1
            return False, retry_after
        conn.execute("INSERT INTO rate_limit_hits (client, ts) VALUES (?, ?)", (client_key, now))
        return True, 0
