import smtplib
import textwrap
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import TYPE_CHECKING

import requests
from dotenv import dotenv_values

if TYPE_CHECKING:
    from graph import AgentState


_ENV = dotenv_values()
DEFAULT_EDIT_LIMIT = int((_ENV.get("EDIT_LIMIT") or "5"))


# ─────────────────────────────────────────────────────────────────────────────
# Node entry point
# ─────────────────────────────────────────────────────────────────────────────

def notify_oncall(state: "AgentState") -> dict:
    """
    LangGraph node: notify the oncall developer via Slack and email.

    Both channels receive the fix summary and action buttons.
    Failures in either channel are logged but do not crash the agent.
    """
    summary      = _build_summary(state)
    branch       = state["branch_name"]
    repo         = state["repo_url"]
    namespace    = state["namespace"]
    webhook_base = (_ENV.get("AGENT_ACTION_WEBHOOK") or "http://localhost:8080/push")

    push_url    = f"{webhook_base}?branch={branch}&repo={repo}&namespace={namespace}"
    discard_url = f"{webhook_base}?action=discard&branch={branch}&namespace={namespace}"

    errors = []

    # ── Slack ─────────────────────────────────────────────────────────────────
    try:
        _send_slack(state, summary, push_url, discard_url)
    except Exception as exc:
        errors.append(f"Slack error: {exc}")

    # ── Email (SMTP app password) ─────────────────────────────────────────────
    try:
        _send_email(state, summary, push_url, discard_url)
    except Exception as exc:
        errors.append(f"Email error: {exc}")

    return {
        "notification_sent": True,
        "error": "; ".join(errors) if errors else None,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Summary builder
# ─────────────────────────────────────────────────────────────────────────────

def _build_summary(state: "AgentState") -> str:
    """Build the core fix summary if evaluate_fix hasn't already done so."""
    if state.get("fix_summary"):
        return state["fix_summary"]

    edits = state.get("file_edits", [])
    edits_desc = "\n".join(
        f"  • `{e['path']}` — {e['reason']}" for e in edits
    ) or "  (no edits applied)"

    test_icon = "✅" if state.get("test_passed") else "⚠️"
    lines = [
        f"*Crash:* {state.get('crash_reason', 'Unknown')}",
        f"*Deployment:* {state['namespace']}/{state['deployment_name']}",
        f"*Files changed:* {len(edits)}",
        edits_desc,
        f"{test_icon} Tests {'passed' if state.get('test_passed') else 'failed'}",
        f"*Edit attempts used:* {state.get('edit_attempts', 0)} / {state.get('max_retries', DEFAULT_EDIT_LIMIT)}",
    ]
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# Slack — Block Kit
# ─────────────────────────────────────────────────────────────────────────────

def _send_slack(
    state: "AgentState",
    summary: str,
    push_url: str,
    discard_url: str,
) -> None:
    """Post a Block Kit message to the Slack incoming webhook."""
    webhook = (_ENV.get("SLACK_WEBHOOK_URL") or "")
    if not webhook:
        print("[notify] SLACK_WEBHOOK_URL not set — skipping Slack")
        return

    edits     = state.get("file_edits", [])
    test_icon = "✅ Passed" if state.get("test_passed") else "⚠️ Failed"

    blocks = [
        # ── Header ───────────────────────────────────────────────────────────
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": "🚨 K8s CrashLoop — Automated Fix Ready",
            },
        },
        # ── Fields ───────────────────────────────────────────────────────────
        {
            "type": "section",
            "fields": [
                {"type": "mrkdwn", "text": f"*Deployment*\n{state['deployment_name']}"},
                {"type": "mrkdwn", "text": f"*Namespace*\n{state['namespace']}"},
                {"type": "mrkdwn", "text": f"*Files Changed*\n{len(edits)}"},
                {"type": "mrkdwn", "text": f"*Tests*\n{test_icon}"},
            ],
        },
        # ── Crash reason ─────────────────────────────────────────────────────
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*Root Cause*\n{state.get('crash_reason', 'Unknown')}",
            },
        },
        {"type": "divider"},
        # ── Summary ──────────────────────────────────────────────────────────
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": summary[:500],
            },
        },
        {"type": "divider"},
        # ── Action buttons ───────────────────────────────────────────────────
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "🚀 Push to GitHub"},
                    "style": "primary",
                    "url": push_url,
                    "action_id": "push_fix_to_github",
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "❌ Discard Fix"},
                    "style": "danger",
                    "url": discard_url,
                    "action_id": "discard_fix",
                },
            ],
        },
        # ── Context footer ────────────────────────────────────────────────────
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": (
                        f"Edit attempts: {state.get('edit_attempts', 0)}/{state.get('max_retries', DEFAULT_EDIT_LIMIT)}"
                        f"  |  Branch: `{state['branch_name']}`"
                    ),
                }
            ],
        },
    ]

    resp = requests.post(webhook, json={"blocks": blocks}, timeout=10)
    resp.raise_for_status()


