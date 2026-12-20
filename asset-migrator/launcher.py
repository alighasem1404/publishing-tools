"""Starts Asset Migrator in its own window and stops it when the window closes."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

HERE = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
FROZEN = getattr(sys, "frozen", False)


def data_folder() -> Path:
    """Settings and results live outside the program, so updates keep them."""
    if not FROZEN:
        return Path(__file__).parent
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local/share")
    folder = Path(base) / "Asset Migrator"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def app_browser() -> str | None:
    """Edge or Chrome, which can show a page as a plain app window."""
    places = [os.environ.get(v, "") for v in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
    for tail in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe"):
        for place in filter(None, places):
            if (Path(place) / tail).is_file():
                return str(Path(place) / tail)
    return shutil.which("google-chrome") or shutil.which("chromium")


def close_splash() -> None:
    try:
        import pyi_splash  # exists only in the packaged program

        pyi_splash.close()
    except ImportError:
        pass


def open_window(port: int, data: Path) -> None:
    url = f"http://127.0.0.1:{port}"
    for _ in range(240):
        try:
            if urllib.request.urlopen(f"{url}/_stcore/health", timeout=1).status == 200:
                break
        except OSError:
            time.sleep(0.25)
    close_splash()
    browser = app_browser()
    if browser:
        # A separate profile makes the browser process last as long as the window.
        started = time.monotonic()
        subprocess.run([browser, f"--app={url}", f"--user-data-dir={data / 'window'}", "--no-first-run",
                        "--no-default-browser-check", "--window-size=980,900"], check=False)
        # When the app is already open, this browser hands its window to the one
        # that is running and ends at once, so ask who is still connected.
        wait_until_unused(60 if time.monotonic() - started < 10 else 5)
    else:
        webbrowser.open(url)
        wait_until_unused()
    os._exit(0)


def wait_until_unused(seconds: int = 60) -> None:
    """Return once no page has been connected for this long."""
    from streamlit import runtime

    idle = 0
    while idle < seconds:
        time.sleep(1)
        idle = 0 if runtime.exists() and runtime.get_instance()._session_mgr.num_active_sessions() else idle + 1


def main() -> None:
    data = data_folder()
    if sys.stdout is None or sys.stderr is None:  # packaged programs have no console
        sys.stdout = sys.stderr = open(data / "log.txt", "w", encoding="utf-8", buffering=1)
    os.environ.setdefault("ASSET_MIGRATOR_CONFIG", str(data / "config.yaml"))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    from streamlit.web import bootstrap

    options = {"server_address": "127.0.0.1", "server_port": port, "server_headless": True,
               "server_fileWatcherType": "none", "server_maxUploadSize": 1000, "browser_gatherUsageStats": False,
               "client_toolbarMode": "minimal", "global_developmentMode": False}
    bootstrap.load_config_options(flag_options=options)
    threading.Thread(target=open_window, args=(port, data), daemon=True).start()
    bootstrap.run(str(HERE / "app.py"), False, [], options)


if __name__ == "__main__":
    main()
