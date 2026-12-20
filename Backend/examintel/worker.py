"""In-process background worker for ExamIntel analysis jobs.

One daemon thread claims queued jobs atomically, so multiple gunicorn workers
can safely share the queue. Crashed jobs are requeued on restart after a
configurable staleness window. Set EXAMINTEL_DISABLE_WORKER=1 in tests or
single-shot processes.
"""

import os
import threading
import time

from . import repository as repo
from . import services

POLL_SECONDS = float(os.environ.get("EXAMINTEL_WORKER_POLL_SECONDS", "3"))
STALE_SECONDS = int(os.environ.get("EXAMINTEL_JOB_STALE_SECONDS", "900"))

_started = False
_lock = threading.Lock()


def _dispatch(job):
    payload = repo.loads(job.get("payload"), {})
    kind = job.get("kind")
    if kind == "analysis":
        return services.run_analysis(
            job["user_id"], job["workspace_id"], job["id"],
            use_ai=payload.get("use_ai", True),
        )
    if kind == "forecast":
        return services.run_forecast(job["user_id"], job["workspace_id"], job["id"])
    if kind == "questions":
        return services.run_generation(job["user_id"], job["workspace_id"], job["id"], payload)
    raise ValueError(f"Unknown ExamIntel job type: {kind}")


def _loop():
    while True:
        try:
            job = repo.claim_job()
            if not job:
                time.sleep(POLL_SECONDS)
                continue
            try:
                _dispatch(job)
            except Exception as exc:  # noqa: BLE001 - keep one bad job from killing the worker
                repo.update_job(job["id"], "error", error=str(exc)[:600])
        except Exception:  # noqa: BLE001 - queue must never stop the daemon thread
            time.sleep(POLL_SECONDS)


def ensure_worker():
    """Start the worker once per process. Returns the thread or None."""
    global _started
    if os.environ.get("EXAMINTEL_DISABLE_WORKER", "").lower() in {"1", "true", "yes"}:
        return None
    with _lock:
        if _started:
            return None
        repo.init_tables()
        try:
            repo.requeue_stale_jobs(STALE_SECONDS)
        except Exception:  # noqa: BLE001
            pass
        thread = threading.Thread(target=_loop, name="examintel-worker", daemon=True)
        thread.start()
        _started = True
        return thread
