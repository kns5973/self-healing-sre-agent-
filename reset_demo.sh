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
      *agent.py*|*test_server.py*|*dashboard.py*) kill -9 "$pid" 2>/dev/null || true; echo "   killed $pid";;
    esac
  done
  sleep 1
  # Processes are dead — safe to remove their logs; a fresh start recreates them.
  # NEVER delete agent.log/server.log while processes are running: the agent
  # holds an open fd to the old inode, so the file never comes back and the
  # dashboard's feed goes permanently empty (a plain reset keeps the log so a
  # running dashboard survives between scenarios).
  rm -f agent.log server.log canary.log
fi

rm -f agent_state.json demo_app.json.backup \
      demo_app.staged.json demo_app.canary.json \
      demo_app.json.rejected.* demo_app.json.broken.*

cat > demo_app.json <<'EOF'
{
  "version": "3.2",
  "feature_flags": {
    "new_checkout": false,
    "dark_mode": true
  },
  "rate_limit_per_sec": 100,
  "db_pool_size": 20
}
EOF
echo "✅ Demo reset: config restored to v3.2, state/backup/forensics cleared"
