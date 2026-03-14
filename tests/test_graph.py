"""
tests/test_graph.py — Graph routing integration tests
=======================================================
Tests the LangGraph conditional routing logic without hitting real K8s
or the Gemini API. All external calls are mocked.
"""

from unittest.mock import patch

import pytest

from graph import build_initial_state, route_after_detection, route_after_tests


# ─────────────────────────────────────────────────────────────────────────────
# route_after_detection
# ─────────────────────────────────────────────────────────────────────────────

def test_route_no_crash_goes_to_notify():
    """If crash not detected (objective), route to notify."""
    state = build_initial_state("prod", "api-server")
    state["crash_detected"] = False
    assert route_after_detection(state) == "notify_oncall"


def test_route_error_goes_to_notify():
    """If detection errored, route to notify regardless of crash_detected."""
    state = build_initial_state("prod", "api-server")
    state["error"] = "kubectl not found"
    state["crash_detected"] = True
    assert route_after_detection(state) == "notify_oncall"


def test_route_crash_found_goes_to_clone():
    """If crash_detected=True (from exit code), proceed to clone_repository."""
    state = build_initial_state("prod", "api-server")
    state["crash_detected"] = True
    assert route_after_detection(state) == "clone_repository"


# ─────────────────────────────────────────────────────────────────────────────
# route_after_tests
# ─────────────────────────────────────────────────────────────────────────────

def test_route_tests_passed_goes_to_notify():
    """On test pass, proceed to notify_oncall."""
    state = build_initial_state("prod", "api-server")
    state["test_passed"]  = True
    state["edit_attempts"] = 1
    state["error_history"] = []
    assert route_after_tests(state) == "notify_oncall"


def test_route_tests_failed_retries_when_attempts_remain():
    """On test fail with retries remaining, go back to edit_files."""
    state = build_initial_state("prod", "api-server")
    state["test_passed"]  = False
    state["edit_attempts"] = 1
    state["max_retries"]   = 3
    state["error_history"] = ["Error A"]
    assert route_after_tests(state) == "edit_files"


def test_route_tests_failed_exhausted_goes_to_notify():
    """On test fail with no retries left, hand off to human via notify_oncall."""
    state = build_initial_state("prod", "api-server")
    state["test_passed"]  = False
    state["edit_attempts"] = 5
    state["max_retries"]   = 5
    state["error_history"] = ["Error A", "Error A"]
    assert route_after_tests(state) == "notify_oncall"


def test_route_same_errors_still_retries_if_attempts_remain():
    """Same errors no longer trigger early stop — only EDIT_LIMIT matters."""
    state = build_initial_state("prod", "api-server")
    state["test_passed"] = False
    state["edit_attempts"] = 1
    state["max_retries"] = 5
    state["error_history"] = ["TypeError: x", "TypeError: x", "TypeError: x"]
    assert route_after_tests(state) == "edit_files"


def test_route_different_errors_can_still_retry():
    """If errors differ, normal retry limits apply."""
    state = build_initial_state("prod", "api-server")
    state["test_passed"] = False
    state["edit_attempts"] = 1
    state["max_retries"] = 5
    state["error_history"] = ["Error A", "Error B", "Error A"]
    assert route_after_tests(state) == "edit_files"


def test_retry_loop_increments_attempts():
    """edit_attempts should increment on each pass through edit_files."""
    state = build_initial_state("prod", "api-server")
    state["test_passed"]  = False
    state["edit_attempts"] = 0
    state["max_retries"]   = 3

    # First failure — should retry
    route1 = route_after_tests(state)
    assert route1 == "edit_files"

    # Simulate edit_attempts incrementing (Annotated[int, operator.add])
    state["edit_attempts"] = 1
    route2 = route_after_tests(state)
    assert route2 == "edit_files"

    state["edit_attempts"] = 3
    route3 = route_after_tests(state)
    assert route3 == "notify_oncall"   # exhausted
