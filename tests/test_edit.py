"""
tests/test_edit.py — Unit tests for nodes/edit.py
===================================================
Tests the file editor's core guarantees:
  - Successful apply
  - Snippet-not-found guard
  - Path traversal protection
  - Drift detection (file changed between READ 1 and READ 2)
  - Read-before-edit ordering
"""

import json
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# Import internals directly so we can test them without running the full graph
from nodes.edit import _apply_edit, _gather_file_context, edit_files


# ─────────────────────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture()
def tmp_repo(tmp_path: Path) -> Path:
    """Create a minimal fake repo in a temp directory."""
    (tmp_path / "app.py").write_text(
        "def handler():\n    x = int('not_a_number')\n    return x\n"
    )
    (tmp_path / "utils.py").write_text("def helper():\n    pass\n")
    return tmp_path


# ─────────────────────────────────────────────────────────────────────────────
# _apply_edit tests
# ─────────────────────────────────────────────────────────────────────────────

def test_apply_edit_success(tmp_repo: Path):
    """A valid edit with an exact-match original should update the file."""
    edit = {
        "path":     "app.py",
        "original": "x = int('not_a_number')",
        "updated":  "x = 42",
        "reason":   "Fix bad int conversion",
    }
    snapshot = {"app.py": (tmp_repo / "app.py").read_text()}

    result = _apply_edit(tmp_repo, edit, snapshot)

    assert result["success"] is True
    assert result["record"]["path"] == "app.py"
    assert result["record"]["file_drifted"] is False
    assert "x = 42" in (tmp_repo / "app.py").read_text()


def test_apply_edit_snippet_not_found(tmp_repo: Path):
    """If original doesn't match file content, return error and leave file unchanged."""
    original_content = (tmp_repo / "app.py").read_text()
    edit = {
        "path":     "app.py",
        "original": "THIS TEXT DOES NOT EXIST IN THE FILE",
        "updated":  "replacement",
        "reason":   "Should fail",
    }
    snapshot = {"app.py": original_content}

    result = _apply_edit(tmp_repo, edit, snapshot)

    assert result["success"] is False
    assert "not found" in result["error"].lower()
    # File must be untouched
    assert (tmp_repo / "app.py").read_text() == original_content


def test_apply_edit_path_traversal_blocked(tmp_repo: Path):
    """Edits targeting paths outside the repo must be blocked."""
    edit = {
        "path":     "../../etc/passwd",
        "original": "root",
        "updated":  "hacked",
        "reason":   "malicious",
    }
    result = _apply_edit(tmp_repo, edit, {})

    assert result["success"] is False
    assert "traversal" in result["error"].lower() or "not found" in result["error"].lower()


def test_apply_edit_drift_detection(tmp_repo: Path):
    """
    If the file was modified after the snapshot was taken (by a prior edit
    in the same batch), file_drifted should be True in the record.
    """
    original_content = (tmp_repo / "app.py").read_text()
    snapshot = {"app.py": original_content}

    # Simulate a prior edit having already modified the file
    (tmp_repo / "app.py").write_text(original_content + "\n# prior edit\n")

    # The new edit targets text that still exists in the (now modified) file
    edit = {
        "path":     "app.py",
        "original": "def handler():",
        "updated":  "def handler():  # fixed",
        "reason":   "add comment",
    }

    result = _apply_edit(tmp_repo, edit, snapshot)

    assert result["success"] is True
    assert result["record"]["file_drifted"] is True   # drift detected ✓


def test_apply_edit_file_not_found(tmp_repo: Path):
    """Editing a non-existent file should return an error."""
    edit = {
        "path":     "nonexistent.py",
        "original": "anything",
        "updated":  "anything",
        "reason":   "should fail",
    }
    result = _apply_edit(tmp_repo, edit, {})

    assert result["success"] is False
    assert "not found" in result["error"].lower()


def test_apply_edit_malformed_missing_original(tmp_repo: Path):
    """Edit dict without 'original' key should return a validation error."""
    edit = {"path": "app.py", "updated": "x", "reason": "missing original"}
    result = _apply_edit(tmp_repo, edit, {})

    assert result["success"] is False


# ─────────────────────────────────────────────────────────────────────────────
# _gather_file_context tests
# ─────────────────────────────────────────────────────────────────────────────

def test_gather_file_context_reads_from_disk(tmp_repo: Path):
    """gather_file_context should return file contents from disk right now."""
    context = _gather_file_context(tmp_repo, "handler")
    paths = [f["path"] for f in context]

    assert "app.py" in paths
    # app.py should rank higher because "handler" appears in the crash hint
    assert paths[0] == "app.py"


def test_gather_file_context_skips_hidden_dirs(tmp_repo: Path):
    """Files inside .git, __pycache__, node_modules etc. must be excluded."""
    git_dir = tmp_repo / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text("gitconfig")

    context = _gather_file_context(tmp_repo, "")
    paths = [f["path"] for f in context]

    assert not any(".git" in p for p in paths)


# ─────────────────────────────────────────────────────────────────────────────
# edit_files node integration
# ─────────────────────────────────────────────────────────────────────────────

def test_edit_files_read_before_edit_ordering(tmp_repo: Path):
    """
    Verify that READ 1 (gather_file_context) happens before the LLM call,
    and the LLM response is used to drive _apply_edit calls.
    """
    read_order = []

    original_gather = _gather_file_context.__wrapped__ if hasattr(
        _gather_file_context, '__wrapped__') else None

    fake_edits = [{
        "path":     "app.py",
        "original": "x = int('not_a_number')",
        "updated":  "x = 42",
        "reason":   "Fix crash",
    }]

    state = {
        "local_repo_path": str(tmp_repo),
        "crash_reason":    "ValueError in handler",
        "test_output":     "",
        "file_edits":      [],
    }

    with patch("nodes.edit._gather_file_context") as mock_gather, \
         patch("nodes.edit._ask_gemini_for_edits") as mock_llm:

        # Track call order
        def gather_side_effect(*args, **kwargs):
            read_order.append("READ_1")
            return [{"path": "app.py", "content": (tmp_repo / "app.py").read_text()}]

        def llm_side_effect(*args, **kwargs):
            read_order.append("LLM_CALL")
            return fake_edits

        mock_gather.side_effect = gather_side_effect
        mock_llm.side_effect    = llm_side_effect

        result = edit_files(state)

    # READ 1 must happen before the LLM call
    assert read_order.index("READ_1") < read_order.index("LLM_CALL")
    # Edit should have been applied
    assert "x = 42" in (tmp_repo / "app.py").read_text()


def test_edit_files_handles_llm_failure(tmp_repo: Path):
    """If Gemini throws, edit_files should return an error state patch."""
    state = {
        "local_repo_path": str(tmp_repo),
        "crash_reason":    "something crashed",
        "test_output":     "",
        "file_edits":      [],
    }

    with patch("nodes.edit._gather_file_context") as mock_gather, \
         patch("nodes.edit._ask_gemini_for_edits") as mock_llm:

        mock_gather.return_value = []
        mock_llm.side_effect     = RuntimeError("Gemini API error")

        result = edit_files(state)

    assert result.get("error") is not None
    assert "Gemini edit planning failed" in result["error"]
    assert result["edit_attempts"] == 1   # counter still incremented
