from __future__ import annotations

import os
from dataclasses import dataclass

from scanhead import __version__ as PACKAGE_VERSION


@dataclass(frozen=True)
class Settings:
    scanner_ip: str
    scanner_port: int = 50536
    app_port: int = 8080
    psi_interval_ms: int = 500
    mediamtx_whep_port: int = 8889
    mediamtx_hls_port: int = 8888
    mediamtx_rtsp_port: int = 8554
    command_timeout_s: float = 8.0
    glt_timeout_s: float = 15.0
    app_version: str = PACKAGE_VERSION
    log_level: str = "INFO"


_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


def _log_level(raw: str | None) -> str:
    level = (raw or "INFO").strip().upper()
    if level not in _LOG_LEVELS:
        return "INFO"
    return level


def load_settings() -> Settings:
    ip = os.environ.get("SCANNER_IP", "").strip()
    if not ip:
        raise RuntimeError("SCANNER_IP is required")
    return Settings(
        scanner_ip=ip,
        scanner_port=int(os.environ.get("SCANNER_PORT", "50536")),
        app_port=int(os.environ.get("APP_PORT", "8080")),
        psi_interval_ms=int(os.environ.get("PSI_INTERVAL_MS", "500")),
        mediamtx_whep_port=int(os.environ.get("MEDIAMTX_WHEP_PORT", "8889")),
        mediamtx_hls_port=int(os.environ.get("MEDIAMTX_HLS_PORT", "8888")),
        mediamtx_rtsp_port=int(os.environ.get("MEDIAMTX_RTSP_PORT", "8554")),
        command_timeout_s=float(os.environ.get("COMMAND_TIMEOUT_S", "8")),
        glt_timeout_s=float(os.environ.get("GLT_TIMEOUT_S", "15")),
        app_version=os.environ.get("SCANHEAD_VERSION", "").strip() or PACKAGE_VERSION,
        log_level=_log_level(os.environ.get("LOG_LEVEL")),
    )
