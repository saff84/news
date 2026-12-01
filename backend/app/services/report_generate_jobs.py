"""Фоновые job генерации отчёта: переживают F5, отмена только явно."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from fastapi.encoders import jsonable_encoder

from app.core.settings import settings
from app.db import SessionLocal
from app.services.report_generation_gate import ReportGenerationCancelled, raise_if_cancelled
from app.services.report_generator import generate_report
from app.services.report_job_storage import (
    delete_report_job_snapshot,
    load_report_job_snapshots,
    save_report_job_snapshot,
)

log = logging.getLogger("services.report_generate_jobs")

JobStatus = Literal["running", "complete", "error", "cancelled"]


@dataclass
class GenerateJob:
    id: str
    user_id: str
    status: JobStatus = "running"
    events: list[dict[str, Any]] = field(default_factory=list)
    result: dict[str, Any] | None = None
    error: str | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    created_at: float = field(default_factory=time.time)
    params: dict[str, Any] = field(default_factory=dict)
    _cv: threading.Condition = field(default_factory=threading.Condition)

    def append_event(self, ev: dict[str, Any]) -> None:
        with self._cv:
            payload = dict(ev)
            payload["_seq"] = len(self.events)
            self.events.append(payload)
            self._cv.notify_all()

    def set_terminal(
        self,
        status: JobStatus,
        *,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        event: dict[str, Any] | None = None,
    ) -> None:
        with self._cv:
            if self.status != "running":
                return
            self.status = status
            self.result = result
            self.error = error
            if event is not None:
                payload = dict(event)
                payload["_seq"] = len(self.events)
                self.events.append(payload)
            self._cv.notify_all()

    def snapshot(self, *, include_result: bool = True) -> dict[str, Any]:
        with self._cv:
            out: dict[str, Any] = {
                "id": self.id,
                "status": self.status,
                "created_at": self.created_at,
                "params": self.params,
                "event_count": len(self.events),
                "events": list(self.events),
                "error": self.error,
            }
            if include_result and self.result is not None:
                out["result"] = self.result
            return out

    def wait_events_after(self, after: int, timeout: float = 2.0) -> tuple[list[dict[str, Any]], JobStatus]:
        with self._cv:
            if after < len(self.events):
                return list(self.events[after:]), self.status
            if self.status != "running":
                return [], self.status
            self._cv.wait(timeout=timeout)
            return list(self.events[after:]), self.status


class GenerateJobStore:
    def __init__(self, storage_dir: Path | None = None) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, GenerateJob] = {}
        self._active_id: str | None = None
        self._storage_dir = storage_dir or Path(settings.storage_dir) / "report_generation_jobs"
        self._load_persisted_jobs()

    def _load_persisted_jobs(self) -> None:
        for payload in load_report_job_snapshots(self._storage_dir):
            try:
                status = payload.get("status")
                if status not in ("running", "complete", "error", "cancelled"):
                    raise ValueError(f"Unknown report job status: {status}")
                job = GenerateJob(
                    id=str(payload["id"]),
                    user_id=str(payload.get("user_id") or ""),
                    status=status,
                    events=list(payload.get("events") or []),
                    result=payload.get("result"),
                    error=payload.get("error"),
                    created_at=float(payload.get("created_at") or time.time()),
                    params=dict(payload.get("params") or {}),
                )
                if job.status == "running":
                    job.status = "error"
                    job.error = "Backend перезапустился во время генерации; можно повторить генерацию."
                    job.events.append(
                        {
                            "_seq": len(job.events),
                            "type": "error",
                            "message": job.error,
                            "interrupted": True,
                        }
                    )
                    self._persist(job)
                self._jobs[job.id] = job
            except Exception:
                log.exception("failed to restore report generation job")
        latest = max(self._jobs.values(), key=lambda job: job.created_at, default=None)
        if latest:
            self._active_id = latest.id

    def get(self, job_id: str) -> GenerateJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def _persist(self, job: GenerateJob) -> bool:
        payload = job.snapshot()
        payload["user_id"] = job.user_id
        try:
            save_report_job_snapshot(
                self._storage_dir,
                job.id,
                jsonable_encoder(payload),
            )
            return True
        except Exception:
            log.exception("failed to persist report generation job", extra={"job_id": job.id})
            return False

    def active(self) -> GenerateJob | None:
        with self._lock:
            if not self._active_id:
                return None
            job = self._jobs.get(self._active_id)
            if job and job.status == "running":
                return job
            return None

    def latest(self) -> GenerateJob | None:
        with self._lock:
            if not self._jobs:
                return None
            return max(self._jobs.values(), key=lambda j: j.created_at)

    def active_or_latest(self) -> GenerateJob | None:
        a = self.active()
        if a:
            return a
        latest = self.latest()
        if latest and latest.status in ("complete", "error", "cancelled", "running"):
            return latest
        return None

    def start(
        self,
        *,
        user_id: str,
        params: dict[str, Any],
        cancel_previous: bool = True,
    ) -> GenerateJob:
        with self._lock:
            if cancel_previous and self._active_id:
                prev = self._jobs.get(self._active_id)
                if prev and prev.status == "running":
                    prev.cancel.set()
            job_id = uuid.uuid4().hex[:12]
            job = GenerateJob(id=job_id, user_id=user_id, params=params)
            self._jobs[job_id] = job
            self._active_id = job_id
            self._prune_locked()
        try:
            if not self._persist(job):
                raise RuntimeError("Не удалось сохранить фоновую задачу отчёта")
        except Exception:
            with self._lock:
                self._jobs.pop(job_id, None)
                if self._active_id == job_id:
                    self._active_id = None
            raise
        threading.Thread(target=self._run_job, args=(job,), daemon=True).start()
        return job

    def cancel(self, job_id: str) -> GenerateJob | None:
        job = self.get(job_id)
        if not job:
            return None
        job.cancel.set()
        return job

    def _prune_locked(self) -> None:
        """Удалить старые завершённые job (держать последние ~20)."""
        finished = sorted(
            (j for j in self._jobs.values() if j.status != "running"),
            key=lambda j: j.created_at,
            reverse=True,
        )
        keep_ids = {j.id for j in finished[:20]}
        if self._active_id:
            keep_ids.add(self._active_id)
        for jid in list(self._jobs.keys()):
            j = self._jobs[jid]
            if j.status == "running":
                keep_ids.add(jid)
            elif jid not in keep_ids:
                self._jobs.pop(jid, None)
                delete_report_job_snapshot(self._storage_dir, jid)

    def _run_job(self, job: GenerateJob) -> None:
        db = SessionLocal()
        try:

            def progress(ev: dict[str, Any]) -> None:
                raise_if_cancelled(job.cancel, step=str(ev.get("step_id") or "progress"))
                job.append_event(ev)
                if not self._persist(job):
                    raise RuntimeError("Не удалось сохранить прогресс генерации отчёта")

            result = generate_report(
                db,
                date_from=job.params.get("date_from"),
                date_to=job.params.get("date_to"),
                date_range_days=job.params.get("date_range_days"),
                report_month=job.params.get("report_month"),
                progress=progress,
                cancel=job.cancel,
            )
            if job.cancel.is_set():
                job.set_terminal(
                    "cancelled",
                    error="Генерация отменена",
                    event={"type": "error", "message": "Генерация отменена", "cancelled": True},
                )
            else:
                job.set_terminal(
                    "complete",
                    result=result,
                    event={"type": "complete", "result": result},
                )
                self._persist(job)
        except ReportGenerationCancelled:
            job.set_terminal(
                "cancelled",
                error="Генерация отменена",
                event={"type": "error", "message": "Генерация отменена", "cancelled": True},
            )
            self._persist(job)
        except Exception as e:
            log.exception("generate job failed", extra={"job_id": job.id})
            job.set_terminal(
                "error",
                error=str(e),
                event={"type": "error", "message": str(e)},
            )
            self._persist(job)
        finally:
            db.close()
            with self._lock:
                if self._active_id == job.id and job.status != "running":
                    # active остаётся на последнем job для resume результата
                    pass


job_store = GenerateJobStore()


def params_from_payload(p: Any) -> dict[str, Any]:
    return {
        "date_from": getattr(p, "date_from", None),
        "date_to": getattr(p, "date_to", None),
        "date_range_days": getattr(p, "date_range_days", None),
        "report_month": getattr(p, "report_month", None),
    }
