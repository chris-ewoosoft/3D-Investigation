"""Independent Alertmanager receiver. No agent runtime or model initialization."""

from __future__ import annotations

import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, closing
from dataclasses import asdict
from pathlib import Path
from threading import Thread
from typing import Literal

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from ai_assistant.adapters.alert_snapshot import enrich
from ai_assistant.adapters.slack import SlackClient
from ai_assistant.domain.notifications import ServiceAlert
from ai_assistant.settings import SlackSettings

TELEMETRY = {"AIAssistantTelemetryAbsent", "ProductionTelemetryAbsent"}
DISPLAY = ("service_name", "service", "deployment_environment", "mode", "tool", "route", "instance", "job")


class Event(BaseModel):
    status: Literal["firing", "resolved"]
    labels: dict[str, str]
    annotations: dict[str, str]
    start: str = Field(alias="startsAt", min_length=1)
    end: str = Field(alias="endsAt")
    fingerprint: str = Field(min_length=1)

    def key(self) -> str:
        if (
            self.labels["alertname"] in TELEMETRY
            and self.labels.get("deployment_environment") == "production"
            and self.labels.get("service_name") == "ai-assistant"
        ):
            return "production:ai-assistant:telemetry"
        return self.fingerprint

    def message(self, start: str) -> ServiceAlert:
        return ServiceAlert(
            self.labels["alertname"],
            self.status,
            self.labels.get("severity", "unknown"),
            " · ".join(f"{k}={self.labels[k][:120]}" for k in DISPLAY if k in self.labels),
            self.annotations.get("summary", "")[:400],
            self.annotations.get("description", "")[:800],
            self.annotations.get("value", "")[:80],
            start,
            self.end,
            service=self.labels.get("service_name", self.labels.get("service", "")),
            environment=self.labels.get("deployment_environment", ""),
        )


class Batch(BaseModel):
    alerts: list[Event] = Field(min_length=1)


def deliver(db: Path, event: Event) -> None:
    """Commit incident state and the unsent message together before acknowledging."""
    key = event.key()
    with closing(sqlite3.connect(db, timeout=10)) as conn, conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS incidents (id TEXT PRIMARY KEY, members TEXT, started TEXT, sent REAL)"
        )
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT members, started, sent FROM incidents WHERE id=?", (key,)).fetchone()
        members, start, sent = row or ("{}", event.start, 0)
        active = json.loads(members)
        now = time.time()
        if event.status == "resolved":
            if active.get(event.fingerprint) != event.start:
                return
            del active[event.fingerprint]
            notify = not active
        else:
            restarted = event.fingerprint in active and active[event.fingerprint] != event.start
            active[event.fingerprint] = event.start
            notify = not row or restarted or now - sent >= 14400
            if restarted:
                start = event.start
        if notify:
            conn.execute("INSERT INTO pending (incident, payload) VALUES (?,?)",
                         (key, json.dumps(asdict(event.message(start)))))
        if active:
            conn.execute(
                "INSERT OR REPLACE INTO incidents VALUES (?,?,?,?)",
                (key, json.dumps(active), start, now if notify else sent),
            )
        else:
            conn.execute("DELETE FROM incidents WHERE id=?", (key,))


def flush(db: Path, send: Callable[[ServiceAlert], bool]) -> None:
    """Retry each incident in order. A failed channel post must not block other incidents."""
    with closing(sqlite3.connect(db, timeout=10)) as conn:
        failed = set()
        for seq, key, payload in conn.execute("SELECT seq, incident, payload FROM pending ORDER BY seq").fetchall():
            if key in failed:
                continue
            if send(ServiceAlert(**json.loads(payload))):
                with conn:
                    conn.execute("DELETE FROM pending WHERE seq=?", (seq,))
            else:
                failed.add(key)


def create_app(db: Path, token: str, send: Callable[[ServiceAlert], bool]) -> FastAPI:
    if not token:
        message = "Empty webhook credential"
        raise ValueError(message)
    wake = threading.Event()
    stop = threading.Event()

    def retry() -> None:
        while not stop.is_set():
            wake.clear()
            try:
                flush(db, send)
            except Exception:
                logging.getLogger(__name__).exception("Slack queue interrupted, retrying")
            wake.wait(15)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS pending "
                         "(seq INTEGER PRIMARY KEY, incident TEXT NOT NULL, payload TEXT NOT NULL)")
        worker = Thread(target=retry, daemon=True)
        worker.start()
        try:
            yield
        finally:
            stop.set()
            wake.set()
            worker.join(timeout=5)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.get("/livez")
    def live() -> bool:
        return True

    @app.post("/alerts")
    def receive(batch: Batch, authorization: str = Header(default="")) -> None:
        if not secrets.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
            raise HTTPException(status_code=401)
        if any(not event.labels.get("alertname") for event in batch.alerts):
            raise HTTPException(status_code=422)
        for event in batch.alerts:
            deliver(db, event)
        wake.set()

    return app


def factory() -> FastAPI:
    bot = Path("/run/secrets/alert_slack_token").read_text().strip()
    token = Path("/run/alert-auth/alert_relay_token").read_text().strip()
    channel = os.environ.get("SLACK_ALERT_CHANNEL_ID", "").strip()
    if not bot or not channel:
        message = "Slack bot token and SLACK_ALERT_CHANNEL_ID are required"
        raise ValueError(message)
    client = SlackClient(SlackSettings(True, bot, "", "", channel, 5))
    url = os.environ.get("ALERT_PROMETHEUS_URL", "http://prometheus:9090")
    return create_app(Path("/app/data/alerts.sqlite"), token, lambda alert: client.service_alert(enrich(alert, url)))
