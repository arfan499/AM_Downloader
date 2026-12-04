import socket
import time
import tkinter as tk
import unittest
from pathlib import Path
from tests.support import ServerTestCase
from amdownloader.app import update as update_mod
from amdownloader.app.controller import DownloadController
from amdownloader.app.events import EventBus
from amdownloader.app.settings import Settings
from amdownloader.ui.main_window import MainWindow
from amdownloader.ui.settings_dialog import SettingsDialog

def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

class MainWindowTests(ServerTestCase):
    def setUp(self):
        super().setUp()
        self._orig_check = update_mod.check
        update_mod.check = lambda timeout=10.0: None
        self.addCleanup(setattr, update_mod, "check", self._orig_check)
        self.server = self.serve(size=2 * 1024 * 1024)
        self.settings = Settings(
            default_folder=str(self.tmp / "downloads"),
            max_conns=6,
            max_concurrent=2,
            theme="light",
            clipboard_monitor=False,
            start_with_windows=False,
            close_to_tray=True,
            browser_api=True,
            api_port=free_port(),
            api_token="test-token-1234"
        )
        self.bus = EventBus()
        self.controller = DownloadController(bus=self.bus, settings=self.settings, db_path=self.tmp / "state.db")
        self.controller.start()
        self.root = tk.Tk()
        self.root.withdraw()
        self.window = MainWindow(self.root, self.controller, self.settings)
        self.addCleanup(self._teardown)

    def _teardown(self):
        try:
            self.window.close()
        except Exception:
            pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass
        self.controller.close(timeout=5.0)
        self.bus.close()

    def pump_until_state(self, wanted, seconds=25.0):
        deadline = time.time() + seconds
        while time.time() < deadline:
            self.root.update()
            self.window.pump.pump_once()
            time.sleep(0.02)
            rows = self.window.tree.get_children()
            for row in rows:
                values = self.window.tree.item(row, "values")
                state = str(values[6]).lower()
                if state == wanted:
                    return values
        return None

    def test_window_shows_and_completes_a_download(self):
        self.controller.add(self.server.url("/file.bin"))
        values = self.pump_until_state("complete")
        self.assertIsNotNone(values, f"Expected download to reach 'complete' state. Tree contents: {self.window.tree.get_children()}")
        self.assertEqual(len(self.window.tree.get_children()), 1)
        downloaded = self.tmp / "downloads" / "file.bin"
        self.assertTrue(downloaded.exists())
        self.assertEqual(downloaded.stat().st_size, 2 * 1024 * 1024)

    def test_browser_api_is_served_by_the_window(self):
        self.assertIsNotNone(self.window._api)
        self.assertTrue(self.window._api.running)
        self.assertEqual(self.window._api.port, self.settings.api_port)

    def test_settings_dialog_round_trips(self):
        dialog = SettingsDialog(self.root, self.settings)
        dialog._folder_var.set(str(self.tmp / "other"))
        dialog._conns_var.set("12")
        dialog._concurrent_var.set("4")
        dialog._theme_var.set("Dark")
        dialog._on_ok()
        self.assertIsNotNone(dialog.result)
        self.assertEqual(dialog.result.max_conns, 12)
        self.assertEqual(dialog.result.max_concurrent, 4)
        self.assertEqual(dialog.result.theme, "dark")
        self.assertEqual(dialog.result.api_token, "test-token-1234")

    def test_close_releases_the_api_port(self):
        port = self.settings.api_port
        self.window.close()
        # A connect attempt is the honest check: Windows SO_REUSEADDR can bind an in-use port
        # and would make a bind-based assertion pass while the listener is still alive.
        probe = socket.socket()
        probe.settimeout(1.0)
        try:
            self.assertNotEqual(probe.connect_ex(("127.0.0.1", port)), 0,
                                "the browser API port is still accepting connections")
        finally:
            probe.close()

    def test_referer_reaches_the_server(self):
        self.controller.add(self.server.url("/file.bin"), filename="ref.bin",
                            referer="https://example.com/page")
        values = self.pump_until_state("complete")
        self.assertIsNotNone(values, "download did not complete")
        headers = [entry.headers.get("Referer") for entry in self.server.request_log]
        self.assertIn("https://example.com/page", headers,
                      f"no Referer reached the server; saw {headers}")


    def test_browser_api_referer_reaches_the_server(self):
        import json
        import urllib.request

        api = self.window._api
        payload = json.dumps({
            "url": self.server.url("/file.bin"),
            "filename": "api-ref.bin",
            "referer": "https://example.com/from-api",
        }).encode()
        request = urllib.request.Request(
            api.base_url + "/add", data=payload, method="POST",
            headers={"Content-Type": "application/json",
                     "X-AMDL-Token": self.settings.api_token})
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 200)
        values = self.pump_until_state("complete")
        self.assertIsNotNone(values, "download did not complete")
        headers = [entry.headers.get("Referer") for entry in self.server.request_log]
        self.assertIn("https://example.com/from-api", headers,
                      f"the API referer did not reach the server; saw {headers}")


if __name__ == "__main__":
    unittest.main()