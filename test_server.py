"""Demo Flask application that reads its config from a watched file.

This simulates a real service (Nginx, API server, etc.) that depends on a
config file. The SRE Agent watches that same config file.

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


def load_config():
    """Load the current config from disk (or cache when caching is on)."""
    global _cache
    if CACHE_CONFIG and _cache is not None:
        return _cache
    try:
        with open(CONFIG_PATH) as f:
            _cache = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        _cache = {"version": "error", "status": "down"}
    return _cache


def reload_config():
    """Re-read the config from disk (clears the cache)."""
    global _cache
    _cache = None
    return load_config()


@app.route("/health")
def health():
    """Health check endpoint. Returns 200 if config says 'up', 500 if 'down'."""
    config = load_config()
    if config.get("status") == "down":
        return jsonify({
            "status": "unhealthy",
            "version": config.get("version", "unknown"),
            "reason": "Config status is 'down'"
        }), 500
    return jsonify({
        "status": "healthy",
        "version": config.get("version", "1.0")
    }), 200


@app.route("/reload", methods=["GET", "POST"])
def reload_endpoint():
    """Reload endpoint the agent can hit after rollback (RELOAD_METHOD=http)."""
    cfg = reload_config()
    return jsonify({"status": "reloaded", "config": cfg}), 200


@app.route("/")
def home():
    """Root endpoint showing current version."""
    config = load_config()
    return f"<h1>Demo App v{config.get('version', '1.0')}</h1><p>Status: {config.get('status', 'unknown')}</p>"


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
