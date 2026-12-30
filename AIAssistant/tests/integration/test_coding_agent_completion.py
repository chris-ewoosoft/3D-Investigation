"""The desktop Agent must never dispatch unrelated coding workflows."""
import unittest

from tests.contract.test_five_cases import DESKTOP, Harness


class CodingScopeTests(unittest.TestCase):
    def test_out_of_scope_tools_cannot_reach_the_gateway(self):
        for task in ("chạy lệnh shell", "sửa file app.cpp", "git diff", "write file output.txt"):
            with self.subTest(task=task):
                run = Harness([task])
                self.assertTrue(run.finish()["failed"])
                self.assertFalse(run.calls)
                self.assertFalse(run.models)

    def test_invalid_tail_prevents_an_earlier_side_effect(self):
        run = Harness([DESKTOP[0], "patch file tests.py"])
        self.assertTrue(run.finish()["failed"])
        self.assertFalse(run.calls)
