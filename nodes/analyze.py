import os
from typing import TYPE_CHECKING

from google import genai
from google.genai import types

if TYPE_CHECKING:
    from graph import AgentState

SYSTEM_INSTRUCTION = (
    "You are a Kubernetes SRE specialist. "
    "Given raw pod crash logs, reply with a SINGLE concise sentence "
    "describing the root cause. No prose, no bullet points — just the cause."
)


def analyze_logs(state: "AgentState") -> dict:
    pod_logs = state.get("pod_logs", "")
    existing = state.get("crash_reason", "")

    # No new logs to analyse — keep whatever detect already set
    if not pod_logs:
        return {"crash_reason": existing or "Unknown crash reason"}

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

    try:
        response = client.models.generate_content(
            model="gemini-2.0-flash",
            contents=pod_logs[:12_000],
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_INSTRUCTION,
            ),
        )
        crash_reason = (response.text or "").strip()
    except Exception as exc:
        crash_reason = existing or f"Analysis failed: {exc}"

    # Never let LLM blank out a reason we already have
    if not crash_reason:
        crash_reason = existing or "Unknown crash reason"

    return {"crash_reason": crash_reason}