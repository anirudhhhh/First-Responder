"""
server.py — FastAPI + Socket.IO Hybrid Server
===============================================
Two concerns, one process, one uvicorn instance:

  FastAPI   → /trigger   POST — manually kick off an agent run
             /push      POST — called when oncall clicks Slack/email button
             /health    GET  — health probe

  Socket.IO → streams live agent progress to the browser dashboard
              Clients join rooms named "{namespace}/{deployment}" and receive
              per-node events as the agent executes each step.

Why two protocols?
  Slack sends a one-shot HTTP POST when the dev clicks a button — FastAPI
  handles this cleanly as a regular endpoint. The dashboard needs a persistent
  connection with real-time push — Socket.IO is ideal here. Both share a
  single uvicorn process via socketio.ASGIApp mounting.

Run:
    uvicorn server:app --host 0.0.0.0 --port 8080 --reload
"""

import asyncio
import json
import traceback
from contextlib import asynccontextmanager
from typing import Optional, TYPE_CHECKING, cast, Any
from langchain_core.runnables import RunnableConfig
from dotenv import load_dotenv

import socketio  # type: ignore
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from graph import agent as langgraph_agent
from graph import build_initial_state
from nodes.push import push_to_github

if TYPE_CHECKING:
    from graph import AgentState


load_dotenv()

# ─────────────────────────────────────────────────────────────────────────────
# Socket.IO server
# ─────────────────────────────────────────────────────────────────────────────

sio = socketio.AsyncServer(
    async_mode="asgi",
    cors_allowed_origins="*",       # tighten in production with explicit origins
    logger=False,
    engineio_logger=False,
    ping_interval=25,
    ping_timeout=120,
)

socket_app = socketio.ASGIApp(sio, socketio_path="")   # mounted at /socket.io below


# ─────────────────────────────────────────────────────────────────────────────
# FastAPI app
# ─────────────────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    print("[server] K8s First Responder agent server started on :8080")
    yield
    print("[server] Shutting down")


app = FastAPI(title="K8s First Responder", version="1.0.0", lifespan=lifespan)

# Mount Socket.IO under /socket.io
app.mount("/socket.io", socket_app)

# Serve the dashboard HTML from ./dashboard/
app.mount("/dashboard", StaticFiles(directory="dashboard", html=True), name="dashboard")


# ─────────────────────────────────────────────────────────────────────────────
# Socket.IO connection lifecycle
# ─────────────────────────────────────────────────────────────────────────────

@sio.event
async def connect(sid: str, environ: dict) -> None:
    """Client connected — greet and wait for a 'watch' event."""
    print(f"[socket.io] client connected: {sid}")
    await sio.emit("connected", {"message": "K8s Agent server ready"}, to=sid)


@sio.event
async def disconnect(sid: str) -> None:
    """Client disconnected."""
    print(f"[socket.io] client disconnected: {sid}")


@sio.event
async def watch(sid: str, data: dict) -> None:
    """
    Client sends: {"namespace": "production", "deployment": "api-server"}
    Server joins the client into a room so it only receives events for that run.
    """
    namespace  = data.get("namespace", "default")
    deployment = data.get("deployment", "")
    room       = f"{namespace}/{deployment}"

    await sio.enter_room(sid, room)
    await sio.emit("watching", {"room": room, "message": f"Watching {room}"}, to=sid)
    print(f"[socket.io] {sid} watching room: {room}")


# ─────────────────────────────────────────────────────────────────────────────
# Agent runner with Socket.IO event emission
# ─────────────────────────────────────────────────────────────────────────────

class AgentRunner:
    """
    Wraps the LangGraph agent and emits Socket.IO events at each node
    completion using astream(stream_mode="updates").
    """

    def __init__(self, namespace: str, deployment: str) -> None:
        self.namespace  = namespace
        self.deployment = deployment
        self.room       = f"{namespace}/{deployment}"
        self.edit_attempts_count = 0

    async def run(self) -> Optional[dict]:
        """Execute the full agent pipeline, emitting events along the way."""
        print(f"[agent] run() started for {self.room}")
        await self._emit("agent_started", {
            "namespace":  self.namespace,
            "deployment": self.deployment,
        })

        config: RunnableConfig = {"configurable": {"thread_id": self.room}}
        initial_state = build_initial_state(self.namespace, self.deployment)
        final_patch: Optional[dict] = None

        try:
            # stream_mode="updates" yields {node_name: patch} dicts
            async for update in langgraph_agent.astream(
                initial_state,
                config=config,
                stream_mode="updates",
            ):
                for node_name, patch in update.items():
                    final_patch = patch
                    await self._on_node(node_name, patch)

        except Exception as exc:
            traceback.print_exc()          # ← add this line
            await self._emit("agent_error", {"error": str(exc)})
            return None

        await self._emit("agent_finished", {
            "test_passed": (final_patch or {}).get("test_passed", False),
            "pr_url":      (final_patch or {}).get("pr_url"),
        })
        return final_patch

    async def _on_node(self, node_name: str, patch: dict) -> None:
        """Emit a generic node_complete event plus richer node-specific events."""
        await self._emit("node_complete", {
            "node":  node_name,
            "patch": _safe_serialise(patch),
        })

        if node_name == "detect_crashloop":
            await self._emit("crash_detected", {
                "crash_reason": patch.get("crash_reason", ""),
                "repo_url":     patch.get("repo_url", ""),
            })

        elif node_name == "analyze_logs":
            await self._emit("analysis_complete", {
                "crash_reason": patch.get("crash_reason", ""),
            })

        elif node_name == "edit_files":
            self.edit_attempts_count += 1
            await self._emit("edits_applied", {
                "edits":         patch.get("file_edits", []),
                "edit_attempts": self.edit_attempts_count,
                "error":         patch.get("error"),
            })

        elif node_name == "run_local_tests":
            await self._emit("tests_complete", {
                "passed":      patch.get("test_passed", False),
                "test_output": (patch.get("test_output") or "")[:3_000],
            })

        elif node_name == "notify_oncall":
            await self._emit("notification_sent", {
                "fix_summary": patch.get("fix_summary", ""),
            })

    async def _emit(self, event: str, data: dict) -> None:
        """Emit a Socket.IO event to the deployment's room."""
        await sio.emit(event, data, room=self.room)


