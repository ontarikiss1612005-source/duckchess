from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from PySide6.QtCore import QObject, Signal


_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_VERSION_RE = re.compile(r"^(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?$")
_MAX_RESPONSE_BYTES = 262_144
_MAX_RELEASE_NOTES_CHARS = 2_000


class UpdateCheckError(RuntimeError):
    """Raised when checking GitHub Releases for a newer version fails."""


@dataclass(frozen=True, slots=True)
class UpdateInfo:
    current_version: str
    latest_version: str
    tag_name: str
    release_name: str
    release_url: str
    download_url: str | None
    release_notes: str
    published_at: str


def normalize_version(raw: str) -> str:
    """Strip whitespace and a single leading 'v'/'V' prefix."""
    cleaned = raw.strip()
    if cleaned[:1] in {"v", "V"}:
        cleaned = cleaned[1:]
    return cleaned.strip()


def parse_version(raw: str) -> tuple[tuple[int, ...], bool] | None:
    """Parse a version tag like 'v1.1', '1.2.0', or '1.2.0-beta.1'."""
    normalized = normalize_version(raw)
    if not normalized:
        return None
    core_and_pre = normalized.split("+", 1)[0]
    match = _VERSION_RE.match(core_and_pre)
    if match is None:
        return None
    numbers = tuple(int(part) for part in match.group(1).split("."))
    is_prerelease = match.group(2) is not None
    return numbers, is_prerelease


def is_newer_version(latest: str, current: str) -> bool:
    """Return True when ``latest`` represents a strictly newer version than ``current``."""
    parsed_latest = parse_version(latest)
    parsed_current = parse_version(current)
    if parsed_latest is None or parsed_current is None:
        return False

    latest_nums, latest_pre = parsed_latest
    current_nums, current_pre = parsed_current
    width = max(len(latest_nums), len(current_nums))
    latest_padded = latest_nums + (0,) * (width - len(latest_nums))
    current_padded = current_nums + (0,) * (width - len(current_nums))

    if latest_padded != current_padded:
        return latest_padded > current_padded
    return current_pre and not latest_pre


def is_safe_release_url(url: str) -> bool:
    """Allow only HTTPS links pointing to GitHub or GitHub asset hosts."""
    if not isinstance(url, str):
        return False
    cleaned = url.strip()
    if not cleaned:
        return False
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    return (
        host == "github.com"
        or host.endswith(".github.com")
        or host.endswith(".githubusercontent.com")
    )


def _select_installer_asset_url(assets: Any) -> str | None:
    if not isinstance(assets, list):
        return None

    fallback_exe: str | None = None
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        url = str(asset.get("browser_download_url") or "").strip()
        if not name.lower().endswith(".exe") or not is_safe_release_url(url):
            continue
        lower_name = name.lower()
        if "setup" in lower_name or "duckchess" in lower_name:
            return url
        if fallback_exe is None:
            fallback_exe = url
    return fallback_exe


def parse_release_payload(
    payload: Any,
    *,
    current_version: str,
    repo: str = "duckconvitt/duckchess",
) -> UpdateInfo | None:
    """Parse a GitHub latest-release JSON object into ``UpdateInfo`` if newer."""
    if not isinstance(payload, dict):
        return None
    if payload.get("draft") or payload.get("prerelease"):
        return None

    tag_name = str(payload.get("tag_name") or "").strip()
    release_name = str(payload.get("name") or tag_name).strip()
    latest_raw = tag_name or release_name
    if not latest_raw or not is_newer_version(latest_raw, current_version):
        return None

    latest_version = normalize_version(latest_raw)
    current_normalized = normalize_version(current_version) or current_version.strip()

    html_url = str(payload.get("html_url") or "").strip()
    if is_safe_release_url(html_url):
        release_url = html_url
    elif _REPO_RE.match(repo):
        release_url = f"https://github.com/{repo}/releases/latest"
    else:
        return None

    download_url = _select_installer_asset_url(payload.get("assets"))
    release_notes = str(payload.get("body") or "").strip()[:_MAX_RELEASE_NOTES_CHARS]
    published_at = str(payload.get("published_at") or "").strip()

    return UpdateInfo(
        current_version=current_normalized,
        latest_version=latest_version,
        tag_name=tag_name or f"v{latest_version}",
        release_name=release_name or f"v{latest_version}",
        release_url=release_url,
        download_url=download_url,
        release_notes=release_notes,
        published_at=published_at,
    )


