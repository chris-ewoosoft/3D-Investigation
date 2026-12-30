"""Test parallel eligibility against the current scheduler and its width limits."""
import unittest

from ai_assistant.domain.parallel import (
    PARALLEL_MAX_DEFAULT,
    PARALLEL_MAX_HARD_CAP,
    clamp_parallel_max,
)
from ai_assistant.orchestration.intents import compile_request
from ai_assistant.orchestration.workflow import _ready


class ScheduleTests(unittest.TestCase):
    def schedule(self, task, steps, approval=False):
        actions, error = compile_request(task, self.fail)
        self.assertFalse(error)
        return _ready(actions, steps, lambda _: approval)

    def test_cross_source_groups_do_not_mix(self):
        task = "Tỷ giá USD/VND; Chính sách nghỉ phép; Giá vàng hôm nay"
        self.assertEqual(self.schedule(task, []), [0, 2])
        self.assertEqual(self.schedule(task, [], approval=True), [0])
        done = [{"type": "reflection", "plan_step_index": 0, "result": {"passed": True}}]
        self.assertEqual(self.schedule(task, done), [1])

    def test_dependency_failure_blocks_following_commands(self):
        task = "Tải ảnh 2D rồi Tải mô hình 3D rồi Mở cài đặt"
        steps = [{"type": "reflection", "plan_step_index": 0, "result": {"passed": False}}]
        self.assertEqual(self.schedule(task, steps), [])
        self.assertEqual([s["result"]["status"] for s in steps[1:]], ["blocked", "blocked"])
        self.assertEqual([s["result"]["attempt"] for s in steps[1:]], [0, 0])
        self.assertEqual([s["result"]["result_ref"] for s in steps[1:]], [None, None])

        # Without an explicit sequence barrier, the final command depends
        # only on the second one. A blocked command cannot unlock it.
        steps = steps[:1]
        self.assertEqual(self.schedule("Tải ảnh 2D; Tải mô hình 3D; Mở cài đặt", steps), [])
        self.assertEqual([s["result"]["status"] for s in steps[1:]], ["blocked", "blocked"])

    def test_successful_but_incomplete_group_cannot_unlock_next_task(self):
        task = "NLP là gì? RAG là gì? rồi Tải ảnh 2D"
        steps = [{"type": "reflection", "plan_step_index": 0, "result": {"passed": True}}]
        self.assertEqual(self.schedule(task, steps), [1])
        self.assertEqual(len(steps), 1)
        # Keep all three requests in the same batch kind so source grouping
        # cannot hide a missing prerequisite.
        same_kind = "NLP là gì? RAG là gì? rồi AI Agent là gì?"
        self.assertEqual(self.schedule(same_kind, steps), [1])
        steps.append({"type": "reflection", "plan_step_index": 1, "result": {"passed": True}})
        self.assertEqual(self.schedule(task, steps), [2])
        self.assertEqual(self.schedule(same_kind, steps), [2])


class ClampParallelMaxTests(unittest.TestCase):
    def test_the_documented_bounds(self) -> None:
        self.assertEqual(PARALLEL_MAX_DEFAULT, 4)
        self.assertEqual(PARALLEL_MAX_HARD_CAP, 8)

    def test_a_zero_or_negative_width_is_raised_to_one(self) -> None:
        self.assertEqual(clamp_parallel_max(0), 1)
        self.assertEqual(clamp_parallel_max(-3), 1)

    def test_a_width_above_the_hard_cap_is_capped(self) -> None:
        self.assertEqual(clamp_parallel_max(PARALLEL_MAX_HARD_CAP + 1), PARALLEL_MAX_HARD_CAP)

    def test_a_width_inside_the_bounds_is_kept(self) -> None:
        self.assertEqual(clamp_parallel_max(3), 3)


if __name__ == "__main__":
    unittest.main()
