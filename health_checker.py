"""Health check implementations for the SRE Agent."""
import json
import re
import subprocess
import time

import requests

from config import (
    CHECK_MODE,
    HEALTH_URL,
    EXPECTED_STATUS,
    REQUEST_TIMEOUT,
    HEALTH_RETRIES,
    HEALTH_RETRY_DELAY,
    VERIFY_CONFIG_VERSION,
    VERSION_FIELD,
    TARGET_FILE,
    LOG_FILE,
    ERROR_PATTERN,
    ERROR_THRESHOLD,
    LOG_TAIL_LINES,
)


def probe(url: str, expected: int, timeout: float, retries: int, delay: float,
          verify_fn=None) -> tuple[bool, str]:
    """Hit an HTTP endpoint and check the status code.

    Retries `retries` times with `delay` backoff so a service that is still
    reloading its config isn't rolled back as a false positive
    (readiness-probe semantics). If `verify_fn` is given, a 2xx-ok response
    must ALSO pass it (e.g. version verification); verify failures are
    retried like any other failure.

    Returns:
        (is_healthy, reason_string)
    """
    retries = max(0, retries)
    delay = max(0.0, delay)
    last_reason = "Unknown failure"
    for attempt in range(1, retries + 2):  # 1 initial + N retries
        try:
            resp = requests.get(url, timeout=timeout)
            if resp.status_code == expected:
                if verify_fn is not None:
                    v_ok, v_reason = verify_fn(resp)
                    if not v_ok:
                        last_reason = v_reason
                    else:
                        return True, f"HTTP {resp.status_code} OK"
                else:
                    return True, f"HTTP {resp.status_code} OK"
            else:
                # Surface the service's OWN diagnosis (e.g. the /health body's
                # "reason" field) so the alert/LLM know WHICH knob broke
                last_reason = f"HTTP {resp.status_code} (expected {expected})"
                try:
                    body = resp.json()
                    if isinstance(body, dict) and body.get("reason"):
                        last_reason += f" — {body['reason']}"
                except (ValueError, AttributeError):
                    pass
        except requests.ConnectionError as e:
            last_reason = f"Connection refused: {e}"
        except requests.Timeout:
            last_reason = f"Request timed out after {timeout}s"
        except requests.RequestException as e:
            last_reason = f"Request failed: {e}"

        if attempt <= retries:
            time.sleep(delay)
    return False, last_reason


def _disk_version():
    """The VERSION_FIELD from the on-disk config.

    Returns:
        (version_or_None, error_or_None) — a readable config WITHOUT the
        version field yields (None, None); an unreadable/missing config
        yields (None, error_message).
    """
    try:
        with open(TARGET_FILE, "r") as f:
            return json.load(f).get(VERSION_FIELD), None
    except FileNotFoundError:
        return None, "config file missing"
    except (OSError, ValueError, AttributeError):
        return None, "cannot read config version from disk"


def _verify_served_version(resp) -> tuple[bool, str]:
    """Is the service serving the CURRENT on-disk config?

    Fail-closed on any real doubt (stale/mismatch, unreadable disk config,
    missing field in the response) so a stale/caching service can never pass
    the probe and poison the backup. Configs that simply don't carry a
    version field are skipped (nothing to verify) rather than fought.
    """
    disk_version, disk_err = _disk_version()
    try:
        served = resp.json().get(VERSION_FIELD)
    except (ValueError, AttributeError):
        return False, f"no '{VERSION_FIELD}' field in health response (cannot verify)"
    if disk_err:
        return False, f"{disk_err} (fail closed)"
    if disk_version is None:
        return True, ""  # config has no version field — nothing to verify
    if served is None:
        return False, f"no '{VERSION_FIELD}' field in health response (cannot verify)"
    if served != disk_version:
        return False, f"service serving v{served}, disk has v{disk_version} — config not loaded (stale)"
    return True, ""


def check_curl() -> tuple[bool, str]:
    """Probe the configured health endpoint, optionally verifying the served
    config version matches the on-disk config (VERIFY_CONFIG_VERSION).

    Returns:
        (is_healthy, reason_string)
    """
    verify = _verify_served_version if VERIFY_CONFIG_VERSION else None
    return probe(HEALTH_URL, EXPECTED_STATUS, REQUEST_TIMEOUT,
                 HEALTH_RETRIES, HEALTH_RETRY_DELAY, verify_fn=verify)


def recovery_probe() -> tuple[bool, str]:
    """Probe used AFTER rollback+reload to confirm recovery.

    Uses a larger retry budget than the incident probe so a service that is
    still mid-reload isn't falsely reported as down.

    Returns:
        (is_healthy, reason_string)
    """
    verify = _verify_served_version if VERIFY_CONFIG_VERSION else None
    return probe(HEALTH_URL, EXPECTED_STATUS, REQUEST_TIMEOUT,
                 max(HEALTH_RETRIES, 3), HEALTH_RETRY_DELAY, verify_fn=verify)


def check_logs() -> tuple[bool, str]:
    """Tail the log file and count error patterns.

    Returns:
        (is_healthy, reason_string)
    """
    try:
        result = subprocess.run(
            ["tail", "-n", str(LOG_TAIL_LINES), LOG_FILE],
            capture_output=True, text=True, check=False
        )
        if result.returncode != 0:
            return False, f"Cannot read log file: {result.stderr.strip()}"

        lines = [l for l in result.stdout.strip().split("\n") if l]
        error_count = sum(1 for line in lines if re.search(ERROR_PATTERN, line))

        if error_count >= ERROR_THRESHOLD:
            return False, f"Found {error_count} errors in last {LOG_TAIL_LINES} lines (threshold: {ERROR_THRESHOLD})"
        return True, f"Only {error_count} errors in last {LOG_TAIL_LINES} lines"
    except FileNotFoundError:
        return False, f"Log file not found: {LOG_FILE}"
    except Exception as e:
        return False, f"Log check failed: {e}"


def is_healthy() -> tuple[bool, str]:
    """Run health check(s) based on CHECK_MODE.

    Returns:
        (is_healthy, reason_string)
    """
    if CHECK_MODE == "curl":
        return check_curl()

    elif CHECK_MODE == "log":
        return check_logs()

    else:  # "both" — both must pass
        curl_ok, curl_reason = check_curl()
        log_ok, log_reason = check_logs()

        if not curl_ok:
            return False, f"Curl failed: {curl_reason}"
        if not log_ok:
            return False, f"Log failed: {log_reason}"
        return True, f"All checks passed | curl: {curl_reason}, log: {log_reason}"
