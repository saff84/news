"""Кооперативная отмена генерации отчёта (перезагрузка страницы / новый запрос)."""

from __future__ import annotations

import threading
import uuid
from typing import Any


class ReportGenerationCancelled(Exception):
    """Генерация отменена новым запросом или клиентом."""


class ReportGenerationGate:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_id: str | None = None
        self._flags: dict[str, threading.Event] = {}

    def begin(self) -> tuple[str, threading.Event]:
        with self._lock:
            for ev in self._flags.values():
                ev.set()
            job_id = uuid.uuid4().hex[:12]
            flag = threading.Event()
            self._flags[job_id] = flag
            self._active_id = job_id
            stale = [jid for jid in self._flags if jid != job_id]
            for jid in stale:
                self._flags.pop(jid, None)
            return job_id, flag

    def end(self, job_id: str) -> None:
        with self._lock:
            self._flags.pop(job_id, None)
            if self._active_id == job_id:
                self._active_id = None

    def cancel_active(self) -> None:
        with self._lock:
            for ev in self._flags.values():
                ev.set()


generation_gate = ReportGenerationGate()


def raise_if_cancelled(cancel: threading.Event | None, *, step: str = "") -> None:
    if cancel is not None and cancel.is_set():
        raise ReportGenerationCancelled(step or "cancelled")


def interruptible_sleep(seconds: float, cancel: threading.Event | None) -> None:
    """Sleep in short chunks so cancel wakes up promptly."""
    if seconds <= 0:
        return
    if cancel is None:
        import time

        time.sleep(seconds)
        return
    import time

    deadline = time.monotonic() + seconds
    while True:
        raise_if_cancelled(cancel, step="pause")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        cancel.wait(timeout=min(0.25, remaining))
