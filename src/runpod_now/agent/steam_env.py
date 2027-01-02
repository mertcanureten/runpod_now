"""Steam/Proton environment preparation for unprivileged containers (stdlib-only).

RunPod containers run with Docker's default seccomp profile, which blocks unprivileged user
namespaces. Three parts of Steam need them, and all three must be handled for a game to start:

1. The Steam client itself. Since November 2026 the supported client is the 64-bit `steamrt64`
   build, started by `srt-client-container` inside a pressure-vessel (bubblewrap) container.
2. `steamwebhelper`, which draws every piece of Steam UI (login, library, install dialogs).
3. Compatibility tools: Proton and the `SteamLinuxRuntime_*` depots used by native games.

Valve's scripts honour `STEAM_RUNTIME_STEAMRT` as a runtime override, so (1) and (2) are solved with
a small mirror of the real runtime whose entry points run the command directly. For (3) the image
ships its own Proton tool that needs no container runtime, and the entry points of any runtime depot
Steam downloads later are replaced in the same way.
"""

from __future__ import annotations

import os
import re
import subprocess
import urllib.request
from pathlib import Path
from typing import Callable, Iterable

COMPAT_TOOL_NAME = "runpod-proton"
SHIM_MARKER = "runpod_now no-namespace entry point"
TOOLS_SUBDIR = Path("pressure-vessel/libexec/steam-runtime-tools-0")

# Native Linux titles whose Windows build is rejected by their own anti-cheat under Proton.
PREFER_NATIVE_APP_IDS = frozenset({730, 570, 440})

# Xvfb has no NVIDIA GLX. Zink translates OpenGL to the NVIDIA Vulkan driver instead of llvmpipe.
OPENGL_ON_VULKAN_ENV = {
    "LIBGL_KOPPER_DRI2": "1",
    "MESA_LOADER_DRIVER_OVERRIDE": "zink",
    "GALLIUM_DRIVER": "zink",
    "__GLX_VENDOR_LIBRARY_NAME": "mesa",
}


# --------------------------------------------------------------------------------------
# Minimal VDF (Valve KeyValues) text support
# --------------------------------------------------------------------------------------

_VDF_TOKEN = re.compile(r'"((?:\\.|[^"\\])*)"|([{}])|//[^\n]*|([^\s"{}]+)')


def _vdf_unescape(text: str) -> str:
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), text)


def _vdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")


def vdf_loads(text: str) -> dict:
    """Parse a text VDF document into nested dicts (later duplicates merge into earlier blocks)."""
    root: dict = {}
    stack = [root]
    key: str | None = None
    for match in _VDF_TOKEN.finditer(text):
        quoted, brace, bare = match.groups()
        if brace == "{":
            if key is None:
                raise ValueError("VDF block without a key")
            child = stack[-1].get(key)
            if not isinstance(child, dict):
                child = {}
                stack[-1][key] = child
            stack.append(child)
            key = None
        elif brace == "}":
            if len(stack) == 1:
                raise ValueError("Unbalanced VDF closing brace")
            stack.pop()
            key = None
        else:
            if quoted is None and bare is None:
                continue  # comment
            value = _vdf_unescape(quoted) if quoted is not None else bare
            if key is None:
                key = value
            else:
                stack[-1][key] = value
                key = None
    if len(stack) != 1:
        raise ValueError("Unterminated VDF block")
    return root


def vdf_dumps(data: dict, indent: int = 0) -> str:
    pad = "\t" * indent
    out: list[str] = []
    for key, value in data.items():
        if isinstance(value, dict):
            out.append(f'{pad}"{_vdf_escape(str(key))}"\n{pad}{{\n{vdf_dumps(value, indent + 1)}{pad}}}\n')
        else:
            out.append(f'{pad}"{_vdf_escape(str(key))}"\t\t"{_vdf_escape(str(value))}"\n')
    return "".join(out)


def vdf_child(node: dict, name: str, *, create: bool = False) -> dict | None:
    """Case-insensitive lookup of a nested block (Steam is inconsistent about `Valve`/`valve`)."""
    for key, value in node.items():
        if key.lower() == name.lower() and isinstance(value, dict):
            return value
    if not create:
        return None
    child: dict = {}
    node[name] = child
    return child


