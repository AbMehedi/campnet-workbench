#!/usr/bin/env bash
# Keep the laptop awake while annotators work (ADR 0009: the laptop is the server).
# Blocks suspend and the lid-close action for as long as this runs. Stop it with Ctrl+C.
# Keep the laptop plugged in. Closing the lid is then safe; the screen may still turn off.
set -euo pipefail
echo "Keeping the laptop awake for Label Studio. Press Ctrl+C to stop."
exec systemd-inhibit --what=sleep:idle:handle-lid-switch --who=campnet-ls \
  --why="Remote annotators are using Label Studio" --mode=block sleep infinity
