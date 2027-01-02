#!/usr/bin/env bash
set -u

# Tee all boot output to a persistent log file while keeping stdout visible in RunPod logs
if command -v tee >/dev/null 2>&1; then
    exec > >(tee -a /tmp/runpod_now_boot.log) 2>&1 || true
fi

echo "[runpod_now] Starting GPU streaming container ($(date -u +%Y-%m-%dT%H:%M:%SZ))..."

DISPLAY_VAL="${DISPLAY:-:99}"
DISPLAY_NUM="${DISPLAY_VAL#:}"
DISPLAY_NUM="${DISPLAY_NUM%%.*}"
XDG_RUNTIME_VAL="/tmp/runtime-gamer"
PULSE_SOCKET_VAL="${XDG_RUNTIME_VAL}/pulse/native"

# 1. Configure SSH public key injected by RunPod / runpod-now orchestrator
mkdir -p /root/.ssh /var/run/sshd /run/sshd || echo "[runpod_now][WARN] mkdir ssh dirs failed"
chmod 700 /root/.ssh || echo "[runpod_now][WARN] chmod /root/.ssh failed"
EFFECTIVE_PUB_KEY="${PUBLIC_KEY:-${RUNPOD_PUBLIC_KEY:-}}"
if [[ -n "${EFFECTIVE_PUB_KEY}" ]]; then
    if printf '%s\n' "${EFFECTIVE_PUB_KEY}" > /root/.ssh/authorized_keys; then
        chmod 600 /root/.ssh/authorized_keys || echo "[runpod_now][WARN] chmod authorized_keys failed"
        echo "[runpod_now] SSH public key configured."
    else
        echo "[runpod_now][WARN] failed to write authorized_keys"
    fi
fi

ssh-keygen -A >/dev/null 2>&1 || echo "[runpod_now][WARN] ssh-keygen -A failed"
if pgrep -x sshd >/dev/null 2>&1; then
    echo "[runpod_now] SSHD already running."
else
    if /usr/sbin/sshd; then
        echo "[runpod_now] SSHD started."
    else
        echo "[runpod_now][WARN] /usr/sbin/sshd failed: $(/usr/sbin/sshd -t 2>&1 || true)"
    fi
fi

# 2. Start system D-Bus daemon (required by Steam/Proton & desktop tools)
mkdir -p /run/dbus || true
rm -f /run/dbus/pid || true
dbus-daemon --system --fork || echo "[runpod_now][WARN] dbus-daemon failed"

# 3. Optional Tailscale mesh VPN (provides direct 1:1 UDP/TCP ports without NAT mismatch)
rm -f /tmp/runpod_now_tailscale_done /tmp/runpod_now_tailscale_ip || true
if [[ -n "${TAILSCALE_AUTHKEY:-}" ]] && command -v tailscaled >/dev/null 2>&1; then
    echo "[runpod_now] Starting Tailscale (userspace networking)..."
    mkdir -p /var/run/tailscale /var/lib/tailscale || true
    (
        tailscaled --tun=userspace-networking --state=/var/lib/tailscale/tailscaled.state >/tmp/tailscaled.log 2>&1 &
        sleep 2
        tailscale up --authkey="${TAILSCALE_AUTHKEY}" --hostname="${RUNPOD_POD_ID:-runpod-now}" --accept-routes || true
        tailscale ip -4 > /tmp/runpod_now_tailscale_ip || true
        touch /tmp/runpod_now_tailscale_done || true
    ) &
else
    touch /tmp/runpod_now_tailscale_done || true
fi

# 4. Prepare runtime dir & gamer shell environment
mkdir -p "${XDG_RUNTIME_VAL}" "${XDG_RUNTIME_VAL}/pulse" || echo "[runpod_now][WARN] mkdir runtime dir failed"
chmod 700 "${XDG_RUNTIME_VAL}" || echo "[runpod_now][WARN] chmod runtime dir failed"
chown -R gamer:gamer "${XDG_RUNTIME_VAL}" || echo "[runpod_now][WARN] chown runtime dir failed"

PROFILE_FILE="/home/gamer/.profile"
touch "${PROFILE_FILE}" || echo "[runpod_now][WARN] touch profile failed"
for env_line in \
    "export DISPLAY=${DISPLAY_VAL}" \
    "export XDG_RUNTIME_DIR=${XDG_RUNTIME_VAL}" \
    "export PULSE_SERVER=unix:${PULSE_SOCKET_VAL}"; do
    grep -qxF "${env_line}" "${PROFILE_FILE}" 2>/dev/null || echo "${env_line}" >> "${PROFILE_FILE}" || echo "[runpod_now][WARN] append profile failed"
done
chown gamer:gamer "${PROFILE_FILE}" || echo "[runpod_now][WARN] chown profile failed"

