"""The RAG apps connected to this server, what each says about its pipeline, and what it is
doing right now.

An app announces itself when it starts (POST /v1/apps: its name, its pipeline, the
documents it searches), then reports each step of a question as it happens (POST
/v1/apps/{id}/events: question asked, passages retrieved, prompt packed, answer written)
and sends a heartbeat. `wittgenstein watch` shows the apps and this activity live, beside
the checked answers from the audit feed.

Everything here is in memory and local to this server: it is the live view, not a record.
The record is the audit feed (live/audit_log.py).
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from datetime import UTC, datetime
from typing import Any

LIVE_SECONDS = 20.0  # an app with no heartbeat for this long is shown as gone
MAX_EVENTS = 300
MAX_APPS = 50


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class AppRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._apps: dict[str, dict[str, Any]] = {}
        self._events: deque[dict[str, Any]] = deque(maxlen=MAX_EVENTS)
        self._seq = 0

    def announce(self, info: dict[str, Any]) -> dict[str, Any]:
        """Register an app (or update it: the same source name keeps its id)."""
        source = (info.get("source") or "app").strip()[:200]
        with self._lock:
            # The same process announcing again under a new name (e.g. `wittgenstein run`
            # announced "app.py", then the app named itself) replaces its first entry.
            old = self._apps.get(info.get("replaces") or "")
            renamed_from = None
            if old is not None and old.get("pid") == info.get("pid") and old["source"] != source:
                self._apps.pop(old["app_id"], None)
                renamed_from = old["source"]
            existing = next((a for a in self._apps.values() if a["source"] == source), None)
            fresh = existing is None or bool(existing.get("stopped"))
            app_id = existing["app_id"] if existing else uuid.uuid4().hex[:12]
            app = existing or {"app_id": app_id, "source": source, "since": _now()}
            if existing and existing.get("stopped"):
                app["since"] = _now()
            for key in ("pipeline", "documents", "passages", "pid", "frameworks", "url", "description"):
                if info.get(key) is not None:
                    app[key] = info[key]
            app["last_seen"] = time.time()
            app["stopped"] = False
            self._apps[app_id] = app
            if len(self._apps) > MAX_APPS:
                oldest = min(self._apps.values(), key=lambda a: a["last_seen"])
                self._apps.pop(oldest["app_id"], None)
        if renamed_from:
            text = f"{renamed_from} identified itself as {source} and described its pipeline"
            self.event(app_id, "connected", text)
        elif fresh:
            self.event(app_id, "connected", f"{source} connected")
        return {"app_id": app_id}

    def set_field(self, app_id: str, key: str, value: Any) -> None:
        with self._lock:
            if app_id in self._apps:
                self._apps[app_id][key] = value

    def event(self, app_id: str, kind: str, text: str, data: dict[str, Any] | None = None) -> bool:
        with self._lock:
            app = self._apps.get(app_id)
            if app is None:
                return False
            app["last_seen"] = time.time()
            if kind == "heartbeat":
                return True
            if kind == "stopped":
                app["stopped"] = True
            self._seq += 1
            self._events.append(
                {
                    "seq": self._seq,
                    "app_id": app_id,
                    "source": app["source"],
                    "kind": kind[:40],
                    "text": text[:500],
                    "data": data or {},
                    "at": _now(),
                }
            )
        return True

    def event_for_source(
        self, source: str | None, kind: str, text: str, data: dict[str, Any] | None = None
    ) -> None:
        """Add an event to the app with this source name, if one is connected."""
        if not source:
            return
        with self._lock:
            app = next((a for a in self._apps.values() if a["source"] == source), None)
        if app is not None:
            self.event(app["app_id"], kind, text, data)

    def list(self, since: int = 0) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            apps = []
            for a in sorted(self._apps.values(), key=lambda x: x["since"]):
                live = not a.get("stopped") and now - a["last_seen"] < LIVE_SECONDS
                apps.append({**a, "live": live, "seconds_since_seen": round(now - a["last_seen"], 1)})
            events = [e for e in self._events if e["seq"] > since]
        return {"apps": apps, "events": events[-100:]}

    def clear(self) -> None:
        with self._lock:
            self._apps.clear()
            self._events.clear()


_registry = AppRegistry()


def app_registry() -> AppRegistry:
    return _registry
