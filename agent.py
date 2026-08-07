"""Self-Healing SRE Agent — Main Orchestrator.

Watches a config file (and, in GATE_MODE=on, a staged file) for changes.
After a settle period, runs health checks. If health fails, it records the
incident, automatically rolls back, and alerts the team. Recurring identical
failures escalate to a human and pause auto-heal.
"""
import os
import queue
import threading
import time
from datetime import datetime

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

from config import (
    TARGET_FILE,
    BACKUP_FILE,
    STAGED_FILE,
    GATE_MODE,
    CANARY_URL,
    GRACE_PERIOD,
    SETTLE_PERIOD,
    CHECK_MODE,
    ROLLBACK_METHOD,
    GROQ_API_KEY,
    MAX_ROLLBACKS,
)
from health_checker import is_healthy, recovery_probe
from rollback import create_backup, rollback, save_broken_version
from notifier import alert, make_diff
from reasoning import generate_reasoning
from reload import reload_config
from gate import stage_and_probe, promote, reject
from state import (
    load_state,
    save_state,
    hash_text,
    mark_last_good,
    record_rollback,
    in_stand_down,
    should_escalate,
    escalate,
)


class AgentHandler(FileSystemEventHandler):
    """Routes watchdog events to the heal cycle and/or the release gate.

    All work runs on a worker thread so the watchdog observer never blocks
    during settle waits, probes, or LLM calls.
    """

    def __init__(self):
        self.cooldown = 3  # seconds — debounce rapid editor saves
        self.last_modified = {}      # target path -> last event timestamp
        self._self_write = {}        # target path -> (mtime_ns, timestamp)
        self._lock = threading.Lock()  # guards the two dicts (watchdog + worker threads)
        self._jobs = queue.Queue()
        threading.Thread(target=self._worker, daemon=True).start()

    # ── worker thread ────────────────────────────────────────────────────
    def _worker(self):
        while True:
            fn = self._jobs.get()
            try:
                fn()
            except Exception as e:
                print(f"  ⚠️  Worker error (continuing to watch): {e}")
                try:
                    alert(f"Agent worker error: {e}", "No action taken")
                except Exception:
                    pass

    def _enqueue(self, fn):
        self._jobs.put(fn)

    # ── helpers ──────────────────────────────────────────────────────────
    @staticmethod
    def _key(path):
        return os.path.abspath(path)

    @staticmethod
    def _is_target(path, target):
        return bool(path) and os.path.abspath(path) == os.path.abspath(target)

    def _prep_self_write(self, path):
        """Mark that we are about to write `path` ourselves.

        Recorded BEFORE the write so the write's own watchdog event is
        suppressed even if it races the post-write marker — previously the
        event could arrive before _remember_self_write ran and slip past
        both suppression and the debounce window, causing a phantom second
        heal cycle. mtime_ns=None means "hard window only" until the write
        lands and _remember_self_write records the real mtime.
        """
        key = self._key(path)
        with self._lock:
            self._self_write[key] = (None, time.time())

    def _remember_self_write(self, path):
        key = self._key(path)
        try:
            mtime = os.stat(path).st_mtime_ns
        except OSError:
            with self._lock:
                self._self_write.pop(key, None)
            return
        with self._lock:
            self._self_write[key] = (mtime, time.time())

    def _is_self_write(self, path) -> bool:
        """True if an event for this file is likely caused by the agent's own write.

        Suppresses events for 1.5s after a self-write (hard window, catches
        events that race the marker being recorded), and afterwards any event
        whose mtime still matches. A genuine edit with a different mtime passes.
        """
        key = self._key(path)
        with self._lock:
            marker = self._self_write.get(key)
            if not marker:
                return False
            mtime_ns, when = marker
            age = time.time() - when
            if age > 5:  # stale marker — stop suppressing
                self._self_write.pop(key, None)
                return False
            if age < 1.5:
                return True  # hard window — suppress regardless of mtime
        if mtime_ns is None:
            # Pre-write marker whose real write never confirmed — stale
            with self._lock:
                self._self_write.pop(key, None)
            return False
        try:
            return os.stat(path).st_mtime_ns == mtime_ns
        except OSError:
            return False

    def _debounced(self, path) -> bool:
        key = self._key(path)
        now = time.time()
        with self._lock:
            if now - self.last_modified.get(key, 0.0) < self.cooldown:
                return False
            self.last_modified[key] = now
        return True

    def _maybe_trigger(self, path, cycle):
        # Self-writes are filtered FIRST so a suppressed event does not
        # advance the debounce timer and swallow a genuine follow-up edit.
        if self._is_self_write(path):
            return
        if not self._debounced(path):
            return
        self._enqueue(cycle)

    # ── watchdog event handlers ──────────────────────────────────────────
    def on_modified(self, event):
        if not event.is_directory:
            self._route(event.src_path)

    def on_created(self, event):
        if not event.is_directory:
            self._route(event.src_path)

    def on_deleted(self, event):
        if not event.is_directory:
            self._route(event.src_path)

    def on_moved(self, event):
        if event.is_directory:
            return
        self._route(event.dest_path)
        if self._is_target(event.src_path, TARGET_FILE) and not self._is_target(event.dest_path, TARGET_FILE):
            self._route(event.src_path)  # live file renamed away -> heal
        elif self._is_target(event.src_path, STAGED_FILE) and not self._is_target(event.dest_path, STAGED_FILE):
            self._route(event.src_path)

    def _route(self, path):
        if self._is_target(path, TARGET_FILE):
            self._maybe_trigger(TARGET_FILE, self._heal_cycle)
        elif GATE_MODE == "on" and self._is_target(path, STAGED_FILE):
            self._maybe_trigger(STAGED_FILE, self._gate_cycle)

    # ── settle wait ──────────────────────────────────────────────────────
    def _wait_for_settle(self, path):
        """Wait until the file is stable for SETTLE_PERIOD, capped at
        GRACE_PERIOD total, so bursty writes collapse into one check."""
        try:
            last_mtime = os.stat(path).st_mtime_ns
        except OSError:
            return
        waited = stable_for = 0.0
        while waited < GRACE_PERIOD:
            time.sleep(0.5)
            waited += 0.5
            try:
                mtime = os.stat(path).st_mtime_ns
            except OSError:
                return
            if mtime == last_mtime:
                stable_for += 0.5
                if stable_for >= SETTLE_PERIOD:
                    return
            else:
                stable_for = 0.0
                last_mtime = mtime

    # ── heal cycle ───────────────────────────────────────────────────────
    def _heal_cycle(self):
        try:
            ts = datetime.now().strftime("%H:%M:%S")
            print(f"\n[{ts}] 🔍 Change detected: {TARGET_FILE}")
            print(f"[{ts}] ⏳ Waiting for config to settle (≤ {GRACE_PERIOD}s)...")
            self._wait_for_settle(TARGET_FILE)

            print(f"[{datetime.now().strftime('%H:%M:%S')}] 🔎 Running health checks (mode: {CHECK_MODE})...")
            healthy, reason = is_healthy()

            if healthy:
                print(f"  ✅ System healthy: {reason}")
                create_backup()
                state = load_state()
                mark_last_good(state, TARGET_FILE)
                save_state(state)
                print("  💾 Backup + last-known-good updated.")
                return

            print(f"  ❌ ISSUE DETECTED: {reason}")

            # Snapshot the BROKEN content BEFORE rollback (diff / LLM / hash)
            try:
                with open(TARGET_FILE, "r") as f:
                    broken_snapshot = f.read()
            except OSError:
                broken_snapshot = ""
            broken_hash = hash_text(broken_snapshot) if broken_snapshot else ""

            state = load_state()
            if in_stand_down(state):
                print("  🛑 Maintenance mode (escalated earlier) — auto-heal paused, manual intervention required")
                alert(
                    f"{reason}\n\n🧠 Auto-heal is paused (recurring failure escalated earlier). Manual intervention required.",
                    "SKIPPED — stand-down active",
                )
                return

            recurring = should_escalate(state, broken_hash)
            if recurring:
                escalate(state, broken_hash, reason)
                print(f"  🚨 Recurring identical failure (≥{MAX_ROLLBACKS}x) — escalating to human, pausing auto-heal")
                alert(
                    f"🚨 RECURRING FAILURE (≥{MAX_ROLLBACKS}x identical): {reason}",
                    "ESCALATED — auto-heal will pause after this rollback",
                )
            else:
                save_state(state)

            # What changed: last good (backup) vs. broken (pre-rollback)
            try:
                with open(BACKUP_FILE, "r") as f:
                    last_good_text = f.read()
            except OSError:
                last_good_text = ""
            diff = make_diff(last_good_text, broken_snapshot)

            broken_path = save_broken_version()
            self._prep_self_write(TARGET_FILE)  # suppress our own write's event
            action = rollback()
            print(f"  ✅ Rollback complete: {action}")

            self._remember_self_write(TARGET_FILE)

            # Reload the service so the rollback actually takes effect
            reload_ok, reload_msg = reload_config()
            if not reload_ok:
                reload_msg = f"⚠️ {reload_msg}"
            print(f"  ♻️  Reload: {reload_msg}")

            # Verify the service actually recovered (generous retry budget)
            recovered, recover_reason = recovery_probe()
            if recovered:
                recovery_msg = f"✅ Service verified recovered ({recover_reason})"
                print(f"  {recovery_msg}")
            else:
                recovery_msg = f"⚠️ Service not yet verified after rollback+reload: {recover_reason} — escalation recommended"
                print(f"  {recovery_msg}")

            record_rollback(state, broken_hash, reason, action)
            mark_last_good(state, TARGET_FILE)
            save_state(state)

            reasoning = self._bounded_reasoning(reason, broken_snapshot, diff)
            full_reason = f"{reason}\n\n🧠 Agent reasoning:\n{reasoning}"
            if recurring:
                full_reason += f"\n🚨 Escalated: same broken config seen ≥{MAX_ROLLBACKS} times."
            full_reason += f"\n♻️ Config reload: {reload_msg}"
            full_reason += f"\n{recovery_msg}"
            alert(full_reason, action, broken_path, diff=diff)
        except Exception as e:
            print(f"  ⚠️  Error handling change (continuing to watch): {e}")
            try:
                alert(f"Self-healing failed: {e}", "No rollback performed — manual intervention required")
            except Exception:
                pass

    def _bounded_reasoning(self, reason: str, snapshot: str, diff: str = "", timeout: float = 6.0) -> str:
        """LLM reasoning that never blocks the heal/alert path for long."""
        out = {}

        def run():
            out["r"] = generate_reasoning(reason, snapshot, diff)

        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(timeout)
        return out.get("r") or f"Health check failed: {reason}. Auto-rollback executed to restore service."

    # ── release gate cycle ───────────────────────────────────────────────
    def _gate_cycle(self):
        if GATE_MODE != "on":
            return
        try:
            if not os.path.exists(STAGED_FILE):
                return
            ts = datetime.now().strftime("%H:%M:%S")
            print(f"\n[{ts}] 🚦 GATE: staged config changed ({STAGED_FILE})")
            self._wait_for_settle(STAGED_FILE)

            try:
                with open(STAGED_FILE, "r") as f:
                    staged_text = f.read()
            except OSError:
                return

            print(f"[{datetime.now().strftime('%H:%M:%S')}] 🚦 Probing canary ({CANARY_URL})...")
            ok, reason = stage_and_probe(staged_text)
            if ok:
                action = promote(staged_text)
                reload_ok, reload_msg = reload_config()
                if not reload_ok:
                    reload_msg = f"⚠️ {reload_msg}"
                recovered, recover_reason = recovery_probe()
                confirm = f"✅ Service verified ({recover_reason})" if recovered \
                    else f"⚠️ Not yet serving promoted config: {recover_reason}"
                print(f"  ✅ GATE: {action}")
                print(f"  ♻️  Reload: {reload_msg}")
                alert(
                    f"✅ Release gate: staged config validated and promoted.\n♻️ Config reload: {reload_msg}\n{confirm}",
                    action,
                )
            else:
                forensics = reject(staged_text)
                print(f"  ❌ GATE: REJECTED — {reason}")
                alert(
                    f"🚦 Release gate REJECTED the staged config.\nReason: {reason}",
                    "Live config untouched.",
                    broken_file=forensics,
                )
        except Exception as e:
            print(f"  ⚠️  Gate error (continuing to watch): {e}")


