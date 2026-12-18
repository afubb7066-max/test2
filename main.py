#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
HF Downloader v2 — entry point.

  python main.py            (or double-click run_windows.bat)
"""

import os
import sys

# fix #26: Xet is never used — plain GET+Range is enough and faster to resume
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

# make "hfd" importable when launched from any directory
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def main() -> int:
    from hfd import config, i18n
    cfg = config.load()
    i18n.set_language(cfg.get("language", "fa"))

    from PySide6.QtWidgets import QApplication
    from hfd.ui.theme import apply_theme

    app = QApplication(sys.argv)
    app.setApplicationName("HFDownloader")
    app.setApplicationDisplayName("")
    apply_theme(app, cfg.get("language", "fa"))

    # log to file (professional feature #10)
    try:
        import logging
        from logging.handlers import RotatingFileHandler
        from hfd import config as _c
        log_dir = _c.logs_dir()
        os.makedirs(log_dir, exist_ok=True)
        fh = RotatingFileHandler(os.path.join(log_dir, "hfd.log"),
                                 maxBytes=2 * 1024 * 1024, backupCount=3,
                                 encoding="utf-8")
        logging.basicConfig(level=logging.INFO, handlers=[fh],
                            format="%(asctime)s %(levelname)s %(message)s")
    except Exception:
        pass

    from hfd.ui.main_window import MainWindow
    win = MainWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
