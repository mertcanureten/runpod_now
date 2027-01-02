#!/usr/bin/env bash
# Starts the image with Docker's default seccomp/AppArmor profile, which blocks user namespaces just
# like RunPod does, and checks every step between "pod booted" and "Steam asks for a login".
# Needs no GPU. Usage: docker/smoke-test.sh IMAGE
set -euo pipefail

IMAGE="$1"
NAME="runpod-now-smoke-$$"
APP_ID=413150
AGENT="env PYTHONPATH=/opt/runpod_now python3 -m runpod_now.agent"

cleanup() {
    status=$?
    if [[ "$status" -ne 0 ]]; then
        echo "=== smoke test failed; container state ==="
        docker logs "$NAME" 2>&1 | tail -40 || true
        docker exec "$NAME" bash -c '
            cd /home/gamer/.local/share/Steam/logs
            tail -n 50 /tmp/runpod_now/*.log /tmp/runpod_now/daemon.out /tmp/xvfb.log console-linux.txt webhelper*.txt cef_log.txt
            DISPLAY=:99 xwininfo -root -tree | head -40
            ps -eo user,args | cut -c1-160 | tail -40' || true
    fi
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    exit "$status"
}
trap cleanup EXIT

# `! cmd` never trips `set -e`, so negative checks need an explicit failure.
refute() { if "$@"; then echo "unexpected success: $*"; exit 1; fi; }
# `cmd | grep -q` fails under pipefail when grep stops reading early, so compare the whole output.
expect() {
    local want="$1" out; shift
    out="$("$@" 2>&1)" || { echo "$out" | tail -40; echo "command failed: $*"; exit 1; }
    [[ "$out" == *"$want"* ]] || { echo "$out" | tail -40; echo "missing in output: $want"; exit 1; }
}
in_pod() { docker exec "$NAME" "$@"; }
stage() { in_pod cat /tmp/runpod_now/game_status.json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["stage"])' 2>/dev/null || true; }

# RunPod gives pods a large /dev/shm; Docker's 64 MB default would crash Steam's browser.
docker run -d --name "$NAME" --shm-size=2g -e ENABLE_SELF_TERMINATE=0 "$IMAGE" >/dev/null
for _ in $(seq 1 60); do in_pod test -S /tmp/.X11-unix/X99 && in_pod pgrep -x sshd >/dev/null && break; sleep 0.5; done

echo "--- user namespaces are blocked, as on RunPod"
refute in_pod su gamer -c 'unshare -U true 2>/dev/null'

echo "--- Steam reaches its login screen with the game queued"
started=$SECONDS
in_pod $AGENT.game_agent request --app-id "$APP_ID" --title "Stardew Valley"
until [[ "$(stage)" == "awaiting_login" ]]; do
    (( SECONDS - started < 180 )) || { echo "Steam stuck at stage: $(stage)"; exit 1; }
    sleep 1
done
echo "login screen after $((SECONDS - started)) s"
in_pod grep -q '"StateFlags".*"1026"' "/workspace/steam/steamapps/appmanifest_${APP_ID}.acf"
in_pod grep -q runpod-proton /home/gamer/.local/share/Steam/config/config.vdf
sleep 15
[[ "$(stage)" == "awaiting_login" ]] || { echo "Steam did not stay up: $(stage)"; exit 1; }
refute in_pod grep -qE 'tick failed|error' /tmp/runpod_now/game_agent.log

echo "--- Proton runs a Windows program without a container runtime"
expect proton-Windows_NT in_pod su - gamer -c '
    export STEAM_COMPAT_CLIENT_INSTALL_PATH=$HOME/.local/share/Steam STEAM_COMPAT_DATA_PATH=/tmp/compatdata/480
    mkdir -p "$STEAM_COMPAT_DATA_PATH"
    timeout 120 "$STEAM_COMPAT_CLIENT_INSTALL_PATH/compatibilitytools.d/runpod-proton/proton" \
        waitforexitandrun cmd /c "echo proton-%OS%> C:\\ok.txt"
    # Proton returns while the program is still starting; Steam itself tracks the whole process tree.
    for _ in $(seq 1 60); do [ -s "$STEAM_COMPAT_DATA_PATH/pfx/drive_c/ok.txt" ] && break; sleep 1; done
    cat "$STEAM_COMPAT_DATA_PATH/pfx/drive_c/ok.txt"'

echo "--- stream relay starts once and runs unprivileged"
first="$(in_pod $AGENT.stream_relay ensure)"
[[ "$first" == "$(in_pod $AGENT.stream_relay ensure)" ]]
expect nobody in_pod bash -c 'ps -eo user,args | grep "[s]tream_relay serve"'

echo "--- backup shuts Steam down cleanly and it stays closed"
in_pod $AGENT.save_agent backup --output /tmp/backup.tar.gz --graceful-shutdown --steam-wait-sec 60 --sync-steam-config \
    | tail -1 | python3 -c 'import json,sys; r=json.load(sys.stdin); print(r["warnings"]); assert r["steam_cloud_synced"]'
expect steam_config/machine-id in_pod tar -tzf /tmp/backup.tar.gz
sleep 4
refute in_pod pgrep -x steam

echo "smoke test passed"
