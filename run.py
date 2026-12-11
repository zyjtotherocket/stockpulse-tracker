"""Entry point for running StockPulse locally (foreground or silent background)."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

import uvicorn

from app.config import AppSettings, DATA_DIR

PID_FILE = DATA_DIR / "tracker.pid"
LOG_FILE = DATA_DIR / "tracker.log"


def setup_logging() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
    ]
    # Only attach StreamHandler if stdout is available (pythonw.exe sets sys.stdout = None)
    if sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


def main() -> None:
    setup_logging()
    settings = AppSettings.from_env()
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")

    logging.info(
        "Starting StockPulse on http://%s:%s (refresh <= %ss)",
        settings.host,
        settings.port,
        settings.price_refresh_seconds,
    )

    try:
        uvicorn.run(
            "app.main:app",
            host=settings.host,
            port=settings.port,
            log_config=None,
            access_log=False,
        )
    finally:
        try:
            if PID_FILE.exists() and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
                PID_FILE.unlink()
        except Exception:
            pass


if __name__ == "__main__":
    main()
