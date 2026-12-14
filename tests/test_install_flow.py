"""Optional Rust setup must directly launch CLI settings."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from scripts import finish_install


class FinishInstallTests(unittest.TestCase):
    def test_optional_rust_outcome_launches_cli_settings_directly(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                events = []
                store = SimpleNamespace(load=lambda: {"language": "en"})

                def configure(language, *, root, events=events, enabled=enabled):
                    self.assertEqual(language, "en")
                    self.assertEqual(root, finish_install.BASE_DIR)
                    events.append("rust")
                    return enabled

                with patch.object(finish_install, "ConfigStore", return_value=store), \
                        patch.object(finish_install, "configure_rust", side_effect=configure), \
                        patch("builtins.input", side_effect=AssertionError("should not prompt for GUI/CLI")), \
                        patch("builtins.print"), \
                        patch.object(finish_install, "console_python", return_value="python"), \
                        patch.object(finish_install.subprocess, "call", return_value=0) as launch:
                    self.assertEqual(finish_install.main(), 0)
                self.assertEqual(events, ["rust"])
                self.assertEqual(
                    launch.call_args.args[0],
                    ["python", str(finish_install.BASE_DIR / "settings.py")],
                )

    def test_settings_launch_failure_returns_error_code(self):
        store = SimpleNamespace(load=lambda: {"language": "en"})
        with patch.object(finish_install, "ConfigStore", return_value=store), \
                patch.object(finish_install, "configure_rust", return_value=False), \
                patch("builtins.print"), \
                patch.object(finish_install, "console_python", return_value="python"), \
                patch.object(finish_install.subprocess, "call", side_effect=OSError("fixture")):
            self.assertEqual(finish_install.main(), 1)


if __name__ == "__main__":
    unittest.main()
