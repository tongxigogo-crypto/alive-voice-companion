#!/bin/bash
set -euo pipefail

SERVER_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PROJECT_DIR="$(cd "$SERVER_DIR/../../../.." && pwd)"
unset PYTHONPATH CODEBUDDY_SESSION_ID CLAUDE_SESSION_ID CODEBUDDY_SANDBOX_BROKER_IPC_ADDRESS
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
if [ -f "$PROJECT_DIR/.env" ]; then
    set -a
    source "$PROJECT_DIR/.env"
    set +a
elif [ -f "$SERVER_DIR/.env" ]; then
    set -a
    source "$SERVER_DIR/.env"
    set +a
fi
cd "$SERVER_DIR"
exec "$SERVER_DIR/.venv/bin/python" -u "$SERVER_DIR/app.py"
