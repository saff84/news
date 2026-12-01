from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any

log = logging.getLogger("services.report_job_storage")

_JOB_ID_RE = re.compile(r"^[0-9a-f]{12}$")


def _job_path(storage_dir: Path, job_id: str) -> Path:
    if not _JOB_ID_RE.fullmatch(job_id):
        raise ValueError("Invalid report job id")
    return storage_dir / f"{job_id}.json"


def save_report_job_snapshot(storage_dir: Path, job_id: str, payload: dict[str, Any]) -> None:
    storage_dir.mkdir(parents=True, exist_ok=True)
    path = _job_path(storage_dir, job_id)
    temporary_path = path.with_suffix(".tmp")
    temporary_path.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    os.replace(temporary_path, path)


def load_report_job_snapshots(storage_dir: Path) -> list[dict[str, Any]]:
    if not storage_dir.is_dir():
        return []
    snapshots: list[dict[str, Any]] = []
    for path in storage_dir.glob("*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or not _JOB_ID_RE.fullmatch(str(payload.get("id", ""))):
                raise ValueError("Invalid report job snapshot")
            snapshots.append(payload)
        except Exception:
            log.exception("failed to read report job snapshot", extra={"path": str(path)})
    return snapshots


def delete_report_job_snapshot(storage_dir: Path, job_id: str) -> None:
    path = _job_path(storage_dir, job_id)
    try:
        path.unlink(missing_ok=True)
    except OSError:
        log.exception("failed to delete report job snapshot", extra={"job_id": job_id})
