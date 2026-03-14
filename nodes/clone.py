"""
nodes/clone.py — Repository Clone Node
========================================
Clones the service's GitHub repository into a temporary directory and
checks out a new fix branch named 'fix/crashloop-{deployment_name}'.

Requires: git installed and GITHUB_TOKEN set in env for private repos.
"""

import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from graph import AgentState


def clone_repository(state: "AgentState") -> dict:
    """
    LangGraph node: clone the repo and create a dedicated fix branch.

    Returns a state patch with local_repo_path set to the temp clone dir.
    """
    repo_url    = state["repo_url"]
    branch_name = state["branch_name"]

    if not repo_url:
        return {
            "error": (
                "No repo-url annotation found on deployment. "
                "Add it with: kubectl annotate deployment <name> repo-url=<url>"
            )
        }

    tmp_dir = tempfile.mkdtemp(prefix="k8s_agent_")

    # ── Clone ────────────────────────────────────────────────────────────────
    result = _run(["git", "clone", repo_url, tmp_dir])
    if result["error"]:
        return {"error": f"git clone failed: {result['error']}"}

    # ── Create fix branch ────────────────────────────────────────────────────
    result = _run(["git", "-C", tmp_dir, "checkout", "-b", branch_name])
    if result["error"]:
        return {"error": f"git checkout failed: {result['error']}"}

    return {
        "local_repo_path": tmp_dir,
        "error": None,
    }


def _run(cmd: list[str]) -> dict:
    """Execute a subprocess command and surface errors cleanly."""
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        return {
            "stdout": result.stdout,
            "error":  result.stderr.strip() if result.returncode != 0 else None,
        }
    except subprocess.TimeoutExpired:
        return {"stdout": "", "error": f"Timeout: {' '.join(cmd)}"}
    except FileNotFoundError:
        return {"stdout": "", "error": f"Command not found: {cmd[0]}"}