def vdf_value(node: dict, name: str, default: str = "") -> str:
    for key, value in node.items():
        if key.lower() == name.lower() and not isinstance(value, dict):
            return str(value)
    return default


def read_vdf(path: Path) -> dict:
    try:
        return vdf_loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}


def _write_atomic(path: Path, text: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".rn-tmp")
    tmp.write_text(text, encoding="utf-8")
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


# --------------------------------------------------------------------------------------
# 1 + 2: Steam client and steamwebhelper without bubblewrap
# --------------------------------------------------------------------------------------

_ENTRY_POINT = f"""#!/bin/bash
# {SHIM_MARKER}
# Accepts pressure-vessel options and runs the command directly on the host libraries.
while [ $# -gt 0 ]; do
    case "$1" in
        --) shift; break ;;
        -*) shift ;;
        *) break ;;
    esac
done
@EXTRA@exec "$@"
"""


def entry_point_script(extra: str = "") -> str:
    return _ENTRY_POINT.replace("@EXTRA@", extra)


def _link(target: Path, link: Path) -> None:
    if link.is_symlink() and os.readlink(link) == str(target):
        return
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(target)


def ensure_client_runtime_shim(steam_root: Path, shim_dir: Path) -> bool:
    """Mirror the bundled steamrt runtime with entry points that need no user namespaces.

    Returns False when the client has not unpacked its runtime yet.
    """
    runtime = steam_root / "steamrt64" / "pv-runtime" / "steam-runtime-steamrt"
    real_bin, real_tools = runtime / "bin", runtime / TOOLS_SUBDIR
    if not (real_tools / "srt-client-container").is_file() or not real_bin.is_dir():
        return False

    tools = shim_dir / TOOLS_SUBDIR
    for source, mirror, replaced in (
        (real_bin, shim_dir / "bin", {"steam-runtime-check-requirements"}),
        (real_tools, tools, {"srt-client-container"}),
    ):
        mirror.mkdir(parents=True, exist_ok=True)
        names = {p.name for p in source.iterdir()} - replaced
        for stale in {p.name for p in mirror.iterdir()} - names - replaced:
            (mirror / stale).unlink()
        for name in names:
            _link(source / name, mirror / name)
    _link(runtime / "pressure-vessel" / "bin", shim_dir / "pressure-vessel" / "bin")

    for name in ("run", "_v2-entry-point"):
        _write_atomic(shim_dir / name, entry_point_script(), 0o755)
    # The requirement probe only tests for bubblewrap, which this environment deliberately avoids.
    _write_atomic(
        shim_dir / "bin" / "steam-runtime-check-requirements",
        f"#!/bin/sh\n# {SHIM_MARKER}\nexit 0\n",
        0o755,
    )
    _write_atomic(
        tools / "srt-client-container",
        f"#!/bin/sh\n# {SHIM_MARKER}\n"
        f'exec "{real_tools}/srt-client-container" --pv-entry-point="{shim_dir}/run" "$@"\n',
        0o755,
    )
    return True


def steam_client_env(shim_dir: Path, base: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    runtime_dir = env.get("XDG_RUNTIME_DIR") or "/tmp/runtime-gamer"
    env.setdefault("DISPLAY", ":99")
    env["XDG_RUNTIME_DIR"] = runtime_dir
    env.setdefault("PULSE_SERVER", f"unix:{runtime_dir}/pulse/native")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime_dir}/bus")
    env["GTK_A11Y"] = "none"
    env["STEAM_RUNTIME_STEAMRT"] = str(shim_dir)
    env["STEAM_FORCE_CLIENT"] = "steamrt64"
    env.pop("STEAM_RUNTIME", None)
    env.pop("LD_LIBRARY_PATH", None)
    env.pop("LD_PRELOAD", None)
    return env


_CLIENT_MANIFEST_URL = "https://client-update.steamstatic.com/steam_client_steamrt64"


