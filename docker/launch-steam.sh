#!/usr/bin/env bash
set -u

export DISPLAY="${DISPLAY:-:99}"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/runtime-gamer}"
export PULSE_SERVER="${PULSE_SERVER:-unix:/tmp/runtime-gamer/pulse/native}"
export GTK_A11Y=none
export STEAM_FORCE_CLIENT=scout

STEAM_DIR="${HOME:-/home/gamer}/.local/share/Steam"
mkdir -p "${STEAM_DIR}" || true
touch "${STEAM_DIR}/.steam-disable-steamrt64-client" 2>/dev/null || true

neutralize_check_req() {
    local target
    while IFS= read -r target; do
        [[ -z "${target}" ]] && continue
        if [[ -L "${target}" ]] || ! grep -q "runpod_now bypass" "${target}" 2>/dev/null; then
            rm -f "${target}" 2>/dev/null || true
            printf '#!/bin/sh\n# runpod_now bypass: Docker seccomp blocks unprivileged user namespaces\nexit 0\n' > "${target}" 2>/dev/null || true
            chmod +x "${target}" 2>/dev/null || true
        fi
    done < <(find "${STEAM_DIR}" -name "steam-runtime-check-requirements" 2>/dev/null || true)

    # Ensure SteamRT3 opt-out sentinel always exists even after self-updates
    touch "${STEAM_DIR}/.steam-disable-steamrt64-client" 2>/dev/null || true

    # Also disable nested bwrap requirement in any installed Proton toolmanifest.vdf
    local manifest
    for manifest in \
        "${STEAM_DIR}"/compatibilitytools.d/*/toolmanifest.vdf \
        /workspace/steam/steamapps/common/Proton*/toolmanifest.vdf; do
        if [[ -f "${manifest}" ]] && grep -q '"require_tool_appid"' "${manifest}" 2>/dev/null; then
            sed -i '/"require_tool_appid"/d' "${manifest}" 2>/dev/null || true
        fi
    done
}

# Pre-extract Steam bootstrap on first run if present so requirements checks are neutralized immediately.
if [[ ! -f "${STEAM_DIR}/steam.sh" && -f "/usr/lib/steam/bootstraplinux_ubuntu12_32.tar.xz" ]]; then
    tar -xJf /usr/lib/steam/bootstraplinux_ubuntu12_32.tar.xz -C "${STEAM_DIR}" 2>/dev/null || true
fi

neutralize_check_req

# Lightweight 180s background watcher catches Steam self-extraction / SteamRT3 symlink updates
(
    for _ in $(seq 1 360); do
        neutralize_check_req
        pkill -f "zenity.*user namespaces" >/dev/null 2>&1 || true
        sleep 0.5
    done
) &

# Determine optional target Steam AppID for one-click cloud install & launch
APP_ID="${TARGET_STEAM_APP_ID:-}"
if [[ -z "${APP_ID}" && -f /tmp/runpod_now_target_appid ]]; then
    APP_ID="$(cat /tmp/runpod_now_target_appid 2>/dev/null | tr -cd '0-9')"
fi
EXTRA_ARGS=("$@")
HAS_STEAM_URI=0
for arg in "${EXTRA_ARGS[@]:-}"; do
    if [[ "${arg}" == steam://* ]]; then
        HAS_STEAM_URI=1
        break
    fi
done
if [[ "${HAS_STEAM_URI}" -eq 0 && "${APP_ID}" =~ ^[0-9]+$ ]]; then
    EXTRA_ARGS+=("steam://rungameid/${APP_ID}")
fi

STEAM_BIN="/usr/bin/steam.real"
if [[ ! -x "${STEAM_BIN}" ]]; then
    STEAM_BIN="/usr/bin/steam"
fi

exec "${STEAM_BIN}" -bigpicture -tenfoot -no-cef-sandbox "${EXTRA_ARGS[@]}"
