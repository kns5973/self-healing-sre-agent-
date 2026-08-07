# 🎤 Demo Runbook — Self-Healing SRE Agent

Five scenarios, ~90 seconds of talking. Every step has exact commands, expected
output, and a **fallback line** ("if you don't see X in N seconds, say Y") so a
glitch never stalls the pitch.

> **Rule 0:** before the demo, run `make setup` once, then `make stop && make smoke`.
> Start from a clean slate with `make stop` (kills processes + clears logs). Between
> scenarios a plain `make reset` is safe — it restores the config and clears
> state/backups **without deleting the agent log** (only `make stop`/`--kill` removes
> logs, after stopping processes), so the dashboard feed keeps flowing. In dashboard
> mode, prefer the ♻️ Reset button.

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

## Dashboard mode (one screen, no typing) ⭐

`make dash` starts server + agent (writing to `agent.log`) + the dashboard at
**http://localhost:8000** — everything the terminals show, on one screen:
a big health card (green → RED the moment a bad deploy lands), the 7-step
pipeline indicator (`detect → settle → probe → rollback → reload → verify →
alert`), the live colorized feed (it auto-scrolls but pauses when you scroll
up to read history — click the amber pill to resume), a **🧠 AI POST-MORTEM
panel** below the feed that surfaces the Groq reasoning as its own card
(fresh per incident, never blocking the heal), a stats bar, and the buttons.
Use its buttons instead of `printf` for every scenario below:

💥 **Break config** · 🚦 **Bad deploy** · ✅ **Good deploy** · ♻️ **Reset**

**DEPLOYMENT SCENARIOS chips** (each breaks the deploy a different way, and
the agent heals it — unique broken hashes, so no accidental escalation):

| Chip | Writes | Watchdog event | Demonstrates |
|------|--------|----------------|--------------|
| ⚡ Rate limit | `rate_limit_per_sec: 0` (plain write) | `on_modified` | the classic heal |
| 🗄️ DB pool | `db_pool_size: 0` (plain write) | `on_modified` | multi-knob judgment |
| 🚩 Feature flag | `new_checkout: true` (plain write) | `on_modified` | multi-knob judgment |
| 🧨 Malformed JSON | invalid JSON (plain write) | `on_modified` | fail-closed judgment |
| 🔀 Atomic rename | temp + `os.replace` | `on_moved` | how editors really save |
| 🗑️ Delete file | `os.remove` | `on_deleted` | delete-heal |

**⚠️ Escalation warning:** the agent stands down after `MAX_ROLLBACKS` (3)
IDENTICAL broken configs. The chips use unique versions so a multi-scenario
demo never trips it (each chip clicked once) — but any single action repeated
3× WILL escalate: **💥 Break config** three times, the same chip three times,
or **🗑️ Delete file** three times (its broken hash is empty and identical each
time). That's the escalation beat — demo it deliberately or avoid it.

**Pitch line:** *"One screen, cause and effect — the card goes red the moment
the deploy lands, and you watch the pipeline walk it back."*

**Fallback:** the dashboard is a *window*, not the system — if it errors, the
terminal scenarios below still run untouched. Ctrl+C the dashboard and use
the terminals.

---

## Scenario 1 — Classic heal (plain write)

**Pitch line:** *"Every deploy is a risk. This agent closes the loop before the pager goes off."*

```bash
# Terminal 3 (agent) — already running
# Terminal 4:
printf '{"version": "3.3", "rate_limit_per_sec": 0}' > demo_app.json
```

**Expected (~10s):** agent log shows `Change detected` → `❌ ISSUE DETECTED: HTTP 500` →
`Broken config saved` → `Rollback complete` → alert with `🔍 What changed` diff.
Then `curl http://localhost:5000/health` → `{"status":"healthy","version":"3.2"}`.

**Fallback:** if no `Change detected` in 5s → *"the debounce window is 3s; the agent collapsed a burst of writes into one check — hitting it again now would have triggered it."* Wait 5s more and re-check.

---

## Scenario 2 — Heal on atomic rename (how editors really save)

**Pitch line:** *"Editors and tools don't rewrite files — they rename. The agent watches all four event types, not just 'modified'."*

```bash
printf '{"version": "3.3", "db_pool_size": 0}' > /tmp/x.json && mv /tmp/x.json demo_app.json
```

**Expected (~10s):** same heal narrative. **Fallback:** same as Scenario 1.

---

## Scenario 3 — Heal on delete

**Pitch line:** *"Even if the config vanishes entirely, it comes back."*

```bash
rm demo_app.json
```

**Expected (~10s):** health check fails (service reports `version: error` — config
unreadable) → rollback restores the file from backup → `/health` healthy. Note the broken-version save
gracefully reports the file was already gone. **Fallback:** if no heal in 8s → *"the settle timer is waiting for the file to stabilize — since the file is gone it returns immediately; one more check."*

---

## Scenario 4 — Reload strategies (caching service)

**Pitch line:** *"Rolling the file back is only half the fix — a real service caches config in memory. The agent reloads it, and proves recovery."*

```bash
# Terminal 1: CACHE_CONFIG=1 make server     (service caches config like a real app)
# Terminal 3: RELOAD_METHOD=http make agent   (default http reload URL = :5000/reload)
# Terminal 4:
printf '{"version": "3.3", "db_pool_size": 0}' > demo_app.json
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
printf '{"version": "9.9", "rate_limit_per_sec": 0}' > demo_app.json
```

**Expected (~10s):** the agent's probe gets HTTP 200 from the *stale cache*, but the
version check sees `service serving v3.2, disk has v9.9 — config not loaded (stale)`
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
printf '{"version": "7.7", "feature_flags": {"new_checkout": true}}' > demo_app.json   # rollback #1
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
make smoke           # 14/14 must pass — if not, do NOT demo, fix first
# verify ports free: curl -s http://localhost:5000/health  (expect connection refused)
```

**Disaster fallback:** if the agent won't start, check `python -m py_compile agent.py`
and that `.venv` exists (`make setup`). If Slack/Groq keys are set, confirm with
`python -c "from config import GROQ_API_KEY, SLACK_WEBHOOK; print(bool(GROQ_API_KEY), bool(SLACK_WEBHOOK))"`.
