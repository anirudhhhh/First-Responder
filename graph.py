import operator
import os
from typing import Annotated, List, Optional, TypedDict

from dotenv import load_dotenv
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, StateGraph

from nodes.analyze import analyze_logs
from nodes.clone import clone_repository
from nodes.detect import detect_crashloop
from nodes.edit import edit_files
from nodes.evaluate import evaluate_fix
from nodes.notify import notify_oncall
from nodes.push import push_to_github
from nodes.test import run_local_tests

load_dotenv()

try:
    DEFAULT_MAX_RETRIES = int(os.getenv("EDIT_LIMIT", 10))
except ValueError:
    DEFAULT_MAX_RETRIES = 10
    
class AgentState(TypedDict):
    # ── K8s context ──────────────────────────────────────────────────────────
    namespace: str
    deployment_name: str
    pod_logs: str
    crash_reason: str                             # root cause from LLM analysis

    # ── Repo context ─────────────────────────────────────────────────────────
    repo_url: str                                 # from K8s deployment annotation
    local_repo_path: str                          # temp clone directory
    branch_name: str                              # fix/crashloop-{deployment}

    # ── Edit context ─────────────────────────────────────────────────────────
    file_edits: List[dict]                        # {path, original, updated, reason, file_drifted}
    edit_attempts: Annotated[int, operator.add]   # auto-increments each retry pass

    # ── Test context ─────────────────────────────────────────────────────────
    crash_detected: bool                          # set from exit codes, never from LLM
    test_output: str
    test_passed: bool
    error_history: List[str]

    # ── Notification ─────────────────────────────────────────────────────────
    fix_summary: str
    pr_url: Optional[str]
    notification_sent: bool

    # ── Control ──────────────────────────────────────────────────────────────
    error: Optional[str]
    should_retry: bool
    max_retries: int                              # default from EDIT_LIMIT


# ─────────────────────────────────────────────────────────────────────────────
# Routing Logic
# ─────────────────────────────────────────────────────────────────────────────

def route_after_detection(state: AgentState) -> str:
    if state.get("error") or not state.get("crash_detected"):
        return "notify_oncall"
    return "clone_repository"


def route_after_clone(state: AgentState) -> str:
    if state.get("error") or not state.get("local_repo_path"):
        return "notify_oncall"
    return "analyze_logs"


def route_after_tests(state: AgentState) -> str:
    if state["test_passed"]:
        return "notify_oncall"

    attempts  = state.get("edit_attempts", 0)
    max_retries = state.get("max_retries", DEFAULT_MAX_RETRIES)

    if attempts < max_retries:
        return "edit_files"      # retry: test_output will be fed back into prompt
    return "notify_oncall"       # exhausted — let human take over


# ─────────────────────────────────────────────────────────────────────────────
# Graph Construction
# ─────────────────────────────────────────────────────────────────────────────

from langgraph.graph.state import CompiledStateGraph

def build_agent() -> CompiledStateGraph:
    """Compile and return the LangGraph agent."""
    builder = StateGraph(AgentState)

    # ── Register nodes ───────────────────────────────────────────────────────
    builder.add_node("detect_crashloop",  detect_crashloop)
    builder.add_node("clone_repository",  clone_repository)
    builder.add_node("analyze_logs",      analyze_logs)
    builder.add_node("edit_files",        edit_files)
    builder.add_node("run_local_tests",   run_local_tests)
    builder.add_node("evaluate_fix",      evaluate_fix)
    builder.add_node("notify_oncall",     notify_oncall)
    builder.add_node("push_to_github",    push_to_github)

    # ── Entry point ──────────────────────────────────────────────────────────
    builder.set_entry_point("detect_crashloop")

    # ── Edges ────────────────────────────────────────────────────────────────
    builder.add_conditional_edges(
        "detect_crashloop",
        route_after_detection,
        {
            "clone_repository": "clone_repository",
            "notify_oncall":    "notify_oncall",
        },
    )

    builder.add_conditional_edges(
        "clone_repository",
        route_after_clone,
        {
            "analyze_logs": "analyze_logs",
            "notify_oncall": "notify_oncall",
        },
    )
    builder.add_edge("analyze_logs",     "edit_files")
    builder.add_edge("edit_files",       "run_local_tests")

    builder.add_conditional_edges(
        "run_local_tests",
        route_after_tests,
        {
            "edit_files":    "edit_files",       # retry loop (max EDIT_LIMIT times)
            "notify_oncall": "notify_oncall",
        },
    )

    # evaluate_fix is an optional quality-gate; wire in by replacing the
    # notify_oncall edge above with → evaluate_fix → notify_oncall
    builder.add_edge("evaluate_fix",  "notify_oncall")
    builder.add_edge("notify_oncall", END)
    builder.add_edge("push_to_github", END)

    return builder.compile(checkpointer=MemorySaver())


# ─────────────────────────────────────────────────────────────────────────────
# Public helpers
# ─────────────────────────────────────────────────────────────────────────────

agent = build_agent()


def build_initial_state(namespace: str, deployment_name: str) -> AgentState:
    """Return a clean initial state for a new agent run."""
    return AgentState(
        namespace=namespace,
        deployment_name=deployment_name,
        pod_logs="",
        crash_reason="",
        repo_url="",
        local_repo_path="",
        branch_name=f"fix/crashloop-{deployment_name}",
        file_edits=[],
        edit_attempts=0,
        crash_detected=False,
        test_output="",
        test_passed=False,
        error_history=[],
        fix_summary="",
        pr_url=None,
        notification_sent=False,
        error=None,
        should_retry=True,
        max_retries=DEFAULT_MAX_RETRIES,
    )


def run_agent(namespace: str, deployment_name: str) -> AgentState:
    """Synchronously invoke the agent (for CLI / testing use)."""
    from typing import cast
    from langchain_core.runnables import RunnableConfig
    
    initial = build_initial_state(namespace, deployment_name)
    config: RunnableConfig = {"configurable": {"thread_id": f"{namespace}/{deployment_name}"}}
    return cast(AgentState, agent.invoke(initial, config=config))


if __name__ == "__main__":
    result = run_agent(namespace="production", deployment_name="api-server")
    print("Fix summary:\n", result.get("fix_summary"))
