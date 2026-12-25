"""Finish CLI setup after dependency/FFmpeg installation."""

import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from config_store import ConfigError, ConfigStore
from i18n import DEFAULT_LANGUAGE, translate
from process_utils import console_python
from scripts.install_rust import configure_rust


def main():
    language = DEFAULT_LANGUAGE
    try:
        store = ConfigStore()
        config = store.load()
        language = config["language"]
        native_bin = BASE_DIR / "native" / "bin" / (
            "chzzk-native.exe" if sys.platform == "win32" else "chzzk-native"
        )
        if native_bin.is_file():
            (BASE_DIR / "native" / ".disabled").unlink(missing_ok=True)
        else:
            configure_rust(language, root=BASE_DIR)
        return subprocess.call(
            [console_python(), str(BASE_DIR / "settings.py")], cwd=BASE_DIR
        )
    except (ConfigError, OSError, subprocess.SubprocessError) as error:
        print(translate(language, "gui.install_failed", error=error), file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
