"""Comprehensive unit tests for EMS Reporter models, storage, and logic."""

import os
import tempfile
import pytest
from pathlib import Path

from app.models import ReportField, FieldType, DepartmentTab, ReporterConfig, DiscordLinkItem
from app.storage import ConfigManager, ReportGenerator
from app.templates import create_default_config
from app.updater import parse_version, is_newer_version, ReleaseInfo


def test_numeric_field_calculation():
    """Verify numeric field calculations and badge format text: '(1 шт - 5 б)'."""
    field = ReportField(
        id="num-1",
        name="Участие в мероприятии",
        field_type=FieldType.NUMERIC,
        points_per_unit=5.0,
        manual_count=1
    )
    assert field.get_count() == 1
    assert field.calculate_points() == 5.0
    assert field.format_status_text() == "(1 шт - 5 б)"

    field.manual_count = 3
    assert field.get_count() == 3
    assert field.calculate_points() == 15.0
    assert field.format_status_text() == "(3 шт - 15 б)"


def test_folder_field_scanning():
    """Verify folder field screenshot scanning and badge format text: '(13 шт - 26 б)'."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        folder_path = Path(tmp_dir)
        # Create 13 dummy screenshot files
        for i in range(13):
            (folder_path / f"screenshot_{i:02d}.png").write_text("fake image data")

        # Also create a non-image file that should be ignored by default filter
        (folder_path / "notes.txt").write_text("some text")

        field = ReportField(
            id="fld-1",
            name="ПМП день (Город)",
            field_type=FieldType.FOLDER,
            folder_path=str(folder_path),
            points_per_unit=2.0
        )

        assert field.get_count() == 13
        assert field.calculate_points() == 26.0
        assert field.format_status_text() == "(13 шт - 26 б)"


def test_folder_batch_threshold_calculation():
    """Verify batch threshold scoring (e.g. 8 screenshots = 60 pts, 7 = 30 pts with batch_size=4, batch_points=30)."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        folder_path = Path(tmp_dir)
        for i in range(8):
            (folder_path / f"img_{i}.png").write_text("data")

        field = ReportField(
            id="fld-batch",
            name="ПМП за городом",
            field_type=FieldType.FOLDER,
            folder_path=str(folder_path),
            points_per_unit=2.0,
            batch_mode_enabled=True,
            batch_size=4,
            batch_points=30.0
        )

        # 8 screenshots // 4 = 2 batches * 30 = 60 points
        assert field.get_count() == 8
        assert field.calculate_points() == 60.0
        assert field.format_status_text() == "(8 шт - 60 б)"

        # Remove 1 screenshot -> 7 screenshots // 4 = 1 batch * 30 = 30 points (remainder 3 ignored)
        (folder_path / "img_7.png").unlink()
        assert field.get_count() == 7
        assert field.calculate_points() == 30.0
        assert field.format_status_text() == "(7 шт - 30 б)"

        # If batch_mode is disabled, counts normally (7 * 2 = 14)
        field.batch_mode_enabled = False
        assert field.calculate_points() == 14.0
        assert field.format_status_text() == "(7 шт - 14 б)"


def test_simple_links_field_calculation_and_report():
    """Verify FieldType.LINKS counts simple links (points awarded per link)."""
    f = ReportField(
        id="simple-lnk-1",
        name="Аудиты в Discord",
        field_type=FieldType.LINKS,
        points_per_unit=5.0,
        simple_links=[
            "https://discord.com/channels/1/2/1",
            "   ",  # Ignored
            "https://discord.com/channels/1/2/2",
            "https://discord.com/channels/1/2/3"
        ]
    )

    assert f.get_count() == 3
    assert f.calculate_points() == 15.0
    assert f.format_status_text() == "(3 шт - 15 б)"

    entry_nl = f.format_report_entry(join_with_newline=True)
    assert "https://discord.com/channels/1/2/1" in entry_nl
    assert "https://discord.com/channels/1/2/3" in entry_nl
    assert "(3 шт - 15 б)" in entry_nl