def fetch_latest_release(
    repo: str,
    current_version: str,
    *,
    timeout_sec: float = 6.0,
    opener: Callable[[urllib.request.Request, float], Any] | None = None,
) -> UpdateInfo | None:
    """Query GitHub Releases API for ``repo`` and return ``UpdateInfo`` if newer."""
    cleaned_repo = repo.strip()
    if not _REPO_RE.match(cleaned_repo):
        raise UpdateCheckError("Cấu hình kho GitHub không hợp lệ.")

    url = f"https://api.github.com/repos/{cleaned_repo}/releases/latest"
    agent_version = normalize_version(current_version) or "dev"
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"duckchess/{agent_version}",
        },
    )
    open_fn = opener or (
        lambda req, timeout: urllib.request.urlopen(req, timeout=timeout)
    )

    try:
        with open_fn(request, timeout_sec) as response:
            raw_bytes = response.read(_MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code in {403, 429}:
            raise UpdateCheckError(
                "GitHub API đang giới hạn lượt truy cập, vui lòng thử lại sau."
            ) from exc
        if exc.code == 404:
            raise UpdateCheckError(
                "Chưa tìm thấy bản phát hành nào trên GitHub."
            ) from exc
        raise UpdateCheckError(
            f"GitHub trả về mã lỗi HTTP {exc.code}."
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpdateCheckError(
            "Không thể kết nối tới GitHub để kiểm tra cập nhật."
        ) from exc

    if len(raw_bytes) > _MAX_RESPONSE_BYTES:
        raise UpdateCheckError("Phản hồi từ GitHub vượt quá kích thước cho phép.")

    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise UpdateCheckError("Dữ liệu phản hồi từ GitHub không hợp lệ.") from exc

    return parse_release_payload(
        payload,
        current_version=current_version,
        repo=cleaned_repo,
    )


class UpdateChecker(QObject):
    """Background GitHub release checker emitting Qt signals on completion."""

    update_available = Signal(object, bool)
    up_to_date = Signal(str, bool)
    check_failed = Signal(str, bool)

    def __init__(
        self,
        *,
        repo: str,
        current_version: str,
        timeout_sec: float = 6.0,
        fetcher: Callable[[str, str, float], UpdateInfo | None] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._repo = repo
        self._current_version = current_version
        self._timeout_sec = timeout_sec
        self._fetcher = fetcher or (
            lambda r, v, t: fetch_latest_release(r, v, timeout_sec=t)
        )
        self._lock = threading.Lock()
        self._checking = False
        self._closed = False

    def check_async(self, *, manual: bool = False) -> bool:
        with self._lock:
            if self._closed or self._checking:
                return False
            self._checking = True

        worker = threading.Thread(
            target=self._run_check,
            args=(manual,),
            name="duckchess-update-checker",
            daemon=True,
        )
        worker.start()
        return True

    def _run_check(self, manual: bool) -> None:
        try:
            info = self._fetcher(self._repo, self._current_version, self._timeout_sec)
        except UpdateCheckError as exc:
            self._emit_safe(self.check_failed, str(exc), manual)
        except Exception:
            self._emit_safe(
                self.check_failed,
                "Đã xảy ra lỗi không xác định khi kiểm tra cập nhật.",
                manual,
            )
        else:
            if info is not None:
                self._emit_safe(self.update_available, info, manual)
            else:
                current = normalize_version(self._current_version) or self._current_version
                self._emit_safe(self.up_to_date, current, manual)
        finally:
            with self._lock:
                self._checking = False

    def _emit_safe(self, signal: Any, *args: Any) -> None:
        with self._lock:
            if self._closed:
                return
        try:
            signal.emit(*args)
        except RuntimeError:
            pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
