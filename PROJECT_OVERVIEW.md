# 🤖 Self-Healing SRE Agent — Project Overview

> **One-liner:** An autonomous agent that guards a config file with **two defense layers** — a *release gate* that rejects a bad config before it ever goes live, and a *self-healer* that detects, rolls back, reloads, and verifies recovery when a bad change slips through anyway — with memory, escalation, Slack alerts, and an LLM-written post-mortem.
>
> **Status:** Hackathon-grade, works end-to-end, 7 iterations since the original build (see [Change Log](#10-change-log)). Smoke-tested **14/14**.
> **Intended use of this doc:** orient anyone reviewing the project and collect ideas for the next iteration.

---

## 1. Problem Statement

Every deploy is a risk. When a config changes — an Nginx rewrite rule, an env var, a feature flag — the developer pushes, crosses fingers, and waits for alerts. If something breaks, a human scrambles to find the old config, restore it, and restart services.

This agent closes that loop. It can work **two ways**:

1. **Prevent the outage** (release gate) — a proposed config is staged, probed against a canary, and only promoted to the live service if it passes. A bad config is **rejected before it ever goes live**: zero downtime window.
2. **Heal the outage** (self-healer) — if a bad change reaches the live file anyway (direct write, script, bypass), the agent detects it, rolls back to the last known good, **reloads the service** (real services cache config), and **verifies recovery** — before the pager goes off.

The pitch: *"Every deploy is a risk. What if your config could heal itself?"*

---

## 2. Quick Demo (60 seconds)

```bash
# Terminal 1 — demo service
python test_server.py                     # Flask app on :5000, reads demo_app.json

# Terminal 2 — the agent
python agent.py                           # watches demo_app.json

# Terminal 3 — simulate a bad deploy
printf '{"version": "3.3", "rate_limit_per_sec": 0}' > demo_app.json

# Watch: agent detects → settles → probe fails → saves forensics →
# rolls back → reloads → verifies → alerts (console or Slack). Then:
curl http://localhost:5000/health         # → {"status":"healthy","version":"3.2"}
```

Verified live output from one incident (stateless service, default settings):

```
[02:02:11] 🔍 Change detected: ./demo_app.json
[02:02:11] ⏳ Waiting for config to settle (≤ 10s)...
[02:02:21] 🔎 Running health checks (mode: curl)...
  ❌ ISSUE DETECTED: HTTP 500 (expected 200)
  📋 Broken config saved: ./demo_app.json.broken.20260807_020213
  ✅ Rollback complete: Restored ./demo_app.json from backup (./demo_app.json.backup)
  ♻️  Reload: no reload configured (RELOAD_METHOD=none)
  ✅ Service verified recovered (HTTP 200 OK)
🔔 ALERT ... (Health check failed: HTTP 500 ... Auto-rollback executed + config diff + LLM reasoning)
```

> For the judged demo: `make dash` starts server + agent + the **live dashboard**
> (health card, pipeline indicator, event feed, Break/Reset buttons) on one screen;
> five scripted scenarios (heal, atomic-rename heal, delete heal, reload strategies,
> backup-poisoning fix) with exact commands and fallback lines live in **`DEMO_RUNBOOK.md`**.

---

## 3. Architecture

```
                     ┌────────────────────────────────────────────────┐
                     │                 SRE AGENT (Python)             │
                     │                                                │
 LAYER 1 — RELEASE GATE (GATE_MODE=on — validate-before-apply)        │
   demo_app.staged.json ──▶ stage to canary (:5001) ──▶ probe ──▶     │
        bad proposal? ──▶ REJECTED (live untouched, saved .rejected)  │
        good proposal? ──▶ promote atomically → reload → verify       │
                     │                                                │
 LAYER 2 — SELF-HEALER (always on — damage control)                   │
   live config ──▶ detect (modified/created/moved/deleted) ──▶ settle │
        ──▶ probe + version-verify ──▶ broken?                       │
             ──▶ rollback ──▶ reload ──▶ recovery-probe ──▶ alert     │
             healthy? ──▶ advance backup (last-known-good)            │
                     │                                                │
 MEMORY: agent_state.json (last-good hash · rollback ledger ·         │
         escalation · stand-down)   FORENSICS: .broken/.rejected.*    │
                     └────────────────────────────────────────────────┘
                                   ▲                    │
                     config file ◀─┘                    ▼
                  (watched target)            demo service (:5000)
```

### Component responsibilities

| File | Role |
|------|------|
| `agent.py` | **Orchestrator.** Watchdog handler for all 4 event types, worker-thread dispatch (observer never blocks), debounce + self-write suppression, settle-based triggering, the heal workflow, the release-gate cycle, startup reconciliation, escalation/stand-down, crash-safe wrapper |
| `gate.py` | **Release gate.** `stage_and_probe()` (write canary + probe), `promote()` (atomic swap to live), `reject()` (forensics, live untouched) |
| `health_checker.py` | Probes: `probe()` (HTTP, retry/backoff, optional verify_fn), `check_curl()` (version-verifying, **fail-closed**), `recovery_probe()` (generous budget after reload), `check_logs()`, `is_healthy()` |
| `rollback.py` | Atomic writes (`atomic_write`/`atomic_copy` via temp + `os.replace`), `create_backup()`, `save_broken_version()` forensics, `prune_forensics()` (retention), `rollback()` — `backup` or `git` |
| `reload.py` | Pluggable reload after rollback/promote: `none` / `http` / `sighup` / `command`. **Never raises** — failures are surfaced, not swallowed |
| `state.py` | Durable memory: last-good hash, rollback ledger, identical-failure counting (24h window), escalation + stand-down |
| `notifier.py` | Console alert fallback, or rich Slack message; `make_diff()` = config diff (`last good` vs `new (broken)`) |
| `reasoning.py` | Optional Groq LLM post-mortem; bounded (6s join cap), non-blocking, graceful fallback |
| `config.py` | All settings via env vars; loads `.env` via python-dotenv (shell env wins) |
| `test_server.py` | Demo Flask service; multi-knob config judgment (rate limit / DB pool / feature flags), `CACHE_CONFIG=1` caching, `/reload` + SIGHUP, canary-capable (`DEMO_PORT`/`CONFIG_PATH`) |
| `dashboard.py` | **Live demo dashboard** (`make dash`, :8000): big health card, 7-step pipeline indicator, live event feed (auto-scroll that pauses when you scroll up to read), **🧠 AI POST-MORTEM panel** (extracts the Groq reasoning from the alert block and renders it as its own card), stats bar, 💥 Break / 🚦 Bad deploy / ✅ Good deploy / ♻️ Reset buttons — a pure reader, never load-bearing; zero build step, vanilla JS |
| `smoke_test.py` | Framework-free test suite — **14 checks** (incl. a full-heal-loop incident matrix: 7 broken configs against the real service), `python smoke_test.py` |
| `demo_app.json` | The watched config — realistic multi-knob settings (`version`, `feature_flags`, `rate_limit_per_sec`, `db_pool_size`); any dangerous value breaks `/health` |
| `Makefile`, `reset_demo.sh`, `DEMO_RUNBOOK.md` | Demo tooling: `make setup/reset/stop/smoke/server/canary/agent/demoagent`, clean-slate reset, judged-pitch runbook |
| `context.md` | Original pre-hardening design doc (historical — see changelog for what changed) |
| `README.md`, `.env.example`, `requirements.txt`, `.gitignore` | Docs, env template, deps, hygiene |

### The heal workflow (decision engine)

```
detect → settle → probe + version-verify → healthy? ──yes──▶ advance backup ("new good")
   │
   no
   ├─ 1. snapshot broken config + diff vs last good     (forensics .broken.<ts>)
   ├─ 2. rollback → restore from backup (atomic) OR git checkout HEAD
   ├─ 3. reload the service (none / http / sighup / command)   (real services cache)
   ├─ 4. recovery probe → "✅ verified recovered" or ⚠️ warning
   ├─ 5. memory: record rollback; identical failure ≥ N → 🚨 escalate + stand-down
   └─ 6. alert → Slack webhook or console (+ diff + LLM reasoning)
```

---

## 4. Detection & Hardening (what was fixed)

The original hackathon build only listened for `modified` events and slept a fixed grace period. The current agent:

1. **Handles all event types** — `on_modified`, `on_created`, `on_moved`, `on_deleted`. Editors and tools (vim, K8s ConfigMap updates, `mv`-based deploys) write via **temp-file + rename**, which never fires `modified`. Deletion also triggers a heal.
2. **Settle-based triggering** — waits until the file has been **stable for `SETTLE_PERIOD`** (capped at `GRACE_PERIOD`). Bursty editor saves collapse into a single check.
3. **Self-write suppression** — the agent's own rollback write used to trigger 2–3 extra heal cycles. It now records a marker (mtime + time) after healing and ignores matching events: a **1.5s hard window**, then mtime match until the marker expires at 5s. Genuine edits with a different mtime always pass. Verified: exactly **1** "Change detected" per incident.
4. **Worker-thread dispatch** — all work (settle waits, probes, LLM calls) runs on a queue-fed worker thread, so the watchdog observer thread never blocks.
5. **Health checks retry with backoff** (`HEALTH_RETRIES` × `HEALTH_RETRY_DELAY`) — readiness-probe semantics, so a service still reloading isn't rolled back as a false positive.
6. **Version-verifying probe (anti backup-poisoning)** — a status code alone can't tell "healthy" from "healthy but stale". With `VERIFY_CONFIG_VERSION=1` (default), `check_curl()` compares the version the service reports against the on-disk config and **fails closed** on staleness, missing field, or unreadable disk config — so a bad-but-unloaded config can never be blessed into the backup. Configs without a version field are skipped, not fought.
7. **Post-recovery verification** — after rollback + reload, `recovery_probe()` (larger retry budget, so a slow reload isn't a false alarm) confirms the service recovered; the alert carries `✅ Service verified recovered` or a soft warning.
8. **Startup reconciliation** — if the config was left broken while the agent was down, it heals at boot (exactly 1 cycle, verified).
9. **Crash-safe handler** — a failure in one event logs, **alerts the team**, and keeps the watcher alive instead of killing the observer thread.
10. **Atomic writes everywhere** — backups, rollbacks, gate writes, and state are all temp-file + `os.replace`, so a crash mid-write never corrupts a file.

All verified live: plain write, atomic-rename save, file deletion, stale-cache poisoning (before/after), and reload recovery each healed exactly once with the service returning to healthy.

---

## 5. Configuration

All settings are env vars with sane defaults; `.env` is loaded automatically (python-dotenv, shell env wins). Full template in `.env.example`:

| Variable | Default | Description |
|----------|---------|-------------|
| `TARGET_FILE` | `./demo_app.json` | File to watch |
| `SETTLE_PERIOD` | `2` | Seconds the file must be unchanged before the agent acts |
| `GRACE_PERIOD` | `10` | Max seconds to wait for the config to settle before probing |
| `CHECK_MODE` | `curl` | `curl`, `log`, or `both` |
| `HEALTH_URL` | `http://localhost:5000/health` | Endpoint to hit |
| `EXPECTED_STATUS` | `200` | Expected HTTP status |
| `REQUEST_TIMEOUT` | `5` | Probe timeout (seconds) |
| `HEALTH_RETRIES` | `2` | Probe retries before declaring failure (1 initial + N) |
| `HEALTH_RETRY_DELAY` | `1` | Seconds between retries |
| `VERIFY_CONFIG_VERSION` | `1` | Compare served vs on-disk config version (fail-closed, anti-poisoning) |
| `VERSION_FIELD` | `version` | JSON field the health endpoint reports |
| `LOG_FILE` / `ERROR_PATTERN` / `ERROR_THRESHOLD` / `LOG_TAIL_LINES` | `./app.log` / `ERROR\|CRITICAL\|Traceback` / `3` / `50` | Log-mode settings |
| `ROLLBACK_METHOD` | `backup` | `backup` (file copy) or `git` (git checkout) |
| `BACKUP_FILE` | `./demo_app.json.backup` | Backup path |
| `SLACK_WEBHOOK` | `""` | Slack incoming webhook URL (else console) |
| `GROQ_API_KEY` / `GROQ_MODEL` / `GROQ_TIMEOUT` | `""` / `llama-3.1-8b-instant` / `10` | LLM reasoning (optional) |
| `GATE_MODE` | `off` | `on` enables the release gate |
| `STAGED_FILE` | `./demo_app.staged.json` | File the gate watches for proposals |
| `CANARY_FILE` | `./demo_app.canary.json` | Canary config location |
| `CANARY_URL` | `http://localhost:5001/health` | Canary endpoint the gate probes |
| `RELOAD_METHOD` | `none` | `none`, `http`, `sighup`, or `command` |
| `RELOAD_URL` | `http://localhost:5000/reload` | Reload endpoint (http method) |
| `RELOAD_COMMAND` | `""` | Shell command (command method) |
| `RELOAD_PID` / `RELOAD_PID_FILE` | `""` | PID to signal (sighup method) |
| `RELOAD_TIMEOUT` | `5` | Reload timeout (seconds) |
| `FORENSICS_KEEP` | `5` | Keep this many `.broken`/`.rejected` files (oldest pruned) |
| `STATE_FILE` | `./agent_state.json` | Durable state (hashes, rollback ledger, escalation) |
| `MAX_ROLLBACKS` | `3` | Escalate after N identical broken configs |
| `STAND_DOWN` | `300` | Seconds auto-heal pauses after an escalation |

---

## 6. Design Decisions (deliberate)

- **Deterministic core, optional garnish** — detect/heal/rollback/reload is plain Python with zero external AI. The LLM only writes the post-mortem text and **can never break the heal** (bounded 6s, fallback message, try/except).
- **Fail closed, not fast** — the version-verify probe treats any doubt (stale cache, missing field, unreadable file) as unhealthy; reload failures are **surfaced with ⚠️**, never hidden; a stand-down leaves the service broken for the human rather than looping.
- **Memory over amnesia** — `agent_state.json` means the agent recognizes a *recurring identical* failure and escalates instead of healing forever (24h counting window).
- **Forensics over deletion** — every broken/rejected config is preserved (`FORENSICS_KEEP=5`) for post-mortem.
- **Backup = last known good, advanced only on a *verified* healthy check** — the version-verifying probe is what makes this safe (see the poisoning fix).
- **Two layers, not one** — the gate prevents; the healer repairs. Direct writes to the live file always hit the healer even with the gate on.

---

## 7. Tech Stack

- Python 3.11+ (`watchdog`, `requests`, `flask`, `python-dotenv`)
- Groq API (optional LLM, free tier)
- git CLI (optional, for `git` rollback mode)

---

## 8. Known Limitations (honest list)

| # | Limitation | Status |
|---|-----------|--------|
| 1 | Backup poisoning (stale service passing the probe) | ~~**Fixed**~~ — version-verifying probe, fail-closed; verified live before/after |
| 2 | No memory / no loop prevention | ~~**Fixed**~~ — `agent_state.json`: rollback ledger, identical-failure escalation, stand-down |
| 3 | Rollback ≠ recovery for caching services | ~~**Fixed**~~ — pluggable `RELOAD_METHOD` + recovery probe; `CACHE_CONFIG=1` demo server |
| 4 | Single file, single observer | Only one `TARGET_FILE`; no glob/multi-file watching, no per-file health mapping |
| 5 | `.env` not loaded | ~~**Fixed**~~ — python-dotenv loads `.env` (shell env wins) |
| 6 | No test suite | Framework-free `smoke_test.py` (14 checks — incl. the full heal loop per broken-config instance) exists; full pytest still pending |
| 7 | Reactive only (can't gate a deploy) | ~~**Fixed**~~ — release gate (`GATE_MODE=on`): validate-before-apply, verified live |
| 8 | No packaging/observability | Runs as a foreground script; no systemd/docker, no structured logs, no liveness check ("who watches the watcher?") |
| 9 | LLM is a narrator, not a decider | It explains failures; it doesn't help classify rollback vs. fix-forward vs. escalate |
| 10 | Gate is demo-scoped | The gate guards one config file via a local canary; wiring it into a real CI/CD pipeline is future work |

---

## 9. Ideas for Additions (for the review session)

Roughly ordered by **effort vs. impact** — great discussion material. Everything shipped already is in the change log; below is only what remains open:

### Quick wins (small effort)
- **pytest suite** — convert `smoke_test.py` into real unit tests (mock watchdog events, probe retries, rollback, gate). Locks in hardened behavior.
- **Structured JSONL logs** — stackable with `jq`, better forensics and demo visuals.

### Medium bets
- **Multi-file / glob watching** — watch a directory, per-file health mapping.
- **LLM as decision support** — feed probe failure + config diff, classify `rollback | fix-forward | escalate` (deterministic fallback still wins).
- **`AUDIT_INTERVAL` periodic reconcile** — today everything is file-event-driven; a timer tick (health + hash check) would catch drift that never arrives as a file write.
- **`make status` incident card** — one screen from `agent_state.json` + forensics: last incident, diff, action, recovery, rollback count (optionally LLM-summarized).

### Big bets (the shake-ups)
- **Gate → real deploy pipeline** — hook the gate into CI (webhook-triggered stage/probe/promote) so it gates real deployments, not just a local config file.
- **Self-monitoring** — agent `/status` heartbeat; alert when the watcher itself dies.
- **Packaging** — systemd service / Docker sidecar so it can run unattended.

---

## 10. Change Log

| Date | Change |
|------|--------|
| Original | Hackathon build: single `on_modified` watcher, fixed grace sleep, star imports, `.env` flow broken |
| Iteration 1 | Fixed mangled newlines that broke compilation; create/move/delete detection, settle-based triggering, self-write suppression, probe retries, crash-safe handler + failure alerts, explicit imports; verified live |
| Iteration 2 | Worker-thread dispatch (observer never blocks); atomic `os.replace` writes; startup reconciliation; **config diff in alerts**; `.env` loading; **release gate** (`GATE_MODE=on`, canary probe → promote/reject); **memory & escalation** (`agent_state.json`, identical-failure ledger → stand-down); `smoke_test.py` |
| Iteration 3 | **Config reload step** — `reload.py` (`none`/`http`/`sighup`/`command`) runs after rollback and gate promote; demo server gains `CACHE_CONFIG=1` caching + `/reload` + SIGHUP |
| Iteration 4 | **Version-verifying probe** (`VERIFY_CONFIG_VERSION`, fail-closed) fixes backup poisoning; **post-recovery verification** (`✅ Service verified recovered`); **forensics retention** (`FORENSICS_KEEP`); `reset_demo.sh` + `Makefile` + `DEMO_RUNBOOK.md` |
| Iteration 5 | Docs consistency pass — this overview, README, and `.env.example` brought fully current with the shipped feature set (gate, memory, reload, anti-poisoning); limitations/ideas de-staled |
| Iteration 6 | **Realistic multi-knob demo config** — `demo_app.json` is now a settings blob (feature flags, rate limit, DB pool) where *any* dangerous knob breaks `/health`, not a `status` switch; **live demo dashboard** (`dashboard.py`, `make dash`): big health card, pipeline-step indicator, live event feed, stats bar, Break/Reset buttons; **fixed a self-write suppression race** (marker now recorded BEFORE the rollback write) that could produce a phantom second heal cycle when the LLM slowed the heal path — re-verified exactly 1 cycle per incident |
| Iteration 7 | **Dashboard pipeline-classifier fix** — a stale 🔔 alert in the log tail no longer masks a new incident's in-flight stage (position-based scan: the alert banner wins only when no newer line started a fresh cycle); the release-gate cycle now lights up `detect`/`probe` in the pipeline. Verified with 7 synthetic log cases + two back-to-back live incidents (each advanced settle→probe→verify→alert, exactly 1 rollback each) |
| Iteration 8 | **Automated full-heal-loop tests + health-judgment hardening** — `smoke_test.py` grows to **14 checks** with an **incident matrix**: it boots the real demo service on a random port and drives the *actual* heal cycle against 7 broken config instances (rate limit 0, DB pool −5, buggy flag, malformed JSON, non-numeric knob, boolean knob, deleted file), asserting service recovery, file restore to last-known-good, and exactly one rollback + alert per incident. The loop's wiring is no longer proven only by hand; `test_server.py` also rejects **boolean knobs** (bool-is-int gotcha) so nonsense config fails closed |
| Iteration 9 | **Dashboard redesign + AI POST-MORTEM panel** — the LLM's Groq reasoning is extracted from the alert block (`_extract_alert`) and rendered as a first-class **🧠 AI POST-MORTEM** card below the feed with a model badge, reason, reasoning, and a "view full alert" expander (diff + action + forensics); the feed's auto-scroll now **pauses when you scroll up** to read history (amber "resume" pill); full visual redesign — glass panels, gradient grid background, glowing hero card, connected pipeline steps, custom scrollbars, micro-animations — still one self-contained HTML file, zero build step, no React (the generic look was a styling problem, not a tech problem) |
| Iteration 10 | **Reset-safety fix** — a plain `bash reset_demo.sh` used to delete `agent.log` while the agent was still running, orphaning its file descriptor so the log (and the dashboard feed + AI panel) went permanently empty mid-demo. Logs are now removed only by `--kill` mode, after processes stop; plain resets between scenarios preserve the feed. Runbook + run doc updated |
| Iteration 11 | **Scenario-driven dashboard** — **DEPLOYMENT SCENARIOS** chips (⚡ rate limit, 🗄️ DB pool, 🚩 feature flag, 🧨 malformed JSON, 🔀 atomic rename, 🗑️ delete) each break the deploy a different way (distinct knob, write style — plain vs atomic — or watchdog event) and the agent heals all of them; each scenario uses a **unique version hash** so a multi-scenario demo never accidentally trips escalation (identical configs ≥3× is the deliberate escalation beat). Feed tail raised 30→60 so a **whole heal iteration** (🔍 Change detected → 🔔 alert) stays visible instead of just the alert recap |
| Iteration 12 | **Distinct, accurate AI post-mortems + no-blink fix** — (1) the probe now surfaces the service's OWN diagnosis (the `/health` body `reason`, e.g. "rate_limit_per_sec=0 — all requests throttled") in the failure reason, so alerts and the LLM know which knob broke; (2) the LLM prompt now receives the **config diff** and explicitly forbids guessing fields (the old prompt's example — "status field was set to 'down'" — was being copied verbatim by the model, producing the same hallucinated message for every incident); (3) the dashboard's AI card renders **only when content changes** — previously it re-rendered every 1.2s poll, replaying the entry animation forever (the blinking bug). Verified: malformed vs delete vs rate-limit now produce three distinct, accurate reasonings |
