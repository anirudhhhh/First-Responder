# K8s First Responder Agent

An autonomous AI agent that detects Kubernetes CrashLoopBackOff events, clones
the affected service's repo, uses Gemini to fix the code, runs tests locally,
and notifies your oncall dev via **Slack + Email** with a one-click push button.

## Architecture

```
┌─────────────────────────────────────────────────────────────────────┐
│  k8s/watcher.py            K8s API → CrashLoopBackOff event         │
│       │ POST /trigger                                                │
│       ▼                                                              │
│  server.py  ◄──── Socket.IO ────► dashboard/index.html (browser)   │
│  FastAPI + Socket.IO                                                 │
│       │                                                              │
│       ▼  (background task)                                           │
│  graph.py  ─  LangGraph StateGraph                                  │
│                                                                      │
│  detect_crashloop  →  clone_repository  →  analyze_logs             │
│         │                                       │                   │
│         │  (kubectl logs)          (Gemini: root cause)             │
│         ▼                                       ▼                   │
│  [crash found?] ──yes──►  edit_files  ◄─────────┘                  │
│         │                (Gemini + str_replace)                     │
│         │                     │                                     │
│         │               run_local_tests                             │
│         │                     │                                     │
│         │         ┌───────────┴───────────┐                         │
│         │         │ pass                  │ fail + retries left     │
│         │         ▼                       └──► edit_files (retry)  │
│         └──►  notify_oncall  ◄─── retries exhausted                │
│               │         │                                           │
│            Slack      Email (SMTP)                                  │
│           [🚀 Push] [❌ Discard]                                    │
│               │                                                     │
│               └──► POST /push ──► push_to_github ──► gh pr create │
└─────────────────────────────────────────────────────────────────────┘
```

## Quick Start

```bash
git clone https://github.com/your-org/k8s-first-responder
cd k8s-first-responder
cp .env.example .env
# Fill in .env (see Environment Variables section)

pip install -r requirements.txt

# Start the server
uvicorn server:app --host 0.0.0.0 --port 8080 --reload

# In a second terminal: start the K8s watcher
python -m k8s.watcher

# Open dashboard
open http://localhost:8080/dashboard/index.html
```

### Docker

```bash
docker build -t k8s-first-responder .
docker run -p 8080:8080 --env-file .env k8s-first-responder
```

## Annotate Your Deployments

The agent discovers the GitHub repo URL from a deployment annotation:

```bash
kubectl annotate deployment api-server \
  repo-url=https://github.com/your-org/api-server
```

## Email Setup (Gmail App Password)

1. Enable 2-Factor Authentication on your Google account
2. Go to [myaccount.google.com → Security → App passwords](https://myaccount.google.com/apppasswords)
3. Generate a password for "Mail"
4. Set these env vars:
   ```
   SMTP_HOST=smtp.gmail.com
   SMTP_PORT=587
   SMTP_USER=your-sender@gmail.com
   SMTP_APP_PASSWORD=xxxx xxxx xxxx xxxx   ← the 16-char app password
   ONCALL_EMAIL=oncall@yourcompany.com
   ```

> **Important:** `SMTP_APP_PASSWORD` is a Google-generated app password, NOT
> your regular Google account password. Using your account password won't work
> if 2FA is enabled.

For **Outlook / Office 365**, use `smtp.office365.com` port `587`.

## Slack Setup

1. Go to [api.slack.com/apps](https://api.slack.com/apps) → Create New App
2. Add "Incoming Webhooks" feature → Activate → Add to workspace
3. Copy the webhook URL → set `SLACK_WEBHOOK_URL`
4. Set `AGENT_ACTION_WEBHOOK` to your server's public URL (use ngrok for local dev)

The Slack message uses Block Kit with two buttons:
- **🚀 Push to GitHub** — POSTs to `/push` on your server → `git push` + PR
- **❌ Discard Fix** — deletes the remote fix branch

## How the Socket.IO Dashboard Works

The dashboard at `/dashboard/index.html` connects to Socket.IO and joins a
room named `{namespace}/{deployment}`. As the agent processes each node, the
server emits events to that room:

| Event              | Triggers                                   |
|--------------------|--------------------------------------------|
| `agent_started`    | Run begins                                 |
| `node_complete`    | Every node completion                      |
| `crash_detected`   | After detect_crashloop                     |
| `edits_applied`    | After edit_files (includes full diffs)     |
| `tests_complete`   | After run_local_tests                      |
| `notification_sent`| After notify_oncall                        |
| `agent_finished`   | Run complete                               |

The diff viewer shows before/after for every file the agent modified.

## Retry Loop

```
edit_files ─► run_local_tests ─► (fail) ─► edit_files ─► ...
                                                  ↑
                               test_output + prior_edits are injected
                               into the Gemini prompt each retry so
                               it doesn't repeat the same broken fix
```

Maximum retries: configured by `max_retries` in AgentState (default: 3).

## File Editor — Read-Before-Edit Guarantee

Inspired by Claude Code's `str_replace` editor. Files are read from disk **twice**:

1. **READ 1** — immediately before the Gemini call → builds the file context sent to the LLM
2. **READ 2** — immediately before each `write_text()` → catches drift caused by a
   prior edit in the same batch already modifying the file

If the `original` snippet isn't found verbatim in the live file, the edit is
rejected with an error rather than silently corrupting the file.

## Environment Variables

| Variable              | Required | Description                                      |
|-----------------------|----------|--------------------------------------------------|
| `GEMINI_API_KEY`      | ✅       | Google Gemini API key                            |
| `SLACK_WEBHOOK_URL`   | ✅       | Slack incoming webhook URL                       |
| `ONCALL_EMAIL`        | ✅       | Recipient email for notifications                |
| `SMTP_HOST`           | ✅       | SMTP server (e.g. smtp.gmail.com)                |
| `SMTP_PORT`           | ✅       | SMTP port (usually 587)                          |
| `SMTP_USER`           | ✅       | Sender email address                             |
| `SMTP_APP_PASSWORD`   | ✅       | App-specific password (NOT account password)     |
| `AGENT_ACTION_WEBHOOK`| ✅       | Public URL of this server's `/push` endpoint     |
| `GITHUB_TOKEN`        | ✅       | GitHub personal access token (for gh CLI)        |
| `KUBECONFIG`          | —        | Path to kubeconfig (auto-detected in-cluster)    |
| `AGENT_TRIGGER_URL`   | —        | URL the watcher POSTs to (default: localhost)    |
| `DEDUP_WINDOW_SECS`   | —        | Seconds between triggers per deployment (def 300)|

## Why FastAPI + Socket.IO (Not One or the Other)

**FastAPI** handles Slack's HTTP POST webhook when the dev clicks a button.
Slack sends a one-shot HTTP request — a persistent WebSocket connection would
be wasteful and unnecessary here.

**Socket.IO** streams live agent progress to the browser dashboard. The agent
can run for 30–60 seconds (clone + LLM calls + tests), so polling won't do.
Socket.IO provides rooms (scoped to a deployment), automatic reconnection, and
a clean event model that maps naturally to LangGraph's node-completion events.

Both run in a single uvicorn process via `socketio.ASGIApp` mounting, so there
is no extra infrastructure.

## Running Tests

```bash
pytest tests/ -v
```
