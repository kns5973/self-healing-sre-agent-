"""Framework-free smoke test — demo-day insurance.

Verifies that imports resolve and the core decision primitives behave.
Run:  python smoke_test.py   (exit code 0 = all good)
"""
import json
import os
import sys
import tempfile
import unittest.mock as mock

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
print("-" * 40)
print(f"{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
