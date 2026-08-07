#!/usr/bin/env bash
# Restore the demo to a clean v1.0 state before a run.
#   ./reset_demo.sh          file cleanup only
#   ./reset_demo.sh --kill   also kill running agent/server processes
set -euo pipefail
cd "$(dirname "$0")"

if [[ "${1:-}" == "--kill" ]]; then
  echo "🔫 Stopping demo processes..."
  for pid in $(pgrep -x python); do
    cmd=$(tr '\0' ' ' < /proc/$pid/cmdline 2>/dev/null || true)
    case "$cmd" in
      *agent.py*|*test_server.py*) kill -9 "$pid" 2>/dev/null || true; echo "   killed $pid";;
    esac
  done
  sleep 1
fi

rm -f agent_state.json demo_app.json.backup \
      demo_app.staged.json demo_app.canary.json \
      demo_app.json.rejected.* demo_app.json.broken.* \
      agent.log server.log canary.log

printf '{\n  "version": "1.0",\n  "status": "up"\n}\n' > demo_app.json
echo "✅ Demo reset: config restored to v1.0, state/backup/forensics cleared"
