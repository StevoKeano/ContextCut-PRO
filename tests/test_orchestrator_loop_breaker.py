"""Unit tests for the runtime tool-loop circuit breaker in orchestrator.py."""

from __future__ import annotations

import json

from orchestrator import (
    LOOP_BREAKER_DUPLICATE_MESSAGE,
    LOOP_BREAKER_READ_CAP_MESSAGE,
    _normalize_tool_call,
    check_tool_loop_guard,
)


def _hist(*calls: tuple[str, dict]) -> list[tuple[str, str]]:
    return [_normalize_tool_call(name, args) for name, args in calls]


class TestExactDuplicateCallCircuitBreaker:
    def test_first_call_allowed(self):
        assert check_tool_loop_guard([], "read_file", {"path": "a.py"}) is None

    def test_second_identical_call_allowed(self):
        history = _hist(("read_file", {"path": "a.py"}))
        assert check_tool_loop_guard(history, "read_file", {"path": "a.py"}) is None

    def test_third_identical_call_blocked(self):
        history = _hist(
            ("read_file", {"path": "a.py"}),
            ("read_file", {"path": "a.py"}),
        )
        result = check_tool_loop_guard(history, "read_file", {"path": "a.py"})
        assert result == LOOP_BREAKER_DUPLICATE_MESSAGE

    def test_argument_order_does_not_matter(self):
        history = _hist(("run_command", {"command": "pytest", "timeout": 60}))
        history += _hist(("run_command", {"command": "pytest", "timeout": 60}))
        result = check_tool_loop_guard(
            history, "run_command", {"timeout": 60, "command": "pytest"}
        )
        assert result == LOOP_BREAKER_DUPLICATE_MESSAGE

    def test_different_args_not_duplicates(self):
        history = _hist(
            ("read_file", {"path": "a.py"}),
            ("read_file", {"path": "b.py"}),
        )
        assert check_tool_loop_guard(history, "read_file", {"path": "c.py"}) is None

    def test_non_read_file_tools_have_no_read_cap(self):
        history = [
            ("grep", json.dumps({"pattern": f"p{i}"}, sort_keys=True)) for i in range(4)
        ]
        assert check_tool_loop_guard(history, "grep", {"pattern": "p4"}) is None


class TestPerFileReadFileCap:
    def test_fifth_read_blocked_with_distinct_ranges(self):
        history = []
        for i in range(4):
            # Vary line ranges so the exact-duplicate rule does not fire first.
            history.append(
                _normalize_tool_call("read_file", {"path": "a.py", "start_line": i + 1})
            )
        result = check_tool_loop_guard(history, "read_file", {"path": "a.py"})
        assert result == LOOP_BREAKER_READ_CAP_MESSAGE

    def test_fifth_read_blocked_even_with_different_line_range(self):
        history = []
        for i in range(4):
            history.append(
                _normalize_tool_call("read_file", {"path": "a.py", "end_line": 50 + i})
            )
        result = check_tool_loop_guard(history, "read_file", {"path": "a.py"})
        assert result == LOOP_BREAKER_READ_CAP_MESSAGE

    def test_reads_of_different_files_do_not_accumulate(self):
        history = []
        for i in range(4):
            history.append(_normalize_tool_call("read_file", {"path": f"f{i}.py"}))
        assert check_tool_loop_guard(history, "read_file", {"path": "new.py"}) is None

    def test_read_cap_counts_only_read_file_entries(self):
        history = []
        for i in range(4):
            # Vary args so the duplicate rule does not fire first.
            history.append(
                _normalize_tool_call("read_file", {"path": "a.py", "start_line": i + 1})
            )
        # Non-read_file entries with an identical path must not count.
        history.append(_normalize_tool_call("grep", {"path": "a.py"}))
        result = check_tool_loop_guard(history, "read_file", {"path": "a.py"})
        assert result == LOOP_BREAKER_READ_CAP_MESSAGE

    def test_duplicate_rule_wins_on_third_identical_read(self):
        history = _hist(
            ("read_file", {"path": "a.py"}),
            ("read_file", {"path": "a.py"}),
        )
        result = check_tool_loop_guard(history, "read_file", {"path": "a.py"})
        assert result == LOOP_BREAKER_DUPLICATE_MESSAGE


class TestEdgeCases:
    def test_empty_history_allows_anything(self):
        assert check_tool_loop_guard([], "run_command", {"command": "ls"}) is None

    def test_none_args_treated_as_empty(self):
        history = _hist(("git_status", {}), ("git_status", {}))
        result = check_tool_loop_guard(history, "git_status", None)
        assert result == LOOP_BREAKER_DUPLICATE_MESSAGE

    def test_guard_returns_none_when_allowed(self):
        assert check_tool_loop_guard([], "read_file", {}) is None