# 5. Prepare ephemeral /workspace for Steam library so games install onto spacious 120GB+ ephemeral disk
mkdir -p /workspace/steam/steamapps /workspace/steam/compatdata /workspace/saves_staging /home/gamer/.local/share/Steam || echo "[runpod_now][WARN] mkdir workspace dirs failed"
if [[ ! -L /home/gamer/.local/share/Steam/steamapps ]]; then
    rm -rf /home/gamer/.local/share/Steam/steamapps || true
    ln -s /workspace/steam/steamapps /home/gamer/.local/share/Steam/steamapps || echo "[runpod_now][WARN] symlink steamapps failed"
fi
chown -R gamer:gamer /home/gamer/.local || echo "[runpod_now][WARN] chown /home/gamer/.local failed"
chown -R gamer:gamer /workspace/steam /workspace/saves_staging || echo "[runpod_now][WARN] chown /workspace failed"
if ! su - gamer -c "test -w /workspace/steam" >/dev/null 2>&1; then
    chmod -R a+rwX /workspace/steam /workspace/saves_staging || echo "[runpod_now][WARN] chmod /workspace failed"
fi

# 6. Start headless virtual X display & window manager for game capture (as gamer so MIT-SHM works)
mkdir -p /tmp/.X11-unix || true
chmod 1777 /tmp/.X11-unix || true
rm -f "/tmp/.X${DISPLAY_NUM}-lock" "/tmp/.X11-unix/X${DISPLAY_NUM}" || true
su - gamer -c "Xvfb ${DISPLAY_VAL} -screen 0 ${STREAM_RESOLUTION:-1920x1080}x24 +extension RANDR +extension GLX >/tmp/xvfb.log 2>&1 &" || echo "[runpod_now][WARN] Xvfb start failed"
sleep 1.5
su - gamer -c "DISPLAY=${DISPLAY_VAL} xsetroot -solid '#141414'" >/dev/null 2>&1 || true
su - gamer -c "DISPLAY=${DISPLAY_VAL} XDG_RUNTIME_DIR=${XDG_RUNTIME_VAL} openbox &" || echo "[runpod_now][WARN] openbox failed"

# 7. Start PulseAudio virtual sink for Moonlight audio capture (-n skips default.pa auth conflicts)
su - gamer -c "XDG_RUNTIME_DIR=${XDG_RUNTIME_VAL} pulseaudio -k" >/dev/null 2>&1 || true
rm -f "${PULSE_SOCKET_VAL}" || true
su - gamer -c "XDG_RUNTIME_DIR=${XDG_RUNTIME_VAL} pulseaudio -n --daemonize=yes --exit-idle-time=-1 --load='module-native-protocol-unix socket=${PULSE_SOCKET_VAL} auth-anonymous=1' --load='module-null-sink sink_name=moonlight_sink sink_properties=device.description=MoonlightAudio' --load='module-always-sink'" || echo "[runpod_now][WARN] pulseaudio start failed"
su - gamer -c "XDG_RUNTIME_DIR=${XDG_RUNTIME_VAL} PULSE_SERVER=unix:${PULSE_SOCKET_VAL} pactl set-default-sink moonlight_sink" || echo "[runpod_now][WARN] pactl set-default-sink failed"

# 8. Configure Sunshine Web UI credentials (per-session password injected by orchestrator)
SUNSHINE_USER_VAL="${SUNSHINE_USER:-gamer}"
if [[ -z "${SUNSHINE_PASS:-}" ]]; then
    SUNSHINE_PASS="$(python3 -c 'import secrets; print(secrets.token_urlsafe(9))' 2>/dev/null || echo 'runpod-now')"
fi
CREDS_CMD="sunshine --creds $(printf '%q %q' "${SUNSHINE_USER_VAL}" "${SUNSHINE_PASS}") /home/gamer/.config/sunshine/sunshine.conf"
su - gamer -c "${CREDS_CMD}" >/dev/null 2>&1 || echo "[runpod_now][WARN] sunshine --creds failed"
echo "[runpod_now] Sunshine Web UI user configured (${SUNSHINE_USER_VAL})."

# 9. Start Watchdog daemon (idle auto-shutdown + safety max session timer)
(PYTHONPATH=/opt/runpod_now python3 -m runpod_now.agent.watchdog || echo "[runpod_now][WARN] watchdog exited") &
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
    pgrep -x sshd >/dev/null 2>&1 || /usr/sbin/sshd || echo "[runpod_now][WARN] sshd respawn failed"
    su - gamer -c "DISPLAY=${DISPLAY_VAL} XDG_RUNTIME_DIR=${XDG_RUNTIME_VAL} PULSE_SERVER=unix:${PULSE_SOCKET_VAL} sunshine /home/gamer/.config/sunshine/sunshine.conf" &
    SUNSHINE_PID=$!
    wait "${SUNSHINE_PID}" || true
    if [[ "${STOP_REQUESTED}" -eq 0 ]]; then
        echo "[runpod_now] Sunshine exited; restarting in 2s..."
        sleep 2
    fi
done
echo "[runpod_now] Container shutdown complete."
