#!/usr/bin/env bash
# Started by Sunshine when a Moonlight client opens the "Steam" app. The supervisor owns Steam's
# lifecycle (see runpod_now.agent.game_agent); this only makes sure that it is running.
set -u
export PYTHONPATH="${PYTHONPATH:-/opt/runpod_now}"
exec python3 -m runpod_now.agent.game_agent ensure