# ─────────────────────────────────────────────────────────────────────────────
# Email — SMTP with app password
# ─────────────────────────────────────────────────────────────────────────────

def _send_email(
    state: "AgentState",
    summary: str,
    push_url: str,
    discard_url: str,
) -> None:
    """
    Send an HTML notification email using SMTP with an app password.

    Gmail setup:
      1. Enable 2FA on your Google account
      2. Go to myaccount.google.com → Security → App passwords
      3. Generate a password for "Mail"
      4. Set SMTP_APP_PASSWORD to that 16-character password

    Outlook / Office 365:
      Use smtp.office365.com:587 and your regular app password.
    """
    print(f"[notify] attempting email to {_ENV.get('ONCALL_EMAIL')}")
    oncall_email = (_ENV.get("ONCALL_EMAIL") or "")
    smtp_host    = (_ENV.get("SMTP_HOST") or "smtp.gmail.com")
    smtp_port    = int((_ENV.get("SMTP_PORT") or "587"))
    smtp_user    = (_ENV.get("SMTP_USER") or "")
    smtp_pass    = (_ENV.get("SMTP_APP_PASSWORD") or "")

    if not all([oncall_email, smtp_user, smtp_pass]):
        print("[notify] Email env vars not fully set — skipping email")
        return

    test_badge  = "✅ Tests Passed" if state.get("test_passed") else "⚠️ Tests Failed"
    edits       = state.get("file_edits", [])
    edit_rows   = "".join(
        f"<tr><td style='padding:6px 8px;font-family:monospace;color:#c9d1d9'>{e['path']}</td>"
        f"<td style='padding:6px 8px;color:#8b949e'>{e['reason']}</td></tr>"
        for e in edits
    ) or "<tr><td colspan='2' style='padding:6px 8px;color:#8b949e'>No edits applied</td></tr>"

    html = textwrap.dedent(f"""
    <!DOCTYPE html>
    <html>
    <head><meta charset="utf-8"></head>
    <body style="margin:0;padding:0;background:#0d1117;font-family:system-ui,sans-serif;">
    <table width="100%" cellpadding="0" cellspacing="0"
           style="max-width:640px;margin:32px auto;background:#161b22;
                  border:1px solid #30363d;border-radius:8px;overflow:hidden;">
      <!-- Header -->
      <tr>
        <td style="background:#1f2937;padding:24px 32px;">
          <span style="font-size:22px;font-weight:700;color:#f0f6fc;">
            🚨 K8s CrashLoop — Automated Fix Ready
          </span>
        </td>
      </tr>

      <!-- Fields -->
      <tr>
        <td style="padding:24px 32px 0;">
          <table width="100%" cellpadding="0" cellspacing="0">
            <tr>
              <td style="width:50%;vertical-align:top;">
                <p style="margin:0 0 4px;color:#8b949e;font-size:12px;">DEPLOYMENT</p>
                <p style="margin:0;color:#f0f6fc;font-weight:600;">{state['deployment_name']}</p>
              </td>
              <td style="width:50%;vertical-align:top;">
                <p style="margin:0 0 4px;color:#8b949e;font-size:12px;">NAMESPACE</p>
                <p style="margin:0;color:#f0f6fc;font-weight:600;">{state['namespace']}</p>
              </td>
            </tr>
            <tr><td colspan="2" style="height:16px;"></td></tr>
            <tr>
              <td style="vertical-align:top;">
                <p style="margin:0 0 4px;color:#8b949e;font-size:12px;">FILES CHANGED</p>
                <p style="margin:0;color:#f0f6fc;font-weight:600;">{len(edits)}</p>
              </td>
              <td style="vertical-align:top;">
                <p style="margin:0 0 4px;color:#8b949e;font-size:12px;">TESTS</p>
                <p style="margin:0;color:#f0f6fc;font-weight:600;">{test_badge}</p>
              </td>
            </tr>
          </table>
        </td>
      </tr>

      <!-- Root cause -->
      <tr>
        <td style="padding:20px 32px 0;">
          <p style="margin:0 0 6px;color:#8b949e;font-size:12px;text-transform:uppercase;
                    letter-spacing:.06em;">Root Cause</p>
          <p style="margin:0;color:#f0f6fc;background:#0d1117;padding:12px 16px;
                    border-radius:6px;font-family:monospace;font-size:13px;
                    border-left:3px solid #f85149;">
            {state.get('crash_reason', 'Unknown')}
          </p>
        </td>
      </tr>

      <!-- Files changed table -->
      <tr>
        <td style="padding:20px 32px 0;">
          <p style="margin:0 0 8px;color:#8b949e;font-size:12px;text-transform:uppercase;
                    letter-spacing:.06em;">Changes</p>
          <table width="100%" cellpadding="0" cellspacing="0"
                 style="background:#0d1117;border-radius:6px;border:1px solid #30363d;">
            <tr style="background:#1f2937;">
              <th style="padding:8px;text-align:left;color:#8b949e;font-size:12px;">File</th>
              <th style="padding:8px;text-align:left;color:#8b949e;font-size:12px;">Reason</th>
            </tr>
            {edit_rows}
          </table>
        </td>
      </tr>

      <!-- Buttons -->
      <tr>
        <td style="padding:28px 32px;">
          <table cellpadding="0" cellspacing="0">
            <tr>
              <td style="padding-right:12px;">
                <a href="{push_url}"
                   style="display:inline-block;padding:12px 24px;background:#238636;
                          color:#fff;text-decoration:none;border-radius:6px;
                          font-weight:600;font-size:14px;">
                  🚀 Push to GitHub
                </a>
              </td>
              <td>
                <a href="{discard_url}"
                   style="display:inline-block;padding:12px 24px;background:#21262d;
                          color:#f85149;text-decoration:none;border-radius:6px;
                          font-weight:600;font-size:14px;border:1px solid #f85149;">
                  ❌ Discard Fix
                </a>
              </td>
            </tr>
          </table>
        </td>
      </tr>

      <!-- Footer -->
      <tr>
        <td style="padding:16px 32px;border-top:1px solid #30363d;
                   color:#484f58;font-size:12px;">
          Branch: <code style="color:#8b949e">{state['branch_name']}</code>
          &nbsp;·&nbsp;
          Edit attempts: {state.get('edit_attempts', 0)}/{state.get('max_retries', DEFAULT_EDIT_LIMIT)}
          &nbsp;·&nbsp; K8s First Responder Agent
        </td>
      </tr>
    </table>
    </body>
    </html>
    """).strip()

    # ── Build the MIME message ────────────────────────────────────────────────
    msg = MIMEMultipart("alternative")
    msg["Subject"] = (
        f"[K8s Agent] CrashLoop fix ready — {state['deployment_name']} "
        f"({'✅ tests passed' if state.get('test_passed') else '⚠️ tests failed'})"
    )
    msg["From"]    = smtp_user
    msg["To"]      = oncall_email

    # Plain-text fallback
    plain = (
        f"K8s First Responder — CrashLoop Fix\n\n"
        f"Deployment: {state['deployment_name']} ({state['namespace']})\n"
        f"Root cause: {state.get('crash_reason', 'Unknown')}\n"
        f"Tests: {'passed' if state.get('test_passed') else 'failed'}\n\n"
        f"Push to GitHub: {push_url}\n"
        f"Discard:        {discard_url}\n"
    )
    msg.attach(MIMEText(plain, "plain"))
    msg.attach(MIMEText(html, "html"))

    # ── Send via STARTTLS ─────────────────────────────────────────────────────
    with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as server:
        server.ehlo()
        server.starttls()
        server.ehlo()
        server.login(smtp_user, smtp_pass)
        server.sendmail(smtp_user, oncall_email, msg.as_string())

    print(f"[notify] Email sent to {oncall_email}")
