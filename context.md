# Self-Healing SRE Agent

> 📌 **Historical note:** this is the **original pre-hardening design doc** (first
> hackathon iteration). The system has since grown a release gate (`GATE_MODE=on`),
> durable memory + escalation (`state.py`), a config-reload step (`reload.py`),
> and a version-verifying probe — see **`PROJECT_OVERVIEW.md`** for the current
> architecture and **`README.md`** for how to run it. Some details below
> (e.g. a "Discord" alert channel) were never implemented.

## Project Overview
An autonomous agent that watches a codebase's config files, detects when a config change breaks the running service, and automatically rolls back to the last known good state — with full reasoning shown in Slack.

## Problem Statement
Every deploy is a risk. When a config changes — an Nginx rewrite rule, an env var, a feature flag — the developer pushes, crosses fingers, and waits for alerts. If something breaks, it's a human scrambling to find the old config, restore it, and restart services. This agent closes that loop: it detects the change, validates health, and heals itself before the pager goes off.

## Architecture

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                              SERVER / LAPTOP                                │
│                                                                             │
│   ┌──────────────┐    file modified     ┌──────────────┐                   │
│   │  Config File │ ───────────────────▶ │  SRE Agent   │                   │
│   │ (watched)    │                      │  (Python)    │                   │
│   └──────────────┘                      └──────┬───────┘                   │
│                                                │                            │
│                       ┌────────────────────────┼────────────────────────┐   │
│                       ▼                        ▼                        ▼   │
│                ┌─────────────┐        ┌─────────────┐          ┌──────────┐│
│                │ Health Check│        │  Log Parser │          │ Rollback ││
│                │  (curl)     │        │ (tail/regex)│          │ (git/    ││
│                └──────┬──────┘        └──────┬──────┘          │  backup) ││
│                       │                        │               └────┬─────┘│
│                       └────────────────────────┼────────────────────┘     │
│                                                ▼                            │
│                                         ┌─────────────┐                   │
│                                         │   Slack/    │                   │
│                                         │   Discord   │                   │
│                                         │   Alert     │                   │
│                                         └─────────────┘                   │
│                                                                             │
└─────────────────────────────────────────────────────────────────────────────┘
```

## Flow Diagram

```
┌──────────────┐
│ Config File  │
│   Changed    │
└──────┬───────┘
       │
       ▼
┌──────────────┐
│   Agent      │
│  Detects     │
│   Change     │
└──────┬───────┘
       │
       ▼
┌──────────────┐     ┌──────────────┐
│ Wait Grace   │────▶│ Health Check │
│   Period     │     │   (curl)     │
└──────────────┘     └──────┬───────┘
                            │
              ┌─────────────┼─────────────┐
              │             │             │
              ▼             ▼             ▼
       ┌──────────┐  ┌──────────┐  ┌──────────┐
       │   PASS   │  │   FAIL   │  │ TIMEOUT  │
       └────┬─────┘  └────┬─────┘  └────┬─────┘
            │             │             │
            ▼             ▼             ▼
       ┌──────────┐  ┌──────────┐  ┌──────────┐
       │ Update   │  │ Save     │  │ Save     │
       │ Backup   │  │ Broken   │  │ Broken   │
       │ (new     │  │ Config   │  │ Config   │
       │  good)   │  │          │  │          │
       └──────────┘  └────┬─────┘  └────┬─────┘
                          │             │
                          └──────┬──────┘
                                 ▼
                          ┌──────────┐
                          │ Rollback │
                          │ to Last  │
                          │  Known   │
                          │  Good    │
                          └────┬─────┘
                               │
                               ▼
                          ┌──────────┐
                          │  Slack   │
                          │  Alert   │
                          │ + Reason │
                          └──────────┘
```

## Components

| File | Purpose |
|------|---------|
| `agent.py` | Main orchestrator — file watcher + decision engine |
| `health_checker.py` | Validates system health via curl or log parsing |
| `rollback.py` | Restores config from backup or git checkout |
| `notifier.py` | Sends rich Slack alerts with reasoning |
| `reasoning.py` | LLM-powered explanation of what broke and why |
| `config.py` | Centralized configuration |
| `test_server.py` | Demo Flask app that reads from watched config |
| `demo_app.json` | The config file the agent watches |
| `requirements.txt` | Python dependencies |
| `.env.example` | Environment variable template |

## Health Check Modes

1. **Curl Mode** — Hits an HTTP endpoint (e.g., `/health`) and checks status code
2. **Log Mode** — Tails log files and counts error patterns
3. **Both Mode** — Requires both curl and log checks to pass

## Rollback Modes

1. **Backup Mode** — Copies a `.backup` file over the broken config
2. **Git Mode** — Runs `git checkout HEAD -- <file>` to revert to last committed version

## LLM Integration

The agent uses Groq API (free tier available) to generate human-readable explanations of failures. If the API is unavailable, it falls back to a hardcoded message so the demo never breaks.

## Real-World Integration Path

| Current (Hackathon) | Production Vision |
|---------------------|-------------------|
| Watches one JSON file | Watches Nginx, Apache, env files, K8s ConfigMaps |
| File backup rollback | GitOps revert, blue-green deployment rollback |
| Simple curl health check | Prometheus metrics, Datadog API, custom probes |
| Slack webhook | PagerDuty, Opsgenie, incident management |
| Local Python script | Docker container, K8s sidecar, systemd service |

## Demo Script (60 seconds)

1. Show Flask app running, curl `/health` returns 200
2. Simulate bad deploy: change `demo_app.json` to set `status: down`
3. Agent detects change, waits grace period, runs health check
4. Health check returns 500
5. Agent auto-rolls back and posts Slack alert with LLM reasoning
6. curl `/health` again — 200 OK, service restored

## Tech Stack

- Python 3.11+
- `watchdog` (file system monitoring)
- `requests` (HTTP health checks + Slack API)
- Flask (demo target service)
- Groq API (LLM reasoning — optional)
- git CLI (optional, for git rollback mode)

## Why This Wins

1. **Acts, not just alerts** — The agent doesn't notify a human to fix it; it fixes it itself
2. **Theatrical demo** — You break something live, and a bot heals it in front of judges
3. **Solves a universal pain** — Every developer has pushed a bad config
4. **Extensible architecture** — Easy to pitch the roadmap to K8s, GitOps, multi-service