def _client_version(manifest: str) -> str | None:
    match = re.search(r'"version"\s+"(\d+)"', manifest)
    return match.group(1) if match else None


def fetch_latest_client_manifest() -> str:
    with urllib.request.urlopen(_CLIENT_MANIFEST_URL, timeout=4) as res:  # noqa: S310 (fixed https URL)
        return res.read(1 << 20).decode("utf-8", errors="replace")


def skip_needless_client_update(steam_root: Path, fetch: Callable[[], str] = fetch_latest_client_manifest) -> bool:
    """Keep Steam from downloading the client it already has. Returns whether the updater is skipped.

    Steam records the kernel it was installed under and downloads all ~500 MB again under another one,
    so the client baked into the image would be fetched on most pods. A really newer client is allowed.
    """
    try:
        installed = _client_version((steam_root / "package/steam_client_steamrt64.manifest").read_text())
    except OSError:
        installed = None
    try:
        latest = _client_version(fetch()) or installed
    except Exception:  # offline or a broken answer: the installed client is the best there is
        latest = installed
    skip = installed is not None and latest == installed
    config = steam_root / "steam.cfg"
    if skip:
        config.write_text("BootStrapperInhibitAll=enable\nBootStrapperForceSelfUpdate=disable\n")
    else:
        config.unlink(missing_ok=True)
    return skip


# --------------------------------------------------------------------------------------
# 3: Compatibility runtimes downloaded by Steam (SteamLinuxRuntime_*)
# --------------------------------------------------------------------------------------