def test_links_with_tasks_calculation_and_report():
    """Verify FieldType.LINKS_WITH_TASKS counts tasks per link and formats report accurately."""
    f = ReportField(
        id="task-lnk-1",
        name="Отчёт в Discord с задачами",
        field_type=FieldType.LINKS_WITH_TASKS,
        points_per_unit=3.0,
        links=[
            DiscordLinkItem(url="https://discord.com/channels/1/2/1", count=3),
            DiscordLinkItem(url="https://discord.com/channels/1/2/2", count=2),
            DiscordLinkItem(url="https://discord.com/channels/1/2/3", count=5),
        ]
    )

    # Total tasks = 3 + 2 + 5 = 10
    assert f.get_count() == 10
    # Total points = 10 * 3 = 30
    assert f.calculate_points() == 30.0
    assert f.format_status_text() == "(10 шт - 30 б)"

    # Format report entry
    report_entry = f.format_report_entry(join_with_newline=True)
    expected_lines = [
        "https://discord.com/channels/1/2/1 (3 шт - 9 б)",
        "https://discord.com/channels/1/2/2 (2 шт - 6 б)",
        "https://discord.com/channels/1/2/3 (5 шт - 15 б)",
        "(10 шт - 30 б)"
    ]
    for line in expected_lines:
        assert line in report_entry


def test_default_config_is_completely_clean():
    """Verify default config starts with NO tabs at all."""
    config = create_default_config()
    assert len(config.tabs) == 0


