import json
import os
import textwrap
from pathlib import Path
from typing import TYPE_CHECKING, List

from google import genai
from google.genai import types

if TYPE_CHECKING:
    from graph import AgentState


# ─────────────────────────────────────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────────────────────────────────────

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "dist", "build", ".next"}
TEXT_EXTS  = {".py", ".go", ".js", ".ts", ".java", ".yaml", ".yml",
              ".json", ".toml", ".env.example", ".sh", ".md"}
DOCKERFILE_NAMES = {"Dockerfile", "dockerfile", ".dockerfile"}
MAX_FILES          = 20
MAX_CHARS_PER_FILE = 8_000

SYSTEM_PROMPT = textwrap.dedent("""
    You are an expert software reliability engineer embedded in a Kubernetes
    first-responder agent. Your only job is to fix crashing workloads by
    making minimal, surgical edits to source files.

    You receive:
      - crash_reason: root cause extracted from pod logs
      - file_context: current contents of relevant source files
      - test_output: stdout/stderr from the last local test run (empty = first attempt)
      - prior_edits: path + reason of edits already applied (to avoid repeating them)

    Respond ONLY with a raw JSON array — no prose, no markdown fences, no explanation.
    Each element MUST have exactly these keys:

    [
      {
        "path":     "relative/path/to/file.py",
        "reason":   "One sentence explaining why this change fixes the crash.",
        "original": "The exact text currently in the file (verbatim, including whitespace).",
        "updated":  "The replacement text."
      }
    ]

    Strict rules:
    - "original" MUST be an exact verbatim substring of the file's current content.
    - Only edit files that appear in file_context.
    - Keep each change minimal — do NOT rewrite whole files.
    - If tests failed, address the test failure as well as the crash.
    - Never repeat an edit from prior_edits.
    - Return [] if no safe, confident fix can be determined.
    - NEVER include markdown, explanation, or any text outside the JSON array.
""")


# ─────────────────────────────────────────────────────────────────────────────
# Public node function
# ─────────────────────────────────────────────────────────────────────────────

def edit_files(state: "AgentState") -> dict:
    local_path = state.get("local_repo_path")
    if not local_path:
        return {"error": "Empty local_repo_path. Aborting edit.", "edit_attempts": 1}
        
    repo_path    = Path(local_path)
    crash_reason = state["crash_reason"]
    test_output  = state.get("test_output", "")
    prior_edits  = state.get("file_edits", [])

    # ── READ 1: gather live file contents right now ───────────────────────────
    file_context    = _gather_file_context(repo_path, crash_reason)
    content_snapshot = {f["path"]: f["content"] for f in file_context}

    # ── LLM planning ─────────────────────────────────────────────────────────
    try:
        edit_plan = _ask_gemini_for_edits(
            crash_reason=crash_reason,
            file_context=file_context,
            test_output=test_output,
            prior_edits=prior_edits,
        )
    except Exception as exc:
        return {"error": f"Gemini edit planning failed: {exc}", "edit_attempts": 1}

    if not edit_plan:
        return {
            "error": "Gemini returned no edits — could not determine a safe fix.",
            "edit_attempts": 1,
        }

    # ── READ 2 + APPLY ────────────────────────────────────────────────────────
    applied, errors = [], []
    for edit in edit_plan:
        result = _apply_edit(repo_path, edit, content_snapshot)
        if result["success"]:
            applied.append(result["record"])
        else:
            errors.append(result["error"])

    return {
        "file_edits":    prior_edits + applied,
        "edit_attempts": 1,                       # Annotated[int, add] → auto-increments
        "error":         "; ".join(errors) if errors else None,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Step 1: Collect file context (READ 1)
# ─────────────────────────────────────────────────────────────────────────────

def _gather_file_context(repo_path: Path, hint: str) -> List[dict]:
    """
    Walk the repo and return [{path, content}] for the most relevant files.
    Files whose names appear in the crash hint are ranked higher.
    Always reads from disk at call time — never uses cached state.
    """
    candidates: list[tuple[int, str, Path]] = []

    for root, dirs, files in os.walk(repo_path):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fname in files:
            fpath = Path(root) / fname
            is_text_ext  = fpath.suffix in TEXT_EXTS
            is_dockerfile = fpath.name in DOCKERFILE_NAMES
            if not (is_text_ext or is_dockerfile):
                continue
            rel   = str(fpath.relative_to(repo_path))
            score = sum(tok in hint for tok in [fpath.stem, fpath.name, rel])
            candidates.append((score, rel, fpath))

    candidates.sort(key=lambda x: (-x[0], x[1]))

    result = []
    for _, rel, fpath in candidates[:MAX_FILES]:
        try:
            content = fpath.read_text(errors="replace")[:MAX_CHARS_PER_FILE]
            result.append({"path": rel, "content": content})
        except OSError:
            pass
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Step 2: Ask Gemini for an edit plan
# ─────────────────────────────────────────────────────────────────────────────

def _ask_gemini_for_edits(
    crash_reason: str,
    file_context: List[dict],
    test_output: str,
    prior_edits: List[dict],
) -> List[dict]:
    """Send crash context + file contents to Gemini and parse the JSON edit plan."""
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

    user_payload = json.dumps({
        "crash_reason": crash_reason,
        "file_context": file_context,
        "test_output":  test_output or "(no test run yet — this is attempt 1)",
        "prior_edits":  [                         # send path+reason only to save tokens
            {"path": e["path"], "reason": e["reason"]}
            for e in prior_edits
        ],
    }, indent=2)

    response = client.models.generate_content(
        model="gemini-2.0-flash",
        contents=user_payload,
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
        ),
    )
    raw = (response.text or "").strip()

    # Strip accidental markdown fences
    if raw.startswith("```"):
        parts = raw.split("```")
        raw = parts[1] if len(parts) > 1 else raw
        if raw.startswith("json"):
            raw = raw[4:]

    parsed = json.loads(raw.strip())
    if not isinstance(parsed, list):
        raise ValueError(f"Expected JSON array, got: {type(parsed)}")
    return parsed


