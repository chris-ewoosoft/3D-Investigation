"""Tool execution protects credentials and evidence shown in traces."""
import unittest

from ai_assistant.orchestration.nodes.sources import trace_result
from ai_assistant.orchestration.nodes.tool import ToolContext, _execute_one


def _ctx(result=None, *, error=None, cancel=False, verify=None):
    def _execute(tool_name, params):
        if error is not None:
            raise error
        return {"success": True} if result is None else result

    return ToolContext(
        execute=_execute,
        verify_result=verify,
        cancel_checker=lambda: cancel,
    )


class ToolNodeLogRedactionTests(unittest.TestCase):
    def test_a_credential_never_reaches_the_execution_log(self) -> None:
        """Params are logged before execution; they must arrive redacted."""
        params = {"action": "admin.login", "username": "alice", "password": "hunter2-secret"}
        with self.assertLogs("agent.tool", level="DEBUG") as captured:
            _execute_one(_ctx(), "application_action", params)
        joined = "\n".join(captured.output)
        self.assertNotIn("hunter2-secret", joined)
        self.assertIn("[redacted]", joined)

    def test_the_tool_payload_never_reaches_the_execution_log(self) -> None:
        """ADR 0032: the result is logged too, and it may hold the file the
        tool just read. The log states the *shape* of the result, never its
        payload — otherwise the plaintext log becomes a second copy of
        everything the at-rest cipher protects."""
        result = {"success": True, "content": "the private document body"}
        with self.assertLogs("agent.tool", level="DEBUG") as captured:
            _execute_one(_ctx(result), "rag_search", {})
        joined = "\n".join(captured.output)
        self.assertNotIn("the private document body", joined)
        self.assertIn("content=<25 chars>", joined)

    def test_the_payload_still_reaches_the_caller(self) -> None:
        """The log is redacted; the *result* is not. The agent must see what
        the tool actually returned."""
        result = {"success": True, "content": "the private document body"}
        with self.assertLogs("agent.tool", level="DEBUG"):
            self.assertIs(_execute_one(_ctx(result), "rag_search", {}), result)


class SourceTests(unittest.TestCase):
    def search(self, tool, rows, previous=(), query="BuildEngine trong dự án?"):
        field = "hits" if tool == "rag_search" else "results"
        result = {field: rows, "query": query}
        filtered = trace_result(list(previous), tool, {"query": query}, result)
        self.assertEqual(result[field], rows)
        return [*previous, {"type": "tool_result", "tool": tool, "result": filtered}]

    def test_missing_or_non_search_evidence(self):
        for name in ("application_action", "web_search", "rag_search"):
            self.assertEqual(trace_result([], name, {}, {"error": "denied"}), {"error": "denied"})

    def test_rag(self):
        noise = {"source_path": "OtherManager.cpp", "text": "trong dự án"}
        rows = [{"source_path": str(i), "text": "BuildEngine"} for i in range(5)]
        steps = self.search("rag_search", [noise, {}, rows[0], *rows])
        self.assertEqual(steps[0]["result"]["hits"], rows[:3])
        self.assertFalse(self.search("rag_search", [noise])[0]["result"]["hits"])

    def test_mentions_in_source_code_are_not_documentation(self):
        query = "DevManager trong dự án?. dev manager; development manager; quan ly phat trien."
        example = {"source_path": "prompts.py", "loader_type": "source", "text": "DevManager trong dự án?"}
        doc = {"source_path": "roles.md", "heading": "Dev Manager"}
        hits = self.search("rag_search", [example, doc], query=query)
        self.assertEqual(hits[0]["result"]["hits"], [doc])
        code = dict(example, symbol="DevManager")
        self.assertEqual(self.search("rag_search", [code], query=query)[0]["result"]["hits"], [code])

    def test_web(self):
        rows = [{"url": f"https://example.org/{i}"} for i in range(5)]
        steps = self.search("web_search", [rows[0], *rows])
        self.assertEqual(steps[0]["result"]["results"], rows[:3])

    def test_across_calls(self):
        rows = [{"url": f"https://example.org/{i}"} for i in range(5)]
        first = self.search("web_search", rows[:2])
        steps = self.search("web_search", rows, first)
        self.assertEqual(steps[-1]["result"]["results"], rows[2:3])
        hit = {"source_path": "manual.md", "heading": "Build Engine"}
        self.assertEqual(self.search("rag_search", [hit], steps)[-1]["result"]["hits"], [hit])


if __name__ == "__main__":
    unittest.main()