# ─────────────────────────────────────────────────────────────────────────────
# REST endpoints
# ─────────────────────────────────────────────────────────────────────────────

@app.post("/trigger")
async def trigger_agent(request: Request, background_tasks: BackgroundTasks):
    """
    Manually trigger the agent for a deployment.
    Body: {"namespace": "production", "deployment": "api-server"}
    The agent runs in a background task; progress streams via Socket.IO.
    """
    body       = await request.json()
    namespace  = body.get("namespace", "default")
    deployment = body.get("deployment", "")

    if not deployment:
        return JSONResponse({"error": "deployment is required"}, status_code=400)

    runner = AgentRunner(namespace, deployment)
    background_tasks.add_task(runner.run)

    return {
        "status":  "started",
        "room":    f"{namespace}/{deployment}",
        "message": f"Agent started. Connect to Socket.IO room '{namespace}/{deployment}' for live updates.",
    }


@app.post("/push")
async def push_webhook(request: Request, background_tasks: BackgroundTasks) -> dict:
    """
    Called when the oncall dev clicks '🚀 Push to GitHub' in Slack or email.

    Query params:
      branch  — fix branch name
      repo    — repo URL
      action  — 'push' (default) or 'discard'
      summary — optional fix summary
    """
    params  = dict(request.query_params)
    action  = params.get("action", "push")
    branch  = params.get("branch", "")
    repo    = params.get("repo", "")

    if action == "discard":
        background_tasks.add_task(_discard_branch, branch)
        return {"status": "discard_queued", "branch": branch}

    # Try to fetch the full rich state from the langgraph checkpointer first!
    namespace = params.get("namespace", "unknown")
    deployment = branch.replace("fix/crashloop-", "")
    
    try:
        from graph import agent as langgraph_agent
        config: RunnableConfig = {"configurable": {"thread_id": f"{namespace}/{deployment}"}}
        full_state = langgraph_agent.get_state(config).values
        if full_state and full_state.get("local_repo_path"):
            stub_state = full_state
        else:
            raise ValueError("No live state found or state was empty")
    except Exception:
        print("[push] Warning: Could not find persistent state for push webhook, falling back to basic stub.")
        stub_state = build_initial_state(
            namespace=namespace,
            deployment_name=deployment,
        )
        stub_state.update({
            "branch_name":       branch,
            "repo_url":          repo,
            "local_repo_path":   f"/tmp/{branch.replace('/', '_')}",
            "fix_summary":       params.get("summary", "Auto-generated fix"),
            "crash_reason":      params.get("crash_reason", ""),
            "crash_detected":    True,
            "test_passed":       True,
            "notification_sent": True,
            "should_retry":      False,
        })

    background_tasks.add_task(_do_push, cast("AgentState", stub_state))
    return {"status": "push_queued", "branch": branch}


@app.get("/health")
async def health() -> dict:
    """Health probe for K8s liveness/readiness checks."""
    return {"status": "ok", "service": "k8s-first-responder"}


@app.get("/", response_class=HTMLResponse)
async def root() -> str:
    """Redirect to the dashboard."""
    return """
    <html><head>
    <meta http-equiv="refresh" content="0; url=/dashboard/index.html">
    </head><body>Redirecting to dashboard...</body></html>
    """


# ─────────────────────────────────────────────────────────────────────────────
# Background task helpers
# ─────────────────────────────────────────────────────────────────────────────

async def _do_push(state: "AgentState") -> None:
    """Run push_to_github in a thread (it's sync) without blocking the event loop."""
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, push_to_github, state)
    print(f"[push] PR URL: {result.get('pr_url')} | error: {result.get('error')}")


async def _discard_branch(branch: str) -> None:
    """Delete the remote fix branch — called when dev clicks Discard."""
    import subprocess
    try:
        subprocess.run(
            ["git", "push", "origin", "--delete", branch],
            capture_output=True,
            timeout=30,
        )
        print(f"[discard] Deleted remote branch: {branch}")
    except Exception as exc:
        print(f"[discard] Failed to delete branch {branch}: {exc}")


def _safe_serialise(data: dict) -> dict:
    """Strip any non-JSON-serialisable values so Socket.IO doesn't blow up."""
    safe = {}
    for k, v in data.items():
        try:
            json.dumps(v)
            safe[k] = v
        except (TypeError, ValueError):
            safe[k] = str(v)
    return safe
