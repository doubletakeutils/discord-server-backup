#!/usr/bin/env python3
"""Windows GUI entry point for dbk.

Double-clickable from source (``pythonw gui.py``) and the entry script used by
``build-gui.ps1`` when producing the redistributable executable.
"""

from __future__ import annotations

import ctypes
import sys
import traceback

APP_ID = "dbk.DiscordServerBackupTool"


def _enable_dpi_awareness() -> None:
    """Crisp text on high-DPI screens; older Windows lacks shcore."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def _set_app_identity() -> None:
    """Give the window its own taskbar group instead of python.exe's."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except Exception:
        pass


def main() -> int:
    _enable_dpi_awareness()
    _set_app_identity()

    from dbk import appdata
    from dbk.util import setup_logging

    log_file = appdata.log_dir() / "ui.log"
    log = setup_logging(verbose=False, log_file=log_file)

    try:
        from dbk.gui import App

        app = App()
        icon = appdata.resource_path("assets/app.ico")
        if icon.is_file():
            try:
                app.iconbitmap(default=str(icon))
            except Exception:  # pragma: no cover - icon is cosmetic
                pass
        app.mainloop()
        return 0
    except Exception:  # noqa: BLE001 - last resort for a windowless build
        log.exception("the UI failed to start")
        last_line = traceback.format_exc().strip().splitlines()[-1]
        try:
            from tkinter import messagebox

            messagebox.showerror(
                appdata.APP_TITLE,
                "The app hit an unexpected error and has to close.\n\n"
                f"{last_line[:400]}\n\nFull traceback:\n{log_file}",
            )
        except Exception:  # pragma: no cover
            pass
        return 1


if __name__ == "__main__":
    sys.exit(main())
