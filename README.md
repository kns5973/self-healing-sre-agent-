# 🤖 Self-Healing SRE Agent

An autonomous agent that watches a config file, detects when a change breaks the running service, and automatically rolls back to the last known good state — with full reasoning shown in Slack.

## Quick Start

### 1. Install dependencies
```bash
# One command (creates .venv + installs):
make setup
# ...or manually:
pip install -r requirements.txt
```

### 2. Start the demo server (Terminal 1)
```bash
python test_server.py
```
The server runs on `http://localhost:5000` and reads its config from `demo_app.json`.

### 3. Start the SRE Agent (Terminal 2)
```bash
# Optional: copy .env.example to .env and fill in your keys
cp .env.example .env

python agent.py
```

### 4. Simulate a bad deploy (Terminal 3)
```bash
# This breaks the app: a rate limit of 0 throttles every request
printf '{"version": "3.3", "rate_limit_per_sec": 0}' > demo_app.json
```

### 5. Watch the magic
The agent will:
1. Detect the file change (including atomic-rename saves and deletes)
2. Wait for the config to settle (`SETTLE_PERIOD`, capped by `GRACE_PERIOD`)
3. Probe `/health` (with retry + backoff) and get a 500 error
4. Save the broken config for forensics
5. Rollback to the last good config
6. Post an alert (console or Slack)

Then verify the fix:
```bash
curl http://localhost:5000/health
# → {"status": "healthy", "version": "3.2"}
```

## The demo config (multi-knob, like a real service)

The watched file is a realistic settings blob, not a single switch:

```json
{
  "version": "3.2",
  "feature_flags": {"new_checkout": false, "dark_mode": true},
  "rate_limit_per_sec": 100,
  "db_pool_size": 20
}
```

`/health` returns **200** only when every knob is safe, and **500** when any
one is dangerous — e.g. `rate_limit_per_sec: 0` (everything throttled),
`db_pool_size: 0` (no DB connections), or `feature_flags.new_checkout: true`
(known-buggy path). The agent never needs to know *which* knob broke it — it
restores the last known good file wholesale and the service re-reads it.

## File Structure

```
.
├── agent.py            # Main orchestrator (self-healer + release gate)
├── gate.py             # Release gate: stage → canary probe → promote/reject
├── health_checker.py   # Curl / log health checks (+ version verification)
├── rollback.py         # Atomic writes, backup/git rollback, forensics retention
├── reload.py           # Config reload after rollback/promote (http/sighup/command)
├── state.py            # Durable memory: hashes, rollback ledger, escalation
├── notifier.py         # Slack / console alerts + config diff
├── reasoning.py        # LLM-powered explanations (optional)
├── config.py           # Centralized settings (env vars + .env)
├── test_server.py      # Demo Flask app (caching + /reload + canary-capable)
├── dashboard.py        # Live demo dashboard (make dash): health card, pipeline, feed
├── smoke_test.py       # Framework-free test suite (14 checks)
├── demo_app.json       # Config file the agent watches
├── requirements.txt    # Python deps
├── .env.example        # Env var template
├── Makefile            # make setup/reset/stop/smoke/server/canary/agent/demoagent
├── reset_demo.sh       # Clean-slate demo restore
├── DEMO_RUNBOOK.md     # Judged-pitch runbook (5 scripted scenarios)
└── context.md          # Original pre-hardening design doc (historical)
```

## Configuration

All settings live in `config.py` or can be overridden via environment variables (see `.env.example`).

