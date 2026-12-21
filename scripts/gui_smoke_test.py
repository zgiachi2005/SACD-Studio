"""Headless GUI startup smoke test — verifies SacdBuilderApp builds and switches all views without crashing."""

import os
import sys
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def main() -> int:
    # Avoid slow external drive/network probes during startup smoke test
    with patch("sacd_studio.services.disc_burner.list_optical_drives", return_value=[]):
        from sacd_studio.ui.main_window import SacdBuilderApp

        app = SacdBuilderApp()
        try:
            app.withdraw()
            app.update_idletasks()
            for view_name in ("create", "extract", "inspect", "batch", "transcode", "burn", "library"):
                app._show_view(view_name)
                app.update_idletasks()
            # Exercise Basic <-> Expert mode switches cleanly
            app._set_ui_mode("basic", persist=False)
            app.update_idletasks()
            app._set_ui_mode("expert", persist=False)
            app.update_idletasks()
            print("GUI SMOKE TEST PASSED: all 7 views initialized and toggled cleanly.")
        finally:
            try:
                app._on_close()
            except Exception:
                try:
                    app.destroy()
                except Exception:
                    pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
