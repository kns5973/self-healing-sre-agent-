"""Durable state + loop prevention for the SRE Agent.

Persists the last-known-good config hash and a rollback ledger to a JSON
file, so the agent can (a) reconcile at startup and (b) recognize a
recurring identical failure and escalate instead of healing forever.
"""
import hashlib
import json
import os
import threading
import time

from config import STATE_FILE, MAX_ROLLBACKS, STAND_DOWN

_lock = threading.Lock()

DEFAULTS = {
    "last_good_hash": "",        # sha256 of the last config that passed health
    "good_backups": [],          # capped history of good-state advances
    "rollbacks": [],             # ledger: {broken_hash, reason, action, ts}
    "escalated": [],             # escalation events
    "stand_down_until": 0.0,     # auto-heal is paused until this timestamp
}

MAX_LEDGER = 100
# Identical-failure counting window: only recent incidents count toward
# escalation, so an identical config rolled back weeks ago doesn't re-trigger
# a stand-down today.
COUNT_WINDOW = 24 * 3600


def hash_text(text: str) -> str:
    """sha256 hex digest of config content."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def hash_file(path: str) -> str:
    """sha256 hex digest of a file's content."""
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def load_state() -> dict:
    """Load state from disk, tolerating a missing/corrupt file."""
    with _lock:
        try:
            with open(STATE_FILE, "r") as f:
                state = json.load(f)
            if not isinstance(state, dict):
                raise ValueError("state is not a dict")
        except (FileNotFoundError, json.JSONDecodeError, ValueError, OSError):
            state = {}
        for key, default in DEFAULTS.items():
            state.setdefault(key, default)
        return state


def save_state(state: dict) -> None:
    """Persist state atomically (temp file + os.replace)."""
    with _lock:
        tmp = f"{STATE_FILE}.tmp.{os.getpid()}"
        with open(tmp, "w") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, STATE_FILE)


def mark_last_good(state: dict, path: str) -> None:
    """Record the current file content as the last known good state."""
    try:
        digest = hash_file(path)
    except OSError:
        return
    state["last_good_hash"] = digest
    backups = state.get("good_backups", [])
    backups.append({"hash": digest, "ts": time.time()})
    state["good_backups"] = backups[-10:]  # keep a small history


def record_rollback(state: dict, broken_hash: str, reason: str, action: str) -> None:
    """Append an entry to the rollback ledger (capped)."""
    ledger = state.get("rollbacks", [])
    ledger.append({
        "broken_hash": broken_hash,
        "reason": reason,
        "action": action,
        "ts": time.time(),
    })
    state["rollbacks"] = ledger[-MAX_LEDGER:]


def identical_rollback_count(state: dict, broken_hash: str) -> int:
    """How many times this exact broken config content has been rolled back
    within the recent window (COUNT_WINDOW)."""
    now = time.time()
    return sum(
        1 for r in state.get("rollbacks", [])
        if r.get("broken_hash") == broken_hash and now - r.get("ts", 0) <= COUNT_WINDOW
    )


def in_stand_down(state: dict) -> bool:
    """True if auto-heal is currently paused after a recent escalation."""
    return time.time() < state.get("stand_down_until", 0.0)


def escalate(state: dict, broken_hash: str, reason: str) -> None:
    """Record an escalation and pause auto-heal for STAND_DOWN seconds."""
    state["escalated"].append({
        "broken_hash": broken_hash,
        "reason": reason,
        "ts": time.time(),
    })
    state["stand_down_until"] = time.time() + STAND_DOWN


def should_escalate(state: dict, broken_hash: str) -> bool:
    """True if rolling this back again would hit the identical-failure limit."""
    if not broken_hash:
        return False
    return identical_rollback_count(state, broken_hash) + 1 >= MAX_ROLLBACKS
