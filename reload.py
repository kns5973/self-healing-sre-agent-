"""Config reload strategies for the SRE Agent.

Rolling a file back is only half the fix: a service that caches its config
in memory keeps serving the broken config until it reloads. This module
gives the agent a pluggable way to actually recover the service.

Strategies (RELOAD_METHOD):
- "none"    do nothing (stateless services that re-read per request)
- "http"    POST to a reload endpoint (RELOAD_URL)
- "sighup"  send SIGHUP to a process (RELOAD_PID or RELOAD_PID_FILE)
- "command" run an arbitrary shell command (RELOAD_COMMAND)

reload_config() never raises — failures are returned as messages so the
heal/alert path always completes.
"""
import os
import signal
import subprocess

import requests

from config import (
    RELOAD_METHOD,
    RELOAD_URL,
    RELOAD_COMMAND,
    RELOAD_PID,
    RELOAD_PID_FILE,
    RELOAD_TIMEOUT,
)


def _resolve_pid():
    """PID from RELOAD_PID, or from RELOAD_PID_FILE if set."""
    if RELOAD_PID:
        try:
            return int(RELOAD_PID)
        except ValueError:
            pass
    if RELOAD_PID_FILE:
        try:
            with open(RELOAD_PID_FILE, "r") as f:
                return int(f.read().strip())
        except (OSError, ValueError):
            pass
    return None


def reload_config() -> tuple[bool, str]:
    """Run the configured reload strategy.

    Returns:
        (ok, human-readable result)
    """
    # Outer guard is intentional: the heal path depends on this never raising
    # (a raising reload would mislabel a successful rollback as a failure).
    try:
        method = (RELOAD_METHOD or "none").lower()

        if method == "none":
            return True, "no reload configured (RELOAD_METHOD=none)"

        if method == "http":
            try:
                resp = requests.post(RELOAD_URL, timeout=RELOAD_TIMEOUT)
                if resp.status_code == 200:
                    return True, f"HTTP reload {RELOAD_URL} → {resp.status_code}"
                return False, f"HTTP reload {RELOAD_URL} → {resp.status_code}"
            except requests.RequestException as e:
                return False, f"HTTP reload failed: {e}"

        if method == "sighup":
            pid = _resolve_pid()
            if pid is None:
                return False, "SIGHUP reload: no PID (set RELOAD_PID or RELOAD_PID_FILE)"
            try:
                os.kill(pid, signal.SIGHUP)
                return True, f"SIGHUP sent to PID {pid}"
            except OSError as e:  # includes ProcessLookupError (no such process)
                return False, f"SIGHUP failed: {e}"

        if method == "command":
            if not RELOAD_COMMAND:
                return False, "command reload: RELOAD_COMMAND is empty"
            try:
                result = subprocess.run(
                    RELOAD_COMMAND, shell=True, capture_output=True,
                    text=True, timeout=RELOAD_TIMEOUT,
                )
                if result.returncode == 0:
                    return True, f"reload command OK: {RELOAD_COMMAND}"
                return False, f"reload command failed ({result.returncode}): {result.stderr.strip()}"
            except subprocess.TimeoutExpired:
                return False, f"reload command timed out: {RELOAD_COMMAND}"
            except OSError as e:
                return False, f"reload command error: {e}"

        return False, f"unknown RELOAD_METHOD: {method}"
    except Exception as e:
        # Never let the reload step break the heal/alert path
        return False, f"reload step error: {e}"
