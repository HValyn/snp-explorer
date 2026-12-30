"""
Minimal job queue for long-running batch work (VCF/large variant-list
annotation + report generation), backed by SQLite rather than Celery/Redis.

Why not Celery+Redis: this tool runs one batch job at a time for one
researcher on one machine — there's no multi-worker task dispatch problem to
solve. A jobs table plus a background thread gives you job persistence
(survives a page refresh / server restart) and progress polling, which is
the actual requirement, without adding a message broker to a small
deployment's dependency list.

If this ever needs multiple concurrent heavy jobs across multiple machines,
that's the point to revisit Celery — not before.
"""

from __future__ import annotations
import sqlite3
import threading
import traceback
import uuid
import json
import time
from pathlib import Path
from contextlib import contextmanager

JOBS_DB_PATH = 'jobs.db'
RESULTS_DIR = Path('job_results')
RESULTS_DIR.mkdir(exist_ok=True)

_lock = threading.Lock()


def init_jobs_db():
    with sqlite3.connect(JOBS_DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,       -- queued | running | done | error
                stage TEXT,                 -- human-readable current stage
                progress REAL DEFAULT 0,    -- 0.0 - 1.0
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                input_count INTEGER,
                error_message TEXT,
                result_path TEXT,
                owner_id INTEGER,           -- users.id (auth.py); NULL = made before accounts existed
                name TEXT                   -- uploaded file name, or NULL
            )
        """)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(jobs)")}
        for column, sql_type in (('owner_id', 'INTEGER'), ('name', 'TEXT')):
            if column not in columns:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {column} {sql_type}")
        conn.commit()


@contextmanager
def _db():
    conn = sqlite3.connect(JOBS_DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def create_job(input_count: int, owner_id: int | None = None, name: str | None = None) -> str:
    job_id = str(uuid.uuid4())
    now = time.time()
    with _db() as conn:
        conn.execute(
            "INSERT INTO jobs (id, status, stage, progress, created_at, updated_at, input_count, owner_id, name) "
            "VALUES (?, 'queued', 'Queued', 0, ?, ?, ?, ?, ?)",
            (job_id, now, now, input_count, owner_id, name)
        )
    return job_id


def update_job(job_id: str, **fields):
    if not fields:
        return
    fields['updated_at'] = time.time()
    set_clause = ', '.join(f"{k} = ?" for k in fields)
    with _lock, _db() as conn:
        conn.execute(f"UPDATE jobs SET {set_clause} WHERE id = ?", (*fields.values(), job_id))


def get_job(job_id: str) -> dict | None:
    with _db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row) if row else None


def get_owned_job(job_id: str, owner_id: int) -> dict | None:
    """The job, or None if it doesn't exist or belongs to someone else."""
    job = get_job(job_id)
    return job if job and job['owner_id'] == owner_id else None


def list_jobs(owner_id: int) -> list[dict]:
    """The owner's jobs, newest first."""
    with _db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM jobs WHERE owner_id = ? ORDER BY created_at DESC", (owner_id,))]


def has_result(job: dict) -> bool:
    """False if the job never finished or its result file was deleted to free space."""
    return bool(job['result_path']) and Path(job['result_path']).exists()


def fail_interrupted_jobs():
    """
    Jobs run in threads of the server, so any still marked as running when it starts are dead.
    Call only at server startup: from another process it would mark live jobs as failed.
    """
    with _lock, _db() as conn:
        conn.execute("UPDATE jobs SET status = 'error', error_message = ?, updated_at = ? "
                     "WHERE status IN ('queued', 'running')",
                     ('The server stopped while this job was running. Please submit it again.', time.time()))


def assign_unowned_jobs(owner_id: int) -> int:
    with _lock, _db() as conn:
        return conn.execute("UPDATE jobs SET owner_id = ? WHERE owner_id IS NULL", (owner_id,)).rowcount


def save_job_result(job_id: str, result: dict):
    path = RESULTS_DIR / f"{job_id}.json"
    path.write_text(json.dumps(result))
    update_job(job_id, result_path=str(path))


def load_job_result(job_id: str) -> dict | None:
    job = get_job(job_id)
    if not job or not job.get('result_path'):
        return None
    p = Path(job['result_path'])
    return json.loads(p.read_text()) if p.exists() else None


def run_job_in_background(job_id: str, target_fn, *args, **kwargs):
    """
    target_fn(job_id, *args, progress_cb=..., **kwargs) -> dict (the result to persist).
    progress_cb(stage: str, progress: float) lets the job report progress as it runs.
    Any exception is caught, logged into the job row, and re-raised in the
    thread's stderr for server-side visibility — the job status still ends
    up 'error' with a message even if something unexpected breaks.
    """
    def progress_cb(stage: str, progress: float):
        update_job(job_id, status='running', stage=stage, progress=progress)

    def runner():
        try:
            update_job(job_id, status='running', stage='Starting', progress=0)
            result = target_fn(job_id, *args, progress_cb=progress_cb, **kwargs)
            save_job_result(job_id, result)
            update_job(job_id, status='done', stage='Complete', progress=1.0)
        except Exception as e:
            traceback.print_exc()
            update_job(job_id, status='error', error_message=str(e))

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()


init_jobs_db()
