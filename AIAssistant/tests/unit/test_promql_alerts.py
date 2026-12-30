"""Contracts for task metrics and the independent Slack receiver."""

import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import yaml
from fastapi.testclient import TestClient

from ai_assistant.adapters.alert_snapshot import RULES, enrich, snapshot_query
from ai_assistant.adapters.promql import queries, with_metrics
from ai_assistant.adapters.slack import SlackClient
from ai_assistant.bootstrap.alert_relay import Event, create_app, factory, flush
from ai_assistant.domain.notifications import MetricValue, format_alert
from ai_assistant.settings import SlackSettings
from tests.unit.test_telegram_notifications import _alert

ROOT = Path(__file__).resolve().parents[2]


class AlertContracts(unittest.TestCase):
    def test_rules(self):
        for file in ("alerts", "production"):
            data = yaml.safe_load((ROOT / f"observability/prometheus/{file}.yml").read_text(encoding="utf8"))
            rules = [r for g in data["groups"] for r in g["rules"] if "alert" in r]
            self.assertEqual(len(rules), 42 if file == "alerts" else 1)
            for rule in rules:
                self.assertIn("$value", rule["annotations"]["value"])
                self.assertEqual(RULES[rule["alert"]].hold, rule.get("for", "0m"))
                self.assertIn(rule["alert"], snapshot_query())

    def test_parallel_destinations(self):
        config = yaml.safe_load((ROOT / "observability/alertmanager/production.yml").read_text(encoding="utf8"))
        old, new = config["receivers"][0]["webhook_configs"]
        self.assertIn("url_file", old)
        self.assertEqual(new["url"], "http://alert-relay:8090/alerts")
        self.assertTrue(new["send_resolved"])
        self.assertIn("authorization", new["http_config"])
        local = yaml.safe_load((ROOT / "observability/alertmanager/slack.yml").read_text(encoding="utf8"))
        self.assertEqual(local["receivers"][0]["webhook_configs"], [new])
        for route in (local, config):
            self.assertNotIn("inhibit_rules", route)
            self.assertEqual(route["route"]["group_wait"], "0s")

    def test_relay_configuration(self):
        config = yaml.safe_load((ROOT / "compose.observability.production.yaml").read_text(encoding="utf8"))
        services = config["services"]
        relay = services["alert-relay"]
        self.assertEqual(config["secrets"]["alert_slack_token"], {"environment": "SLACK_BOT_TOKEN"})
        self.assertEqual(relay["secrets"], ["alert_slack_token"])
        self.assertNotIn("env_file", relay)
        self.assertNotIn("ai-assistant", relay["depends_on"])
        self.assertIn("SLACK_ALERT_CHANNEL_ID", relay["environment"])
        self.assertNotIn("alert_slack_token", services["alertmanager"]["secrets"])
        init = services["alert-token-init"]
        for name in ("alertmanager", "alert-relay"):
            self.assertIn("alert_auth:/run/alert-auth:ro", services[name]["volumes"])
            self.assertEqual(
                services[name]["depends_on"]["alert-token-init"]["condition"], "service_completed_successfully"
            )
        token = self.db.parent / "alert_relay_token"
        command = [sys.executable, *init["command"][1:]]
        subprocess.run(command, cwd=self.db.parent, check=True)
        first = token.read_bytes()
        self.assertGreaterEqual(len(first), 43)
        subprocess.run(command, cwd=self.db.parent, check=True)
        self.assertEqual(token.read_bytes(), first)

    def test_formatter(self):
        from ai_assistant.domain.notifications import AgentAlert, ServiceAlert

        self.assertIn("metrics", AgentAlert.__dataclass_fields__)
        self.assertNotIn("task_id", ServiceAlert.__dataclass_fields__)

    def test_relay(self):
        from ai_assistant.bootstrap.alert_relay import create_app

        self.assertTrue(callable(create_app))

    def test_promql(self):
        from ai_assistant.adapters.promql import queries

        self.assertEqual(len(queries("ai-assistant", "production", "MODEL_TIMEOUT")), 4)

    def test_task_delivery(self):
        port = Mock()
        env = {
            "OTEL_SERVICE_NAME": "ai-assistant",
            "OTEL_RESOURCE_ATTRIBUTES": "deployment.environment=production",
            "ALERT_PROMETHEUS_URL": "http://prometheus:9090",
        }
        self.assertIs(with_metrics(port, {}), port)
        self.assertIsNone(with_metrics(None, env))
        for missing in env:
            self.assertIs(with_metrics(port, {**env, missing: ""}), port)
        target = with_metrics(port, env)
        target.notify("status")
        target.stream("task", "delta")
        port.notify.assert_called_once_with("status")
        port.stream.assert_called_once_with("task", "delta")
        alert = _alert(stream_text="partial")

        def sample(value):
            return httpx.Response(
                200,
                request=httpx.Request("GET", "http://prometheus"),
                json={"data": {"result": [{"value": [123, value]}]}},
            )

        with patch.object(
            httpx.Client,
            "get",
            side_effect=[
                sample("0"),
                sample("NaN"),
                httpx.ReadTimeout("timeout"),
                sample("0.01"),
                sample("Inf"),
                sample("NaN"),
                sample("Inf"),
                sample("NaN"),
            ],
        ) as get:
            target.alert(alert)
            text = format_alert(port.alert.call_args.args[0])
            self.assertIn("HTTP / 5xx | 0% | > 1% | 5m | ✅", text)
            self.assertIn("LLM / Errors | 1% | > 10% | 5m | ✅", text)
            self.assertIn("ai-assistant / production", text)
            self.assertIn("partial", text)
            self.assertIn("Agent / P95 | N/A | > 120s | 5m | ⚪", text)
            self.assertIn("LLM / TTFT P95 | N/A | > 10s | 5m | ⚪", text)
            self.assertEqual(get.call_count, 4)
            target.alert(alert)
            unavailable = format_alert(port.alert.call_args.args[0])
            self.assertEqual(unavailable.count(" | N/A | "), 4)
            self.assertIn("partial", unavailable)
        self.assertEqual(len(queries("svc", "prod", "OTHER")), 2)
        tool = queries("svc", "prod", "TOOL_ERROR")
        self.assertEqual(len(tool), 3)
        for expr in tool.values():
            self.assertIn('service_name="svc",deployment_environment="prod"', expr)
        self.assertIn("sum(rate(agent_tool_calls_total", tool[("Tool", "Errors", "%")])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "state.db"
        self.send = Mock(return_value=True)
        self.headers = {"Authorization": "Bearer fixture"}
        self.event = dict(
            status="firing",
            labels=dict(
                alertname="ProductionTelemetryAbsent",
                service_name="ai-assistant",
                deployment_environment="production",
                severity="critical",
            ),
            annotations=dict(summary="Missing uptime", description="Check exporter", value="1"),
            startsAt="2026-01-01T00:00:00Z",
            endsAt="2026-01-01T00:03:00Z",
            fingerprint="a",
        )

    def post(self, *events, status=200):
        with (
            patch("ai_assistant.bootstrap.alert_relay.Thread"),
            TestClient(create_app(self.db, "fixture", self.send)) as client,
        ):
            response = client.post("/alerts", json={"alerts": events}, headers=self.headers)
            self.assertEqual(response.status_code, status)
            flush(self.db, self.send)

    def test_relay_auth(self):
        with self.assertRaises(ValueError):
            create_app(self.db, "", self.send)
        with TestClient(create_app(self.db, "fixture", self.send)) as client:
            self.assertEqual(client.get("/livez").status_code, 200)
            self.assertEqual(client.post("/alerts", json={"alerts": [self.event]}).status_code, 401)
        self.post(dict(self.event, labels={}), status=422)
        self.send.assert_not_called()
        with (
            patch.dict(os.environ, SLACK_ALERT_CHANNEL_ID="C0D072V7TEJ"),
            patch.object(Path, "read_text", side_effect=[" ", "valid-internal-token"]),
        ):
            with self.assertRaisesRegex(ValueError, "Slack bot token"):
                factory()
        with (
            patch.dict(os.environ, SLACK_ALERT_CHANNEL_ID=" "),
            patch.object(Path, "read_text", return_value="fixture"),
        ):
            with self.assertRaises(ValueError):
                factory()
        with (
            patch.dict(os.environ, SLACK_CHANNEL_ID="task", SLACK_ALERT_CHANNEL_ID="C_TEST_ONLY"),
            patch.object(Path, "read_text", return_value="fixture"),
            patch.object(SlackClient, "_call_api", return_value={"ok": True}) as send,
            patch("ai_assistant.bootstrap.alert_relay.create_app") as build,
            patch("ai_assistant.adapters.alert_snapshot.snapshot", return_value={}),
        ):
            factory()
            event = Event(**self.event)
            build.call_args.args[2](event.message(event.start))
            self.assertEqual(send.call_args.args[1]["channel"], "C_TEST_ONLY")

    def test_merge_and_restart(self):
        other = dict(
            self.event, fingerprint="b", labels=dict(self.event["labels"], alertname="AIAssistantTelemetryAbsent")
        )
        self.post(self.event, other)
        self.post(self.event)
        self.send.assert_called_once()
        alert = self.send.call_args.args[0]
        text = format_alert(alert)
        for part in ("FIRING", "CRITICAL", "Value: 1", "Check exporter", "production"):
            self.assertIn(part, text)
        self.assertNotIn("Task ID", text)
        slack = SlackClient(SlackSettings(True, "fixture", "", "", "C0D072V7TEJ", 1, "dm"))
        with patch.object(slack, "_send_text", return_value=True) as send:
            slack.service_alert(alert)
            send.assert_called_once_with(text, "C0D072V7TEJ")
        self.post(dict(self.event, status="resolved"))
        self.send.assert_called_once()
        self.post(dict(other, status="resolved"))
        self.post(dict(other, status="resolved"))
        self.assertEqual(self.send.call_count, 2)
        resolved = format_alert(self.send.call_args.args[0])
        self.assertIn("RESOLVED", resolved)
        self.assertNotIn("Value:", resolved)

    def test_retry_and_reminder(self):
        event = dict(self.event, labels={"alertname": "HighLlmErrorRate"}, annotations={})
        self.send.side_effect = [True, False, True, True]
        other = dict(event, fingerprint="b")
        self.post(event, other)
        self.post(event, other)
        self.assertEqual(self.send.call_count, 3)
        self.assertNotIn("Value:", format_alert(self.send.call_args.args[0]))
        import time

        with patch("ai_assistant.bootstrap.alert_relay.time.time", return_value=time.time() + 14401):
            self.post(event)
        self.assertEqual(self.send.call_count, 4)

    def test_snapshot(self):
        def sample(name, value, **labels):
            return {"metric": {"snapshot": name + ":0", **labels}, "value": [1, value]}

        data = [
            sample("LowDiskSpace", 15), sample("LowDiskSpace", 8),
            sample("LowDiskSpace", 1, deployment_environment="dev"),
            sample("LowDiskSpace", 2, service_name="other"),
            sample("HighLlmErrorRate", 10), sample("LokiDown", 0),
            sample("ProcessOpenFdsHigh", 1025), sample("HighAgentP95Latency", "NaN"),
            sample("ProductionTelemetryAbsent", 0),
        ]
        response = httpx.Response(200, json={"data": {"result": data}}, request=httpx.Request("POST", "http://p"))
        event = Event(**self.event)
        alert = event.message(event.start)
        with patch.object(httpx.Client, "post", return_value=response):
            current = enrich(alert, "http://p")
            resolved = enrich(replace(alert, status="resolved"), "http://p")
            local = enrich(replace(alert, environment="local", name="Unknown"), "http://p")
            self.assertIn("ProductionTelemetryAbsent | N/A | > 0 | 2m | ⚪", format_alert(local))
            self.assertIn("Value: 1", format_alert(local))
            self.assertIn("ProductionTelemetryAbsent | 0 | > 0 | 2m | ✅", format_alert(resolved))
        text = format_alert(current)
        for part in ("🔔 Rule:", "🔥 Severity:", "🏷️ Scope:", "🕒 Started:", "🔧 Details:",
                     "📈 ProductionTelemetryAbsent | 1 | > 0 | 2m | ❌", "LowDiskSpace | 8% | < 15% | 5m | ❌",
                     "HighLlmErrorRate | 10% | > 10% | 5m | ✅", "LokiDown | 0 | == 0 | 1m | ❌",
                     "ProcessOpenFdsHigh | 1025 | > 1024 | 5m | ❌"):
            self.assertIn(part, text)
        self.assertIn("HighAgentP95Latency | N/A | > 120s | 5m | ⚪", text)
        self.assertEqual(len(current.rows), 43)
        self.assertEqual({row[0] for row in current.rows}, {f"📈 {name}" for name in RULES})
        self.assertEqual(text.count(" | N/A | "), 38)
        self.assertIn("📊 Metrics", text)
        self.assertNotIn(" | Value", format_alert(current, include_table=False))
        self.assertNotIn("Value:", text)
        with patch.object(httpx.Client, "post", side_effect=httpx.ReadTimeout("test")):
            offline = enrich(alert, "http://p")
            self.assertEqual(offline.rows[0], current.rows[0])
            self.assertEqual(sum(row[-1] == "⚪" for row in offline.rows), 42)
            for unknown in (replace(alert, value=""), replace(alert, status="resolved")):
                rows = enrich(unknown, "http://p").rows
                self.assertEqual(len(rows), 43)
                self.assertTrue(all(row[1] == "N/A" and row[-1] == "⚪" for row in rows))
        self.assertNotIn("📊 Metrics", format_alert(alert))
        self.assertNotIn("🔧 Details", format_alert(replace(alert, description="")))

    def test_slack_table(self):
        self.assertEqual(MetricValue("Custom", 1, "s").row()[-1], "—")
        self.assertEqual(MetricValue("Custom", None, "s").row()[2], "—")
        slack = SlackClient(SlackSettings(True, "fixture", "", "", "C_TEST", 1))
        alert = _alert(metrics=(MetricValue("5xx", 1, "%", "HTTP"), MetricValue("P95", 121, "s", "Agent")))
        with patch.object(slack, "_call_api", side_effect=[{"ok": True}, None, {"ok": True}]) as api:
            self.assertTrue(slack.alert(alert))
            self.assertEqual(api.call_count, 1)
            table = api.call_args.args[1]["blocks"][-1]
            self.assertEqual(table["type"], "table")
            self.assertEqual([row[-1]["text"] for row in table["rows"]], ["Status", "✅", "❌"])
            self.assertTrue(slack.alert(alert))
            self.assertNotIn("blocks", api.call_args.args[1])
            self.assertIn("121s", api.call_args.args[1]["text"])

    def test_service_table_includes_unavailable_metrics(self):
        event = Event(**self.event)
        slack = SlackClient(SlackSettings(True, "fixture", "", "", "C_TEST", 1))
        with (
            patch("ai_assistant.adapters.alert_snapshot.snapshot", return_value={"High503Rate": 0}),
            patch.object(slack, "_call_api", return_value={"ok": True}) as api,
        ):
            self.assertTrue(slack.service_alert(enrich(event.message(event.start), "http://p")))
        table = api.call_args.args[1]["blocks"][-1]["rows"]
        self.assertEqual(len(table), 44)
        self.assertEqual([r[-1]["text"] for r in table], ["Status", "❌", "✅", *(["⚪"] * 41)])
        self.assertIn('ai_assistant:http_requests:rate5m{status="503"}', snapshot_query())
        self.assertIn("present_over_time(agent_process_uptime_seconds", snapshot_query())

    def test_persistent_queue(self):
        self.send.return_value = False
        self.post(self.event)
        self.post(dict(self.event, status="resolved"), dict(self.event, fingerprint="b", labels={"alertname": "Z"}))
        self.assertEqual([c.args[0].status for c in self.send.call_args_list], ["firing"] * 3)
        self.send.return_value = True
        flush(self.db, self.send)
        flush(self.db, self.send)
        self.assertEqual([c.args[0].status for c in self.send.call_args_list[3:]], ["firing", "resolved", "firing"])
        self.post(dict(self.event, fingerprint="b", labels={"alertname": "Z"}, startsAt="next"))
        self.assertEqual(self.send.call_args.args[0].start, "next")

    def test_worker_recovers(self):
        called = threading.Event()
        retried = threading.Event()
        with (
            patch("ai_assistant.bootstrap.alert_relay.flush") as retry,
            self.assertLogs("ai_assistant.bootstrap.alert_relay"),
        ):
            def attempt(*args):
                if retry.call_count == 1:
                    called.set()
                    raise RuntimeError
                self.send()
                retried.set()

            retry.side_effect = attempt
            with TestClient(create_app(self.db, "fixture", self.send)) as client:
                self.assertTrue(called.wait(3))
                client.post("/alerts", json={"alerts": [self.event]}, headers=self.headers)
                self.assertTrue(retried.wait(3))
            self.send.assert_called_once()
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM pending").fetchone()[0], 1)

    def test_no_cross_environment_merge(self):
        self.post(
            self.event,
            dict(self.event, fingerprint="b", labels=dict(self.event["labels"], deployment_environment="staging")),
            dict(self.event, fingerprint="c", labels=dict(self.event["labels"], service_name="another")),
        )
        self.assertEqual(self.send.call_count, 3)