def test_config_save_load_and_export():
    """Verify saving, loading, exporting and importing configuration."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        cfg_file = Path(tmp_dir) / "test_config.json"
        mgr = ConfigManager(str(cfg_file))
        config = create_default_config()
        config.player_name = "Dr. House"
        config.player_static = "77777"
        config.tabs.append(DepartmentTab(id="tab-1", title="Главная", fields=[]))

        # Save & load
        mgr.save(config)
        assert cfg_file.exists()

        loaded = mgr.load()
        assert loaded.player_name == "Dr. House"
        assert loaded.player_static == "77777"
        assert len(loaded.tabs) == 1

        # Export & Import
        export_file = Path(tmp_dir) / "exported_preset.json"
        ConfigManager.export_to_file(loaded, str(export_file))
        assert export_file.exists()

        imported = ConfigManager.import_from_file(str(export_file))
        assert imported.player_name == "Dr. House"
        assert len(imported.tabs) == 1


def test_default_config_path_uses_localappdata(monkeypatch, tmp_path):
    """Default config lives in %LOCALAPPDATA%\\EMS_Reporter\\ems_config.json; no legacy fallback."""
    from app.storage import get_default_config_path

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    expected = tmp_path / "EMS_Reporter" / "ems_config.json"
    assert get_default_config_path() == expected

    mgr = ConfigManager()
    assert mgr.filepath == expected
    cfg = mgr.load()
    assert expected.is_file()
    assert cfg.tabs == []

    # Even if a legacy ems_config.json exists in the working directory, it is ignored
    legacy_dir = tmp_path / "legacy"
    legacy_dir.mkdir()
    (legacy_dir / "ems_config.json").write_text(
        '{"player_name": "Old", "tabs": []}', encoding="utf-8"
    )
    monkeypatch.chdir(legacy_dir)
    assert get_default_config_path() == expected
    assert mgr.load().player_name == ""


def test_zero_points_returns_dash():
    """Verify that if a field has 0 points, report entry is '-'."""
    f_num = ReportField(
        id="f-zero",
        name="Реанимация",
        field_type=FieldType.NUMERIC,
        points_per_unit=2.0,
        manual_count=0
    )
    assert f_num.calculate_points() == 0
    assert f_num.format_report_entry() == "-"

    f_links = ReportField(
        id="f-zero-links",
        name="Ссылки",
        field_type=FieldType.LINKS,
        points_per_unit=5.0,
        simple_links=[]
    )
    assert f_links.calculate_points() == 0
    assert f_links.format_report_entry() == "-"


def test_plain_report_generation():
    """Verify plain text report matches user required format with separate fields."""
    config = create_default_config()
    config.player_name = "Jason Mitsui"
    config.player_static = "206277"

    tab = DepartmentTab(id="t1", title="Paramedic (PM)", fields=[
        ReportField(
            id="f1",
            name="ПМП день (Город)",
            field_type=FieldType.NUMERIC,
            points_per_unit=2.0,
            manual_count=10,
            cloud_link="https://drive.google.com/folder1"
        ),
        ReportField(
            id="f2",
            name="ПМП ночь (Город)",
            field_type=FieldType.NUMERIC,
            points_per_unit=3.0,
            manual_count=6,
            cloud_link=""
        ),
    ])

    report = ReportGenerator.generate_plain_report(config, tab)
    expected_lines = [
        "Имя Фамилия | статик",
        "Jason Mitsui | 206277",
        "ПМП день (Город)",
        "https://drive.google.com/folder1 (10 шт - 20 б)",
        "ПМП ночь (Город)",
        "(6 шт - 18 б)",
        "Общее количество баллов",
        "38"
    ]

    for expected in expected_lines:
        assert expected in report


def test_updater_version_parsing():
    """Verify semantic version parsing and comparison."""
    assert parse_version("1.1.0") == (1, 1, 0)
    assert parse_version("v1.2.3") == (1, 2, 3)
    assert parse_version("1.1.1a") == (1, 1, 1, 1)
    assert parse_version("1.1.1b") == (1, 1, 1, 2)

    assert is_newer_version("1.1.0", "1.1.1") is True
    assert is_newer_version("1.1.1", "1.1.1a") is True
    assert is_newer_version("1.1.1a", "1.1.1b") is True
    assert is_newer_version("1.1.1b", "1.1.2") is True
    assert is_newer_version("1.1.1b", "1.1.1b") is False


def test_numeric_with_folder_field():
    """Verify NUMERIC_WITH_FOLDER uses manual_count for points while scanning local folder."""
    with tempfile.TemporaryDirectory() as tmpdir:
        p = Path(tmpdir)
        (p / "shot1.png").write_bytes(b"img1")
        (p / "shot2.jpg").write_bytes(b"img2")
        (p / "notes.txt").write_text("ignore")

        field = ReportField(
            id="nf1",
            name="Мед. справки",
            field_type=FieldType.NUMERIC_WITH_FOLDER,
            folder_path=str(p),
            points_per_unit=5.0,
            manual_count=3,
            cloud_link="https://drive.google.com/drive/folders/abc",
        )

        assert field.get_count() == 3
        assert field.calculate_points() == 15.0
        assert len(field.get_local_image_files()) == 2
        assert field.format_report_entry() == "https://drive.google.com/drive/folders/abc (3 шт - 15 б)"

        tpl = field.to_template()
        assert tpl.folder_path == ""
        assert tpl.manual_count == 0
        assert tpl.cloud_link == ""


def test_gdrive_plan_sync():
    """Verify incremental sync planning: new, already synced, and orphaned remote files."""
    from app.gdrive import compute_md5, plan_sync

    with tempfile.TemporaryDirectory() as tmpdir:
        p = Path(tmpdir)
        f_same = p / "same.png"
        f_same.write_bytes(b"identical-content")
        f_new = p / "new.png"
        f_new.write_bytes(b"brand-new-content")
        f_changed = p / "changed.png"
        f_changed.write_bytes(b"updated-content")

        remote_files = [
            {"id": "r1", "name": "same.png", "md5Checksum": compute_md5(f_same), "size": str(f_same.stat().st_size)},
            {"id": "r2", "name": "changed.png", "md5Checksum": "00000000000000000000000000000000", "size": "5"},
            {"id": "r3", "name": "deleted_locally.png", "md5Checksum": "1111", "size": "10"},
        ]

        plan = plan_sync([f_same, f_new, f_changed], remote_files)
        assert [x.name for x in plan.already_synced] == ["same.png"]
        assert sorted(x.name for x in plan.to_upload) == ["changed.png", "new.png"]
        assert [x["name"] for x in plan.orphaned_remote] == ["deleted_locally.png"]


def test_gdrive_client_unique_folder_and_subfolder():
    """Verify GoogleDriveClient folder creation with suffixing and permissions using a mock service."""
    from unittest.mock import MagicMock
    from app.gdrive import GoogleDriveClient

    mock_service = MagicMock()
    mock_files = mock_service.files.return_value
    mock_perms = mock_service.permissions.return_value

    # Simulate existing folders: "Paramedic — 26.11.2026" and "Paramedic — 26.11.2026 (2)"
    mock_files.list.return_value.execute.return_value = {
        "files": [
            {"id": "id1", "name": "Paramedic — 26.11.2026"},
            {"id": "id2", "name": "Paramedic — 26.11.2026 (2)"},
        ]
    }
    mock_files.create.return_value.execute.return_value = {
        "id": "id3",
        "name": "Paramedic — 26.11.2026 (3)",
        "webViewLink": "https://drive.google.com/drive/folders/id3",
    }

    client = GoogleDriveClient(service=mock_service)
    created = client.create_unique_report_folder("Paramedic — 26.11.2026")
    assert created["name"] == "Paramedic — 26.11.2026 (3)"
    create_body = mock_files.create.call_args.kwargs["body"]
    assert create_body["name"] == "Paramedic — 26.11.2026 (3)"

    # Subfolder creation when not found
    mock_files.list.return_value.execute.return_value = {"files": []}
    mock_files.create.return_value.execute.return_value = {
        "id": "sub1",
        "name": "ПМП день",
        "webViewLink": "https://drive.google.com/drive/folders/sub1",
    }
    sub = client.get_or_create_subfolder("id3", "ПМП день")
    assert sub["id"] == "sub1"
    mock_perms.create.assert_called_once()
    assert is_newer_version("1.2.0", "1.1.9") is False
    assert is_newer_version("v1.1.0", "v1.2.0") is True


def test_release_info_model():
    """Verify ReleaseInfo creation and properties."""
    info = ReleaseInfo(
        tag_name="v1.2.0",
        version="1.2.0",
        name="Update 1.2.0",
        body="Major improvements",
        html_url="https://github.com/Zefous/EMS-Reporter/releases/tag/v1.2.0",
        download_url="https://github.com/Zefous/EMS-Reporter/releases/download/v1.2.0/EMS_Reporter.exe",
        asset_name="EMS_Reporter.exe",
        asset_size=65000000,
    )
    assert info.tag_name == "v1.2.0"
    assert info.version == "1.2.0"
    assert "EMS_Reporter.exe" in info.download_url


def test_gdrive_quota_check_and_error_formatting():
    """Verify pre-upload quota check and friendly Russian error messages."""
    from unittest.mock import MagicMock
    from app.gdrive import GoogleDriveClient, format_gdrive_error

    mock_service = MagicMock()
    # 1000 bytes limit, 990 bytes used -> 10 bytes free
    mock_service.about.return_value.get.return_value.execute.return_value = {
        "storageQuota": {"limit": "1000", "usage": "990"}
    }
    client = GoogleDriveClient(service=mock_service)

    with tempfile.TemporaryDirectory() as tmp_dir:
        big_file = Path(tmp_dir) / "big.png"
        big_file.write_bytes(b"x" * 50)  # 50 bytes > 10 bytes free

        err = client.check_quota_for_files([big_file])
        assert err is not None
        assert "недостаточно свободного места" in err.lower()

        # When enough space is available
        mock_service.about.return_value.get.return_value.execute.return_value = {
            "storageQuota": {"limit": "10000", "usage": "100"}
        }
        assert client.check_quota_for_files([big_file]) is None

    # Friendly error formatting
    quota_msg = format_gdrive_error(RuntimeError("HttpError 403: storageQuotaExceeded"))
    assert "закончилось свободное место" in quota_msg.lower()

    rate_msg = format_gdrive_error(RuntimeError("HttpError 429: rateLimitExceeded"))
    assert "лимит запросов" in rate_msg.lower()

    auth_msg = format_gdrive_error(RuntimeError("invalid_grant: Token has been expired"))
    assert "сессия google устарела" in auth_msg.lower()


def test_update_bat_script_generation(tmp_path):
    """Updater batch script must be non-empty even in Cyrillic folders and use relative paths."""
    from app.updater import build_update_bat_content, write_update_bat

    content = build_update_bat_content("EMS_Reporter.update", "EMS_Reporter.exe")
    content.encode("ascii")  # no absolute folder path (may be Cyrillic) is embedded
    assert "%~dp0" in content
    assert 'move /y "EMS_Reporter.update" "EMS_Reporter.exe"' in content
    assert "ping -n 2 127.0.0.1" in content
    assert "timeout" not in content
    assert 'start "" "EMS_Reporter.exe"' in content
    assert 'del "%~f0"' in content

    # Folder path with Cyrillic characters and spaces (previously produced an empty bat file)
    bat_dir = tmp_path / "Проверка обновлений" / "v1.2.0"
    bat_dir.mkdir(parents=True)
    bat_path = bat_dir / "_apply_update.bat"
    assert write_update_bat(bat_path, "EMS_Reporter.update", "EMS_Reporter.exe") is True
    data = bat_path.read_bytes()
    assert len(data) > 0
    assert data.decode("ascii") == content

    # Renamed exe with Cyrillic name is encoded with the OEM code page
    assert write_update_bat(bat_path, "EMS_Reporter.update", "Отчёты.exe") is True
    assert bat_path.stat().st_size > 0
    assert "Отчёты.exe".encode("oem") in bat_path.read_bytes()
