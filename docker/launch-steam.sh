#!/usr/bin/env bash
set -u

export DISPLAY="${DISPLAY:-:99}"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/runtime-gamer}"
export PULSE_SERVER="${PULSE_SERVER:-unix:/tmp/runtime-gamer/pulse/native}"
export GTK_A11Y=none
export STEAM_RUNTIME=1

STEAM_DIR="${HOME:-/home/gamer}/.local/share/Steam"

neutralize_check_req() {
    local target
    for target in \
        "${STEAM_DIR}/ubuntu12_32/steam-runtime/amd64/usr/bin/steam-runtime-check-requirements" \
        "${STEAM_DIR}/ubuntu12_32/steam-runtime/i386/usr/bin/steam-runtime-check-requirements"; do
        if [[ -f "${target}" ]] && ! grep -q "runpod_now bypass" "${target}" 2>/dev/null; then
            printf '#!/bin/sh\n# runpod_now bypass: Docker seccomp blocks unprivileged user namespaces\nexit 0\n' > "${target}" 2>/dev/null || true
            chmod +x "${target}" 2>/dev/null || true
        fi
    done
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

# Pre-extract Steam bootstrap on first run if present so steam-runtime-check-requirements
# can be neutralized BEFORE steam.sh invokes it.
if [[ ! -f "${STEAM_DIR}/steam.sh" && -f "/usr/lib/steam/bootstraplinux_ubuntu12_32.tar.xz" ]]; then
    mkdir -p "${STEAM_DIR}" || true
    tar -xJf /usr/lib/steam/bootstraplinux_ubuntu12_32.tar.xz -C "${STEAM_DIR}" 2>/dev/null || true
fi

neutralize_check_req

# Lightweight 90s background watcher catches self-extraction / self-update races
(
    for _ in $(seq 1 180); do
        neutralize_check_req
        pkill -f "zenity.*user namespaces" >/dev/null 2>&1 || true
        sleep 0.5
    done
) &

exec /usr/bin/steam -bigpicture -tenfoot -no-cef-sandbox "$@"
