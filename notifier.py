"""Slack / console notification for the SRE Agent."""
import difflib
import json
import requests
from config import SLACK_WEBHOOK


def make_diff(before: str, after: str) -> str:
    """Unified diff between the last good and the broken config (empty if same)."""
    if not before or not after or before == after:
        return ""
    return "\n".join(difflib.unified_diff(
        before.splitlines(), after.splitlines(),
        fromfile="last good", tofile="new (broken)", lineterm=""
    ))


def alert(reason: str, rollback_action: str, broken_file: str = "", diff: str = ""):
    """Send an alert with the rollback details.

    If SLACK_WEBHOOK is not set, prints to console instead.
    """
    if not SLACK_WEBHOOK:
        print("\n" + "=" * 60)
        print("🔔  ALERT (no Slack webhook configured)")
        print("=" * 60)
        print(f"Reason:    {reason}")
        print(f"Action:    {rollback_action}")
        if diff:
            print("🔍 What changed:")
            print(diff)
        if broken_file:
            print(f"Forensics: {broken_file}")
        print("=" * 60 + "\n")
        return

    payload = {
        "text": "🚨 SRE Agent Auto-Rollback Triggered",
        "blocks": [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": "🤖 SRE Agent Auto-Rollback",
                    "emoji": True
                }
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*An autonomous agent detected a config-related outage and healed it.*"
                }
            },
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*Reason:*\n{reason}"},
                    {"type": "mrkdwn", "text": f"*Action:*\n{rollback_action}"},
                ]
            },
        ]
    }

    # Only include the diff block when there is an actual change to show
    if diff:
        payload["blocks"].insert(4, {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*What changed:*\n```{diff}```"
            }
        })

    try:
        resp = requests.post(SLACK_WEBHOOK, json=payload, timeout=10)
        if resp.status_code == 200:
            print("  📨 Slack alert sent successfully")
        else:
            print(f"  ⚠️  Slack returned HTTP {resp.status_code}: {resp.text}")
    except requests.RequestException as e:
        print(f"  ⚠️  Failed to send Slack alert: {e}")
