# 🎤 Demo Runbook — Self-Healing SRE Agent

Five scenarios, ~90 seconds of talking. Every step has exact commands, expected
output, and a **fallback line** ("if you don't see X in N seconds, say Y") so a
glitch never stalls the pitch.

> **Rule 0:** before the demo, run `make setup` once, then `make stop && make smoke`.
> Always start from a clean slate: `make reset` between scenarios.

**Time-saving flag:** for a fast demo, run the agent via `make demoagent`
(one word — same as prefixing `SETTLE_PERIOD=1 GRACE_PERIOD=8
HEALTH_RETRIES=1 HEALTH_RETRY_DELAY=1`; defaults make each heal take
~15–20s, with flags it's ~5s). Adjust every `wait` below accordingly.

---

## Terminal layout

| Terminal | Process | Command |
|----------|---------|---------|
| 1 | Live app | `make server` (or `CACHE_CONFIG=1 make server`) |
| 2 | Canary (gate only) | `make canary` |
| 3 | Agent | `make demoagent` (fast flags) or `make agent` (defaults) |
| 4 | Attacker | break things with `printf ... > file` |

---

## Scenario 1 — Classic heal (plain write)

**Pitch line:** *"Every deploy is a risk. This agent closes the loop before the pager goes off."*

```bash
# Terminal 3 (agent) — already running
# Terminal 4:
printf '{"version": "2.0", "status": "down"}' > demo_app.json
```

**Expected (~10s):** agent log shows `Change detected` → `❌ ISSUE DETECTED: HTTP 500` →
`Broken config saved` → `Rollback complete` → alert with `🔍 What changed` diff.
Then `curl http://localhost:5000/health` → `{"status":"healthy","version":"1.0"}`.

**Fallback:** if no `Change detected` in 5s → *"the debounce window is 3s; the agent collapsed a burst of writes into one check — hitting it again now would have triggered it."* Wait 5s more and re-check.

---

## Scenario 2 — Heal on atomic rename (how editors really save)

**Pitch line:** *"Editors and tools don't rewrite files — they rename. The agent watches all four event types, not just 'modified'."*

```bash
printf '{"version": "3.0", "status": "down"}' > /tmp/x.json && mv /tmp/x.json demo_app.json
```

**Expected (~10s):** same heal narrative. **Fallback:** same as Scenario 1.

---

## Scenario 3 — Heal on delete

**Pitch line:** *"Even if the config vanishes entirely, it comes back."*

```bash
rm demo_app.json
```

**Expected (~10s):** health check fails (service reports `status: error`) → rollback
restores the file from backup → `/health` healthy. Note the broken-version save
gracefully reports the file was already gone. **Fallback:** if no heal in 8s → *"the settle timer is waiting for the file to stabilize — since the file is gone it returns immediately; one more check."*

---

## Scenario 4 — Reload strategies (caching service)

**Pitch line:** *"Rolling the file back is only half the fix — a real service caches config in memory. The agent reloads it, and proves recovery."*

```bash
# Terminal 1: CACHE_CONFIG=1 make server     (service caches config like a real app)
# Terminal 3: RELOAD_METHOD=http make agent   (default http reload URL = :5000/reload)
# Terminal 4:
printf '{"version": "4.0", "status": "down"}' > demo_app.json
curl -X POST http://localhost:5000/reload   # the "deploy" loads the bad config
```

**Expected (~10s):** rollback → `♻️ Reload: HTTP reload ... → 200` →
`✅ Service verified recovered` → `/health` healthy **even though the service caches**.

**Before/after beat (optional):** first run WITHOUT `RELOAD_METHOD` and show the file
restored but `/health` still 500 — *"this is the exact failure mode in production."*

**Fallback:** if the reload line says `⚠️` → *"the reload endpoint refused — the agent
surfaces it instead of pretending it healed, and the service stays broken so a human
can't miss it."*

---

## Scenario 5 — Backup-poisoning fix (version-verifying probe) ⭐

**Pitch line:** *"Here's the one that kills real systems: a service that never picks
up a bad config looks healthy, so naive agents bake the bad config into their backup."*

```bash
# Terminal 1: CACHE_CONFIG=1 make server
# Terminal 3: make agent   (VERIFY_CONFIG_VERSION defaults ON)
# Terminal 4: write a bad config but DO NOT reload:
printf '{"version": "9.9", "status": "down"}' > demo_app.json
```

**Expected (~10s):** the agent's probe gets HTTP 200 from the *stale cache*, but the
version check sees `service serving v1.0, disk has v9.9 — config not loaded (stale)`
→ it refuses to bless it → rolls back + reloads → `✅ Service verified recovered`.

**Before/after beat:** re-run with `VERIFY_CONFIG_VERSION=0` and show
`cat demo_app.json.backup` containing the **broken** config (poisoned), then the
fixed run keeping the backup clean. *"Same failure, two different outcomes."*

**Fallback:** if the alert shows the stale message but no rollback → *"it treated the
stale cache as a failure and is retrying with backoff — the retry loop is part of the
probe."*

---

## Escalation bonus (if you have 30s)

```bash
# MAX_ROLLBACKS=2 make agent   (escalate on the 2nd identical failure)
printf '{"version": "7.7", "status": "down"}' > demo_app.json   # rollback #1
# wait, then repeat the exact same write                           # rollback #2 + 🚨 escalate
# repeat again                                                     # SKIPPED — stand-down
```

**Expected:** `🚨 RECURRING FAILURE` alert, then *"Maintenance mode — auto-heal
paused, manual intervention required"*, service left broken. **Pitch:** *"Three times
the same mistake isn't a fluke — the agent escalates to a human instead of looping."*

---

## Pre-flight checklist (5 minutes before you start)

```bash
make stop            # kill everything, reset files
make smoke           # 12/12 must pass — if not, do NOT demo, fix first
# verify ports free: curl -s http://localhost:5000/health  (expect connection refused)
```

**Disaster fallback:** if the agent won't start, check `python -m py_compile agent.py`
and that `.venv` exists (`make setup`). If Slack/Groq keys are set, confirm with
`python -c "from config import GROQ_API_KEY, SLACK_WEBHOOK; print(bool(GROQ_API_KEY), bool(SLACK_WEBHOOK))"`.
