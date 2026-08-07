"""Demo Flask application that reads its config from a watched file.

This simulates a real service (Nginx, API server, etc.) that depends on a
config file with MULTIPLE settings. The SRE Agent watches that same file.

The config is deliberately realistic: several knobs, any one of which can
take the service down if set to a dangerous value. /health is the single
verdict the agent reads — the agent never needs to know WHICH knob broke.

With CACHE_CONFIG=1 the service behaves like a real app: it reads the config
once and serves it from memory until /reload or SIGHUP. So restoring the
file alone does NOT heal it — the agent's reload step (RELOAD_METHOD) is
what actually recovers the service.
"""
import json
import os
import signal

from flask import Flask, jsonify

app = Flask(__name__)
# Config path + port are env-configurable so the same demo service can act
# as the live app (:5000) and as the gate's canary (:5001).
# (Named DEMO_PORT to avoid colliding with platform PORT env vars.)
CONFIG_PATH = os.getenv("CONFIG_PATH", "./demo_app.json")
PORT = int(os.getenv("DEMO_PORT", "5000"))
CACHE_CONFIG = os.getenv("CACHE_CONFIG", "0") == "1"

_cache = None  # in-memory copy of the config (only used when CACHE_CONFIG=1)

# Defaults are the "last known good" values — a config that omits a knob
# behaves as if the knob were set safely.
DEFAULTS = {
    "version": "1.0",
    "feature_flags": {},
    "rate_limit_per_sec": 100,
    "db_pool_size": 20,
}


def load_config():
    """Load the current config from disk (or cache when caching is on)."""
    global _cache
    if CACHE_CONFIG and _cache is not None:
        return _cache
    try:
        with open(CONFIG_PATH) as f:
            _cache = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        _cache = {"version": "error"}
    if not isinstance(_cache, dict):
        _cache = {"version": "error"}
    return _cache


def reload_config():
    """Re-read the config from disk (clears the cache)."""
    global _cache
    _cache = None
    return load_config()


def _validate(config: dict):
    """Return a failure reason if the config is dangerous, else None.

    Each knob is judged independently — any one being wrong is enough to
    take the service down, and the agent doesn't need to know which one it
    was to recover (it restores the last known good file wholesale).
    """
    if not isinstance(config, dict) or config.get("version") == "error":
        return "config file missing or unreadable"
    rate = config.get("rate_limit_per_sec", DEFAULTS["rate_limit_per_sec"])
    # bool is a subclass of int in Python — reject it explicitly so a boolean
    # knob (nonsense config) fails instead of silently counting as 0/1.
    if isinstance(rate, bool) or not isinstance(rate, (int, float)) or rate <= 0:
        return f"rate_limit_per_sec={rate} — all requests throttled"
    pool = config.get("db_pool_size", DEFAULTS["db_pool_size"])
    if isinstance(pool, bool) or not isinstance(pool, (int, float)) or pool <= 0:
        return f"db_pool_size={pool} — cannot open database connections"
    flags = config.get("feature_flags", {})
    if isinstance(flags, dict) and flags.get("new_checkout") is True:
        return "feature flag 'new_checkout' is enabled (known-buggy path)"
    return None


@app.route("/health")
def health():
    """Health check endpoint. 200 if every knob is safe, 500 otherwise."""
    config = load_config()
    reason = _validate(config)
    if reason:
        return jsonify({
            "status": "unhealthy",
            "version": config.get("version", DEFAULTS["version"]),
            "reason": reason,
        }), 500
    return jsonify({
        "status": "healthy",
        "version": config.get("version", DEFAULTS["version"]),
    }), 200


@app.route("/reload", methods=["GET", "POST"])
def reload_endpoint():
    """Reload endpoint the agent can hit after rollback (RELOAD_METHOD=http)."""
    cfg = reload_config()
    return jsonify({"status": "reloaded", "config": cfg}), 200


@app.route("/")
def home():
    """Root endpoint showing the current settings."""
    config = load_config()
    return (
        f"<h1>Demo App v{config.get('version', '?')}</h1>"
        f"<p>rate_limit: {config.get('rate_limit_per_sec', '?')} · "
        f"db_pool: {config.get('db_pool_size', '?')} · "
        f"flags: {json.dumps(config.get('feature_flags', {}))}</p>"
    )


def _sighup_handler(signum, frame):
    """SIGHUP handler — reloads the config from disk (RELOAD_METHOD=sighup)."""
    reload_config()


if __name__ == "__main__":
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _sighup_handler)
    print(f"🌐 Starting demo server on http://localhost:{PORT}")
    print(f"   Config: {CONFIG_PATH}  (cache: {'on' if CACHE_CONFIG else 'off'})")
    print(f"   Health check: http://localhost:{PORT}/health")
    print(f"   Reload:       http://localhost:{PORT}/reload  (+ SIGHUP)")
    app.run(host="0.0.0.0", port=PORT, debug=False)
