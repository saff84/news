"""Single-flight control for report AI generation (cancel on reload / new start)."""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass


@dataclass
class GenerationHandle:
    job_id: str
    cancel: threading.Event

    def is_cancelled(self) -> bool:
        return self.cancel.is_set()

    def check(self) -> None:
        if self.cancel.is_set():
            raise GenerationCancelled("Генерация отменена (перезагрузка страницы или новый запуск)")


class GenerationCancelled(Exception):
    """Raised when an in-flight report generation should stop."""


_lock = threading.Lock()
_active: GenerationHandle | None = None


def begin_generation() -> GenerationHandle:
    """Start a new generation job; cancels any previous in-flight job."""
    global _active
    with _lock:
        if _active is not None:
            _active.cancel.set()
        handle = GenerationHandle(job_id=uuid.uuid4().hex[:12], cancel=threading.Event())
        _active = handle
        return handle


def end_generation(job_id: str) -> None:
    global _active
    with _lock:
        if _active is not None and _active.job_id == job_id:
            _active = None


def cancel_active_generation() -> bool:
    """Cancel the current job if any. Returns True if a job was cancelled."""
    with _lock:
        if _active is None:
            return False
        _active.cancel.set()
        return True
