"""Live demo dashboard for the SRE Agent.

A window onto the running system — it reads, it never interferes:
  * polls the demo service's /health for the big status card
  * tails the agent's log file for the live event feed + pipeline indicator
  * parses the most recent alert block to surface the LLM post-mortem
    ("AI POST-MORTEM") as a first-class panel instead of burying it in logs
  * reads agent_state.json for the stats (rollbacks / escalations / stand-down)
  * the Break/Reset buttons just write config files (same actions the
    runbook performs by hand)

The dashboard is NEVER load-bearing: if it crashes, the demo still works in
raw terminals. It needs the agent writing to a log file (make dash handles
the redirect). NOTE: the AI POST-MORTEM panel parses the agent's CONSOLE
alert block, so run WITHOUT SLACK_WEBHOOK for the demo (the webhook path
prints '📨 Slack alert sent' instead and the panel stays idle):

    make dash      # server (:5000) + agent (-> agent.log) + dashboard (:8000)

UI philosophy: deliberately zero build step — one self-contained HTML string,
vanilla JS, system fonts. It must survive venue wifi with no npm install.
"""
import glob
import json
import os
import subprocess
import time

import requests
from flask import Flask, jsonify, request

app = Flask(__name__)

DASHBOARD_PORT = int(os.getenv("DASHBOARD_PORT", "8000"))
HEALTH_URL = os.getenv("HEALTH_URL", "http://localhost:5000/health")
TARGET_FILE = os.getenv("TARGET_FILE", "./demo_app.json")
STAGED_FILE = os.getenv("STAGED_FILE", "./demo_app.staged.json")
STATE_FILE = os.getenv("STATE_FILE", "./agent_state.json")
AGENT_LOG = os.getenv("AGENT_LOG", "./agent.log")
LOG_TAIL = int(os.getenv("DASH_LOG_TAIL", "60"))  # long enough to keep a WHOLE heal iteration (🔍 Change detected → 🔔 alert) in view, not just the alert recap
AI_SCAN = int(os.getenv("DASH_AI_SCAN", "200"))   # lines to scan for the last alert block
GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.1-8b-instant")

# Healthy seed config (matches reset_demo.sh)
DEFAULT_CONFIG = {
    "version": "3.2",
    "feature_flags": {"new_checkout": False, "dark_mode": True},
    "rate_limit_per_sec": 100,
    "db_pool_size": 20,
}

# Pipeline steps, in order — keyword-matched against the agent log.
STAGES = ["detect", "settle", "probe", "rollback", "reload", "verify", "alert"]
STAGE_RULES = [
    ("detect", "Change detected"),
    ("detect", "GATE: staged config changed"),
    ("settle", "settle"),
    ("probe", "health checks"),
    ("probe", "Probing canary"),
    ("probe", "ISSUE DETECTED"),
    ("rollback", "Broken config saved"),
    ("rollback", "Rollback complete"),
    ("reload", "Reload:"),
    ("verify", "verified recovered"),
    ("verify", "not yet verified"),
    ("alert", "ALERT"),
]

# Lines that start a fresh heal/gate cycle. Anchored to the agent's own
# emoji-prefixed prints so LLM reasoning text inside an alert body can never
# be mistaken for a new cycle start.
NEW_CYCLE = ("🔍 Change detected", "🚦 GATE: staged config changed", "🔄 Startup reconciliation")


# ── helpers ─────────────────────────────────────────────────────────────
def _atomic_write(path: str, text: str):
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def _direct_write(path: str, text: str):
    """Plain in-place write (what most tools do) — fires on_modified."""
    with open(path, "w") as f:
        f.write(text)


# Deployment scenarios the UI chips trigger. Different knob, different
# failure reason — same heal loop. IMPORTANT: each scenario uses a UNIQUE
# version so its broken-content hash is distinct — the agent escalates after
# MAX_ROLLBACKS IDENTICAL failures, so identical scenario content would
# accidentally stand the agent down mid-demo. (The escalation beat is shown
# deliberately by breaking the SAME chip 3x.)
BREAK_CONFIGS = {
    "break":           '{"version": "4.1", "rate_limit_per_sec": 0}\n',
    "break_pool":      '{"version": "4.2", "db_pool_size": 0}\n',
    "break_flag":      '{"version": "4.3", "feature_flags": {"new_checkout": true}}\n',
    "break_malformed": '{ "version": "4.4", "rate_limit" \n',
    "break_rename":    '{"version": "4.5", "rate_limit_per_sec": 0}\n',
}


