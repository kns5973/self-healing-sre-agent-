"""Framework-free smoke test — demo-day insurance.

Verifies that imports resolve, the core decision primitives behave, AND
that the FULL heal loop (probe -> rollback -> reload -> verify -> alert)
recovers the real demo service for every broken config instance.
Run:  python smoke_test.py   (exit code 0 = all good)
"""
import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest.mock as mock

import requests

PASS = 0
FAIL = 0


def check(name, fn):
    global PASS, FAIL
    try:
        fn()
        PASS += 1
        print(f"  ✅ {name}")
    except Exception as e:
        FAIL += 1
        print(f"  ❌ {name}: {e}")


def test_imports():
    import agent          # noqa: F401
    import gate           # noqa: F401
    import health_checker  # noqa: F401
    import notifier       # noqa: F401
    import reasoning      # noqa: F401
    import rollback       # noqa: F401
    import state          # noqa: F401
    assert agent.AgentHandler is not None


def test_probe_ok():
    import health_checker as h
    with mock.patch.object(h.requests, "get") as m:
        m.return_value.status_code = 200
        ok, reason = h.probe("http://x/health", 200, 1, 0, 0)
        assert ok is True and "200" in reason


def test_probe_fails_and_retries():
    import health_checker as h
    with mock.patch.object(h.requests, "get") as m:
        m.return_value.status_code = 500
        ok, reason = h.probe("http://x/health", 200, 1, 2, 0)
        assert ok is False and "500" in reason
        assert m.call_count == 3  # 1 initial + 2 retries


def test_probe_zero_retries_clamped():
    import health_checker as h
    with mock.patch.object(h.requests, "get", side_effect=h.requests.ConnectionError("x")) as m:
        ok, reason = h.probe("http://x", 200, 1, -5, -1)  # negative inputs
        assert ok is False and "Connection refused" in reason
        assert m.call_count == 1


def test_atomic_write_and_rollback():
    import rollback as r
    with tempfile.TemporaryDirectory() as d:
        target = os.path.join(d, "cfg.json")
        backup = os.path.join(d, "cfg.json.backup")
        with open(target, "w") as f:
            f.write('{"status": "up"}')
        r.atomic_copy(target, backup)
        r.atomic_write(target, '{"status": "down"}')
        # restore via rollback primitives
        r.atomic_copy(backup, target)
        with open(target) as f:
            assert f.read() == '{"status": "up"}'
        # no leftover temp files
        leftovers = [x for x in os.listdir(d) if ".tmp." in x]
        assert not leftovers, f"temp files left behind: {leftovers}"


def test_state_roundtrip_and_escalation():
    import state as s
    with tempfile.TemporaryDirectory() as d:
        s.STATE_FILE = os.path.join(d, "agent_state.json")
        st = s.load_state()
        assert st["last_good_hash"] == ""
        h1 = s.hash_text('{"status": "up"}')
        s.mark_last_good(st, "/nonexistent")  # must not raise
        st["last_good_hash"] = h1
        s.save_state(st)
        st2 = s.load_state()
        assert st2["last_good_hash"] == h1

        s.record_rollback(st2, h1, "HTTP 500", "restore")
        s.record_rollback(st2, h1, "HTTP 500", "restore")
        assert s.identical_rollback_count(st2, h1) == 2
        # config MAX_ROLLBACKS=3 -> 3rd identical should escalate
        assert s.should_escalate(st2, h1) is True
        s.escalate(st2, h1, "HTTP 500")
        s.save_state(st2)
        assert s.in_stand_down(s.load_state()) is True
        assert s.identical_rollback_count(st2, "other-hash") == 0


def test_make_diff():
    import notifier as n
    diff = n.make_diff('{"version": "1.0"}', '{"version": "2.0"}')
    assert "-" in diff and "+" in diff
    assert n.make_diff('{"a": 1}', '{"a": 1}') == ""


