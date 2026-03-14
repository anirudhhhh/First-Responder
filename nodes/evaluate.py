import json
import os
from typing import TYPE_CHECKING

from google import genai
from google.genai import types

if TYPE_CHECKING:
    from graph import AgentState


def evaluate_fix(state: "AgentState") -> dict:
    """
    LangGraph node: ask Gemini to review the fix and produce a summary.

    Returns a state patch with fix_summary populated.
    """
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

    payload = json.dumps({
        "crash_reason": state["crash_reason"],
        "edits":        state["file_edits"],
        "test_passed":  state["test_passed"],
        "test_output":  state.get("test_output", "")[:1_000],
    })

    try:
        response = client.models.generate_content(
            model="gemini-2.0-flash",
            contents=payload,
            config=types.GenerateContentConfig(
                system_instruction=(
                    "You are a senior code reviewer. Given a crash reason, file edits, "
                    "and test results, respond ONLY with raw JSON (no fences):\n"
                    '{"safe_to_ship": true/false, "concern": "<one sentence or empty string>"}'
                ),
            ),
        )
        verdict = json.loads((response.text or "").strip())
    except Exception:
        verdict = {"safe_to_ship": state["test_passed"], "concern": ""}

    return {"fix_summary": _build_summary(state, verdict)}


def _build_summary(state: "AgentState", verdict: dict) -> str:
    """Build a human-readable Markdown summary of the fix."""
    edits_desc = "\n".join(
        f"  • `{e['path']}` — {e['reason']}"
        for e in state.get("file_edits", [])
    ) or "  (no edits applied)"

    test_icon = "✅" if state.get("test_passed") else "⚠️"
    ship_icon = "🟢" if verdict.get("safe_to_ship") else "🔴"
    concern   = verdict.get("concern", "")

    lines = [
        f"*Crash:* {state['crash_reason']}",
        "",
        f"*Files changed ({len(state.get('file_edits', []))}):*",
        edits_desc,
        "",
        f"{test_icon} Tests {'passed' if state.get('test_passed') else 'failed'}  "
        f"|  {ship_icon} {'Safe to ship' if verdict.get('safe_to_ship') else 'Needs human review'}",
    ]
    if concern:
        lines.append(f"*Concern:* {concern}")

    return "\n".join(lines)