def _read_tail(n: int) -> list[str]:
    try:
        with open(AGENT_LOG) as f:
            lines = f.read().splitlines()
        return lines[-n:]
    except (OSError, ValueError):
        return []


def _feed_class(line: str) -> str:
    if any(k in line for k in ("❌", "REJECTED", "ISSUE DETECTED", "SKIPPED", "RECURRING")):
        return "danger"
    if "🚨" in line or "ESCALATED" in line:
        return "alert"
    if "⚠️" in line or "not yet verified" in line:
        return "warn"
    if any(k in line for k in ("✅", "verified recovered", "Rollback complete", "promoted")):
        return "good"
    if any(k in line for k in ("🔍", "⏳", "🔎")):
        return "info"
    if "🔔" in line or "=====" in line:
        return "heading"
    return "muted"


def _current_stage(lines: list[str]) -> int:
    """Index of the newest pipeline stage (by file position, newest wins).

    The 🔔 banner opens an alert block whose body re-mentions earlier stages
    ("verified recovered", "Rollback complete"), so the banner — not the body
    — is what marks the terminal stage. But a banner is only terminal if NO
    newer line started a fresh cycle: a new incident mid-flight must beat a
    stale alert that is still in the tail.
    """
    newest_start = -1          # index of the newest cycle-start line
    newest_banner = -1         # index of the newest 🔔 banner
    newest_stage_idx = -1
    newest_stage = -1
    for idx, line in enumerate(lines):
        if any(m in line for m in NEW_CYCLE):
            newest_start = idx
        if "🔔" in line:
            newest_banner = idx
        for stage, needle in STAGE_RULES:
            if needle in line:
                newest_stage_idx = idx
                newest_stage = STAGES.index(stage)
    if newest_banner > newest_start:
        return STAGES.index("alert")   # newest content is an alert block
    if newest_stage_idx >= newest_start:
        return newest_stage             # a fresh cycle is in progress
    return -1  # idle


def _extract_alert(lines: list[str]) -> dict:
    """Parse the MOST RECENT alert block (console format) from the log.

    The agent's console alert looks like:

        ==== ... ====
        🔔  ALERT (no Slack webhook configured)
        ==== ... ====
        Reason:    <reason>

        🧠 Agent reasoning:
        <LLM post-mortem, possibly multi-line>
        ♻️ Config reload: <msg>
        ✅ Service verified recovered (HTTP 200 OK)
        Action:    <rollback action>
        🔍 What changed:
        <unified diff>
        Forensics: <broken file path>
        ==== ... ====

    Returns {"present": True, ...} or {"present": False} when the log has
    no alert yet (or a Slack webhook is configured — no console block).
    """
    empty = {"present": False, "reason": "", "reasoning": "", "action": "",
             "forensics": "", "diff": ""}
    banner = next((i for i in range(len(lines) - 1, -1, -1) if "🔔" in lines[i]), None)
    if banner is None:
        return empty
    ai = dict(empty, present=True)
    reasoning, diff = [], []
    in_reasoning = in_diff = False
    for ln in lines[banner:]:
        s = ln.strip()
        if s.startswith("Reason:"):
            ai["reason"] = s[len("Reason:"):].strip()
        elif s.startswith("🧠"):
            in_reasoning = True
        elif in_reasoning:
            # Anchor to the agent's exact field labels — the LLM's own text
            # could legitimately start a line with ✅/⚠️ and must not truncate it.
            if s.startswith(("♻️ Config reload:", "✅ Service verified recovered",
                             "⚠️ Service not yet verified", "Action:")):
                in_reasoning = False
            else:
                reasoning.append(ln)
        elif s.startswith("Action:"):
            ai["action"] = s[len("Action:"):].strip()
        elif s.startswith("🔍 What changed:"):
            in_diff = True
        elif in_diff:
            if s.startswith("Forensics:"):
                ai["forensics"] = s[len("Forensics:"):].strip()
                in_diff = False
            else:
                diff.append(ln)   # includes the "--- last good" / "+++ new" headers
        elif s.startswith("Forensics:"):
            ai["forensics"] = s[len("Forensics:"):].strip()
    ai["reasoning"] = "\n".join(reasoning).strip()
    ai["diff"] = "\n".join(diff).strip()
    return ai


