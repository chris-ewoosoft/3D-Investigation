"""Result and evidence contracts shared by the tool gateway and adapters."""
from __future__ import annotations

import unittest

from ai_assistant.domain.tools import (
    tool_result_has_evidence as _result_has_evidence,
)
from ai_assistant.domain.tools import (
    tool_result_succeeded as _result_is_successful,
)


class ResultContractTests(unittest.TestCase):
    """A tool result only counts as progress if it really succeeded."""

    def test_a_non_mapping_result_is_never_successful(self):
        self.assertFalse(_result_is_successful("done"))
        self.assertFalse(_result_is_successful(None))
        self.assertFalse(_result_is_successful(0))

    def test_an_error_payload_is_not_successful(self):
        self.assertFalse(_result_is_successful({"error": "File not found"}))

    def test_an_explicit_success_flag_of_false_is_not_successful(self):
        """Absence of ``error`` is not enough; ``success: false`` is a failure."""
        self.assertFalse(_result_is_successful({"success": False}))

    def test_a_non_zero_exit_code_is_not_successful(self):
        """A command can exit without ``error`` and still have failed."""
        self.assertFalse(_result_is_successful({"return_code": 1, "stdout": "boom"}))

    def test_a_zero_exit_code_is_successful(self):
        self.assertTrue(_result_is_successful({"return_code": 0, "stdout": "ok"}))
        self.assertTrue(_result_is_successful({"content": "read"}))

    def test_a_failed_result_never_carries_evidence(self):
        self.assertFalse(_result_has_evidence("read_file", "not a mapping"))
        self.assertFalse(_result_has_evidence("read_file", {"error": "boom"}))
        self.assertFalse(_result_has_evidence("read_file", {"content": ""}))

    def test_blank_string_content_is_not_evidence(self):
        """``" "`` must not masquerade as a read result (shared table, #24/7)."""
        self.assertFalse(_result_has_evidence("read_file", {"content": "  \n"}))

    def test_an_unmapped_tool_is_trusted_on_success_alone(self):
        self.assertTrue(_result_has_evidence("run_command", {"success": True}))

    def test_git_diff_evidence_is_its_content_field(self):
        """``git_diff`` is listed in the shared table on both call sites."""
        self.assertFalse(_result_has_evidence("git_diff", {"success": True}))
        self.assertTrue(
            _result_has_evidence("git_diff", {"content": "diff --git a/x b/x"}),
        )

    def test_analyse_code_evidence_needs_one_of_its_three_fields(self):
        evidence = _result_has_evidence(
            "analyze_code", {"functions": ["main"], "classes": [], "includes": []},
        )
        self.assertTrue(evidence)
        self.assertFalse(
            _result_has_evidence(
                "analyze_code", {"functions": [], "classes": [], "includes": []},
            )
        )
