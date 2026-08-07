"""LLM-powered reasoning for the SRE Agent.

Provides human-readable explanations of what broke and why.
Falls back to a simple message if the LLM is unavailable.
"""
import requests

from config import GROQ_API_KEY, GROQ_MODEL, GROQ_TIMEOUT


def generate_reasoning(error_reason: str, config_snapshot: str, diff: str = "") -> str:
    """Generate a human-readable explanation of the failure.

    Args:
        error_reason: The health check failure message (includes the service's
            own diagnosis when available, e.g. "rate_limit_per_sec=0 — ...").
        config_snapshot: The contents of the broken config file.
        diff: Unified diff of last-good -> broken (lets the model name the
            EXACT change instead of guessing — essential for delete vs.
            malformed, which share a generic failure reason).

    Returns:
        A concise, professional explanation suitable for Slack.
    """
    if not GROQ_API_KEY:
        return f"Health check failed: {error_reason}. Auto-rollback executed to restore service."

    diff_section = (
        f"\nWhat changed (diff, last good -> broken):\n```\n{diff[:2000]}\n```\n"
        if diff else ""
    )
    prompt = f"""You are an SRE on-call agent. A config change caused a service outage.

Health check failure: {error_reason}

Current (broken) config contents:
```
{config_snapshot[:2000]}
```
{diff_section}Write a 2-sentence explanation for the engineering team Slack channel.
- Be concise, professional, and SPECIFIC: name the exact field and value that
  caused the failure (e.g. "rate_limit_per_sec was set to 0"). Do NOT guess or
  invent fields that are not in the config or diff.
- If the config file was deleted, missing, or unreadable, say so explicitly.
- Mention that a rollback was performed automatically.
- End with a reminder to review before re-deploying.
"""

    try:
        resp = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {GROQ_API_KEY}",
                "Content-Type": "application/json"
            },
            json={
                "model": GROQ_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.3,
                "max_tokens": 200
            },
            timeout=GROQ_TIMEOUT
        )
        resp.raise_for_status()
        data = resp.json()
        reasoning = data["choices"][0]["message"]["content"].strip()
        return reasoning
    except Exception as e:
        # Never let the LLM failure break the agent
        return f"Health check failed: {error_reason}. Auto-rollback executed. (LLM reasoning unavailable: {e})"
