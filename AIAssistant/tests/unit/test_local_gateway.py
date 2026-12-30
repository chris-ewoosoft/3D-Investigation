"""Local production profile: reproduce routing, protocol and failover boundaries."""
from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

from ai_assistant.adapters.a2a_models import SendMessageParams
from ai_assistant.adapters.a2a_router import _submit_message
from ai_assistant.application.tasks import TaskService
from ai_assistant.llm.model_loader import load_backend


class ProductionProfileTests(unittest.TestCase):
    def test_local_profile_avoids_embedded_download(self):
        with patch.dict("os.environ", AI_LOCAL_GATEWAY_KEY="sk-local-test"), patch(
            "ai_assistant.llm.model_loader.download_if_missing", side_effect=AssertionError("embedded download")
        ):
            backend = load_backend(Mock(), "unused")
            self.assertTrue(backend.is_vision_supported)
            self.assertIn("LiteLLM", backend.model_description)

    def test_replay_is_per_owner_and_durable(self):
        store = Mock()
        rows = {}
        store.get.side_effect = rows.get
        store.commit.side_effect = lambda t, **kw: rows.update({t.id: t})
        params = SendMessageParams.model_validate({"message": {"messageId": "client-1", "parts": [{"text": "open"}]}})
        service = TaskService(store, Mock(), frozenset())
        first = _submit_message(service, params, "one")
        restart = TaskService(store, Mock(), frozenset())
        self.assertEqual(_submit_message(restart, params, "one").id, first.id)
        self.assertNotEqual(_submit_message(restart, params, "two").id, first.id)
        self.assertEqual(store.commit.call_count, 2)
