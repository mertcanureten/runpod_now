"""Native cross-platform Desktop Application runtime & OS shortcut/bundle installer.

Runs the runpod_now UI inside a dedicated native desktop window:
- macOS  : Native Cocoa NSWindow + WKWebView (via pywebview) + `~/Applications/runpod_now.app` bundle
- Windows: Native Win32 + Microsoft Edge WebView2 (via pywebview) + consoleless `pythonw.exe` shortcut
- Fallback: Chromeless `--app=...` desktop window via Edge/Chrome/Brave if WebView runtime is absent
"""

from __future__ import annotations

import os
import platform
import plistlib
import shlex
import shutil
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Callable

from runpod_now.ui.server import DashboardController, create_http_server


class DesktopBridge:
    """JS-accessible native desktop helpers exposed as `window.pywebview.api`."""

    def open_external(self, url: str) -> bool:
        clean = (url or "").strip()
        if clean.startswith(("https://", "http://")):
            return webbrowser.open(clean)
        return False


def _safe_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def find_chromeless_browser(
    system_name: str | None = None,
    path_exists: Callable[[Path], bool] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> Path | None:
    """Locate a Chromium-based browser capable of `--app=<url>` chromeless window fallback."""
    exists = path_exists or _safe_exists
    os_name = (system_name or platform.system()).lower()
    candidates: list[Path] = []

    if os_name == "darwin":
        candidates.extend(
            [
                Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
                Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            ]
        )
        names = ("google-chrome", "chromium", "brave")
    elif os_name == "windows":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pfx86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local = os.environ.get("LOCALAPPDATA", "")
        candidates.extend(
            [
                Path(pfx86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
            ]
        )
        if local:
            candidates.append(Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe")
        names = ("msedge", "chrome")
    else:
        names = ("google-chrome", "chromium", "chromium-browser", "brave-browser")

    for c in candidates:
        if exists(c):
            return c
    for name in names:
        found = which_fn(name)
        if found:
            return Path(found)
    return None


def launch_desktop_app(
    *,
    config_path: Path | None = None,
    width: int = 1380,
    height: int = 880,
    title: str = "runpod_now",
) -> None:
    """Start local controller server on an ephemeral port and open a native OS desktop window."""
    controller = DashboardController(config_path=config_path)
    server = create_http_server(controller, host="127.0.0.1", port=0)
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}"

    server_thread = threading.Thread(
        target=server.serve_forever,
        name="runpod-now-desktop-http",
        daemon=True,
    )
    server_thread.start()
    controller.append_log(f"Masaüstü uygulaması başlatıldı ({url})")

    try:
        try:
            import webview  # type: ignore[import-untyped]

            window = webview.create_window(
                title=title,
                url=url,
                width=width,
                height=height,
                min_size=(940, 640),
                background_color="#000000",
                text_select=True,
                js_api=DesktopBridge(),
            )

            def on_closing() -> bool:
                ov = controller.get_overview(reconcile_remote=False)
                job = ov.get("job") or {}
                if job.get("running") and job.get("name") in ("session-down", "session-sync", "auto-checkpoint"):
                    controller.append_log("UYARI: Save yedeklemesi sürerken pencere kapatılmamalıdır.")
                    return False
                return True

            window.events.closing += on_closing
            webview.start(private_mode=False)
            return
        except ImportError:
            pass

        # Fallback: Chromeless standalone browser window (`--app=...`)
        browser_exe = find_chromeless_browser()
        if browser_exe is not None:
            proc = subprocess.Popen(
                [
                    str(browser_exe),
                    f"--app={url}",
                    f"--window-size={width},{height}",
                ]
            )
            proc.wait()
        else:
            webbrowser.open(url)
            server_thread.join()
    except KeyboardInterrupt:
        pass
    finally:
        controller.stop()
        server.shutdown()
        server.server_close()


def install_desktop_launcher(
    *,
    target_dir: Path | None = None,
    python_executable: Path | None = None,
    system_name: str | None = None,
) -> Path:
    """Create a native double-clickable desktop application bundle/shortcut for macOS or Windows."""
    os_name = (system_name or platform.system()).lower()
    py_exe = python_executable or Path(sys.executable).resolve()

    if os_name == "darwin":
        from runpod_now import __version__
        from runpod_now.icons import write_icns

        apps_dir = target_dir or (Path.home() / "Applications")
        app_bundle = apps_dir / "runpod_now.app"
        contents_dir = app_bundle / "Contents"
        macos_dir = contents_dir / "MacOS"
        resources_dir = contents_dir / "Resources"
        macos_dir.mkdir(parents=True, exist_ok=True)
        resources_dir.mkdir(parents=True, exist_ok=True)

        icon_name = "icon.icns"
        try:
            write_icns(resources_dir / icon_name)
        except Exception:
            icon_name = ""

        info_plist = {
            "CFBundleName": "runpod_now",
            "CFBundleDisplayName": "runpod_now",
            "CFBundleIdentifier": "com.runpodnow.desktop",
            "CFBundleVersion": __version__,
            "CFBundleShortVersionString": __version__,
            "CFBundlePackageType": "APPL",
            "CFBundleExecutable": "runpod_now_launcher",
            "LSMinimumSystemVersion": "12.0",
            "NSHighResolutionCapable": True,
        }
        if icon_name:
            info_plist["CFBundleIconFile"] = icon_name
        with (contents_dir / "Info.plist").open("wb") as fp:
            plistlib.dump(info_plist, fp)

        quoted_py = shlex.quote(str(py_exe))
        project_cwd = shlex.quote(str(Path.cwd()))
        launcher_script = (
            "#!/usr/bin/env bash\n"
            "export PATH=\"/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH\"\n"
            f"cd {project_cwd} 2>/dev/null || cd \"$HOME\"\n"
            f"exec {quoted_py} -m runpod_now.desktop\n"
        )
        launcher_path = macos_dir / "runpod_now_launcher"
        launcher_path.write_text(launcher_script, encoding="utf-8")
        os.chmod(launcher_path, 0o755)
        return app_bundle

    if os_name == "windows":
        from runpod_now.config import default_data_dir
        from runpod_now.icons import write_ico

        try:
            write_ico(default_data_dir() / "icons" / "runpod_now.ico")
        except Exception:
            pass
        dest_dir = target_dir or (Path.home() / "Desktop")
        dest_dir.mkdir(parents=True, exist_ok=True)
        pythonw = py_exe.with_name("pythonw.exe")
        runner = pythonw if pythonw.exists() else py_exe
        vbs_path = dest_dir / "runpod_now.vbs"
        escaped_runner = str(runner).replace('"', '""')
        vbs_content = (
            'Set WshShell = CreateObject("WScript.Shell")\r\n'
            f'WshShell.Run """{escaped_runner}"" -m runpod_now.desktop", 0, False\r\n'
        )
        vbs_path.write_text(vbs_content, encoding="utf-8")
        return vbs_path

    # Linux `.desktop` entry
    dest_dir = target_dir or (Path.home() / ".local" / "share" / "applications")
    dest_dir.mkdir(parents=True, exist_ok=True)
    desktop_file = dest_dir / "runpod-now.desktop"
    desktop_file.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=runpod_now\n"
        "Comment=Personal Cloud Gaming Rig Launcher\n"
        f"Exec={shlex.quote(str(py_exe))} -m runpod_now.desktop\n"
        "Terminal=false\n"
        "Categories=Game;\n",
        encoding="utf-8",
    )
    os.chmod(desktop_file, 0o755)
    return desktop_file


def main() -> None:
    launch_desktop_app()


if __name__ == "__main__":
    main()
