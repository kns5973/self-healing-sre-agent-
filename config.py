"""Centralized configuration for the SRE Agent."""
import os

from dotenv import load_dotenv

# Load .env if present (env vars exported in the shell take precedence)
load_dotenv()

# ── File Watching ──────────────────────────────────────────────────────────
# The file your agent watches for changes
TARGET_FILE = os.getenv("TARGET_FILE", "./demo_app.json")

# How long the config file must remain unchanged before the agent acts
# (collapses bursty editor saves into a single check)
SETTLE_PERIOD = float(os.getenv("SETTLE_PERIOD", "2"))

# Upper bound on how long to wait for the config to settle before running
# health checks anyway (gives the system time to stabilize / reload)
GRACE_PERIOD = int(os.getenv("GRACE_PERIOD", "10"))

# ── Health Check ─────────────────────────────────────────────────────────
# Mode: "curl", "log", or "both"
CHECK_MODE = os.getenv("CHECK_MODE", "curl")

# --- Curl settings ---
HEALTH_URL = os.getenv("HEALTH_URL", "http://localhost:5000/health")
EXPECTED_STATUS = int(os.getenv("EXPECTED_STATUS", "200"))
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "5"))
# Retry with backoff so a service still reloading isn't rolled back (probe semantics)
HEALTH_RETRIES = int(os.getenv("HEALTH_RETRIES", "2"))
HEALTH_RETRY_DELAY = float(os.getenv("HEALTH_RETRY_DELAY", "1"))
# Verify the service is serving the CURRENT on-disk config (compare version
# fields). Fail-closed: prevents a stale/caching service from passing the
# probe and poisoning the backup with an unverified config.
VERIFY_CONFIG_VERSION = os.getenv("VERIFY_CONFIG_VERSION", "1") == "1"
VERSION_FIELD = os.getenv("VERSION_FIELD", "version")

# --- Log settings ---
LOG_FILE = os.getenv("LOG_FILE", "./app.log")
ERROR_PATTERN = os.getenv("ERROR_PATTERN", r"ERROR|CRITICAL|Traceback")
ERROR_THRESHOLD = int(os.getenv("ERROR_THRESHOLD", "3"))
LOG_TAIL_LINES = int(os.getenv("LOG_TAIL_LINES", "50"))

# ── Rollback ─────────────────────────────────────────────────────────────
# Method: "backup" (copy .backup file) or "git" (git checkout HEAD)
ROLLBACK_METHOD = os.getenv("ROLLBACK_METHOD", "backup")
BACKUP_FILE = os.getenv("BACKUP_FILE", f"{TARGET_FILE}.backup")

# ── Notification ─────────────────────────────────────────────────────────
SLACK_WEBHOOK = os.getenv("SLACK_WEBHOOK", "")

# ── LLM Reasoning (optional) ─────────────────────────────────────────────
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.1-8b-instant")
GROQ_TIMEOUT = int(os.getenv("GROQ_TIMEOUT", "10"))

# ── Release Gate (optional) ─────────────────────────────────────────────
# "on" watches STAGED_FILE and only promotes it to TARGET_FILE if a canary
# probe passes (validate-before-apply). Live writes still hit the healer.
GATE_MODE = os.getenv("GATE_MODE", "off")
STAGED_FILE = os.getenv("STAGED_FILE", "./demo_app.staged.json")
CANARY_FILE = os.getenv("CANARY_FILE", "./demo_app.canary.json")
CANARY_URL = os.getenv("CANARY_URL", "http://localhost:5001/health")

# ── Config Reload (after rollback / gate promote) ──────────────────────
# Method: "none", "http" (POST RELOAD_URL), "sighup" (signal RELOAD_PID), "command"
RELOAD_METHOD = os.getenv("RELOAD_METHOD", "none")
RELOAD_URL = os.getenv("RELOAD_URL", "http://localhost:5000/reload")
RELOAD_COMMAND = os.getenv("RELOAD_COMMAND", "")
RELOAD_PID = os.getenv("RELOAD_PID", "")
RELOAD_PID_FILE = os.getenv("RELOAD_PID_FILE", "")
RELOAD_TIMEOUT = int(os.getenv("RELOAD_TIMEOUT", "5"))

# ── Forensics ───────────────────────────────────────────────────────────
# Keep this many .broken/.rejected forensics files (oldest pruned)
FORENSICS_KEEP = int(os.getenv("FORENSICS_KEEP", "5"))

# ── Memory / Loop Prevention ────────────────────────────────────────────
# Durable state (hashes, rollback ledger, escalation) for the agent
STATE_FILE = os.getenv("STATE_FILE", "./agent_state.json")
# Escalate (and pause auto-heal) after this many IDENTICAL broken configs
MAX_ROLLBACKS = int(os.getenv("MAX_ROLLBACKS", "3"))
# Seconds auto-heal stays paused after an escalation
STAND_DOWN = int(os.getenv("STAND_DOWN", "300"))
