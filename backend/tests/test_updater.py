from __future__ import annotations

import io
import json
import time
import urllib.error
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

import app.desktop.main as desktop_main
import app.desktop.play_tab as play_tab_module
from app.desktop.main import DesktopMainWindow
from app.desktop.worker import DesktopWorkerSignals
from app.desktop.updater import (
    UpdateCheckError,
    UpdateChecker,
    UpdateInfo,
    fetch_latest_release,
    is_newer_version,
    is_safe_release_url,
    parse_release_payload,
    parse_version,
)


class _FakeResponse:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            return self._payload
        return self._payload[:size]

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _sample_release_payload(
    *,
    tag_name: str = "v1.2",
    draft: bool = False,
    prerelease: bool = False,
    html_url: str = "https://github.com/duckconvitt/duckchess/releases/tag/v1.2",
    assets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if assets is None:
        assets = [
            {
                "name": "notes.txt",
                "browser_download_url": "https://github.com/duckconvitt/duckchess/releases/download/v1.2/notes.txt",
            },
            {
                "name": "duckchess-Setup.exe",
                "browser_download_url": "https://github.com/duckconvitt/duckchess/releases/download/v1.2/duckchess-Setup.exe",
            },
        ]
    return {
        "tag_name": tag_name,
        "name": tag_name,
        "html_url": html_url,
        "body": "### Điểm mới\n- Thêm thông báo cập nhật phiên bản mới.",
        "published_at": "2026-12-06T12:00:00Z",
        "draft": draft,
        "prerelease": prerelease,
        "assets": assets,
    }


def _spin_until(app: QApplication, predicate, *, timeout_sec: float = 2.0) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Timed out waiting for Qt signal condition")


def test_version_parsing_and_comparison() -> None:
    assert parse_version("v1.1") == ((1, 1), False)
    assert parse_version("1.2.0-beta.1") == ((1, 2, 0), True)
    assert parse_version("invalid") is None

    assert is_newer_version("v1.1", "1.1") is False
    assert is_newer_version("v1.1.0", "1.1") is False
    assert is_newer_version("v1.2", "1.1") is True
    assert is_newer_version("v1.1.1", "1.1") is True
    assert is_newer_version("v1.10", "1.2") is True
    assert is_newer_version("v1.2.0", "1.2.0-beta.1") is True
    assert is_newer_version("v1.2.0-beta.1", "1.2.0") is False
    assert is_newer_version("not-a-version", "1.1") is False
    assert is_newer_version("1.2", "not-a-version") is False


def test_is_safe_release_url() -> None:
    assert is_safe_release_url(
        "https://github.com/duckconvitt/duckchess/releases/tag/v1.2"
    )
    assert is_safe_release_url(
        "https://objects.githubusercontent.com/github-production-release-asset/setup.exe"
    )
    assert not is_safe_release_url("http://github.com/duckconvitt/duckchess")
    assert not is_safe_release_url("file:///C:/evil.exe")
    assert not is_safe_release_url("javascript:alert(1)")
    assert not is_safe_release_url("https://evil-github.com/releases/v1.2")
    assert not is_safe_release_url("")


def test_parse_release_payload_filters_draft_prerelease_and_unsafe_urls() -> None:
    assert (
        parse_release_payload(
            _sample_release_payload(draft=True), current_version="1.1"
        )
        is None
    )
    assert (
        parse_release_payload(
            _sample_release_payload(prerelease=True), current_version="1.1"
        )
        is None
    )
    assert (
        parse_release_payload(
            _sample_release_payload(tag_name="v1.1"), current_version="1.1"
        )
        is None
    )

    info = parse_release_payload(
        _sample_release_payload(
            html_url="http://insecure.example.com/release",
            assets=[
                {
                    "name": "evil-Setup.exe",
                    "browser_download_url": "https://evil.example.com/duckchess-Setup.exe",
                },
                {
                    "name": "duckchess-Setup.exe",
                    "browser_download_url": "https://github.com/duckconvitt/duckchess/releases/download/v1.2/duckchess-Setup.exe",
                },
            ],
        ),
        current_version="1.1",
        repo="duckconvitt/duckchess",
    )
    assert info is not None
    assert info.latest_version == "1.2"
    assert info.release_url == "https://github.com/duckconvitt/duckchess/releases/latest"
    assert info.download_url == (
        "https://github.com/duckconvitt/duckchess/releases/download/v1.2/duckchess-Setup.exe"
    )


def test_fetch_latest_release_handles_success_and_errors() -> None:
    payload_bytes = json.dumps(_sample_release_payload(tag_name="v1.3")).encode("utf-8")
    info = fetch_latest_release(
        "duckconvitt/duckchess",
        "1.1",
        opener=lambda req, timeout: _FakeResponse(payload_bytes),
    )
    assert info is not None
    assert info.latest_version == "1.3"

    same_bytes = json.dumps(_sample_release_payload(tag_name="v1.1")).encode("utf-8")
    assert (
        fetch_latest_release(
            "duckconvitt/duckchess",
            "1.1",
            opener=lambda req, timeout: _FakeResponse(same_bytes),
        )
        is None
    )

    with pytest.raises(UpdateCheckError):
        fetch_latest_release("invalid repo!", "1.1")

    def raise_403(req, timeout):
        raise urllib.error.HTTPError(
            req.full_url, 403, "Forbidden", hdrs=None, fp=io.BytesIO(b"")
        )

    with pytest.raises(UpdateCheckError, match="giới hạn"):
        fetch_latest_release("duckconvitt/duckchess", "1.1", opener=raise_403)

    def raise_404(req, timeout):
        raise urllib.error.HTTPError(
            req.full_url, 404, "Not Found", hdrs=None, fp=io.BytesIO(b"")
        )

    with pytest.raises(UpdateCheckError, match="Chưa tìm thấy"):
        fetch_latest_release("duckconvitt/duckchess", "1.1", opener=raise_404)

    with pytest.raises(UpdateCheckError, match="Không thể kết nối"):
        fetch_latest_release(
            "duckconvitt/duckchess",
            "1.1",
            opener=lambda req, timeout: (_ for _ in ()).throw(
                urllib.error.URLError("offline")
            ),
        )

    with pytest.raises(UpdateCheckError, match="không hợp lệ"):
        fetch_latest_release(
            "duckconvitt/duckchess",
            "1.1",
            opener=lambda req, timeout: _FakeResponse(b"{bad-json"),
        )


def test_update_checker_emits_signals_for_available_up_to_date_and_failure() -> None:
    app = QApplication.instance() or QApplication([])
    sample_info = UpdateInfo(
        current_version="1.1",
        latest_version="1.2",
        tag_name="v1.2",
        release_name="v1.2",
        release_url="https://github.com/duckconvitt/duckchess/releases/tag/v1.2",
        download_url=None,
        release_notes="Bug fixes",
        published_at="",
    )

    available_events: list[tuple[UpdateInfo, bool]] = []
    up_to_date_events: list[tuple[str, bool]] = []
    failed_events: list[tuple[str, bool]] = []

    checker_available = UpdateChecker(
        repo="duckconvitt/duckchess",
        current_version="1.1",
        fetcher=lambda r, v, t: sample_info,
    )
    checker_available.update_available.connect(
        lambda info, manual: available_events.append((info, manual))
    )
    assert checker_available.check_async(manual=False) is True
    _spin_until(app, lambda: len(available_events) == 1)
    assert available_events == [(sample_info, False)]
    checker_available.close()

    checker_current = UpdateChecker(
        repo="duckconvitt/duckchess",
        current_version="v1.1",
        fetcher=lambda r, v, t: None,
    )
    checker_current.up_to_date.connect(
        lambda ver, manual: up_to_date_events.append((ver, manual))
    )
    assert checker_current.check_async(manual=True) is True
    _spin_until(app, lambda: len(up_to_date_events) == 1)
    assert up_to_date_events == [("1.1", True)]
    checker_current.close()

    checker_fail = UpdateChecker(
        repo="duckconvitt/duckchess",
        current_version="1.1",
        fetcher=lambda r, v, t: (_ for _ in ()).throw(UpdateCheckError("network down")),
    )
    checker_fail.check_failed.connect(
        lambda msg, manual: failed_events.append((msg, manual))
    )
    assert checker_fail.check_async(manual=True) is True
    _spin_until(app, lambda: len(failed_events) == 1)
    assert failed_events == [("network down", True)]
    checker_fail.close()


def test_desktop_main_window_update_banner_dismissal_and_manual_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = QApplication.instance() or QApplication([])
    ini_path = tmp_path / "desktop-settings.ini"
    monkeypatch.setattr(
        desktop_main,
        "QSettings",
        lambda *args, **kwargs: QSettings(str(ini_path), QSettings.Format.IniFormat),
    )

    class StubWorker:
        def __init__(self, _config) -> None:
            self.signals = DesktopWorkerSignals()

        def set_analysis_time(self, *_args, **_kwargs) -> None:
            pass

        def set_analysis_elo(self, *_args, **_kwargs) -> None:
            pass

        def set_region(self, *_args, **_kwargs) -> None:
            pass

        def reset_game(self, *_args, **_kwargs) -> None:
            pass

        def close(self) -> None:
            pass

    class StubPlayWorker:
        def __init__(self, _config) -> None:
            self.signals = play_tab_module.SnapshotWorkerSignals()

        def cancel_engine(self) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr(desktop_main, "DesktopAnalyzerWorker", StubWorker)
    monkeypatch.setattr(play_tab_module, "SnapshotPlayWorker", StubPlayWorker)

    window = DesktopMainWindow(auto_check_updates=False)
    try:
        assert window.update_banner.isHidden() is True

        info_12 = UpdateInfo(
            current_version="1.1",
            latest_version="1.2",
            tag_name="v1.2",
            release_name="1.2",
            release_url="https://github.com/duckconvitt/duckchess/releases/tag/v1.2",
            download_url="https://github.com/duckconvitt/duckchess/releases/download/v1.2/duckchess-Setup.exe",
            release_notes="Cải thiện độ ổn định.",
            published_at="",
        )
        info_13 = UpdateInfo(
            current_version="1.1",
            latest_version="1.3",
            tag_name="v1.3",
            release_name="1.3",
            release_url="https://github.com/duckconvitt/duckchess/releases/tag/v1.3",
            download_url=None,
            release_notes="",
            published_at="",
        )

        # Silent errors/up-to-date do not show status text on automatic check
        window._on_update_check_failed("offline", manual=False)
        assert window.update_status_label.isHidden() is True

        window._on_up_to_date("1.1", manual=True)
        assert window.update_status_label.isHidden() is False
        assert "mới nhất" in window.update_status_label.text()

        # Auto-notification shows banner
        window._on_update_available(info_12, manual=False)
        assert window.update_banner.isHidden() is False
        assert "v1.2" in window.update_banner_label.text()

        # Dismissing skips v1.2 for future automatic checks
        window._dismiss_update_banner()
        assert window.update_banner.isHidden() is True
        window._on_update_available(info_12, manual=False)
        assert window.update_banner.isHidden() is True

        # Manual check overrides skipped version and opens details dialog
        window._on_update_available(info_12, manual=True)
        assert window.update_banner.isHidden() is False
        assert window._update_dialog is not None
        assert window._update_dialog.isVisible() is True
        window._update_dialog.close()

        # Newer version v1.3 appears automatically even though v1.2 was skipped
        window._dismiss_update_banner()
        window._on_update_available(info_13, manual=False)
        assert window.update_banner.isHidden() is False
        assert "v1.3" in window.update_banner_label.text()
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()