def _service_health() -> dict:
    try:
        resp = requests.get(HEALTH_URL, timeout=2)
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code == 200:
            return {"ok": True, "code": 200, "reason": None, "version": body.get("version", "?")}
        return {
            "ok": False, "code": resp.status_code,
            "reason": body.get("reason", f"HTTP {resp.status_code}"),
            "version": body.get("version", "?"),
        }
    except requests.RequestException as e:
        return {"ok": False, "code": 0, "reason": f"unreachable ({e.__class__.__name__})", "version": "?"}


def _disk_version() -> str:
    try:
        with open(TARGET_FILE) as f:
            return str(json.load(f).get("version", "?"))
    except (OSError, ValueError):
        return "?"


def _state_stats() -> dict:
    stats = {"rollbacks": 0, "escalations": 0, "stand_down": False}
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
        stats["rollbacks"] = len(state.get("rollbacks", []))
        stats["escalations"] = len(state.get("escalated", []))
        stats["stand_down"] = time.time() < state.get("stand_down_until", 0.0)
    except (OSError, ValueError):
        pass
    return stats


def _forensics_count() -> int:
    return len(glob.glob(f"{TARGET_FILE}.broken.*")) + len(glob.glob(f"{TARGET_FILE}.rejected.*"))


def _agent_online() -> bool:
    try:
        return subprocess.run(
            ["pgrep", "-f", "agent.py"], capture_output=True, timeout=3
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# ── API ─────────────────────────────────────────────────────────────────
@app.route("/api/status")
def api_status():
    health = _service_health()
    lines = _read_tail(LOG_TAIL)
    return jsonify({
        "health": health,
        "disk_version": _disk_version(),
        "pipeline": {"index": _current_stage(lines), "stages": STAGES},
        "feed": [{"line": l, "cls": _feed_class(l)} for l in lines],
        "ai": _extract_alert(_read_tail(AI_SCAN)),
        "model": GROQ_MODEL,
        "stats": _state_stats(),
        "forensics": _forensics_count(),
        "agent_online": _agent_online(),
        "log_present": os.path.exists(AGENT_LOG),
    })


@app.route("/api/action", methods=["POST"])
def api_action():
    """Simulate a deployment action. Each break scenario takes the service
    down a DIFFERENT way (different knob / different write style), and the
    agent heals every one — that's the demo."""
    action = (request.json or {}).get("action", "")
    if action in BREAK_CONFIGS and action != "break_rename":
        # plain write -> on_modified (the classic bad-deploy write)
        _direct_write(TARGET_FILE, BREAK_CONFIGS[action])
    elif action == "break_rename":
        # break_rename lives in BREAK_CONFIGS only to reuse its versioned
        # content, but is routed here: temp + os.replace -> on_moved
        _atomic_write(TARGET_FILE, BREAK_CONFIGS["break_rename"])
    elif action == "break_delete":
        try:
            os.remove(TARGET_FILE)                            # delete -> on_deleted
        except OSError:
            pass
    elif action == "propose_bad":
        _atomic_write(STAGED_FILE, '{"version": "3.3", "db_pool_size": 0}\n')
    elif action == "propose_good":
        _atomic_write(STAGED_FILE, '{"version": "3.3", "rate_limit_per_sec": 150}\n')
    elif action == "reset":
        _atomic_write(TARGET_FILE, json.dumps(DEFAULT_CONFIG, indent=2) + "\n")
    else:
        return jsonify({"ok": False, "error": f"unknown action: {action}"}), 400
    return jsonify({"ok": True, "action": action})


# ── page ────────────────────────────────────────────────────────────────
@app.route("/")
def index():
    return HTML


HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>SRE Agent — Live Demo</title>
<style>
  :root {
    --bg0:#060a11; --bg1:#0c1320; --panel:rgba(17,26,42,.72);
    --line:rgba(148,163,184,.14); --text:#e2e8f0; --muted:#7d8ba0;
    --green:#34d399; --red:#f87171; --amber:#fbbf24;
    --blue:#60a5fa; --violet:#a78bfa;
    --mono:'SF Mono','JetBrains Mono','Cascadia Code',Menlo,Consolas,monospace;
    --sans:'Inter',system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;
  }
  * { box-sizing:border-box; margin:0; padding:0; }
  html,body { height:100%; }
  body {
    font-family:var(--sans); color:var(--text); overflow:hidden;
    background:
      radial-gradient(1100px 560px at 12% -12%, rgba(59,130,246,.12), transparent 60%),
      radial-gradient(900px 520px at 108% 8%, rgba(167,139,250,.10), transparent 55%),
      radial-gradient(820px 600px at 50% 118%, rgba(52,211,153,.07), transparent 60%),
      var(--bg0);
  }
  /* subtle grid texture so the page isn't flat */
  body::before {
    content:""; position:fixed; inset:0; pointer-events:none;
    background-image:
      linear-gradient(rgba(148,163,184,.035) 1px, transparent 1px),
      linear-gradient(90deg, rgba(148,163,184,.035) 1px, transparent 1px);
    background-size:34px 34px;
  }
  .wrap { height:100vh; display:flex; flex-direction:column; padding:16px 18px 18px; gap:14px; }

  header { display:flex; align-items:center; justify-content:space-between; }
  .brand { display:flex; align-items:center; gap:12px; }
  .logo {
    width:38px; height:38px; border-radius:11px; display:grid; place-items:center; font-size:19px;
    background:linear-gradient(140deg, rgba(96,165,250,.22), rgba(167,139,250,.18));
    border:1px solid rgba(96,165,250,.4); box-shadow:0 0 18px rgba(96,165,250,.18);
  }
  .brand h1 { font-size:16px; font-weight:800; letter-spacing:.6px; }
  .brand .tagline { font-size:11px; color:var(--muted); margin-top:2px; letter-spacing:.3px; }
  .header-right { display:flex; gap:8px; }
  .pill {
    display:inline-flex; align-items:center; gap:7px; font-family:var(--mono); font-size:10.5px;
    letter-spacing:1px; padding:6px 12px; border-radius:99px; color:var(--muted);
    border:1px solid var(--line); background:rgba(148,163,184,.05);
  }
  .pill.live { color:var(--green); border-color:rgba(52,211,153,.4); background:rgba(52,211,153,.07); }
  .pdot { width:8px; height:8px; border-radius:50%; background:var(--muted); }
  .pdot.good { background:var(--green); box-shadow:0 0 9px var(--green); animation:blink 2s infinite; }
  .pdot.warn { background:var(--amber); box-shadow:0 0 9px var(--amber); animation:blink 1.2s infinite; }
  @keyframes blink { 50% { opacity:.35; } }

  main { flex:1; min-height:0; display:grid; grid-template-columns:310px 1fr; gap:14px; }
  .col-left { display:flex; flex-direction:column; gap:14px; min-height:0; overflow-y:auto; }
  .col-right { display:flex; flex-direction:column; gap:14px; min-height:0; }

  .panel {
    background:var(--panel); border:1px solid var(--line); border-radius:14px;
    padding:14px; backdrop-filter:blur(6px); box-shadow:0 8px 30px rgba(0,0,0,.25);
  }
  .panel-title {
    font-size:10.5px; font-weight:700; letter-spacing:1.8px; color:var(--muted);
    text-transform:uppercase; margin-bottom:12px;
  }
  .panel-title-row { display:flex; align-items:center; justify-content:space-between; margin-bottom:12px; }
  .panel-title-row .panel-title { margin-bottom:0; }

  /* ── service hero ─────────────────────────────────────────────── */
  .hero {
    border-radius:13px; padding:24px 10px; text-align:center; position:relative;
    transition:background .5s, border-color .5s, box-shadow .5s, color .5s;
  }
  .hero.good {
    background:linear-gradient(160deg, rgba(52,211,153,.17), rgba(52,211,153,.03));
    border:1px solid rgba(52,211,153,.5); color:var(--green);
    box-shadow:0 0 42px rgba(52,211,153,.14), inset 0 0 34px rgba(52,211,153,.05);
  }
  .hero.bad {
    background:linear-gradient(160deg, rgba(248,113,113,.18), rgba(248,113,113,.03));
    border:1px solid rgba(248,113,113,.55); color:var(--red);
    box-shadow:0 0 46px rgba(248,113,113,.18), inset 0 0 34px rgba(248,113,113,.06);
  }
  .hero.warn {
    background:linear-gradient(160deg, rgba(251,191,36,.15), rgba(251,191,36,.03));
    border:1px solid rgba(251,191,36,.5); color:var(--amber);
    box-shadow:0 0 40px rgba(251,191,36,.12);
  }
  .hero.flash { animation:heroflash .55s; }
  @keyframes heroflash { 0%{ transform:scale(1);} 35%{ transform:scale(1.035);} 100%{ transform:scale(1);} }
  .hero-text { font-size:32px; font-weight:800; letter-spacing:2.5px; }
  .hero-sub { font-family:var(--mono); font-size:11.5px; opacity:.8; margin-top:9px; }

  .stats { display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-top:12px; }
  .stat {
    background:rgba(9,14,24,.6); border:1px solid var(--line); border-radius:10px;
    padding:9px 6px; text-align:center;
  }
  .stat b { display:block; font-size:19px; font-weight:800; font-family:var(--mono); }
  .stat span { color:var(--muted); font-size:10px; letter-spacing:.8px; text-transform:uppercase; }

  .actions { display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-top:12px; }
  button {
    font-family:var(--sans); font-size:12.5px; font-weight:600; padding:11px 6px;
    border-radius:10px; border:1px solid var(--line); cursor:pointer;
    background:rgba(148,163,184,.06); color:var(--text);
    transition:transform .08s, background .2s, border-color .2s, box-shadow .2s;
  }
  button:hover { transform:translateY(-1px); background:rgba(148,163,184,.13); }
  button:active { transform:translateY(0); }
  button.danger { color:#fca5a5; border-color:rgba(248,113,113,.32); }
  button.danger:hover { border-color:rgba(248,113,113,.6); box-shadow:0 5px 20px rgba(248,113,113,.14); }
  button.ok { color:#6ee7b7; border-color:rgba(52,211,153,.28); }
  button.ok:hover { border-color:rgba(52,211,153,.55); box-shadow:0 5px 20px rgba(52,211,153,.13); }

  .scenarios { display:flex; flex-wrap:wrap; gap:6px; margin-top:11px; }
  .chip {
    font-family:var(--sans); font-size:11px; font-weight:600; padding:7px 10px;
    border-radius:99px; border:1px solid rgba(248,113,113,.3); color:#fca5a5;
    background:rgba(248,113,113,.05); cursor:pointer;
    transition:transform .08s, background .18s, border-color .18s;
  }
  .chip:hover { transform:translateY(-1px); background:rgba(248,113,113,.14); border-color:rgba(248,113,113,.6); }
  .chip:active { transform:none; }
  .scenario-hint { font-family:var(--mono); font-size:9.5px; color:var(--muted); margin-top:9px; line-height:1.7; }

  .left-foot { font-family:var(--mono); font-size:10px; color:var(--muted); margin-top:12px; line-height:1.7; }

  /* ── pipeline ─────────────────────────────────────────────────── */
  .pipeline { display:flex; align-items:center; gap:3px; }
  .stepwrap { display:flex; align-items:center; flex:1; min-width:0; }
  .step {
    flex:1; min-width:0; text-align:center; font-size:11px; font-weight:600; letter-spacing:.3px;
    padding:8px 2px; border-radius:9px; color:var(--muted);
    background:rgba(148,163,184,.05); border:1px solid var(--line);
    transition:all .3s; white-space:nowrap;
  }
  .step.active {
    background:linear-gradient(180deg, rgba(96,165,250,.30), rgba(59,130,246,.18));
    border-color:rgba(96,165,250,.7); color:#fff;
    animation:pulse 1.5s infinite; text-shadow:0 0 12px rgba(96,165,250,.6);
  }
  .step.done { color:var(--green); border-color:rgba(52,211,153,.35); }
  @keyframes pulse { 0%,100%{ box-shadow:0 0 12px rgba(96,165,250,.28);} 50%{ box-shadow:0 0 24px rgba(96,165,250,.55);} }
  .arrow { color:var(--muted); font-size:13px; opacity:.45; margin:0 2px; flex:none; }

  /* ── feed ─────────────────────────────────────────────────────── */
  .feed-panel { flex:1; min-height:0; display:flex; flex-direction:column; }
  .follow-pill {
    display:none; font-family:var(--mono); font-size:10.5px; color:var(--amber); cursor:pointer;
    border:1px solid rgba(251,191,36,.45); background:rgba(251,191,36,.08);
    padding:3px 11px; border-radius:99px; letter-spacing:.4px;
  }
  .follow-pill:hover { background:rgba(251,191,36,.16); }
  .feed {
    flex:1; min-height:0; overflow-y:auto; font-family:var(--mono); font-size:12px; line-height:1.6;
    background:rgba(6,10,17,.75); border:1px solid var(--line); border-radius:10px; padding:10px 12px;
  }
  .feed::-webkit-scrollbar { width:9px; }
  .feed::-webkit-scrollbar-thumb { background:rgba(148,163,184,.22); border-radius:99px; border:2px solid rgba(6,10,17,.9); }
  .feed::-webkit-scrollbar-track { background:transparent; }
  .feed div { white-space:pre-wrap; word-break:break-word; border-radius:4px; padding:0 4px; transition:background .15s; }
  .feed div:hover { background:rgba(148,163,184,.07); }
  .feed div.fresh { animation:linein .35s; }
  @keyframes linein { from { opacity:0; transform:translateY(-3px); } to { opacity:1; transform:none; } }
  .feed .muted { color:var(--muted); } .feed .info { color:#7fb3ff; } .feed .good { color:var(--green); }
  .feed .danger { color:var(--red); } .feed .warn { color:var(--amber); }
  .feed .alert { color:var(--red); font-weight:700; }
  .feed .heading { color:var(--text); font-weight:700; }

  /* ── AI post-mortem ───────────────────────────────────────────── */
  .ai-card { border-radius:14px; padding:1px; background:linear-gradient(120deg, rgba(167,139,250,.5), rgba(96,165,250,.28), rgba(52,211,153,.4)); box-shadow:0 6px 30px rgba(0,0,0,.3); }
  .ai-inner { background:rgba(12,18,30,.94); border-radius:13px; padding:13px 15px 14px; }
  .badge {
    font-family:var(--mono); font-size:10px; color:var(--violet); letter-spacing:.5px;
    border:1px solid rgba(167,139,250,.4); background:rgba(167,139,250,.09);
    padding:3px 10px; border-radius:99px; white-space:nowrap;
  }
  .ai-wait { color:var(--muted); font-size:12.5px; font-style:italic; }
  .ai-reason { color:var(--amber); font-size:12.5px; font-weight:600; }
  .ai-think {
    margin-top:9px; font-size:13px; line-height:1.65; color:#dbe4f1;
    border-left:2px solid rgba(167,139,250,.55); padding-left:11px;
    animation:linein .4s;
  }
  details.ai-details { margin-top:10px; }
  details.ai-details summary {
    cursor:pointer; font-family:var(--mono); font-size:10.5px; color:var(--muted);
    letter-spacing:.6px; list-style:none; user-select:none;
  }
  details.ai-details summary::-webkit-details-marker { display:none; }
  details.ai-details summary::before { content:"▸ "; }
  details.ai-details[open] summary::before { content:"▾ "; }
  details.ai-details summary:hover { color:var(--text); }
  .ai-raw { margin-top:9px; font-family:var(--mono); font-size:11px; line-height:1.6; color:#b6c2d4; }
  .ai-raw .k { color:var(--violet); margin-right:7px; }
  .ai-raw pre {
    margin-top:8px; padding:9px 11px; background:rgba(6,10,17,.7); border:1px solid var(--line);
    border-radius:9px; overflow-x:auto; color:#9fd0b0;
  }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand">
      <div class="logo">🛡️</div>
      <div>
        <h1>SELF-HEALING SRE AGENT</h1>
        <div class="tagline">autonomous config guardian · release gate + self-healer</div>
      </div>
    </div>
    <div class="header-right">
      <span class="pill"><span class="pdot warn" id="agentDot"></span><span id="agentTxt">AGENT …</span></span>
      <span class="pill live">● LIVE</span>
    </div>
  </header>

  <main>
    <!-- LEFT: service -->
    <section class="col-left">
      <div class="panel">
        <div class="panel-title">SERVICE</div>
        <div class="hero warn" id="hero">
          <div class="hero-text" id="heroText">…</div>
          <div class="hero-sub" id="heroSub">polling…</div>
        </div>
        <div class="stats">
          <div class="stat"><b id="sRoll">0</b><span>rollbacks</span></div>
          <div class="stat"><b id="sEsc">0</b><span>escalations</span></div>
          <div class="stat"><b id="sFor">0</b><span>forensics</span></div>
          <div class="stat"><b id="sStand">off</b><span>stand-down</span></div>
        </div>
        <div class="actions">
          <button class="danger" onclick="act('break')">💥 Break config</button>
          <button class="danger" onclick="act('propose_bad')">🚦 Bad deploy</button>
          <button class="ok" onclick="act('propose_good')">✅ Good deploy</button>
          <button class="ok" onclick="act('reset')">♻️ Reset</button>
        </div>
        <div class="panel-title" style="margin-top:15px">DEPLOYMENT SCENARIOS</div>
        <div class="scenarios">
          <button class="chip" onclick="act('break')">⚡ Rate limit</button>
          <button class="chip" onclick="act('break_pool')">🗄️ DB pool</button>
          <button class="chip" onclick="act('break_flag')">🚩 Feature flag</button>
          <button class="chip" onclick="act('break_malformed')">🧨 Malformed JSON</button>
          <button class="chip" onclick="act('break_rename')">🔀 Atomic rename</button>
          <button class="chip" onclick="act('break_delete')">🗑️ Delete file</button>
        </div>
        <div class="scenario-hint">each chip breaks the deploy a different way (knob, write style, or event) — the agent heals all of them</div>
        <div class="left-foot" id="foot"></div>
      </div>
    </section>

    <!-- RIGHT: pipeline → feed → AI -->
    <section class="col-right">
      <div class="panel">
        <div class="panel-title">AGENT PIPELINE</div>
        <div class="pipeline" id="pipeline"></div>
      </div>

      <div class="panel feed-panel">
        <div class="panel-title-row">
          <div class="panel-title">LIVE EVENT FEED</div>
          <span class="follow-pill" id="followPill" onclick="resumeFollow()">⏸ paused · click to resume ⬇</span>
        </div>
        <div class="feed" id="feed">waiting for agent log…</div>
      </div>

      <div class="ai-card">
        <div class="ai-inner">
          <div class="panel-title-row">
            <div class="panel-title">🧠 AI POST-MORTEM</div>
            <span class="badge" id="aiBadge">Groq · llama-3.1-8b-instant</span>
          </div>
          <div class="ai-wait" id="aiBody">Waiting for the agent to analyze an incident…</div>
          <details class="ai-details" id="aiDetails">
            <summary>view full alert</summary>
            <div class="ai-raw" id="aiRaw"></div>
          </details>
        </div>
      </div>
    </section>
  </main>
</div>

<script>
const $ = id => document.getElementById(id);
const feed = $('feed');
let follow = true;      // auto-scroll follows new lines
let lastCount = 0;      // feed line count (to highlight the newest line)
let lastHeroState = '';

feed.addEventListener('scroll', () => {
  const near = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 40;
  if (near !== follow) {
    follow = near;
    $('followPill').style.display = follow ? 'none' : 'inline-flex';
  }
});
function resumeFollow() { follow = true; feed.scrollTop = feed.scrollHeight; $('followPill').style.display = 'none'; }

function esc(s) { return s.replace(/[<>&]/g, c => ({'<':'&lt;','>':'&gt;','&':'&amp;'}[c])); }

function paint(d) {
  const h = d.health, pip = d.pipeline;
  // hero card
  const hero = $('hero');
  let cls, txt;
  if (h.code === 0)      { cls = 'warn'; txt = 'UNREACHABLE'; }
  else if (h.ok)         { cls = 'good'; txt = 'HEALTHY'; }
  else                   { cls = 'bad';  txt = 'UNHEALTHY'; }
  hero.className = 'hero ' + cls;
  if (cls !== lastHeroState) {
    lastHeroState = cls;
    hero.classList.remove('flash'); void hero.offsetWidth; hero.classList.add('flash');
  }
  $('heroText').textContent = txt;
  $('heroSub').textContent = h.ok
    ? 'v' + h.version + ' · disk v' + d.disk_version + ' · HTTP ' + h.code
    : (h.reason ? h.reason + ' · HTTP ' + (h.code || '—') : '…');

  // agent pill
  $('agentDot').className = 'pdot ' + (d.agent_online ? 'good' : 'warn');
  $('agentTxt').textContent = d.agent_online ? 'AGENT ONLINE' : 'AGENT DOWN';

  // stats
  $('sRoll').textContent = d.stats.rollbacks;
  $('sEsc').textContent  = d.stats.escalations;
  $('sFor').textContent  = d.forensics;
  $('sStand').textContent = d.stats.stand_down ? 'ON' : 'off';

  // pipeline
  $('pipeline').innerHTML = pip.stages.map((s, i) =>
    '<div class="stepwrap"><div class="step ' + (i === pip.index ? 'active' : (i < pip.index ? 'done' : '')) +
    '">' + s + '</div>' +
    (i < pip.stages.length - 1 ? '<div class="arrow">›</div>' : '') + '</div>'
  ).join('');

  // feed (auto-scroll respects manual scrolling)
  const n = d.feed.length, grew = n > lastCount;
  feed.innerHTML = d.feed.map((x, i) =>
    '<div class="' + x.cls + (grew && i === n - 1 ? ' fresh' : '') + '">' + esc(x.line) + '</div>'
  ).join('') || '<div class="muted">no log lines yet…</div>';
  lastCount = n;
  if (follow) feed.scrollTop = feed.scrollHeight;

  // AI post-mortem
  paintAI(d.ai || {});

  $('foot').textContent = d.log_present
    ? 'feed: tail of agent.log · state: agent_state.json'
    : '⚠️ agent.log not found — start with `make dash`';
}

let lastAIKey = '';
function paintAI(ai) {
  // Render ONLY when the content changes. Re-rendering on every poll would
  // replay the entry animation forever (the "blinking" bug).
  const body = $('aiBody'), raw = $('aiRaw');
  if (!ai.present) {
    if (lastAIKey === '__empty__') return;
    lastAIKey = '__empty__';
    body.className = 'ai-wait';
    body.textContent = 'Waiting for the agent to analyze an incident…';
    raw.innerHTML = '';
    $('aiDetails').style.display = 'none';
    return;
  }
  const key = (ai.reason||'') + '\u0000' + (ai.reasoning||'') + '\u0000' +
              (ai.action||'') + '\u0000' + (ai.forensics||'') + '\u0000' + (ai.diff||'');
  if (key === lastAIKey) return;
  lastAIKey = key;
  $('aiDetails').style.display = '';
  body.className = '';
  body.innerHTML =
    '<div class="ai-reason">' + esc(ai.reason || 'reason unavailable') + '</div>' +
    (ai.reasoning ? '<div class="ai-think">' + esc(ai.reasoning) + '</div>' : '');
  raw.innerHTML =
    (ai.action ? '<div><span class="k">action</span>' + esc(ai.action) + '</div>' : '') +
    (ai.forensics ? '<div><span class="k">forensics</span>' + esc(ai.forensics) + '</div>' : '') +
    (ai.diff ? '<pre>' + esc(ai.diff) + '</pre>' : '');
}

async function act(action) {
  await fetch('/api/action', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action})});
  refresh();
}
async function refresh() {
  try {
    const d = await (await fetch('/api/status')).json();
    paint(d);
  } catch (e) { $('heroText').textContent = 'DASHBOARD ERROR'; }
}
refresh();
setInterval(refresh, 1200);
</script>
</body>
</html>
"""


if __name__ == "__main__":
    print(f"🖥️  Dashboard: http://localhost:{DASHBOARD_PORT}")
    print(f"   Reading health from {HEALTH_URL} · agent log {AGENT_LOG} · state {STATE_FILE}")
    print(f"   AI post-mortem model: {GROQ_MODEL}")
    app.run(host="0.0.0.0", port=DASHBOARD_PORT, debug=False)
