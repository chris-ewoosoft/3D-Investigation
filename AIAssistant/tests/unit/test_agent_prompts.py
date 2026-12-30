"""Unit tests for the agent system-prompt builder.

``build_agent_system_prompt`` is pure (no I/O), so a fake tool registry is
enough to render the prompt deterministically.
"""
from __future__ import annotations

import unittest

from ai_assistant.agents.prompts import build_agent_system_prompt


class AgentSystemPromptTest(unittest.TestCase):
    def test_answer_prompt_has_no_tools(self):
        prompt = build_agent_system_prompt()
        self.assertIn("Vietnamese", prompt)
        self.assertIn("concrete steps", prompt)
        self.assertLess(len(prompt), 300)
        for name in ("run_command", "write_file", "application_action", "web_search", "rag_search"):
            self.assertNotIn(name, prompt)

    def test_response_language_does_not_require_catalogue(self):
        self.assertIn("English", build_agent_system_prompt("en"))
        self.assertEqual(build_agent_system_prompt(object(), language="en"), build_agent_system_prompt("en"))
