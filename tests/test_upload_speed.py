"""Tests for parallel cloud uploads, Google multipart threshold and upload retries."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PySide6.QtWidgets import QApplication

from app.cloud_common import SyncPlan, compute_md5
from app.cloud_dialog import CloudExecuteThread, FieldSyncTask
from app.models import FieldType, ReportField


@pytest.fixture(scope="session")
def qapp():
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class RetryableError(Exception):
    def __init__(self, status: int = 503, retry_after=None):
        super().__init__(f"HTTP {status}")
        self.status_code = status
        if retry_after is not None:
            self.resp = {"retry-after": str(retry_after)}


class FakeCloudClient:
    provider_name = "Fake cloud"
    max_upload_workers = 4

    def __init__(self, fail_names=(), delay: float = 0.15):
        self.fail_names = set(fail_names)
        self.delay = delay
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.uploaded = []
        self.deleted = []

    def format_error(self, exc):
        return f"Ошибка: {exc}"

    def delete_file(self, file_id):
        self.deleted.append(file_id)

    def upload_file(self, parent_id, file_path):
        name = Path(file_path).name
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if name in self.fail_names:
                raise RuntimeError(f"boom {name}")
            time.sleep(self.delay)
            with self.lock:
                self.uploaded.append((parent_id, name))
        finally:
            with self.lock:
                self.active -= 1


def _make_task(tmp_path: Path, names, field_name: str = "Поле 1") -> FieldSyncTask:
    files = []
    for n in names:
        p = tmp_path / n
        p.write_bytes(b"data-" + n.encode("utf-8"))
        files.append(p)
    field = ReportField(id="f1", name=field_name, field_type=FieldType.FOLDER, folder_path=str(tmp_path))
    return FieldSyncTask(
        field=field,
        local_files=files,
        subfolder={"id": "app:/Отчёт/Поле 1", "webViewLink": "https://disk.yandex.ru/d/test"},
        plan=SyncPlan(to_upload=files),
    )


def test_cloud_execute_thread_uploads_in_parallel(qapp, tmp_path):
    names = [f"shot{i}.png" for i in range(8)]
    task = _make_task(tmp_path, names)
    client = FakeCloudClient(delay=0.2)

    progress = []
    results = []
    thread = CloudExecuteThread(client=client, tasks=[task], delete_orphans=False)
    thread.progress.connect(lambda cur, tot, text: progress.append((cur, tot, text)))
    thread.finished_execute.connect(lambda summary, err: results.append((summary, err)))
    thread.run()
    qapp.processEvents()

    assert len(results) == 1
    summary, err = results[0]
    assert err == ""
    assert summary["uploaded"] == 8
    assert summary["failed"] == 0
    assert summary["errors"] == []
    assert summary["field_links"] == {"f1": "https://disk.yandex.ru/d/test"}
    assert sorted(name for _, name in client.uploaded) == sorted(names)
    assert 2 <= client.max_active <= 4  # really parallel, but bounded by max_upload_workers
    assert (8, 8, "Готово!") in progress
    file_progress = [p for p in progress if p[2].startswith("Загрузка")]
    assert len(file_progress) == 8
    assert sorted(p[0] for p in file_progress) == list(range(1, 9))


def test_cloud_execute_thread_continues_after_file_failure(qapp, tmp_path):
    names = [f"file{i}.png" for i in range(6)]
    task = _make_task(tmp_path, names, field_name="ПМП день")
    client = FakeCloudClient(fail_names={"file1.png", "file4.png"}, delay=0.05)
    client.max_upload_workers = 3

    results = []
    thread = CloudExecuteThread(client=client, tasks=[task], delete_orphans=False)
    thread.finished_execute.connect(lambda summary, err: results.append((summary, err)))
    thread.run()
    qapp.processEvents()

    summary, err = results[0]
    assert err == ""
    assert summary["uploaded"] == 4
    assert summary["failed"] == 2
    assert len(summary["errors"]) == 2
    # Errors are reported in task/file order and include field, file and formatted reason
    assert "ПМП день: file1.png" in summary["errors"][0]
    assert "Ошибка: boom file1.png" in summary["errors"][0]
    assert "ПМП день: file4.png" in summary["errors"][1]
    assert sorted(name for _, name in client.uploaded) == ["file0.png", "file2.png", "file3.png", "file5.png"]


def test_gdrive_small_upload_multipart_and_retry(tmp_path, monkeypatch):
    import app.gdrive as gdrive
    from app.gdrive import GoogleDriveClient

    sleeps = []
    monkeypatch.setattr(gdrive.time, "sleep", lambda s: sleeps.append(s))
    f = tmp_path / "small.png"
    f.write_bytes(b"small-file-content")

    svc = MagicMock()
    execute = svc.files.return_value.create.return_value.execute
    execute.side_effect = [
        RetryableError(429, retry_after=2),
        {"id": "ok", "name": f.name, "webViewLink": "https://drive.google.com/file/ok"},
    ]
    svc.files.return_value.list.return_value.execute.return_value = {"files": []}
    client = GoogleDriveClient(service=svc)

    res = client.upload_file("parent1", f)

    assert res["id"] == "ok"
    assert execute.call_count == 2
    media = svc.files.return_value.create.call_args.kwargs["media_body"]
    assert media.resumable() is False  # <= 5 MB → single multipart request
    assert sleeps == [2.0]  # Retry-After honoured
    svc.files.return_value.list.assert_called_once()  # duplicate check before retry


def test_gdrive_large_file_stays_resumable(tmp_path, monkeypatch):
    import app.gdrive as gdrive
    from app.gdrive import GoogleDriveClient

    monkeypatch.setattr(gdrive, "RESUMABLE_UPLOAD_THRESHOLD_BYTES", 4)
    f = tmp_path / "big.png"
    f.write_bytes(b"12345")

    svc = MagicMock()
    svc.files.return_value.create.return_value.execute.return_value = {"id": "big"}
    client = GoogleDriveClient(service=svc)

    assert client.upload_file("p", f)["id"] == "big"
    media = svc.files.return_value.create.call_args.kwargs["media_body"]
    assert media.resumable() is True
    assert svc.files.return_value.create.return_value.execute.call_count == 1


def test_gdrive_small_upload_retry_returns_existing_duplicate(tmp_path, monkeypatch):
    import app.gdrive as gdrive
    from app.gdrive import GoogleDriveClient

    monkeypatch.setattr(gdrive.time, "sleep", lambda s: None)
    f = tmp_path / "dup.png"
    f.write_bytes(b"same-content")

    svc = MagicMock()
    execute = svc.files.return_value.create.return_value.execute
    execute.side_effect = [RetryableError(503)]
    svc.files.return_value.list.return_value.execute.return_value = {
        "files": [
            {"id": "dup", "name": f.name, "webViewLink": "https://drive.google.com/file/dup", "md5Checksum": compute_md5(f)}
        ]
    }
    client = GoogleDriveClient(service=svc)

    res = client.upload_file("p", f)

    assert res["id"] == "dup"
    assert execute.call_count == 1  # upload was not repeated after finding existing copy


def test_gdrive_upload_does_not_retry_permanent_error(tmp_path, monkeypatch):
    import app.gdrive as gdrive
    from app.gdrive import GoogleDriveClient

    sleeps = []
    monkeypatch.setattr(gdrive.time, "sleep", lambda s: sleeps.append(s))
    f = tmp_path / "denied.png"
    f.write_bytes(b"data")

    svc = MagicMock()
    execute = svc.files.return_value.create.return_value.execute
    execute.side_effect = RetryableError(403)
    client = GoogleDriveClient(service=svc)

    with pytest.raises(RetryableError):
        client.upload_file("p", f)
    assert execute.call_count == 1
    assert sleeps == []
