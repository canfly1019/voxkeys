#!/usr/bin/env bash
# Launch voxkeys with crash diagnostics.
#
# It has died twice today leaving no traceback in the log, so this records the
# exit status: 137 = SIGKILL (OOM killer), 139 = SIGSEGV (crash inside Tk/C),
# 143 = SIGTERM, 0 = closed normally. PYTHONFAULTHANDLER dumps a stack on a
# hard crash. Log is appended so restarts do not erase the evidence.
LOG="$HOME/.config/voxkeys/gui.log"
APP_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd) || exit 1
PYTHON="$APP_DIR/.venv/bin/python"

# API tokens live here, not in config.json — the settings dialog rewrites that
# file, so a key stored there is one stray save away from being copied around.
SECRETS="$HOME/.config/voxkeys/secrets.env"
if [ -f "$SECRETS" ]; then
  # shellcheck source=/dev/null
  . "$SECRETS"
fi

# GPUStack credentials are shared with other local clients and kept in their
# own mode-600 file, so Voxkeys does not duplicate the API key.
GPUSTACK_SECRETS="$HOME/.config/gpustack/secrets.env"
if [ -f "$GPUSTACK_SECRETS" ]; then
  # shellcheck source=/dev/null
  set -a
  . "$GPUSTACK_SECRETS"
  set +a
fi

if [ ! -x "$PYTHON" ]; then
  echo "[$(date '+%F %T')] VoxKeys virtual environment is missing: $PYTHON" >> "$LOG"
  exit 1
fi

cd "$APP_DIR" || exit 1
echo "[$(date '+%F %T')] === voxkeys start ===" >> "$LOG"
PYTHONFAULTHANDLER=1 "$PYTHON" gui.py >> "$LOG" 2>&1
code=$?
if (( code >= 128 )); then
  reason=$(kill -l "$((code-128))" 2>/dev/null || echo "unknown signal")
else
  reason="normal exit"
fi
echo "[$(date '+%F %T')] === voxkeys exited code=$code ($reason) ===" >> "$LOG"
