"""Release gate for the SRE Agent.

Validate-before-apply: a proposed config (STAGED_FILE) is written to a
canary location, probed via CANARY_URL, and only promoted to the live
TARGET_FILE if healthy. Bad proposals are rejected with the live config
left untouched — the healer still guards direct writes to TARGET_FILE.
"""
import os
from datetime import datetime

from config import (
    TARGET_FILE,
    CANARY_FILE,
    CANARY_URL,
    EXPECTED_STATUS,
    REQUEST_TIMEOUT,
    HEALTH_RETRIES,
    HEALTH_RETRY_DELAY,
)
from health_checker import probe
from rollback import atomic_write, prune_forensics


def stage_and_probe(staged_text: str) -> tuple[bool, str]:
    """Write the proposed config to the canary location and probe it.

    Returns:
        (canary_healthy, reason_string)
    """
    try:
        atomic_write(CANARY_FILE, staged_text)
    except OSError as e:
        return False, f"Could not write canary config: {e}"
    return probe(CANARY_URL, EXPECTED_STATUS, REQUEST_TIMEOUT, HEALTH_RETRIES, HEALTH_RETRY_DELAY)


def promote(staged_text: str) -> str:
    """Promote the validated config to the live target (atomic)."""
    atomic_write(TARGET_FILE, staged_text)
    return f"Promoted staged config to {TARGET_FILE}"


def reject(staged_text: str) -> str:
    """Save the rejected proposal for forensics; live config untouched."""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = f"{TARGET_FILE}.rejected.{timestamp}"
    try:
        atomic_write(path, staged_text)
        prune_forensics(f"{TARGET_FILE}.rejected")
    except OSError as e:
        print(f"  ⚠️  Could not save rejected config: {e}")
        return ""
    print(f"  📋 Rejected config saved: {path}")
    return path
