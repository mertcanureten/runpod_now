#!/usr/bin/env bash
set -euo pipefail

echo "[runpod_now] Starting GPU streaming container..."

DISPLAY_VAL="${DISPLAY:-:99}"
DISPLAY_NUM="${DISPLAY_VAL#:}"
DISPLAY_NUM="${DISPLAY_NUM%%.*}"
XDG_RUNTIME_VAL="/tmp/runtime-gamer"
PULSE_SOCKET_VAL="${XDG_RUNTIME_VAL}/pulse/native"

# 1. Configure SSH public key injected by RunPod / runpod-now orchestrator
mkdir -p /root/.ssh /var/run/sshd
chmod 700 /root/.ssh
if [[ -n "${PUBLIC_KEY:-}" ]]; then
    echo "${PUBLIC_KEY}" > /root/.ssh/authorized_keys
    chmod 600 /root/.ssh/authorized_keys
    echo "[runpod_now] SSH public key configured."
fi

ssh-keygen -A >/dev/null 2>&1 || true
/usr/sbin/sshd
echo "[runpod_now] SSHD started."

# 2. Start system D-Bus daemon (required by Steam/Proton & desktop tools)
mkdir -p /run/dbus
rm -f /run/dbus/pid
dbus-daemon --system --fork || true

# 3. Optional Tailscale mesh VPN (provides direct 1:1 UDP/TCP ports without NAT mismatch)
rm -f /tmp/runpod_now_tailscale_done /tmp/runpod_now_tailscale_ip
if [[ -n "${TAILSCALE_AUTHKEY:-}" ]] && command -v tailscaled >/dev/null 2>&1; then
    echo "[runpod_now] Starting Tailscale (userspace networking)..."
    mkdir -p /var/run/tailscale /var/lib/tailscale
    (
        tailscaled --tun=userspace-networking --state=/var/lib/tailscale/tailscaled.state >/tmp/tailscaled.log 2>&1 &
        sleep 2
        tailscale up --authkey="${TAILSCALE_AUTHKEY}" --hostname="${RUNPOD_POD_ID:-runpod-now}" --accept-routes || true
        tailscale ip -4 > /tmp/runpod_now_tailscale_ip || true
        touch /tmp/runpod_now_tailscale_done
    ) &
else
    touch /tmp/runpod_now_tailscale_done
fi

# 4. Prepare runtime dir & gamer shell environment
mkdir -p "${XDG_RUNTIME_VAL}" "${XDG_RUNTIME_VAL}/pulse"
chmod 700 "${XDG_RUNTIME_VAL}"
chown -R gamer:gamer "${XDG_RUNTIME_VAL}"

PROFILE_FILE="/home/gamer/.profile"
touch "${PROFILE_FILE}"
for env_line in \
    "export DISPLAY=${DISPLAY_VAL}" \
    "export XDG_RUNTIME_DIR=${XDG_RUNTIME_VAL}" \
    "export PULSE_SERVER=unix:${PULSE_SOCKET_VAL}"; do
    grep -qxF "${env_line}" "${PROFILE_FILE}" || echo "${env_line}" >> "${PROFILE_FILE}"
done
chown gamer:gamer "${PROFILE_FILE}"

# 5. Prepare ephemeral /workspace for Steam library so games install onto spacious 120GB+ ephemeral disk
mkdir -p /workspace/steam/steamapps /workspace/steam/compatdata /workspace/saves_staging /home/gamer/.local/share/Steam
if [[ ! -L /home/gamer/.local/share/Steam/steamapps ]]; then
    rm -rf /home/gamer/.local/share/Steam/steamapps
    ln -s /workspace/steam/steamapps /home/gamer/.local/share/Steam/steamapps
fi
chown -R gamer:gamer /workspace/steam /workspace/saves_staging /home/gamer/.local

# 6. Start headless virtual X display & window manager for game capture
rm -f "/tmp/.X${DISPLAY_NUM}-lock" "/tmp/.X11-unix/X${DISPLAY_NUM}" || true
Xvfb "${DISPLAY_VAL}" -screen 0 "${STREAM_RESOLUTION:-1920x1080}x24" +extension RANDR +extension GLX &
sleep 1
su - gamer -c "DISPLAY=${DISPLAY_VAL} XDG_RUNTIME_DIR=${XDG_RUNTIME_VAL} openbox &" || true

# 7. Start PulseAudio virtual sink for Moonlight audio capture
su - gamer -c "XDG_RUNTIME_DIR=${XDG_RUNTIME_VAL} pulseaudio --start --exit-idle-time=-1 --load='module-native-protocol-unix socket=${PULSE_SOCKET_VAL} auth-anonymous=1' --load='module-null-sink sink_name=moonlight_sink sink_properties=device.description=MoonlightAudio'" || true
su - gamer -c "XDG_RUNTIME_DIR=${XDG_RUNTIME_VAL} PULSE_SERVER=unix:${PULSE_SOCKET_VAL} pactl set-default-sink moonlight_sink" || true

# 8. Configure Sunshine Web UI credentials (per-session password injected by orchestrator)
SUNSHINE_USER_VAL="${SUNSHINE_USER:-gamer}"
if [[ -z "${SUNSHINE_PASS:-}" ]]; then
    SUNSHINE_PASS="$(python3 -c 'import secrets; print(secrets.token_urlsafe(9))')"
fi
CREDS_CMD="sunshine --creds $(printf '%q %q' "${SUNSHINE_USER_VAL}" "${SUNSHINE_PASS}") /home/gamer/.config/sunshine/sunshine.conf"
su - gamer -c "${CREDS_CMD}" >/dev/null 2>&1 || true
echo "[runpod_now] Sunshine Web UI user configured (${SUNSHINE_USER_VAL})."

# 9. Start Watchdog daemon (idle auto-shutdown + safety max session timer)
PYTHONPATH=/opt/runpod_now python3 -m runpod_now.agent.watchdog &
WATCHDOG_PID=$!
echo "[runpod_now] Watchdog started (idle=${IDLE_TIMEOUT_MINUTES:-15}m, max=${MAX_SESSION_MINUTES:-240}m)."

# 10. Supervise Sunshine so save hydration can safely reload pairing certificates without killing container
STOP_REQUESTED=0
SUNSHINE_PID=""

handle_shutdown() {
    STOP_REQUESTED=1
    if [[ -n "${SUNSHINE_PID}" ]]; then
        kill -TERM "${SUNSHINE_PID}" 2>/dev/null || true
    fi
    if [[ -n "${WATCHDOG_PID:-}" ]]; then
        kill -TERM "${WATCHDOG_PID}" 2>/dev/null || true
    fi
}
trap handle_shutdown SIGTERM SIGINT

echo "[runpod_now] Launching Sunshine NVENC streamer (supervised)..."
while [[ "${STOP_REQUESTED}" -eq 0 ]]; do
    su - gamer -c "DISPLAY=${DISPLAY_VAL} XDG_RUNTIME_DIR=${XDG_RUNTIME_VAL} PULSE_SERVER=unix:${PULSE_SOCKET_VAL} sunshine /home/gamer/.config/sunshine/sunshine.conf" &
    SUNSHINE_PID=$!
    wait "${SUNSHINE_PID}" || true
    if [[ "${STOP_REQUESTED}" -eq 0 ]]; then
        echo "[runpod_now] Sunshine exited; restarting in 1s..."
        sleep 1
    fi
done
echo "[runpod_now] Container shutdown complete."
