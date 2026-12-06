from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import chess
import mss
from PySide6.QtCore import QDir, QLockFile, QObject, QRect, QSettings, QTimer, QUrl, Qt, Signal
from PySide6.QtGui import QCloseEvent, QDesktopServices, QFont, QGuiApplication, QIcon, QPixmap
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from app.config import settings
from app.desktop.openings import BLACK_OPENINGS, WHITE_OPENINGS, apply_opening_preference
from app.desktop.play_tab import SnapshotPlayTab
from app.desktop.tactics_tab import TacticsTab
from app.desktop.updater import UpdateChecker, UpdateInfo, is_safe_release_url
from app.desktop.widgets import BoardOverlayWindow, ChessBoardWidget, EvalBarWidget
from app.desktop.worker import DesktopAnalyzerWorker, ScreenRegion


START_FEN = chess.STARTING_FEN
INSTANCE_SERVER_NAME = "ChessAI-DesktopAnalyzer-v1"


def _resolve_logo_path() -> Path | None:
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "app" / "desktop" / "assets" / "duckchess-logo.png")
    candidates.append(Path(__file__).resolve().parent / "assets" / "duckchess-logo.png")
    for path in candidates:
        if path.exists():
            return path
    return None
ANALYSIS_TIME_OPTIONS = (
    ("Nhanh · 0,2 giây", 180),
    ("Cân bằng · 1 giây", 1_000),
    ("Sâu · 3 giây", 3_000),
    ("Rất sâu · 10 giây", 10_000),
    ("Chuyên sâu · 30 giây", 30_000),
)


VALID_MOVE_CATEGORIES = {"best", "good", "brilliant"}


def validated_analysis_suggestions(
    current_fen: str | None,
    analysis: dict[str, Any],
    *,
    limit: int = 4,
) -> list[dict[str, Any]] | None:
    """Return categorized legal choices for exactly the visible position.

    Capture and Stockfish run on different threads.  A completed analysis can
    already be queued in Qt while the capture thread advances to a newer
    position.  Comparing the full FEN at the UI boundary prevents an old move
    from being painted on the new board, and checking legality provides a
    second guard against malformed or mismatched engine output.

    ``None`` means the result belongs to another position and must be ignored.
    An empty list is a current, valid result with no legal move (for example a
    finished game).
    """

    analyzed_fen = analysis.get("fen")
    if not current_fen or not analyzed_fen:
        return None
    try:
        current = chess.Board(str(current_fen))
        analyzed = chess.Board(str(analyzed_fen))
    except ValueError:
        return None
    if current.fen() != analyzed.fen():
        return None

    raw_suggestions = analysis.get("suggestions") or []
    if not raw_suggestions:
        raw_suggestions = [
            {
                **line,
                "category": (
                    "brilliant"
                    if index == 0
                    and analysis.get("best_move_quality") in {"brilliant", "legendary"}
                    else "best" if index == 0 else "good"
                ),
            }
            for index, line in enumerate(analysis.get("lines") or [])
            if isinstance(line, dict)
        ]
    if not raw_suggestions and analysis.get("best_move"):
        raw_suggestions = [
            {"move": analysis.get("best_move"), "category": "best"}
        ]

    legal: list[dict[str, Any]] = []
    used_moves: set[str] = set()
    for raw_suggestion in raw_suggestions:
        if not isinstance(raw_suggestion, dict):
            continue
        raw_move = raw_suggestion.get("move")
        if not raw_move:
            continue
        try:
            move = chess.Move.from_uci(str(raw_move))
        except ValueError:
            continue
        normalized = move.uci()
        category = str(raw_suggestion.get("category") or "good")
        if category not in VALID_MOVE_CATEGORIES:
            continue
        if move in current.legal_moves and normalized not in used_moves:
            suggestion = dict(raw_suggestion)
            suggestion["move"] = normalized
            suggestion["category"] = category
            legal.append(suggestion)
            used_moves.add(normalized)
        if len(legal) >= max(1, int(limit)):
            break
    return legal


def validated_analysis_moves(
    current_fen: str | None,
    analysis: dict[str, Any],
    *,
    limit: int = 4,
) -> list[str] | None:
    """Backward-compatible move-only view of validated suggestions."""

    suggestions = validated_analysis_suggestions(
        current_fen,
        analysis,
        limit=limit,
    )
    if suggestions is None:
        return None
    return [str(suggestion["move"]) for suggestion in suggestions]


class SingleInstanceGuard(QObject):
    """Keep one desktop analyzer process and focus it on repeated launches."""

    activation_requested = Signal()

    def __init__(self) -> None:
        super().__init__()
        lock_path = str(Path(QDir.tempPath()) / "chessai-desktop-analyzer.lock")
        self._lock = QLockFile(lock_path)
        self._server = QLocalServer(self)
        self._server.newConnection.connect(self._receive_activation)

    def acquire(self) -> bool:
        if not self._lock.tryLock(0):
            client = QLocalSocket()
            client.connectToServer(INSTANCE_SERVER_NAME)
            if client.waitForConnected(300):
                client.write(b"activate")
                client.flush()
                client.waitForBytesWritten(300)
                client.disconnectFromServer()
            return False

        # The process lock already proves no live instance owns this endpoint.
        QLocalServer.removeServer(INSTANCE_SERVER_NAME)
        self._server.listen(INSTANCE_SERVER_NAME)
        return True

    def _receive_activation(self) -> None:
        while self._server.hasPendingConnections():
            client = self._server.nextPendingConnection()
            if client is not None:
                client.readAll()
                client.disconnectFromServer()
                client.deleteLater()
        self.activation_requested.emit()


