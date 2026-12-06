from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from app import __version__


SOURCE_BACKEND_DIR = Path(__file__).resolve().parents[1]
SOURCE_PROJECT_DIR = SOURCE_BACKEND_DIR.parent
FROZEN = bool(getattr(sys, "frozen", False))
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", SOURCE_PROJECT_DIR)).resolve()
PROJECT_DIR = Path(sys.executable).resolve().parent if FROZEN else SOURCE_PROJECT_DIR
BACKEND_DIR = PROJECT_DIR if FROZEN else SOURCE_BACKEND_DIR
APP_DATA_DIR = (
    Path(os.getenv("LOCALAPPDATA", Path.home() / ".chessai")) / "ChessAI"
    if FROZEN
    else SOURCE_BACKEND_DIR / "data"
)


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables prefixed with CHESSAI_."""

    model_config = SettingsConfigDict(
        env_prefix="CHESSAI_",
        env_file=PROJECT_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "ChessAI"
    app_version: str = __version__
    update_check_enabled: bool = True
    update_repo: str = "duckconvitt/duckchess"
    update_check_timeout_sec: float = Field(default=6.0, ge=1.0, le=30.0)
    host: str = "127.0.0.1"
    port: int = 8000
    log_level: str = "INFO"
    stockfish_path: Path | None = None
    stockfish_threads: int = Field(default=2, ge=1, le=32)
    stockfish_hash_mb: int = Field(default=256, ge=16, le=4096)
    default_movetime_ms: int = Field(default=180, ge=25, le=10_000)
    default_multipv: int = Field(default=4, ge=1, le=10)
    stable_frames: int = Field(default=2, ge=1, le=10)
    stable_threshold: float = Field(default=1.8, ge=0.1, le=30)
    min_recognition_confidence: float = Field(default=0.65, ge=0, le=1)
    calibration_path: Path = APP_DATA_DIR / "calibration" / "default.npz"

    def resolve_stockfish(self) -> Path | None:
        candidates: list[Path] = []
        if self.stockfish_path:
            candidates.append(self.stockfish_path.expanduser())

        env_path = os.getenv("STOCKFISH_EXECUTABLE")
        if env_path:
            candidates.append(Path(env_path).expanduser())

        for bundled_dir in {
            PROJECT_DIR / "tools" / "stockfish",
            BUNDLE_DIR / "tools" / "stockfish",
        }:
            if bundled_dir.exists():
                candidates.extend(bundled_dir.rglob("stockfish*.exe"))
                candidates.extend(
                    path
                    for path in bundled_dir.rglob("stockfish*")
                    if path.is_file() and not path.suffix
                )

        system_binary = shutil.which("stockfish")
        if system_binary:
            candidates.append(Path(system_binary))

        for candidate in candidates:
            resolved = candidate.resolve()
            if resolved.is_file():
                return resolved
        return None


settings = Settings()