# ─────────────────────────────────────────────────────────────────────────────
# Step 3: Apply a single edit (READ 2 lives here)
# ─────────────────────────────────────────────────────────────────────────────

def _apply_edit(
    repo_path: Path,
    edit: dict,
    content_snapshot: dict[str, str],
) -> dict:
    """
    Apply one edit to disk with the Read-Before-Edit guarantee.

    READ 2 happens here: we re-read the live file immediately before writing.
    We compare against content_snapshot to detect drift caused by a prior edit
    in the same batch having already modified this file.

    Returns {"success": True, "record": {...}} or {"success": False, "error": "..."}.
    """
    rel_path = edit.get("path", "")
    original = edit.get("original")
    updated  = edit.get("updated", "")
    reason   = edit.get("reason", "")

    # ── Basic validation ──────────────────────────────────────────────────────
    if not rel_path or not isinstance(original, str) or not original:
        return {"success": False, "error": f"Malformed edit — missing path or original for '{rel_path}'"}

    target = (repo_path / rel_path).resolve()

    # ── Path traversal guard ──────────────────────────────────────────────────
    try:
        target.relative_to(repo_path.resolve())
    except ValueError:
        return {"success": False, "error": f"Path traversal blocked: '{rel_path}'"}

    if not target.exists():
        return {"success": False, "error": f"File not found in repo: '{rel_path}'"}

    # ── READ 2: re-read live file RIGHT NOW before writing ────────────────────
    # Never trust content_snapshot for the actual write — another edit in this
    # batch may have already modified this file.
    current_content = target.read_text(errors="replace")

    # Drift detection: did a prior edit in this batch already touch this file?
    snapshot_content = content_snapshot.get(rel_path, "")
    file_drifted     = bool(snapshot_content and current_content != snapshot_content)

    # ── Exact-match guard (against live content, not snapshot) ────────────────
    if original not in current_content:
        drift_note = " File drifted since planning." if file_drifted else ""
        return {
            "success": False,
            "error": (
                f"Original snippet not found verbatim in '{rel_path}'.{drift_note} "
                "Gemini must re-read the file before retrying."
            ),
        }

    # ── Apply ─────────────────────────────────────────────────────────────────
    new_content = current_content.replace(original, updated, 1)   # first occurrence only
    target.write_text(new_content, encoding="utf-8")

    return {
        "success": True,
        "record": {
            "path":         rel_path,
            "reason":       reason,
            "original":     original,
            "updated":      updated,
            "file_drifted": file_drifted,   # logged for observability
        },
    }