def main():
    """Entry point — start the file watcher (+ optional release gate)."""
    if not os.path.exists(TARGET_FILE):
        print(f"❌ Target file does not exist: {TARGET_FILE}")
        print("   Create it first, or update TARGET_FILE in config.py")
        return

    print("🚀 SRE Agent starting up...")
    handler = AgentHandler()

    # Startup reconciliation: if a config was left in a state we've never
    # validated while we were down, heal it now — but preserve the old backup
    # as the "last good" source until the reconcile passes.
    state = load_state()
    try:
        with open(TARGET_FILE, "r") as f:
            current_text = f.read()
        current_hash = hash_text(current_text) if current_text else ""
    except OSError:
        current_hash = ""

    if state.get("last_good_hash") and current_hash and current_hash != state.get("last_good_hash"):
        print("🔄 Startup reconciliation: config differs from last known good — running heal cycle.")
        handler._enqueue(handler._heal_cycle)
    else:
        create_backup()
        mark_last_good(state, TARGET_FILE)
        save_state(state)

    watch_dir = os.path.dirname(os.path.abspath(TARGET_FILE))
    if not watch_dir:
        watch_dir = "."

    observer = Observer()
    observer.schedule(handler, watch_dir, recursive=False)
    observer.start()

    print(f"\n{'=' * 60}")
    print("👁️  SRE Agent is watching")
    print(f"   File:        {TARGET_FILE}")
    print(f"   Directory:   {watch_dir}")
    print(f"   Health mode: {CHECK_MODE}")
    print(f"   Rollback:    {ROLLBACK_METHOD}")
    print(f"   Settle:      {SETTLE_PERIOD}s (max wait {GRACE_PERIOD}s)")
    print(f"   Gate:        {GATE_MODE}" + (f" ({STAGED_FILE} → canary {CANARY_URL})" if GATE_MODE == "on" else ""))
    print(f"   LLM:         {'enabled' if GROQ_API_KEY else 'disabled (fallback)'}")
    print("=" * 60)
    print("   Waiting for changes... (Ctrl+C to stop)\n")

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n🛑 Shutting down SRE Agent...")
        observer.stop()
    observer.join()
    print("👋 Agent stopped.")


if __name__ == "__main__":
    main()
