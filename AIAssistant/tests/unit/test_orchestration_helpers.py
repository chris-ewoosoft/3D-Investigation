"""Unit tests for orchestration helper utilities."""
from __future__ import annotations

import unittest

from ai_assistant.orchestration.helpers import (
    completed_plan_steps,
    project_role_rag_query,
)

_casefold = str.casefold


class CompletedPlanStepsTests(unittest.TestCase):
    def test_no_plan_means_zero(self) -> None:
        self.assertEqual(completed_plan_steps([], None), 0)
        self.assertEqual(completed_plan_steps([{"type": "reflection"}], []), 0)

    def test_indexed_reflections_count_consecutively(self) -> None:
        plan = ["a", "b", "c"]
        steps = [
            {"type": "reflection", "tool": "step_answer", "result": {"passed": True}, "plan_step_index": 0},
            {"type": "reflection", "tool": "step_answer", "result": {"passed": True}, "plan_step_index": 1},
            {"type": "reflection", "tool": "step_answer", "result": {"passed": True}, "plan_step_index": 2},
        ]
        self.assertEqual(completed_plan_steps(steps, plan), 3)

    def test_gap_breaks_consecutive_run(self) -> None:
        plan = ["a", "b", "c"]
        steps = [
            {"type": "reflection", "tool": "step_answer", "result": {"passed": True}, "plan_step_index": 0},
            {"type": "reflection", "tool": "step_answer", "result": {"passed": True}, "plan_step_index": 2},
        ]
        self.assertEqual(completed_plan_steps(steps, plan), 1)

    def test_retries_are_not_double_counted(self) -> None:
        plan = ["a"]
        steps = [
            {"type": "reflection", "tool": "step_answer", "result": {"passed": True}, "plan_step_index": 0},
            {"type": "reflection", "tool": "step_answer", "result": {"passed": True}, "plan_step_index": 0},
        ]
        self.assertEqual(completed_plan_steps(steps, plan), 1)

    def test_failed_reflections_not_counted(self) -> None:
        plan = ["a", "b"]
        steps = [
            {"type": "reflection", "tool": "step_answer", "result": {"passed": False}, "plan_step_index": 0},
        ]
        self.assertEqual(completed_plan_steps(steps, plan), 0)

    def test_unindexed_reflections_use_min(self) -> None:
        plan = ["a", "b", "c"]
        steps = [
            {"type": "reflection", "tool": "step_answer", "result": {"passed": True}},
            {"type": "reflection", "tool": "step_answer", "result": {"passed": True}},
        ]
        self.assertEqual(completed_plan_steps(steps, plan), 2)

    def test_out_of_range_index_excluded(self) -> None:
        plan = ["a"]
        steps = [
            {"type": "reflection", "tool": "step_answer", "result": {"passed": True}, "plan_step_index": 9},
        ]
        self.assertEqual(completed_plan_steps(steps, plan), 0)


class RoleQueryHelperTests(unittest.TestCase):
    def test_role_alias_augmentation(self) -> None:
        result = project_role_rag_query("Vai trò của Devmanager", _casefold)
        self.assertIn("dev manager", result)
        self.assertIn("development manager", result)
        self.assertNotIn("devmanager", result)  # already present, not duplicated

    def test_no_role_returns_unchanged(self) -> None:
        text = "tài liệu hướng dẫn cài đặt"
        self.assertEqual(project_role_rag_query(text, _casefold), text)