def test_self_write_suppression():
    import queue as _queue
    import threading
    import agent as a

    h = a.AgentHandler.__new__(a.AgentHandler)  # bypass __init__ (worker thread)
    h.cooldown = 3
    h.last_modified = {}
    h._self_write = {}
    h._lock = threading.Lock()
    h._jobs = _queue.Queue()

    with tempfile.TemporaryDirectory() as d:
        target = os.path.join(d, "cfg.json")
        with open(target, "w") as f:
            f.write('{"status": "up"}')

        # A self-write is suppressed AND does not advance the debounce timer
        h._remember_self_write(target)
        assert h._is_self_write(target) is True
        h._maybe_trigger(target, lambda: None)
        assert h._jobs.qsize() == 0, "self-write event must not be enqueued"
        assert h.last_modified == {}, "suppressed event must not advance debounce"

        # A genuine (non-self) write passes through and is debounced once
        h._self_write = {}
        h._maybe_trigger(target, lambda: None)
        h._maybe_trigger(target, lambda: None)  # second is debounced
        assert h._jobs.qsize() == 1, "only the first genuine event enqueues"

        # A PRE-write marker (recorded BEFORE the agent's own write) also
        # suppresses that write's event even when it would race the
        # post-write marker — and must not advance the debounce timer
        h._self_write = {}
        lm_before = dict(h.last_modified)
        h._prep_self_write(target)
        assert h._is_self_write(target) is True, "pre-write marker must suppress"
        h._maybe_trigger(target, lambda: None)
        assert h._jobs.qsize() == 1, "pre-marked write must not enqueue"
        assert h.last_modified == lm_before, "pre-marked write must not advance debounce"


def test_gate_reject():
    import gate as g
    with tempfile.TemporaryDirectory() as d:
        with mock.patch.object(g, "probe", return_value=(False, "HTTP 500 (expected 200)")):
            g.CANARY_FILE = os.path.join(d, "canary.json")
            ok, reason = g.stage_and_probe('{"status": "down"}')
            assert ok is False and "500" in reason
            assert os.path.exists(g.CANARY_FILE)


def test_version_verify_probe():
    import health_checker as h

    orig_target, orig_verify, orig_field = h.TARGET_FILE, h.VERIFY_CONFIG_VERSION, h.VERSION_FIELD
    try:
        _run_version_verify_cases(h)
    finally:
        h.TARGET_FILE, h.VERIFY_CONFIG_VERSION, h.VERSION_FIELD = orig_target, orig_verify, orig_field


def _run_version_verify_cases(h):
    with tempfile.TemporaryDirectory() as d:
        cfg = os.path.join(d, "cfg.json")
        with open(cfg, "w") as f:
            json.dump({"version": "2.0", "status": "up"}, f)

        h.TARGET_FILE = cfg
        h.VERIFY_CONFIG_VERSION = True
        h.VERSION_FIELD = "version"

        # matching version -> healthy
        with mock.patch.object(h.requests, "get") as m:
            m.return_value.status_code = 200
            m.return_value.json.return_value = {"status": "healthy", "version": "2.0"}
            ok, reason = h.check_curl()
            assert ok is True, reason

        # stale version (service serving 1.0, disk has 2.0) -> fail closed
        with mock.patch.object(h.requests, "get") as m:
            m.return_value.status_code = 200
            m.return_value.json.return_value = {"status": "healthy", "version": "1.0"}
            ok, reason = h.check_curl()
            assert ok is False and "stale" in reason, reason

        # missing version field in response -> fail closed
        with mock.patch.object(h.requests, "get") as m:
            m.return_value.status_code = 200
            m.return_value.json.return_value = {"status": "healthy"}
            ok, reason = h.check_curl()
            assert ok is False and "cannot verify" in reason, reason

        # unreadable disk config -> fail closed
        h.TARGET_FILE = os.path.join(d, "missing.json")
        with mock.patch.object(h.requests, "get") as m:
            m.return_value.status_code = 200
            m.return_value.json.return_value = {"status": "healthy", "version": "1.0"}
            ok, reason = h.check_curl()
            assert ok is False and "fail closed" in reason, reason

        # config WITHOUT a version field -> verification skipped (not fought)
        nover = os.path.join(d, "nover.json")
        with open(nover, "w") as f:
            json.dump({"status": "up"}, f)
        h.TARGET_FILE = nover
        with mock.patch.object(h.requests, "get") as m:
            m.return_value.status_code = 200
            m.return_value.json.return_value = {"status": "healthy"}
            ok, reason = h.check_curl()
            assert ok is True, reason

        # verification disabled -> plain 200 passes
        h.VERIFY_CONFIG_VERSION = False
        with mock.patch.object(h.requests, "get") as m:
            m.return_value.status_code = 200
            ok, reason = h.check_curl()
            assert ok is True, reason