class DesktopMainWindow(QMainWindow):
    def __init__(self, *, auto_check_updates: bool | None = None) -> None:
        super().__init__()
        self.setWindowTitle("duckchess — Desktop Analyzer")
        logo_path = _resolve_logo_path()
        if logo_path is not None:
            self.setWindowIcon(QIcon(str(logo_path)))
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        self.setMinimumWidth(390)
        self.resize(430, 730)
        self._settings = QSettings("ChessAI", "DesktopAnalyzer")
        self._worker = DesktopAnalyzerWorker(settings)
        self._region: ScreenRegion | None = None
        self._running = False
        self._calibrated = settings.calibration_path.exists()
        self._position: dict[str, Any] = {
            "fen": START_FEN,
            "board_fen": START_FEN.split()[0],
            "last_move": None,
            "turn": "white",
            "fullmove_number": 1,
        }
        self._best_move: str | None = None
        self._overlay: BoardOverlayWindow | None = None
        self._settings_dialog: QDialog | None = None
        self._update_dialog: QDialog | None = None
        self._available_update: UpdateInfo | None = None
        self._auto_check_updates = (
            settings.update_check_enabled
            if auto_check_updates is None
            else bool(auto_check_updates)
        )
        self._update_checker = UpdateChecker(
            repo=settings.update_repo,
            current_version=settings.app_version,
            timeout_sec=settings.update_check_timeout_sec,
            parent=self,
        )
        self._update_timer = QTimer(self)
        self._update_timer.setSingleShot(True)
        self._update_timer.setInterval(1500)
        self._latest_suggestions: list[dict[str, Any]] = []
        self._latest_premove: tuple[str, str] | None = None
        self._latest_evaluation: dict[str, object] | None = None
        self._current_orientation: str = "white"
        self._minimized_for_sync = False
        self._elo_debounce_timer = QTimer(self)
        self._elo_debounce_timer.setSingleShot(True)
        self._elo_debounce_timer.setInterval(120)

        self._build_ui()
        self._connect_signals()
        self._restore_settings()
        self._status_changed(
            "Bấm Đồng bộ ván đấu để tự tìm bàn cờ và bắt đầu phân tích"
        )
        if self._auto_check_updates and self.auto_update_checkbox.isChecked():
            self._update_timer.start()

    def _build_ui(self) -> None:
        outer = QWidget()
        outer_layout = QVBoxLayout(outer)
        outer_layout.setContentsMargins(16, 14, 16, 14)
        outer_layout.setSpacing(10)

        header = QHBoxLayout()
        header.setSpacing(10)
        logo_path = _resolve_logo_path()
        if logo_path is not None:
            logo_label = QLabel()
            pixmap = QPixmap(str(logo_path)).scaled(
                34,
                34,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            logo_label.setPixmap(pixmap)
            logo_label.setFixedSize(36, 36)
            logo_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            header.addWidget(logo_label)
        title_box = QVBoxLayout()
        title_box.setSpacing(0)
        title = QLabel("duckchess")
        title.setObjectName("appTitle")
        subtitle = QLabel(f"DESKTOP ANALYZER · v{settings.app_version}")
        subtitle.setObjectName("eyebrow")
        title_box.addWidget(title)
        title_box.addWidget(subtitle)
        header.addLayout(title_box)
        header.addStretch()
        self.settings_button = QPushButton("⚙")
        self.settings_button.setObjectName("settingsButton")
        self.settings_button.setFixedSize(36, 36)
        self.settings_button.setToolTip("Cài đặt phân tích & hiển thị")
        header.addWidget(self.settings_button)
        outer_layout.addLayout(header)

        self.update_banner = QFrame()
        self.update_banner.setObjectName("updateBanner")
        banner_layout = QHBoxLayout(self.update_banner)
        banner_layout.setContentsMargins(10, 7, 10, 7)
        banner_layout.setSpacing(6)
        self.update_banner_label = QLabel("")
        self.update_banner_label.setObjectName("updateBannerText")
        self.update_banner_label.setWordWrap(True)
        self.update_details_button = QPushButton("Chi tiết")
        self.update_details_button.setObjectName("bannerButton")
        self.update_download_button = QPushButton("Tải về")
        self.update_download_button.setObjectName("accentButton")
        self.update_dismiss_button = QPushButton("✕")
        self.update_dismiss_button.setObjectName("bannerCloseButton")
        self.update_dismiss_button.setFixedSize(26, 26)
        self.update_dismiss_button.setToolTip("Bỏ qua phiên bản này")
        banner_layout.addWidget(self.update_banner_label, 1)
        banner_layout.addWidget(self.update_details_button)
        banner_layout.addWidget(self.update_download_button)
        banner_layout.addWidget(self.update_dismiss_button)
        self.update_banner.setVisible(False)
        outer_layout.addWidget(self.update_banner)

        self.tabs = QTabWidget()
        outer_layout.addWidget(self.tabs, 1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        live_root = QWidget()
        scroll.setWidget(live_root)
        layout = QVBoxLayout(live_root)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(10)

        board_row = QHBoxLayout()
        board_row.setSpacing(6)
        self.eval_bar = EvalBarWidget()
        self.board = ChessBoardWidget()
        self.board.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        board_row.addWidget(self.eval_bar)
        board_row.addWidget(self.board, 1)
        layout.addLayout(board_row, 1)

        controls = QFrame()
        controls.setObjectName("card")
        controls_layout = QVBoxLayout(controls)
        controls_layout.setContentsMargins(12, 10, 12, 11)
        controls_layout.setSpacing(8)

        elo_row = QHBoxLayout()
        elo_caption = QLabel("MỨC ELO")
        elo_caption.setObjectName("eyebrow")
        self.realtime_elo_slider = QSlider(Qt.Orientation.Horizontal)
        self.realtime_elo_slider.setRange(1320, 3200)
        self.realtime_elo_slider.setSingleStep(50)
        self.realtime_elo_slider.setPageStep(100)
        self.realtime_elo_slider.setValue(3200)
        self.realtime_elo_slider.setToolTip(
            "Giới hạn sức mạnh gợi ý theo mức Elo để giảng dạy (kéo kịch phải = Tối đa)."
        )
        self.realtime_elo_label = QLabel("Tối đa")
        self.realtime_elo_label.setMinimumWidth(58)
        self.realtime_elo_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        elo_row.addWidget(elo_caption)
        elo_row.addWidget(self.realtime_elo_slider, 1)
        elo_row.addWidget(self.realtime_elo_label)
        controls_layout.addLayout(elo_row)

        self.sync_button = QPushButton("↻ Đồng bộ ván đấu")
        self.sync_button.setObjectName("accentButton")
        self.sync_button.setMinimumHeight(38)
        self.sync_button.setToolTip(
            "Tự tìm bàn cờ trên màn hình, hiệu chỉnh nếu cần, đồng bộ thế cờ và bắt đầu theo dõi"
        )
        controls_layout.addWidget(self.sync_button)
        layout.addWidget(controls)

        self._build_settings_dialog()

        status_card = QFrame()
        status_card.setObjectName("statusCard")
        status_layout = QVBoxLayout(status_card)
        status_layout.setContentsMargins(11, 8, 11, 8)
        status_layout.setSpacing(2)
        self.turn_label = QLabel("Trắng đến lượt · Nước 1")
        self.turn_label.setObjectName("turn")
        self.status_label = QLabel("Đang khởi động…")
        self.status_label.setObjectName("statusText")
        self.status_label.setWordWrap(True)
        status_layout.addWidget(self.turn_label)
        status_layout.addWidget(self.status_label)
        layout.addWidget(status_card)

        self.tabs.addTab(scroll, "🔴 Trực tiếp")

        play_scroll = QScrollArea()
        play_scroll.setWidgetResizable(True)
        play_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.play_tab = SnapshotPlayTab(settings, host_window=self)
        play_scroll.setWidget(self.play_tab)
        self.tabs.addTab(play_scroll, "♟ Chơi từ ảnh chụp")

        tactics_scroll = QScrollArea()
        tactics_scroll.setWidgetResizable(True)
        tactics_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.tactics_tab = TacticsTab()
        tactics_scroll.setWidget(self.tactics_tab)
        self.tabs.addTab(tactics_scroll, "📚 Học")

        self.setCentralWidget(outer)
        self.setStyleSheet(STYLESHEET)

    def _build_settings_dialog(self) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("Cài đặt phân tích & hiển thị")
        dialog.setModal(False)
        dialog.setMinimumWidth(340)
        dialog_layout = QVBoxLayout(dialog)
        dialog_layout.setContentsMargins(16, 14, 16, 14)
        dialog_layout.setSpacing(10)

        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(12, 12, 12, 12)
        card_layout.setSpacing(10)

        analysis_row = QHBoxLayout()
        analysis_caption = QLabel("ĐỘ SUY NGHĨ")
        analysis_caption.setObjectName("eyebrow")
        self.analysis_time_combo = QComboBox()
        for label, milliseconds in ANALYSIS_TIME_OPTIONS:
            self.analysis_time_combo.addItem(label, milliseconds)
        self.analysis_time_combo.setToolTip(
            "Stockfish nghĩ lâu hơn sẽ phân tích sâu hơn. Vùng bàn cờ vẫn được quét trong lúc chờ."
        )
        analysis_row.addWidget(analysis_caption)
        analysis_row.addStretch()
        analysis_row.addWidget(self.analysis_time_combo, 1)
        card_layout.addLayout(analysis_row)

        move_count_row = QHBoxLayout()
        move_count_caption = QLabel("SỐ NƯỚC HIỂN THỊ")
        move_count_caption.setObjectName("eyebrow")
        self.move_count_combo = QComboBox()
        for count in range(1, 5):
            self.move_count_combo.addItem(f"{count} nước", count)
        self.move_count_combo.setToolTip(
            "Số mũi tên tối đa trên bàn. Ưu tiên nhóm nước tốt nhất rồi đến nước tốt."
        )
        move_count_row.addWidget(move_count_caption)
        move_count_row.addStretch()
        move_count_row.addWidget(self.move_count_combo, 1)
        card_layout.addLayout(move_count_row)

        white_open_row = QHBoxLayout()
        white_open_caption = QLabel("KHAI CUỘC TRẮNG")
        white_open_caption.setObjectName("eyebrow")
        self.white_opening_combo = QComboBox()
        for label, key in WHITE_OPENINGS:
            self.white_opening_combo.addItem(label, key)
        self.white_opening_combo.setToolTip("Ưu tiên gợi ý nước đi theo khai cuộc Trắng đã chọn (mặc định: Không).")
        white_open_row.addWidget(white_open_caption)
        white_open_row.addStretch()
        white_open_row.addWidget(self.white_opening_combo, 1)
        card_layout.addLayout(white_open_row)

        black_open_row = QHBoxLayout()
        black_open_caption = QLabel("KHAI CUỘC ĐEN")
        black_open_caption.setObjectName("eyebrow")
        self.black_opening_combo = QComboBox()
        for label, key in BLACK_OPENINGS:
            self.black_opening_combo.addItem(label, key)
        self.black_opening_combo.setToolTip("Ưu tiên gợi ý nước đi theo khai cuộc Đen đã chọn (mặc định: Không).")
        black_open_row.addWidget(black_open_caption)
        black_open_row.addStretch()
        black_open_row.addWidget(self.black_opening_combo, 1)
        card_layout.addLayout(black_open_row)

        opacity_row = QHBoxLayout()
        opacity_caption = QLabel("ĐỘ MỜ MŨI TÊN")
        opacity_caption.setObjectName("eyebrow")
        self.arrow_opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self.arrow_opacity_slider.setRange(20, 100)
        self.arrow_opacity_slider.setValue(90)
        self.arrow_opacity_slider.setToolTip("Điều chỉnh độ đậm / trong suốt của mũi tên gợi ý (20% - 100%).")
        self.arrow_opacity_label = QLabel("90%")
        self.arrow_opacity_label.setMinimumWidth(38)
        opacity_row.addWidget(opacity_caption)
        opacity_row.addWidget(self.arrow_opacity_slider, 1)
        opacity_row.addWidget(self.arrow_opacity_label)
        card_layout.addLayout(opacity_row)

        self.overlay_checkbox = QCheckBox("Hiện mũi tên trực tiếp trên bàn cờ thật")
        self.overlay_checkbox.setChecked(True)
        self.overlay_checkbox.setToolTip(
            "Vẽ mũi tên gợi ý trong suốt, xuyên chuột đè trực tiếp lên bàn cờ trên màn hình."
        )
        card_layout.addWidget(self.overlay_checkbox)

        self.eval_bar_checkbox = QCheckBox("Hiện thanh đánh giá (Evaluation bar)")
        self.eval_bar_checkbox.setChecked(True)
        self.eval_bar_checkbox.setToolTip(
            "Hiển thị thanh đánh giá ưu thế Trắng / Đen bên cạnh bàn cờ."
        )
        card_layout.addWidget(self.eval_bar_checkbox)

        update_caption = QLabel("CẬP NHẬT PHIÊN BẢN")
        update_caption.setObjectName("eyebrow")
        card_layout.addWidget(update_caption)

        self.auto_update_checkbox = QCheckBox(
            "Tự động kiểm tra cập nhật khi mở ứng dụng"
        )
        self.auto_update_checkbox.setChecked(True)
        card_layout.addWidget(self.auto_update_checkbox)

        update_row = QHBoxLayout()
        version_label = QLabel(f"Phiên bản hiện tại: v{settings.app_version}")
        version_label.setObjectName("muted")
        self.check_update_button = QPushButton("Kiểm tra cập nhật")
        self.check_update_button.setObjectName("primaryButton")
        update_row.addWidget(version_label)
        update_row.addStretch()
        update_row.addWidget(self.check_update_button)
        card_layout.addLayout(update_row)

        self.update_status_label = QLabel("")
        self.update_status_label.setObjectName("helpText")
        self.update_status_label.setWordWrap(True)
        self.update_status_label.setVisible(False)
        card_layout.addWidget(self.update_status_label)

        dialog_layout.addWidget(card)

        close_row = QHBoxLayout()
        close_row.addStretch()
        close_button = QPushButton("Đóng")
        close_button.setObjectName("primaryButton")
        close_button.clicked.connect(dialog.close)
        close_row.addWidget(close_button)
        dialog_layout.addLayout(close_row)

        self._settings_dialog = dialog

    def _open_settings(self) -> None:
        if self._settings_dialog is None:
            return
        self._settings_dialog.show()
        self._settings_dialog.raise_()
        self._settings_dialog.activateWindow()

    def _auto_update_toggled(self, checked: bool) -> None:
        self._settings.setValue("update/auto_check", checked)

    def _maybe_auto_check_updates(self) -> None:
        if self._auto_check_updates and self.auto_update_checkbox.isChecked():
            self._update_checker.check_async(manual=False)

    def _manual_check_updates(self) -> None:
        if self._update_checker.check_async(manual=True):
            self.check_update_button.setEnabled(False)
            self.update_status_label.setText("Đang kiểm tra bản cập nhật mới…")
            self.update_status_label.setVisible(True)

    def _on_update_available(self, info: UpdateInfo, manual: bool) -> None:
        self.check_update_button.setEnabled(True)
        self._available_update = info
        skipped = str(self._settings.value("update/skipped_version", "") or "")
        message = (
            f"Có bản cập nhật mới v{info.latest_version} "
            f"(hiện tại v{info.current_version})"
        )
        self.update_status_label.setText(f"{message}.")
        self.update_status_label.setVisible(True)
        if not manual and skipped == info.latest_version:
            return
        self.update_banner_label.setText(message)
        self.update_banner.setVisible(True)
        if manual:
            self._open_update_dialog()

    def _on_up_to_date(self, current_version: str, manual: bool) -> None:
        self.check_update_button.setEnabled(True)
        if manual:
            self.update_status_label.setText(
                f"Bạn đang dùng phiên bản mới nhất (v{current_version})."
            )
            self.update_status_label.setVisible(True)

    def _on_update_check_failed(self, error_message: str, manual: bool) -> None:
        self.check_update_button.setEnabled(True)
        if manual:
            self.update_status_label.setText(
                f"Không thể kiểm tra cập nhật: {error_message}"
            )
            self.update_status_label.setVisible(True)

    def _dismiss_update_banner(self) -> None:
        self.update_banner.setVisible(False)
        if self._available_update is not None:
            self._settings.setValue(
                "update/skipped_version", self._available_update.latest_version
            )

    @staticmethod
    def _open_update_url(url: str) -> None:
        if is_safe_release_url(url):
            QDesktopServices.openUrl(QUrl(url))

    def _download_available_update(self) -> None:
        if self._available_update is None:
            return
        target = self._available_update.download_url or self._available_update.release_url
        self._open_update_url(target)

    def _open_update_dialog(self) -> None:
        info = self._available_update
        if info is None:
            return
        if self._update_dialog is not None:
            self._update_dialog.close()
            self._update_dialog.deleteLater()
            self._update_dialog = None

        dialog = QDialog(self)
        dialog.setWindowTitle("Cập nhật duckchess")
        dialog.setStyleSheet(STYLESHEET)
        dialog.setMinimumWidth(380)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(12, 12, 12, 12)
        card_layout.setSpacing(8)

        heading = QLabel(f"Phiên bản mới v{info.latest_version}")
        heading.setObjectName("turn")
        subtext = QLabel(f"Phiên bản hiện tại: v{info.current_version}")
        subtext.setObjectName("muted")
        notes = QPlainTextEdit()
        notes.setObjectName("releaseNotes")
        notes.setReadOnly(True)
        notes.setMinimumHeight(140)
        notes.setPlainText(
            info.release_notes or "Xem chi tiết thay đổi trên GitHub Releases."
        )

        card_layout.addWidget(heading)
        card_layout.addWidget(subtext)
        card_layout.addWidget(notes)
        layout.addWidget(card)

        actions = QHBoxLayout()
        skip_button = QPushButton("Bỏ qua bản này")
        github_button = QPushButton("Xem trên GitHub")
        download_button = QPushButton("Tải bản cài đặt")
        download_button.setObjectName("accentButton")
        later_button = QPushButton("Để sau")

        skip_button.clicked.connect(
            lambda: (self._dismiss_update_banner(), dialog.close())
        )
        github_button.clicked.connect(lambda: self._open_update_url(info.release_url))
        download_button.clicked.connect(self._download_available_update)
        later_button.clicked.connect(dialog.close)

        actions.addWidget(skip_button)
        actions.addStretch()
        actions.addWidget(github_button)
        actions.addWidget(download_button)
        actions.addWidget(later_button)
        layout.addLayout(actions)

        self._update_dialog = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _ensure_overlay(self) -> BoardOverlayWindow:
        if self._overlay is None:
            self._overlay = BoardOverlayWindow()
        return self._overlay

    def _clear_overlay(self) -> None:
        self._latest_suggestions = []
        self._latest_premove = None
        if self._overlay is not None:
            self._overlay.set_move_suggestions([])
            self._overlay.set_evaluation(None)
            self._overlay.hide()

    def _sync_overlay(self) -> None:
        if (
            not self.overlay_checkbox.isChecked()
            or self._region is None
            or self.tabs.currentIndex() != 0
            or self._position.get("game_over")
        ):
            if self._overlay is not None:
                self._overlay.hide()
            return

        suggestions: list[dict[str, object]] = []
        if self._is_player_turn() and self._latest_suggestions:
            suggestions = list(self._latest_suggestions)
        elif self._running and not self._is_player_turn() and self._latest_premove is not None:
            move, reason = self._latest_premove
            suggestions = [{"move": move, "category": "premove", "reason": reason}]

        show_eval = self.eval_bar_checkbox.isChecked() and self._latest_evaluation is not None
        if not suggestions and not show_eval:
            if self._overlay is not None:
                self._overlay.set_move_suggestions([])
                self._overlay.set_evaluation(None)
                self._overlay.hide()
            return

        overlay = self._ensure_overlay()
        overlay.set_orientation(self._orientation())
        overlay.set_display_move_count(int(self.move_count_combo.currentData() or 4))
        overlay.set_arrow_opacity(self.arrow_opacity_slider.value() / 100.0)
        overlay.set_show_eval_bar(self.eval_bar_checkbox.isChecked())
        overlay.set_evaluation(self._latest_evaluation)
        overlay.set_board_geometry(self._to_logical_rect(self._region))
        overlay.set_move_suggestions(suggestions)
        if not overlay.isVisible():
            overlay.show()

    def _overlay_toggled(self, checked: bool) -> None:
        self._settings.setValue("display/overlay_enabled", checked)
        self._sync_overlay()

    def _eval_bar_toggled(self, checked: bool) -> None:
        self._settings.setValue("display/eval_bar_enabled", checked)
        self.eval_bar.setVisible(checked)
        self.play_tab.eval_bar.setVisible(checked)
        self._sync_overlay()

    def _demo_record_toggled(self, checked: bool) -> None:
        self._settings.setValue("display/demo_recording_mode", checked)
        if hasattr(self._worker, "set_demo_recording_mode"):
            self._worker.set_demo_recording_mode(checked)
        self._ensure_overlay().set_exclude_from_capture(not checked)
        self._sync_overlay()

    def _opening_changed(self) -> None:
        self._settings.setValue("openings/white", str(self.white_opening_combo.currentData() or ""))
        self._settings.setValue("openings/black", str(self.black_opening_combo.currentData() or ""))

    def _arrow_opacity_changed(self, value: int) -> None:
        clamped = max(20, min(100, int(value)))
        self.arrow_opacity_label.setText(f"{clamped}%")
        self._settings.setValue("display/arrow_opacity", clamped)
        opacity = clamped / 100.0
        self.board.set_arrow_opacity(opacity)
        self.play_tab.board.set_arrow_opacity(opacity)
        self.tactics_tab.board.set_arrow_opacity(opacity)
        if self._overlay is not None:
            self._overlay.set_arrow_opacity(opacity)

    @staticmethod
    def _elo_from_slider(value: int) -> int | None:
        if value >= 3200:
            return None
        return max(1320, min(3190, int(value)))

    def _realtime_elo_changed(self, value: int) -> None:
        clamped_value = max(1320, min(3200, int(value)))
        self.realtime_elo_label.setText(
            "Tối đa" if clamped_value >= 3200 else f"{clamped_value}"
        )
        self._settings.setValue("analysis/elo", clamped_value)
        if self.realtime_elo_slider.isSliderDown():
            self._elo_debounce_timer.start()
        else:
            self._elo_debounce_timer.stop()
            self._apply_realtime_elo()

    def _apply_realtime_elo(self) -> None:
        elo = self._elo_from_slider(self.realtime_elo_slider.value())
        if hasattr(self._worker, "set_analysis_elo"):
            self._worker.set_analysis_elo(elo)

    def _connect_signals(self) -> None:
        self.tabs.currentChanged.connect(self._tab_changed)
        self.settings_button.clicked.connect(self._open_settings)
        self.sync_button.clicked.connect(self._sync_game)
        self.realtime_elo_slider.valueChanged.connect(self._realtime_elo_changed)
        self.realtime_elo_slider.sliderReleased.connect(self._apply_realtime_elo)
        self._elo_debounce_timer.timeout.connect(self._apply_realtime_elo)
        self.analysis_time_combo.currentIndexChanged.connect(self._analysis_time_changed)
        self.move_count_combo.currentIndexChanged.connect(self._move_count_changed)
        self.white_opening_combo.currentIndexChanged.connect(self._opening_changed)
        self.black_opening_combo.currentIndexChanged.connect(self._opening_changed)
        self.arrow_opacity_slider.valueChanged.connect(self._arrow_opacity_changed)
        self.overlay_checkbox.toggled.connect(self._overlay_toggled)
        self.eval_bar_checkbox.toggled.connect(self._eval_bar_toggled)
        self.auto_update_checkbox.toggled.connect(self._auto_update_toggled)
        self.check_update_button.clicked.connect(self._manual_check_updates)
        self.update_details_button.clicked.connect(self._open_update_dialog)
        self.update_download_button.clicked.connect(self._download_available_update)
        self.update_dismiss_button.clicked.connect(self._dismiss_update_banner)
        self._update_timer.timeout.connect(self._maybe_auto_check_updates)
        self._update_checker.update_available.connect(self._on_update_available)
        self._update_checker.up_to_date.connect(self._on_up_to_date)
        self._update_checker.check_failed.connect(self._on_update_check_failed)

        signals = self._worker.signals
        signals.state_changed.connect(self._state_changed)
        signals.analysis_ready.connect(self._analysis_ready)
        signals.premove_ready.connect(self._premove_ready)
        signals.recognition_ready.connect(self._recognition_ready)
        signals.calibration_ready.connect(self._calibration_ready)
        signals.region_detected.connect(self._region_detected)
        signals.orientation_changed.connect(self._sync_orientation_ui)
        signals.status_changed.connect(self._status_changed)
        signals.error.connect(self._show_error)
        signals.running_changed.connect(self._running_changed)

    def _tab_changed(self, index: int) -> None:
        if index == 1:
            self.play_tab.on_tab_activated()
        self._sync_overlay()

    def _sync_game(self) -> None:
        self._best_move = None
        self.board.set_best_move(None)
        self._clear_overlay()
        if self._settings_dialog is not None and self._settings_dialog.isVisible():
            self._settings_dialog.hide()
        self._minimized_for_sync = True
        was_visible = self.isVisible() and not self.isMinimized()
        self.showMinimized()
        if was_visible:
            QTimer.singleShot(240, self._dispatch_sync_game)
        else:
            self._dispatch_sync_game()

    def _dispatch_sync_game(self) -> None:
        exclude = (
            None
            if self.isMinimized() or self._minimized_for_sync
            else self._to_physical_region(self.frameGeometry())
        )
        self._worker.sync_game(exclude_region=exclude)

    def _region_detected(self, left: int, top: int, width: int, height: int) -> None:
        self._region = ScreenRegion(left, top, width, height)
        self._settings.setValue("region/left", left)
        self._settings.setValue("region/top", top)
        self._settings.setValue("region/width", width)
        self._settings.setValue("region/height", height)
        logical_rect = self._to_logical_rect(self._region)
        if self._overlay is not None:
            self._overlay.set_board_geometry(logical_rect)
        if not self.isMinimized():
            win_phys = self._to_physical_region(self.frameGeometry())
            overlaps = not (
                win_phys.left + win_phys.width <= left
                or left + width <= win_phys.left
                or win_phys.top + win_phys.height <= top
                or top + height <= win_phys.top
            )
            if overlaps:
                self._position_next_to(logical_rect)
        self._sync_overlay()

    @staticmethod
    def _to_physical_region(rect) -> ScreenRegion:
        """Map Qt's device-independent coordinates to MSS physical pixels."""

        screens = QGuiApplication.screens()
        screen = QGuiApplication.screenAt(rect.center()) or QGuiApplication.primaryScreen()
        if screen is None:
            return ScreenRegion(rect.left(), rect.top(), rect.width(), rect.height())
        try:
            logical = screen.geometry()
            ratio = screen.devicePixelRatio()
            expected = (
                round(logical.left() * ratio),
                round(logical.top() * ratio),
                round(logical.width() * ratio),
                round(logical.height() * ratio),
            )
            with mss.mss() as capturer:
                monitors = capturer.monitors[1:]
            if not monitors:
                raise IndexError("No monitors reported by mss")
            try:
                screen_index = screens.index(screen)
            except ValueError:
                screen_index = 0
            monitor = min(
                enumerate(monitors),
                key=lambda item: (
                    abs(item[1]["left"] - expected[0])
                    + abs(item[1]["top"] - expected[1])
                    + abs(item[1]["width"] - expected[2])
                    + abs(item[1]["height"] - expected[3]),
                    abs(item[0] - screen_index),
                ),
            )[1]
            scale_x = monitor["width"] / logical.width()
            scale_y = monitor["height"] / logical.height()
            return ScreenRegion(
                monitor["left"] + round((rect.left() - logical.left()) * scale_x),
                monitor["top"] + round((rect.top() - logical.top()) * scale_y),
                max(1, round(rect.width() * scale_x)),
                max(1, round(rect.height() * scale_y)),
            )
        except (OSError, ValueError, ZeroDivisionError, IndexError):
            ratio = screen.devicePixelRatio()
            return ScreenRegion(
                round(rect.left() * ratio),
                round(rect.top() * ratio),
                max(1, round(rect.width() * ratio)),
                max(1, round(rect.height() * ratio)),
            )

    @staticmethod
    def _to_logical_rect(region: ScreenRegion) -> QRect:
        """Map physical MSS pixels back to Qt logical coordinates."""

        screens = QGuiApplication.screens()
        if not screens:
            return QRect(region.left, region.top, region.width, region.height)
        center_x = region.left + region.width // 2
        center_y = region.top + region.height // 2
        try:
            with mss.mss() as capturer:
                monitors = capturer.monitors[1:]
            if not monitors:
                raise IndexError("No monitors reported by mss")
            monitor = next(
                (
                    m
                    for m in monitors
                    if m["left"] <= center_x < m["left"] + m["width"]
                    and m["top"] <= center_y < m["top"] + m["height"]
                ),
                monitors[0],
            )
            best_screen = min(
                screens,
                key=lambda screen: (
                    abs(round(screen.geometry().left() * screen.devicePixelRatio()) - monitor["left"])
                    + abs(round(screen.geometry().top() * screen.devicePixelRatio()) - monitor["top"])
                    + abs(round(screen.geometry().width() * screen.devicePixelRatio()) - monitor["width"])
                    + abs(round(screen.geometry().height() * screen.devicePixelRatio()) - monitor["height"])
                ),
            )
            logical = best_screen.geometry()
            scale_x = logical.width() / monitor["width"]
            scale_y = logical.height() / monitor["height"]
            return QRect(
                logical.left() + round((region.left - monitor["left"]) * scale_x),
                logical.top() + round((region.top - monitor["top"]) * scale_y),
                max(1, round(region.width * scale_x)),
                max(1, round(region.height * scale_y)),
            )
        except (OSError, ValueError, ZeroDivisionError, IndexError):
            primary = QGuiApplication.primaryScreen()
            ratio = primary.devicePixelRatio() if primary else 1.0
            return QRect(
                round(region.left / ratio),
                round(region.top / ratio),
                max(1, round(region.width / ratio)),
                max(1, round(region.height / ratio)),
            )

    def _position_next_to(self, region_rect) -> None:
        screen = QGuiApplication.screenAt(region_rect.center()) or QGuiApplication.primaryScreen()
        if screen is None:
            return
        available = screen.availableGeometry()
        width = self.width()
        right_x = region_rect.right() + 14
        left_x = region_rect.left() - width - 14
        x = right_x if right_x + width <= available.right() else left_x
        x = max(available.left(), min(x, available.right() - width))
        y = max(available.top(), min(region_rect.top(), available.bottom() - self.height()))
        self.move(x, y)

    def _sync_orientation_ui(self, orientation: str) -> None:
        normalized = "black" if orientation == "black" else "white"
        self._current_orientation = normalized
        self.board.set_orientation(normalized)
        self.eval_bar.set_orientation(normalized)
        self._settings.setValue("orientation", normalized)
        self._sync_overlay()

    def _orientation(self) -> str:
        return self._current_orientation

    def _is_player_turn(self) -> bool:
        return self._position.get("turn") == self._orientation()

    def _analysis_time_changed(self) -> None:
        movetime_ms = int(
            self.analysis_time_combo.currentData() or settings.default_movetime_ms
        )
        self._settings.setValue("analysis/movetime_ms", movetime_ms)
        self._worker.set_analysis_time(movetime_ms)
        self._status_changed(
            f"Đã đặt Stockfish suy nghĩ {movetime_ms / 1000:g} giây cho mỗi vị trí"
        )

    def _move_count_changed(self) -> None:
        count = int(self.move_count_combo.currentData() or 4)
        self._settings.setValue("display/move_count", count)
        self.board.set_display_move_count(count)
        self._sync_overlay()
        self._status_changed(f"Đang hiển thị {count} phương án trên bàn cờ")

    def _state_changed(self, position: dict[str, Any]) -> None:
        self._position = position
        current_fen = position.get("fen")
        if current_fen:
            self._settings.setValue("game/fen", str(current_fen))
        self._best_move = None
        self._latest_suggestions = []
        self._latest_premove = None
        self.board.set_position(
            str(position["board_fen"]),
            last_move=position.get("last_move"),
            best_move=None,
        )
        self._sync_overlay()
        side = "Trắng" if position.get("turn") == "white" else "Đen"
        self.turn_label.setText(f"{side} đến lượt · Nước {position.get('fullmove_number', 1)}")

    def _analysis_ready(self, analysis: dict[str, Any]) -> None:
        fen_str = str(self._position.get("fen") or "")
        suggestions = validated_analysis_suggestions(fen_str, analysis)
        if suggestions is None:
            # A late Stockfish result for an older frame must never be drawn
            # over the position that is currently visible.
            return
        evaluation = analysis.get("evaluation")
        if evaluation is None and suggestions:
            evaluation = suggestions[0].get("evaluation")
        if isinstance(evaluation, dict):
            self._latest_evaluation = dict(evaluation)
            self.eval_bar.set_evaluation(evaluation)

        if self._is_player_turn():
            turn = self._position.get("turn")
            opening_key = (
                str(self.white_opening_combo.currentData() or "")
                if turn == "white"
                else str(self.black_opening_combo.currentData() or "")
            )
            if opening_key and fen_str:
                suggestions = apply_opening_preference(fen_str, suggestions, opening_key)
            self._best_move = str(suggestions[0]["move"]) if suggestions else None
            self._latest_suggestions = list(suggestions)
            self._latest_premove = None
            self.board.set_move_suggestions(suggestions)
        else:
            self._best_move = None
            self._latest_suggestions = []
        self._sync_overlay()

    def _premove_ready(self, fen: str, move: str, reason: str) -> None:
        if (
            self._running
            and not self._is_player_turn()
            and not self._position.get("game_over")
            and self._position.get("fen") == fen
        ):
            self._latest_suggestions = []
            self._latest_premove = (move, reason)
            self.board.set_premove(move, reason)
            self._sync_overlay()
            self._status_changed(reason)

    def _recognition_ready(self, result: dict[str, Any]) -> None:
        confidence = float(result.get("confidence", 0)) * 100
        status = result.get("status")
        if status in {"advanced", "reset", "resynced", "unchanged"}:
            self._minimized_for_sync = False

        if status == "advanced":
            sans = result.get("sans") or []
            move_text = " ".join(str(san) for san in sans)
            if not move_text:
                move_text = str(result.get("san") or result.get("move"))
            self._status_changed(
                f"Đã nhận {move_text} · tin cậy {confidence:.1f}%"
            )
        elif status == "reset":
            self._status_changed(
                f"Đã phát hiện ván mới và tự hiệu chỉnh · tin cậy {confidence:.1f}%"
            )
        elif status == "resynced":
            self._status_changed(
                f"Đã đồng bộ lại bàn cờ · tin cậy {confidence:.1f}%"
            )
        elif status == "desynced":
            self._status_changed(
                "Không thể nối vị trí hiện tại bằng nước hợp lệ; "
                "hãy bấm Đồng bộ ván đấu"
            )
        elif status == "unchanged":
            self._status_changed(f"Vị trí ổn định · tin cậy {confidence:.1f}%")
        elif status == "rejected":
            self._status_changed("Thay đổi hình chưa tạo thành một nước hợp lệ")
        elif status == "occluded":
            self._status_changed(
                "Không nhìn thấy đầy đủ bàn cờ; vùng đã chọn có thể đang bị che"
            )

    def _calibration_ready(self, metadata: dict[str, Any]) -> None:
        confidence = float(metadata.get("confidence", 0)) * 100
        missing = metadata.get("missing_classes") or []
        calibration_fen = metadata.get("fen")
        if calibration_fen:
            self._settings.setValue("fen", str(calibration_fen))
        calibrated_orientation = str(metadata.get("orientation") or self._orientation())
        self._sync_orientation_ui(calibrated_orientation)
        self._calibrated = True
        self._minimized_for_sync = False
        message = f"Hiệu chỉnh thành công · tự kiểm tra {confidence:.1f}%"
        if metadata.get("orientation_corrected"):
            direction = "Trắng ở dưới" if calibrated_orientation == "white" else "Đen ở dưới"
            message += f" · đã tự sửa hướng thành {direction}"
        if missing:
            message += " · chưa có mẫu: " + ", ".join(str(label) for label in missing)
        self._status_changed(message)

    def _status_changed(self, message: str) -> None:
        self.status_label.setProperty("error", False)
        self.status_label.setText(message)
        self.status_label.style().unpolish(self.status_label)
        self.status_label.style().polish(self.status_label)

    def _show_error(self, message: str) -> None:
        if self._minimized_for_sync:
            self._minimized_for_sync = False
            if self.isMinimized():
                self.showNormal()
                self.raise_()
        self.status_label.setProperty("error", True)
        self.status_label.setText(message)
        self.status_label.style().unpolish(self.status_label)
        self.status_label.style().polish(self.status_label)

    def _running_changed(self, running: bool) -> None:
        self._running = running
        if not running and not self._is_player_turn():
            self.board.set_best_move(None)
            self._clear_overlay()
        else:
            self._sync_overlay()

    def _restore_settings(self) -> None:
        orientation = str(self._settings.value("orientation", "white"))
        self._current_orientation = "black" if orientation == "black" else "white"
        self.board.set_orientation(self._orientation())
        self.eval_bar.set_orientation(self._orientation())
        saved_movetime = int(
            self._settings.value("analysis/movetime_ms", settings.default_movetime_ms)
        )
        analysis_index = self.analysis_time_combo.findData(saved_movetime)
        if analysis_index < 0:
            analysis_index = min(
                range(self.analysis_time_combo.count()),
                key=lambda index: abs(
                    int(self.analysis_time_combo.itemData(index)) - saved_movetime
                ),
            )
        self.analysis_time_combo.blockSignals(True)
        self.analysis_time_combo.setCurrentIndex(analysis_index)
        self.analysis_time_combo.blockSignals(False)
        self._worker.set_analysis_time(
            int(self.analysis_time_combo.currentData() or settings.default_movetime_ms),
            reanalyze=False,
        )

        saved_elo = max(
            1320,
            min(3200, int(self._settings.value("analysis/elo", 3200))),
        )
        self.realtime_elo_slider.blockSignals(True)
        self.realtime_elo_slider.setValue(saved_elo)
        self.realtime_elo_slider.blockSignals(False)
        self.realtime_elo_label.setText(
            "Tối đa" if saved_elo >= 3200 else f"{saved_elo}"
        )
        if hasattr(self._worker, "set_analysis_elo"):
            self._worker.set_analysis_elo(
                self._elo_from_slider(saved_elo),
                reanalyze=False,
            )

        saved_move_count = max(
            1,
            min(4, int(self._settings.value("display/move_count", 4))),
        )
        move_count_index = self.move_count_combo.findData(saved_move_count)
        self.move_count_combo.blockSignals(True)
        self.move_count_combo.setCurrentIndex(max(0, move_count_index))
        self.move_count_combo.blockSignals(False)
        self.board.set_display_move_count(saved_move_count)
        overlay_enabled = self._settings.value("display/overlay_enabled", True, type=bool)
        self.overlay_checkbox.blockSignals(True)
        self.overlay_checkbox.setChecked(bool(overlay_enabled))
        self.overlay_checkbox.blockSignals(False)
        eval_bar_enabled = self._settings.value("display/eval_bar_enabled", True, type=bool)
        self.eval_bar_checkbox.blockSignals(True)
        self.eval_bar_checkbox.setChecked(bool(eval_bar_enabled))
        self.eval_bar_checkbox.blockSignals(False)
        auto_update_enabled = self._settings.value("update/auto_check", True, type=bool)
        self.auto_update_checkbox.blockSignals(True)
        self.auto_update_checkbox.setChecked(bool(auto_update_enabled))
        self.auto_update_checkbox.blockSignals(False)
        self.eval_bar.setVisible(bool(eval_bar_enabled))
        self.play_tab.eval_bar.setVisible(bool(eval_bar_enabled))
        saved_white_open = str(self._settings.value("openings/white", "") or "")
        w_idx = max(0, self.white_opening_combo.findData(saved_white_open))
        self.white_opening_combo.blockSignals(True)
        self.white_opening_combo.setCurrentIndex(w_idx)
        self.white_opening_combo.blockSignals(False)

        saved_black_open = str(self._settings.value("openings/black", "") or "")
        b_idx = max(0, self.black_opening_combo.findData(saved_black_open))
        self.black_opening_combo.blockSignals(True)
        self.black_opening_combo.setCurrentIndex(b_idx)
        self.black_opening_combo.blockSignals(False)

        saved_opacity = max(20, min(100, int(self._settings.value("display/arrow_opacity", 90))))
        self.arrow_opacity_slider.blockSignals(True)
        self.arrow_opacity_slider.setValue(saved_opacity)
        self.arrow_opacity_slider.blockSignals(False)
        self.arrow_opacity_label.setText(f"{saved_opacity}%")
        self.board.set_arrow_opacity(saved_opacity / 100.0)
        self.play_tab.board.set_arrow_opacity(saved_opacity / 100.0)
        self.tactics_tab.board.set_arrow_opacity(saved_opacity / 100.0)
        geometry = self._settings.value("windowGeometry")
        if geometry:
            self.restoreGeometry(geometry)

        keys = ("left", "top", "width", "height")
        values = [self._settings.value(f"region/{key}") for key in keys]
        if all(value is not None for value in values):
            left, top, width, height = (int(value) for value in values)
            if width >= 160 and height >= 160:
                self._region = ScreenRegion(left, top, width, height)
                self._worker.set_region(self._region)

        saved_game_fen = str(
            self._settings.value("game/fen", self._settings.value("fen", START_FEN))
        )
        self._worker.reset_game(saved_game_fen, orientation=self._orientation())

    def _activate_from_second_launch(self) -> None:
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._settings.setValue("windowGeometry", self.saveGeometry())
        self._update_timer.stop()
        self._update_checker.close()
        if self._update_dialog is not None:
            self._update_dialog.close()
            self._update_dialog.deleteLater()
            self._update_dialog = None
        if self._settings_dialog is not None:
            self._settings_dialog.close()
            self._settings_dialog.deleteLater()
            self._settings_dialog = None
        if self._overlay is not None:
            self._overlay.close()
            self._overlay.deleteLater()
            self._overlay = None
        self.play_tab.close_worker()
        self._worker.close()
        event.accept()


STYLESHEET = """
QMainWindow, QDialog, QScrollArea, QScrollArea > QWidget > QWidget, QTabWidget::pane {
    background: #0d100c;
    color: #f2f4eb;
}
QWidget { font-family: "Segoe UI"; font-size: 13px; }
QCheckBox { color: #e8ebe2; spacing: 8px; font-size: 13px; font-weight: 600; }
QCheckBox::indicator {
    width: 16px; height: 16px; border-radius: 4px;
    border: 1px solid #4e5d31; background: #0d100c;
}
QCheckBox::indicator:checked { background: #d9ff61; border-color: #d9ff61; }
QTabWidget::pane { border: none; padding-top: 2px; }
QTabBar::tab {
    background: #171b14;
    color: #929b89;
    border: 1px solid #2a3025;
    border-radius: 8px;
    padding: 7px 14px;
    margin-right: 6px;
    font-size: 13px;
    font-weight: 600;
}
QTabBar::tab:hover { color: #e8ebe2; border-color: #4e5d31; }
QTabBar::tab:selected {
    background: #252b20;
    color: #d9ff61;
    border-color: #778e37;
}
QLabel#appTitle { font-size: 25px; font-weight: 750; color: #f6f8f0; }
QLabel#eyebrow { color: #a9ca42; font-size: 10px; font-weight: 750; letter-spacing: 1px; }
QLabel#badge {
    color: #d9ff61; background: #202619; border: 1px solid #3b4729;
    border-radius: 9px; padding: 5px 8px; font-size: 10px; font-weight: 700;
}
QFrame#card, QFrame#statusCard {
    background: #171b14; border: 1px solid #2a3025; border-radius: 11px;
}
QFrame#updateBanner {
    background: #202819; border: 1px solid #53662f; border-radius: 10px;
}
QLabel#updateBannerText { color: #e9f2c8; font-size: 12px; font-weight: 600; }
QPlainTextEdit#releaseNotes {
    background: #0d100c; color: #e8ebe2; border: 1px solid #30372b;
    border-radius: 7px; padding: 8px; font-size: 12px;
}
QLabel#muted { color: #929b89; font-size: 11px; }
QLabel#turn { color: #e7eadf; font-size: 13px; font-weight: 700; }
QLabel#statusText { color: #9ea695; font-size: 12px; }
QLabel#statusText[error="true"] { color: #ff837a; }
QLabel#helpText { color: #727b6d; font-size: 11px; }
QLineEdit, QComboBox {
    background: #0d100c; color: #e8ebe2; border: 1px solid #30372b;
    border-radius: 7px; padding: 7px 10px; font-size: 13px; selection-background-color: #536329;
}
QLineEdit:focus, QComboBox:focus { border-color: #778e37; }
QComboBox QAbstractItemView { background: #171b14; color: #e8ebe2; selection-background-color: #394426; }
QListWidget {
    background: #0d100c; color: #e8ebe2; border: 1px solid #30372b;
    border-radius: 7px; padding: 3px; font-size: 12px;
}
QListWidget::item { padding: 4px 6px; border-radius: 4px; }
QListWidget::item:selected { background: #303925; color: #d9ff61; }
QListWidget#motifList {
    background: #0d100c; border: 1px solid #2a3025;
    border-radius: 10px; padding: 6px; font-size: 14px;
}
QListWidget#motifList::item {
    background: #171c13; color: #e8ebe2;
    border: 1px solid #353f2c; border-radius: 9px;
    padding: 10px 12px; margin: 3px 2px;
    font-size: 14px; font-weight: 600;
}
QListWidget#motifList::item:hover {
    background: #283320; color: #ffffff;
    border: 1px solid #a9ca42;
}
QListWidget#motifList::item:selected {
    background: #303925; color: #d9ff61;
    border: 1px solid #d9ff61;
}
QPushButton {
    background: #252b20; color: #e9ece3; border: 1px solid #363e30;
    border-radius: 8px; padding: 8px 10px; font-size: 13px; font-weight: 600;
}
QPushButton:hover { border-color: #778e37; background: #2b3225; }
QPushButton:checked { background: #303925; color: #d9ff61; border-color: #778e37; }
QPushButton:disabled { color: #697064; background: #191c17; border-color: #282d24; }
QPushButton#primaryButton { background: #303925; border-color: #4e5d31; }
QPushButton#bannerButton {
    background: #2a3322; color: #e8ebe2; border: 1px solid #4e5d31;
    border-radius: 7px; padding: 5px 9px; font-size: 12px; font-weight: 600;
}
QPushButton#bannerCloseButton {
    background: transparent; color: #929b89; border: none;
    border-radius: 6px; padding: 0px; font-size: 12px; font-weight: 700;
}
QPushButton#bannerCloseButton:hover { background: #2b3421; color: #f2f4eb; }
QPushButton#navButton {
    background: #242422; color: #dcdad5; border: 1px solid #353532;
    border-radius: 7px; padding: 4px 0px; font-size: 16px; font-weight: 700;
}
QPushButton#navButton:hover { background: #30302d; border-color: #5b6e35; }
QPushButton#navButton:checked { background: #303925; color: #d9ff61; border-color: #778e37; }
QPushButton#navButton:disabled { color: #595954; background: #191917; border-color: #252522; }
QPushButton#settingsButton {
    background: #202619; color: #d9ff61; border: 1px solid #3b4729;
    border-radius: 10px; padding: 0px; font-size: 17px; font-weight: 700;
}
QPushButton#settingsButton:hover { background: #2b3421; border-color: #778e37; }
QPushButton#accentButton { background: #d9ff61; color: #12150d; border-color: #d9ff61; }
QPushButton#accentButton:hover { background: #e4ff84; border-color: #e4ff84; }
QPushButton#accentButton:disabled { background: #2f332d; color: #7d8578; border-color: #3f453c; }
QPushButton#accentButton[running="true"] { background: #452623; color: #ffc5bf; border-color: #71403a; }
QPushButton#accentButton[wrong="true"] { background: #b8332a; color: #ffffff; border-color: #e04f44; }
QPushButton#accentButton[wrong="true"]:hover { background: #cf3d33; border-color: #ff6b61; }
QScrollBar:vertical { background: #0d100c; width: 7px; }
QScrollBar::handle:vertical { background: #333b2e; border-radius: 3px; min-height: 30px; }
QSlider::groove:horizontal {
    height: 4px;
    background: #2a3025;
    border-radius: 2px;
}
QSlider::sub-page:horizontal {
    background: #a9ca42;
    border-radius: 2px;
}
QSlider::handle:horizontal {
    width: 14px;
    margin: -5px 0;
    background: #d9ff61;
    border: 1px solid #d9ff61;
    border-radius: 7px;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
"""


def run() -> int:
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    app.setApplicationName("duckchess")
    app.setOrganizationName("duckchess")
    logo_path = _resolve_logo_path()
    if logo_path is not None:
        app.setWindowIcon(QIcon(str(logo_path)))
    app.setFont(QFont("Segoe UI", 10))
    instance_guard = SingleInstanceGuard()
    if not instance_guard.acquire():
        return 0
    window = DesktopMainWindow()
    instance_guard.activation_requested.connect(window._activate_from_second_launch)
    # QApplication must retain these objects for the full event loop.
    app._instance_guard = instance_guard  # type: ignore[attr-defined]
    app._main_window = window  # type: ignore[attr-defined]
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(run())