def host_library_names(
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> set[tuple[str, str]]:
    """Return `(arch, soname)` pairs the host loader already resolves."""
    try:
        res = run_cmd(["ldconfig", "-p"], capture_output=True, text=True, check=False, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return set()
    found: set[tuple[str, str]] = set()
    for line in (res.stdout or "").splitlines():
        match = re.match(r"\s*(\S+) \(([^)]*)\) => ", line)
        if match:
            found.add(("x86_64" if "x86-64" in match.group(2) else "i386", match.group(1)))
    return found


def _link_missing_runtime_libs(depot: Path, host_libs: set[tuple[str, str]]) -> list[Path]:
    """Expose runtime libraries the host lacks; host versions always win (drivers, glibc, libstdc++)."""
    dirs: list[Path] = []
    for arch in ("x86_64", "i386"):
        out = depot / ".runpod_now" / arch
        for lib_dir in sorted(depot.glob(f"*_platform_*/files/lib/{arch}-linux-gnu")):
            for lib in lib_dir.glob("*.so*"):
                if (arch, lib.name) in host_libs or lib.name.startswith(("ld-linux", "libc.so", "libc-")):
                    continue
                out.mkdir(parents=True, exist_ok=True)
                _link(lib, out / lib.name)
        if out.is_dir():
            dirs.append(out)
    return dirs


def patch_runtime_depots(
    steamapps: Path,
    *,
    host_libs: Callable[[], set[tuple[str, str]]] = host_library_names,
) -> list[str]:
    """Replace container entry points in every installed SteamLinuxRuntime depot. Idempotent."""
    patched: list[str] = []
    cached: set[tuple[str, str]] | None = None
    for entry in sorted((steamapps / "common").glob("SteamLinuxRuntime*/_v2-entry-point")):
        try:
            if SHIM_MARKER in entry.read_text(encoding="utf-8", errors="replace")[:400]:
                continue
            if cached is None:
                cached = host_libs()
            depot = entry.parent
            extra = "".join(f'export {k}="${{{k}-{v}}}"\n' for k, v in OPENGL_ON_VULKAN_ENV.items())
            lib_dirs = _link_missing_runtime_libs(depot, cached)
            if lib_dirs:
                joined = ":".join(str(d) for d in lib_dirs)
                extra += f'export LD_LIBRARY_PATH="${{LD_LIBRARY_PATH:+$LD_LIBRARY_PATH:}}{joined}"\n'
            _write_atomic(entry, entry_point_script(extra), 0o755)
            patched.append(depot.name)
        except OSError:
            continue  # depot is still being written by Steam; retried on the next pass
    return patched


# --------------------------------------------------------------------------------------
# Steam configuration: Proton for everything, unattended installs
# --------------------------------------------------------------------------------------


def configure_compat_tools(steam_root: Path, app_id: int | None = None) -> None:
    """Select the bundled Proton as default tool, and explicitly for `app_id`.

    The `0` entry is Steam's "enable Steam Play for all other titles"; without it Windows-only games
    cannot be installed at all. The explicit entry also covers games that have a native Linux build,
    because those often need 32-bit NVIDIA libraries that RunPod does not mount.
    Must run while Steam is stopped: the client rewrites config.vdf when it exits.
    """
    path = steam_root / "config" / "config.vdf"
    data = read_vdf(path)
    node = vdf_child(data, "InstallConfigStore", create=True)
    for name in ("Software", "Valve", "Steam", "CompatToolMapping"):
        node = vdf_child(node, name, create=True)  # type: ignore[arg-type]
    assert node is not None
    node["0"] = {"name": COMPAT_TOOL_NAME, "config": "", "priority": "75"}
    if app_id:
        if app_id in PREFER_NATIVE_APP_IDS:
            node.pop(str(app_id), None)
        else:
            node[str(app_id)] = {"name": COMPAT_TOOL_NAME, "config": "", "priority": "250"}
    _write_atomic(path, vdf_dumps(data), 0o600)


def _safe_install_dir(name: str, app_id: int) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name).strip(" .")
    return cleaned or f"app_{app_id}"


def manifest_path(steamapps: Path, app_id: int) -> Path:
    return steamapps / f"appmanifest_{app_id}.acf"


def queue_install(steamapps: Path, app_id: int, title: str = "") -> bool:
    """Create an `update required` manifest so Steam downloads the game without asking.

    Returns False when Steam already tracks the game.
    """
    path = manifest_path(steamapps, app_id)
    if path.exists():
        return False
    name = title.strip() or f"App {app_id}"
    state = {
        "appid": str(app_id),
        "universe": "1",
        "name": name,
        "StateFlags": "1026",  # UpdateRequired | UpdateStarted
        "installdir": _safe_install_dir(name, app_id),
        "AutoUpdateBehavior": "0",
        "AllowOtherDownloadsWhileRunning": "0",
        "ScheduledAutoUpdate": "0",
    }
    _write_atomic(path, vdf_dumps({"AppState": state}), 0o644)
    return True


def read_app_state(steamapps: Path, app_id: int) -> dict[str, str]:
    node = vdf_child(read_vdf(manifest_path(steamapps, app_id)), "AppState") or {}
    return {k.lower(): str(v) for k, v in node.items() if not isinstance(v, dict)}


def is_fully_installed(state: dict[str, str]) -> bool:
    try:
        flags = int(state.get("stateflags", "0"))
    except ValueError:
        return False
    return bool(flags & 4) and not flags & (2 | 256 | 512 | 1024)


_STEAM_WINDOW = re.compile(r'^\s+(0x[0-9a-f]+) .*\("steamwebhelper" "steam"\)\s+(\d+)x\d+', re.MULTILINE)


def steam_window_visible(
    env: dict[str, str],
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> bool:
    """Whether Steam shows a real window (login, library), not just its tiny hidden helper windows.

    Process names cannot tell: Chromium's renderers are forked from a zygote and keep its command line.
    """

    def xwininfo(*args: str) -> str:
        res = run_cmd(["xwininfo", *args], env=env, capture_output=True, text=True, check=False, timeout=5)
        return res.stdout or ""

    try:
        return any(
            int(width) >= 400 and "IsViewable" in xwininfo("-id", window)
            for window, width in _STEAM_WINDOW.findall(xwininfo("-root", "-tree"))
        )
    except (OSError, subprocess.SubprocessError):
        return False


def iter_process_cmdlines(proc_root: Path = Path("/proc")) -> Iterable[tuple[int, str]]:
    for entry in proc_root.iterdir():
        if entry.name.isdigit():
            try:
                raw = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            if raw:
                yield int(entry.name), raw.replace(b"\0", b" ").decode("utf-8", errors="replace").strip()