| Variable | Default | Description |
|----------|---------|-------------|
| `TARGET_FILE` | `./demo_app.json` | File to watch |
| `SETTLE_PERIOD` | `2` | Seconds the file must be unchanged before the agent acts |
| `GRACE_PERIOD` | `10` | Max seconds to wait for the config to settle before checking |
| `CHECK_MODE` | `curl` | `curl`, `log`, or `both` |
| `HEALTH_URL` | `http://localhost:5000/health` | Endpoint to hit |
| `HEALTH_RETRIES` | `2` | Health check retries (with backoff) before declaring failure |
| `HEALTH_RETRY_DELAY` | `1` | Seconds between health check retries |
| `EXPECTED_STATUS` | `200` | Expected HTTP status |
| `REQUEST_TIMEOUT` | `5` | Probe timeout (seconds) |
| `ROLLBACK_METHOD` | `backup` | `backup` (copy file) or `git` (git checkout) |
| `BACKUP_FILE` | `./demo_app.json.backup` | Backup path |
| `SLACK_WEBHOOK` | `""` | Slack incoming webhook URL |
| `GROQ_API_KEY` / `GROQ_MODEL` / `GROQ_TIMEOUT` | `""` / `llama-3.1-8b-instant` / `10` | Groq LLM reasoning (optional) |
| `VERIFY_CONFIG_VERSION` | `1` | Compare the served config version to the on-disk config (fail-closed, prevents backup poisoning) |
| `VERSION_FIELD` | `version` | JSON field the health endpoint reports |
| `FORENSICS_KEEP` | `5` | Keep this many `.broken`/`.rejected` files |
| `RELOAD_METHOD` | `none` | `none`, `http` (POST `RELOAD_URL`), `sighup`, or `command` |
| `RELOAD_URL` | `http://localhost:5000/reload` | Reload endpoint (http method) |
| `RELOAD_COMMAND` | `""` | Shell command (command method) |
| `RELOAD_PID` / `RELOAD_PID_FILE` | `""` | PID to signal (sighup method) |
| `RELOAD_TIMEOUT` | `5` | Reload timeout (seconds) |
| `GATE_MODE` | `off` | `on` enables the release gate (validate-before-apply) |
| `STAGED_FILE` | `./demo_app.staged.json` | File the gate watches for proposals |
| `CANARY_FILE` | `./demo_app.canary.json` | Canary config location |
| `CANARY_URL` | `http://localhost:5001/health` | Canary endpoint the gate probes |
| `STATE_FILE` | `./agent_state.json` | Durable state (hashes, rollback ledger) |
| `MAX_ROLLBACKS` | `3` | Escalate after N identical broken configs |
| `STAND_DOWN` | `300` | Seconds auto-heal pauses after escalation |
| `LOG_FILE` / `ERROR_PATTERN` / `ERROR_THRESHOLD` / `LOG_TAIL_LINES` | `./app.log` / `ERROR\|CRITICAL\|Traceback` / `3` / `50` | Log-mode settings |

> **Note:** `.env` is loaded automatically (python-dotenv). Shell-exported env vars take precedence.

## Config Reload (rollback is only half the fix)

Real services cache their config in memory — restoring the file does nothing
until the process reloads. After a rollback (or gate promote), the agent runs
a pluggable reload step so the service actually recovers:

- `RELOAD_METHOD=http` — POST to a `/reload` endpoint (`RELOAD_URL`)
- `RELOAD_METHOD=sighup` — send SIGHUP to a process (`RELOAD_PID`)
- `RELOAD_METHOD=command` — run a shell command (`RELOAD_COMMAND`)
- `RELOAD_METHOD=none` — default; stateless services that re-read per request

Try it against a *caching* service to see the difference:

```bash
# Terminal 1 — live app that caches its config (behaves like a real service)
CACHE_CONFIG=1 python test_server.py

# Terminal 2 — agent that reloads the service after healing
RELOAD_METHOD=http python agent.py

# Terminal 3 — break it; the agent rolls back AND reloads, service recovers
printf '{"version": "3.3", "rate_limit_per_sec": 0}' > demo_app.json
curl http://localhost:5000/health   # → healthy again
```

## Version-Verifying Probe (anti backup-poisoning)

A status code alone can't tell "healthy" from "healthy but stale" — a service
that caches config and never picked up a bad change looks perfectly fine, so a
naive agent would bake the bad config into its backup.With `VERIFY_CONFIG_VERSION=1` (default), the probe also compares the version the
service reports against the on-disk config and fails closed on any mismatch
or doubt, so the backup is only ever advanced to a config the service is
actually serving. A config that simply has no `VERSION_FIELD` is skipped
(nothing to verify), not rolled back. After rollback + reload, the agent
re-probes with a generous retry budget and reports
`✅ Service verified recovered` (or a soft `not yet verified` warning).

## Release Gate (validate-before-apply)