def test_reload_strategies():
    import reload as rl

    # none -> no-op success
    rl.RELOAD_METHOD = "none"
    ok, msg = rl.reload_config()
    assert ok is True and "none" in msg

    # http -> fails gracefully when nothing is listening
    rl.RELOAD_METHOD = "http"
    rl.RELOAD_URL = "http://localhost:9/reload"
    ok, msg = rl.reload_config()
    assert ok is False and "failed" in msg

    # http -> succeeds on 200 (mocked)
    with mock.patch.object(rl.requests, "post") as m:
        m.return_value.status_code = 200
        ok, msg = rl.reload_config()
        assert ok is True and "200" in msg

    # command -> succeeds
    rl.RELOAD_METHOD = "command"
    rl.RELOAD_COMMAND = "echo reload-ok"
    ok, msg = rl.reload_config()
    assert ok is True and "OK" in msg

    # command -> reports failure without raising
    rl.RELOAD_COMMAND = "exit 3"
    ok, msg = rl.reload_config()
    assert ok is False and "failed" in msg

    # unknown method -> graceful failure
    rl.RELOAD_METHOD = "warp-drive"
    ok, msg = rl.reload_config()
    assert ok is False and "unknown" in msg


def test_incident_matrix():
    """The FULL heal loop, against the REAL service, per broken config.

    Every other test mocks or isolates a single function. This one starts the
    actual demo server on a random port, points the agent's modules at it,
    and drives the REAL heal cycle once per broken-config instance — the
    wiring (probe fails -> rollback -> reload -> verify -> alert) included.
    """
    import agent as a
    import health_checker as h
    import rollback as r
    import state as s

    # ── snapshot module globals so nothing leaks into other checks ──────
    def snap(mod, names):
        return {n: getattr(mod, n) for n in names}

    saved = [
        snap(a, ["TARGET_FILE", "BACKUP_FILE", "GRACE_PERIOD", "SETTLE_PERIOD", "alert", "generate_reasoning"]),
        snap(r, ["TARGET_FILE", "BACKUP_FILE"]),
        snap(h, ["HEALTH_URL", "EXPECTED_STATUS", "REQUEST_TIMEOUT", "HEALTH_RETRIES", "HEALTH_RETRY_DELAY", "VERIFY_CONFIG_VERSION"]),
        snap(s, ["STATE_FILE"]),
    ]

    def restore():
        for mod, names in ((a, saved[0]), (r, saved[1]), (h, saved[2]), (s, saved[3])):
            for n, v in names.items():
                setattr(mod, n, v)

    proc = None
    try:
        with tempfile.TemporaryDirectory() as d:
            cfg = os.path.join(d, "cfg.json")
            backup = os.path.join(d, "cfg.json.backup")
            stfile = os.path.join(d, "agent_state.json")

            # a free port + the real server as a subprocess
            # seed a healthy config BEFORE the server boots (otherwise the
            # wait loop below would see 500 forever and time out)
            SAFE = json.dumps({
                "version": "1.0", "feature_flags": {"new_checkout": False},
                "rate_limit_per_sec": 100, "db_pool_size": 20,
            })
            with open(cfg, "w") as f:
                f.write(SAFE)

            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
            env = {**os.environ, "CONFIG_PATH": cfg, "DEMO_PORT": str(port)}
            # absolute path so the suite works from any cwd (judges may run it
            # from outside the repo root)
            server_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_server.py")
            proc = subprocess.Popen(
                [sys.executable, server_py],
                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            url = f"http://127.0.0.1:{port}/health"

            deadline = time.time() + 10
            while True:
                try:
                    if requests.get(url, timeout=0.5).status_code == 200:
                        break
                except requests.RequestException:
                    pass
                assert time.time() < deadline, "test server never came up"
                time.sleep(0.2)

            # point the agent at this service + temp files (fast flags: no
            # settle wait, no retry delays — the wiring is what we test)
            a.TARGET_FILE = cfg
            a.BACKUP_FILE = backup
            a.GRACE_PERIOD = 0
            a.SETTLE_PERIOD = 0
            r.TARGET_FILE = cfg
            r.BACKUP_FILE = backup
            h.HEALTH_URL = url
            h.EXPECTED_STATUS = 200
            h.REQUEST_TIMEOUT = 2
            h.HEALTH_RETRIES = 0
            h.HEALTH_RETRY_DELAY = 0
            h.VERIFY_CONFIG_VERSION = False  # version-verify is tested separately
            s.STATE_FILE = stfile

            handler = a.AgentHandler.__new__(a.AgentHandler)  # no observer thread
            handler.cooldown = 3
            handler.last_modified = {}
            handler._self_write = {}
            handler._lock = threading.Lock()

            alerts = []
            a.alert = lambda *args, **kwargs: alerts.append(args)
            a.generate_reasoning = lambda _reason, _snapshot, _diff="": "test reasoning"

            # seed: healthy state -> backup + last-known-good
            with contextlib.redirect_stdout(io.StringIO()):
                handler._heal_cycle()
            assert os.path.exists(backup), "seed heal must create a backup"

            CASES = [
                ("rate_limit_per_sec: 0", '{"version": "9.1", "rate_limit_per_sec": 0}'),
                ("db_pool_size: -5", '{"version": "9.2", "db_pool_size": -5}'),
                ("feature flag new_checkout on", '{"version": "9.3", "feature_flags": {"new_checkout": true}}'),
                ("malformed JSON", '{"version": "9.4", "rate_limit"'),
                ("non-numeric knob", '{"version": "9.5", "rate_limit_per_sec": "fast"}'),
                ("boolean knob", '{"version": "9.6", "rate_limit_per_sec": true}'),
                ("deleted file", None),
            ]

            for name, broken in CASES:
                if broken is None:
                    os.remove(cfg)
                else:
                    with open(cfg, "w") as f:
                        f.write(broken)
                with contextlib.redirect_stdout(io.StringIO()):
                    handler._heal_cycle()  # the REAL detect->rollback->verify->alert

                resp = requests.get(url, timeout=2)
                assert resp.status_code == 200, \
                    f"[{name}] service not recovered after heal: HTTP {resp.status_code} {resp.text}"
                with open(cfg) as f:
                    assert f.read() == SAFE, f"[{name}] file not restored to last known good"

            st = s.load_state()
            assert len(st.get("rollbacks", [])) == len(CASES), \
                f"expected {len(CASES)} rollbacks, got {len(st.get('rollbacks', []))}"
            assert len(alerts) == len(CASES), \
                f"expected {len(CASES)} alerts, got {len(alerts)}"
    finally:
        restore()
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def test_health_verdicts():
    """Multi-knob config: any dangerous knob → 500, all safe → 200."""
    import test_server as ts
    with tempfile.TemporaryDirectory() as d:
        cfg = os.path.join(d, "cfg.json")
        ts.CONFIG_PATH = cfg
        ts.CACHE_CONFIG = False
        ts._cache = None
        client = ts.app.test_client()

        def write(obj):
            with open(cfg, "w") as f:
                json.dump(obj, f)
            ts._cache = None

        def status():
            return client.get("/health").status_code

        # all knobs safe
        write({"version": "1.0", "feature_flags": {"new_checkout": False},
               "rate_limit_per_sec": 100, "db_pool_size": 20})
        assert status() == 200

        # rate limit throttles everything
        write({"version": "1.1", "rate_limit_per_sec": 0})
        assert status() == 500

        # db pool exhausted
        write({"version": "1.2", "db_pool_size": -5})
        assert status() == 500

        # buggy feature flag enabled
        write({"version": "1.3", "feature_flags": {"new_checkout": True}})
        assert status() == 500

        # boolean knob (bool is an int subclass — must still fail)
        write({"version": "1.4", "rate_limit_per_sec": True})
        assert status() == 500

        # missing file -> unhealthy (delete-heal scenario)
        os.remove(cfg)
        assert status() == 500

        # omitted knobs fall back to safe defaults
        write({"version": "1.5"})
        assert status() == 200


def test_gate_helpers():
    import gate as g
    with tempfile.TemporaryDirectory() as d:
        # stage_and_probe with a healthy canary -> promotes
        with mock.patch.object(g, "probe", return_value=(True, "HTTP 200 OK")) as p:
            g.CANARY_FILE = os.path.join(d, "canary.json")
            ok, reason = g.stage_and_probe('{"status": "up"}')
            assert ok is True
            assert os.path.exists(g.CANARY_FILE)


print("SRE Agent smoke test")
print("-" * 40)
check("all modules import", test_imports)
check("probe returns healthy on 200", test_probe_ok)
check("probe fails + retries on 500", test_probe_fails_and_retries)
check("probe clamps zero/negative retries", test_probe_zero_retries_clamped)
check("atomic writes + rollback restore", test_atomic_write_and_rollback)
check("state roundtrip + escalation", test_state_roundtrip_and_escalation)
check("config diff generation", test_make_diff)
check("self-write suppression + debounce", test_self_write_suppression)
check("gate rejects bad canary", test_gate_reject)
check("version-verify probe (stale/fail-closed)", test_version_verify_probe)
check("reload strategies (none/http/command)", test_reload_strategies)
check("gate stage-and-probe", test_gate_helpers)
check("multi-knob health verdicts", test_health_verdicts)
check("incident matrix: 7 broken configs, FULL heal loop each", test_incident_matrix)
print("-" * 40)
print(f"{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
