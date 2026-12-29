"""Local worker ownership. The OS releases the lock even after SIGKILL."""
import hashlib
import os
import threading
import time
import uuid
from functools import wraps
from datetime import datetime

from ..security import ensure_secure_dir


def marker(db, key):
    return db.state_dir / "workers" / hashlib.sha256(key.encode()).hexdigest()


def acquire(path):
    import fcntl
    stream = path.open("a+")
    try:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        stream.close()
        return None
    return stream


def interrupted(db, key, code):
    db.settle_interrupted(key)
    db.append_event(task_id=key, event_type="task_failed_closed",
                    user_message="执行中断。请检查工作区和最后一次调用后从断点恢复。",
                    tech_detail={"code": code})
    db.update_task(key, status="failed")


def inspect_worker(db, key):
    row = db.get_task(key)
    path = marker(db, key)
    if row and path.exists() and path.stat().st_size:
        if row["status"] != "running" and path.read_bytes() == b"done":
            return row
        lock = acquire(path)
        if lock:
            with lock:
                row = db.get_task(key)
                if row and row["status"] == "running" and path.stat().st_size:
                    interrupted(db, key, "worker_lost")
                    row = db.get_task(key)
        else:
            # The worker may have stored the terminal status but still be writing the
            # last event or checkpoint. Observers must not stop before that tail.
            row["status"] = "running"
            row["heartbeat_age_seconds"] = max(0, int(time.time() - path.stat().st_mtime))
    return row


def guarded(method):
    @wraps(method)
    def run(self, *args, **kwargs):
        resume = method.__name__ == "resume_task"
        key = args[0] if args else kwargs.get("task_id")
        if not key and not resume:
            key = kwargs["task_id"] = "tsk_" + uuid.uuid4().hex[:10]
        db = self.state_db
        if resume and not db.get_task(key):
            return dict(task_id=key, status="failed", error_code="task_not_found")
        path = marker(db, key)
        ensure_secure_dir(path.parent)
        lock = acquire(path)
        if not lock:
            return dict(task_id=key, status="running", error_code="worker_busy")
        with lock:
            row = db.get_task(key)
            incomplete = False
            if row and resume and row["status"] in {"completed", "ready_to_apply"} and row["playbook_id"] == "council_decision":
                try:
                    incomplete = "decision" not in self._load_checkpoint(self.runs_dir / key)["completed_stages"]
                except (OSError, ValueError):
                    return self._invalid_resume(key, "invalid_resume_checkpoint")
            if row and not incomplete and (not resume or row["status"] not in ("running", "waiting_quota", "failed")):
                return dict(task_id=key, status=row["status"], replayed=True)
            lock.seek(0)
            lock.truncate()
            lock.write("active")
            lock.flush()
            stop = threading.Event()

            def pulse():
                while not stop.wait(5):
                    os.utime(path, None)

            thread = threading.Thread(target=pulse, daemon=True)
            thread.start()
            try:
                if resume and row:
                    db.settle_interrupted(key)
                result = method(self, *args, **kwargs)
                if result.get("stopped_after"):
                    lock.truncate(0)
                elif result.get("status") != "running":
                    # Preserve evidence that a worker owned the task for lost-worker checks.
                    lock.seek(0)
                    lock.write("done")
                    lock.truncate()
                    lock.flush()
                return result
            except BaseException:
                if (db.get_task(key) or {}).get("status") == "running":
                    interrupted(db, key, "worker_error")
                raise
            finally:
                stop.set()
                thread.join()
    return run


def timings(row, events):
    """Wall clock and per-attempt intervals. Missing boundaries stay unknown."""
    def stamp(value):
        try:
            return datetime.fromisoformat(value).timestamp()
        except (ValueError, TypeError):
            return None

    def ms(a, b):
        return round((b - a) * 1000) if None not in (a, b) and b >= a else None

    start = stamp(row.get("created_at"))
    live = row["status"] in ("running", "waiting_quota")
    end = time.time() if live else stamp(row.get("updated_at"))
    attempts, active, stages = [], {}, {}
    checks = []
    waits, retries = [], {}
    waiting = verify = delivery = first = verification_end = resumed_at = None
    durations = []
    for event in events:
        at = stamp(event.get("at"))
        kind, seat = event["event_type"], event.get("stage_id")
        detail = event.get("tech_detail") or {}
        if kind == "stage_started":
            if seat in retries:
                since, record = retries.pop(seat)
                record["retry_ms"] = ms(since, at)
            first = first or at
            active[seat] = (at, {"stage": seat, "route": detail.get("route_id"), "duration_ms": None})
            attempts.append(active[seat][1])
            stages.setdefault(seat, [at, None])[1] = None
        elif kind in ("attempt_finished", "stage_completed", "stage_failed", "route_failover") and seat in active:
            since, attempt = active.pop(seat)
            attempt["duration_ms"] = detail.get("duration_ms") or ms(since, at)
            attempt["exit_code"] = detail.get("exit_code")
            stages[seat][1] = at
        elif kind in ("retry_wait", "repair_triggered"):
            waits.append({"stage": seat, "retry_ms": None, "planned_ms": detail.get("delay_ms")})
            retries[seat] = at, waits[-1]
        elif kind == "waiting_quota":
            waiting = waiting or at
        elif kind == "worker_resumed":
            resumed_at = at
            if waiting:
                waits.append({"quota_ms": ms(waiting, at)})
            waiting = None
            active.clear()
            retries.clear()
            durations.append(ms(verify, delivery or verification_end))
            verify = delivery = verification_end = None
        elif kind == "check_finished":
            checks.append({"stage": seat, **detail})
            if seat in stages and at:
                stages[seat][1] = at
        elif kind == "verification_started":
            verify = at
            verification_end = None
        elif kind == "delivery_started":
            delivery = at
        elif kind in ("task_failed_closed", "task_failed") and at and verify and not delivery:
            verification_end = at
        elif kind in ("task_completed", "task_ready_to_apply") and at and not live:
            end = at
    if waiting:
        waits.append({"quota_ms": ms(waiting, end)})
    durations.append(ms(verify, delivery or verification_end))
    durations.extend(c.get("duration_ms") for c in checks)
    measured = [d for d in durations if isinstance(d, (float, int))]
    execution = {}
    for attempt in attempts:
        seat, elapsed = attempt["stage"], attempt["duration_ms"]
        if elapsed is None or (seat in execution and execution[seat] is None):
            execution[seat] = None
        else:
            execution[seat] = execution.get(seat, 0) + elapsed
    return dict(total_ms=ms(start, end), preparation_ms=ms(start, first),
                since_resume_ms=ms(resumed_at, end),
                stage_execution_ms=execution,
                heartbeat_age_seconds=row.get("heartbeat_age_seconds"),
                heartbeat_stale=row.get("heartbeat_age_seconds", 0) > 20,
                synthesis_ms=ms(*stages.get("decision", (None, None))),
                stages_ms={k: ms(a, b or (end if live and k in active else None))
                           for k, (a, b) in stages.items()},
                attempts=attempts, waits=waits, checks=checks, verification_ms=sum(measured) if measured else None,
                delivery_ms=ms(delivery, end))