With `GATE_MODE=on`, a second defense layer: a proposed config written to
`demo_app.staged.json` is staged to a canary and probed *before* it ever hits
the live file. Healthy proposals are promoted atomically; bad ones are
rejected with the live config untouched. The healer still guards direct
writes to the live file.

```bash
# Terminal 1 — live app
python test_server.py

# Terminal 2 — canary (reads the canary config)
CONFIG_PATH=./demo_app.canary.json DEMO_PORT=5001 python test_server.py

# Terminal 3 — agent with the gate on
GATE_MODE=on python agent.py

# Terminal 4 — propose a config
printf '{"version": "3.3", "rate_limit_per_sec": 0}'   > demo_app.staged.json   # REJECTED
printf '{"version": "3.3", "rate_limit_per_sec": 150}' > demo_app.staged.json   # promoted
```

## Demo tooling

`Makefile` + `reset_demo.sh` + `DEMO_RUNBOOK.md` exist so the judged pitch is
reproducible: `make reset` restores a clean v3.2 state, `make stop` also kills
agent/server processes, and the runbook scripts five scenarios (classic heal,
atomic-rename heal, delete heal, reload strategies, backup-poisoning fix) with
exact commands and fallback lines. For a fast demo the agent can run with
speed flags — `make demoagent` (SETTLE_PERIOD=1 GRACE_PERIOD=8
HEALTH_RETRIES=1 HEALTH_RETRY_DELAY=1).

**Live dashboard:** `make dash` starts the server, the agent (writing to
`agent.log`), and a single-page dashboard at **http://localhost:8000** — a big
health card (green → red the moment a bad deploy lands), a 7-step pipeline
indicator (`detect → settle → probe → rollback → reload → verify → alert`),
the live event feed (auto-scrolls, but pauses when you scroll up to read —
click "resume" to follow again), a **🧠 AI POST-MORTEM panel** that surfaces
the Groq-generated reasoning as its own card below the feed (never blocking
the heal), a stats bar (rollbacks / escalations / forensics / stand-down),
💥 Break / 🚦 Bad deploy / ✅ Good deploy / ♻️ Reset buttons, and a
**DEPLOYMENT SCENARIOS** chip row — ⚡ rate limit, 🗄️ DB pool, 🚩 feature
flag, 🧨 malformed JSON, 🔀 atomic rename, 🗑️ delete file — each breaking
the deploy a different way (knob, write style, or watchdog event) while the
agent heals them all. Zero build step — one HTML file, vanilla JS, no npm.
The dashboard is a pure reader — if it crashes, the demo still works in
terminals.

## Health Check Modes

- **curl**: Hits an HTTP endpoint, checks status code
- **log**: Tails a log file, counts error patterns
- **both**: Both must pass

## Rollback Modes

- **backup**: Copies a `.backup` file over the broken config
- **git**: Runs `git checkout HEAD -- <file>` (requires the file to be tracked in git)

## Demo Script for Hackathon Pitch (60 seconds)

> 📌 **This is the original 60-second healer pitch.** For the full judged demo
> (gate, reload strategies, escalation), use the scripted **`DEMO_RUNBOOK.md`** instead.

```
[0:00]  "Every deploy is a risk. What if your config could heal itself?"
[0:10]  [Show curl /health → 200]
[0:20]  "Simulating a bad deploy — changing config to break the app"
[0:25]  [echo bad config > demo_app.json]
[0:35]  "Agent detected change, waited for stabilization, health check failed"
[0:45]  [Show Slack alert with LLM reasoning]
[0:50]  "Auto-rolled back. Broken config saved for forensics."
[0:55]  [curl /health → 200] "Service restored. Zero human intervention."
```

## Extending to Real-World Use

| Hackathon Demo | Production Vision |
|----------------|-------------------|
| Watches `demo_app.json` | Watches Nginx, Apache, env files, K8s ConfigMaps |
| File backup rollback | GitOps revert, blue-green deployment rollback |
| Simple curl health check | Prometheus metrics, Datadog API, custom probes |
| Local Python script | Docker container, K8s sidecar, systemd service |
| Slack webhook | PagerDuty, Opsgenie, incident management |

## License

MIT — built for hackathons, ship it.
