import pytest

from app.services.report_job_storage import (
    load_report_job_snapshots,
    save_report_job_snapshot,
)


def test_report_job_snapshot_survives_reload(tmp_path):
    payload = {
        "id": "9afaecd6797e",
        "status": "complete",
        "result": {"processed_regions_by_name": {"Северо-Западный ФО": "Ответ ИИ"}},
    }

    save_report_job_snapshot(tmp_path, payload["id"], payload)

    assert load_report_job_snapshots(tmp_path) == [payload]


def test_report_job_snapshot_rejects_path_like_ids(tmp_path):
    with pytest.raises(ValueError, match="Invalid report job id"):
        save_report_job_snapshot(tmp_path, "../report", {"id": "../report"})
