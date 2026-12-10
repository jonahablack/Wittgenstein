"""Background reporting to a Wittgenstein server (standard library only)."""

from __future__ import annotations

import atexit
import contextlib
import json
import logging
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("wittgenstein.monitor")

MAX_CANDIDATES = 500
MAX_TEXT = 20_000
MAX_QUERY = 2000


@dataclass
class _Settings:
    url: str = field(default_factory=lambda: os.environ.get("WITTGENSTEIN_URL", "http://127.0.0.1:8100"))
    api_key: str | None = field(default_factory=lambda: os.environ.get("WITTGENSTEIN_API_KEY"))
    source: str | None = field(default_factory=lambda: os.environ.get("WITTGENSTEIN_SOURCE"))
    timeout: float = 120.0


_settings = _Settings()
_queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=1000)
_worker: threading.Thread | None = None
_worker_lock = threading.Lock()
_warned = False
#: The last report the server returned (for scripts and tests).
last_report: dict[str, Any] | None = None


def configure(url: str | None = None, api_key: str | None = None, source: str | None = None) -> None:
    if url is not None:
        _settings.url = url
    if api_key is not None:
        _settings.api_key = api_key
    if source is not None:
        _settings.source = source


def _post(body: dict[str, Any]) -> dict[str, Any]:
    headers = {"content-type": "application/json"}
    if _settings.api_key:
        headers["authorization"] = f"Bearer {_settings.api_key}"
    req = urllib.request.Request(
        _settings.url.rstrip("/") + "/v1/audits", data=json.dumps(body).encode(), headers=headers, method="POST"
    )
    with urllib.request.urlopen(req, timeout=_settings.timeout) as r:
        return json.loads(r.read())


def _run() -> None:
    global _warned, last_report
    while True:
        body = _queue.get()
        try:
            if body is None:
                return
            last_report = _post(body)
            _warned = False
        except Exception as e:  # noqa: BLE001 -- reporting must never break the caller's pipeline
            detail = e.read().decode(errors="replace")[:300] if isinstance(e, urllib.error.HTTPError) else str(e)
            if not _warned:
                log.warning("Wittgenstein: couldn't send an audit to %s (%s)", _settings.url, detail)
                _warned = True
        finally:
            _queue.task_done()


def _ensure_worker() -> None:
    global _worker
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            if _worker is None:
                # A short script can end before its audits are sent: give them a moment.
                atexit.register(flush, 15.0)
            _worker = threading.Thread(target=_run, name="wittgenstein-monitor", daemon=True)
            _worker.start()


def flush(timeout: float | None = None) -> bool:
    """Wait until queued audits are sent. True if the queue drained."""
    done = threading.Event()

    def wait() -> None:
        _queue.join()
        done.set()

    threading.Thread(target=wait, daemon=True).start()
    return done.wait(timeout)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def context_order(texts: Sequence[str], prompt: str) -> list[int]:
    """Indices of the passages that appear in the prompt, in prompt order. A passage
    counts if its text (whitespace-normalized) is in the prompt, or, for long passages a
    template may trim, its first 200 characters are."""
    p = _norm(prompt)
    found: list[tuple[int, int]] = []
    for i, t in enumerate(texts):
        n = _norm(t)
        if not n:
            continue
        pos = p.find(n)
        if pos < 0 and len(n) > 200:
            pos = p.find(n[:200])
        if pos >= 0:
            found.append((pos, i))
    return [i for _, i in sorted(found)]


def record(
    question: str,
    retrieved: Sequence[Any],
    answer: str | None = None,
    *,
    context: Sequence[Any] | None = None,
    prompt: str | None = None,
    pipeline: dict[str, Any] | None = None,
    source: str | None = None,
) -> None:
    """Report one run of the pipeline. Returns at once; the check runs on the server.

    retrieved: what the retriever returned, best first. Each item may be a string, a
      dict with "text" (and optionally "id", "score"), a LangChain Document, or a
      LlamaIndex node / NodeWithScore.
    context: the items that went into the prompt, in prompt order (default: inferred
      from `prompt` if given, else all of `retrieved`).
    """
    cands = _candidates(retrieved)
    if not cands or not question or len(question.strip()) < 2:
        return
    ctx_ids: list[str] | None = None
    if context is not None:
        by_text = {c["text"]: c["id"] for c in cands}
        ctx_ids = []
        for c in _candidates(context):
            cid = by_text.get(c["text"])
            if cid is None:  # in the prompt but not among the retrieved: add it
                c["id"] = f"ctx-{len(cands)}"
                cands.append(c)
                cid = c["id"]
            ctx_ids.append(cid)
    elif prompt:
        order = context_order([c["text"] for c in cands], prompt)
        ctx_ids = [cands[i]["id"] for i in order] or None
    body: dict[str, Any] = {
        "query": question.strip()[:MAX_QUERY],
        "candidates": cands[:MAX_CANDIDATES],
        "pipeline": pipeline or {},
        "source": source or _settings.source,
    }
    if ctx_ids:
        body["context_ids"] = [i for i in ctx_ids if any(c["id"] == i for c in body["candidates"])]
    if answer:
        body["answer"] = answer[:20_000]
    if _app["info"] is not None:
        # Live view on: queue the audit behind this app's events, so the watcher sees
        # "answered" before "checking".
        with contextlib.suppress(queue.Full):
            _events.put_nowait(("__audit__", "", body))
        return
    _enqueue_audit(body)


def _enqueue_audit(body: dict[str, Any]) -> None:
    try:
        _queue.put_nowait(body)
    except queue.Full:
        log.warning("Wittgenstein: audit queue full; dropping one audit")
        return
    _ensure_worker()


def _candidates(items: Sequence[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, item in enumerate(items):
        text, cid, score = _unpack(item)
        if not text or not text.strip():
            continue
        cid = (cid or f"p{i + 1}")[:200]
        if cid in seen:
            cid = f"{cid}#{i + 1}"
        seen.add(cid)
        c: dict[str, Any] = {"id": cid, "text": text[:MAX_TEXT]}
        if isinstance(score, int | float):
            c["score"] = float(score)
        if isinstance(item, dict):
            for key in ("document_id", "location"):
                if item.get(key) is not None:
                    c[key] = str(item[key])[:200]
        out.append(c)
    return out


def _unpack(item: Any) -> tuple[str, str | None, Any]:
    if isinstance(item, str):
        return item, None, None
    if isinstance(item, dict):
        return str(item.get("text") or item.get("page_content") or ""), _str(item.get("id")), item.get("score")
    # LlamaIndex NodeWithScore -> node
    node = getattr(item, "node", None)
    if node is not None and hasattr(node, "get_content"):
        return node.get_content(), _str(getattr(node, "node_id", None)), getattr(item, "score", None)
    if hasattr(item, "get_content"):  # LlamaIndex node
        return item.get_content(), _str(getattr(item, "node_id", None)), None
    if hasattr(item, "page_content"):  # LangChain Document
        meta = getattr(item, "metadata", {}) or {}
        cid = getattr(item, "id", None) or meta.get("id")
        if cid is None and meta.get("source") is not None:
            cid = f"{meta['source']}:{meta.get('page', meta.get('start_index', ''))}".rstrip(":")
        return item.page_content, _str(cid), meta.get("score")
    return str(item), None, None


def _str(x: Any) -> str | None:
    return None if x is None else str(x)


# --- live view: the app announces itself and reports what it is doing ----------------------
# `wittgenstein watch` shows connected apps, their pipelines, and each step of a question as
# it happens. These calls are optional; record() alone still fills the audit feed.

_app: dict[str, Any] = {"id": None, "info": None}
_events: queue.Queue[tuple[str, str, dict[str, Any]] | None] = queue.Queue(maxsize=1000)
_live_thread: threading.Thread | None = None
HEARTBEAT_SECONDS = 5.0


def _send(path: str, body: dict[str, Any], timeout: float = 3.0) -> dict[str, Any]:
    headers = {"content-type": "application/json"}
    if _settings.api_key:
        headers["authorization"] = f"Bearer {_settings.api_key}"
    req = urllib.request.Request(
        _settings.url.rstrip("/") + path, data=json.dumps(body).encode(), headers=headers, method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _announce_now() -> bool:
    try:
        _app["id"] = _send("/v1/apps", _app["info"])["app_id"]
        return True
    except Exception:  # noqa: BLE001 -- the live view must never break the app
        _app["id"] = None
        return False


def announce(
    *,
    source: str | None = None,
    description: str | None = None,
    pipeline: dict[str, Any] | None = None,
    documents: Sequence[dict[str, Any] | str] | None = None,
    passages: int | None = None,
    frameworks: Sequence[str] | None = None,
) -> str | None:
    """Tell the server this app is running and what its pipeline is. Returns the app id, or
    None if the server can't be reached (the app carries on; it retries on the next event).

    pipeline: free-form, e.g. {"retriever": "lexical", "chunking": "...", "top_k": 5,
      "token_budget": 800, "llm": "gpt-4o-mini"}.
    documents: names, or dicts like {"name": "metformin.md", "words": 5200}.
    """
    global _live_thread
    if source:
        _settings.source = source
    docs = [{"name": d} if isinstance(d, str) else dict(d) for d in (documents or [])]
    info: dict[str, Any] = {
        "source": _settings.source or "app",
        "description": description,
        "pipeline": pipeline,
        "documents": docs or None,
        "passages": passages,
        "pid": os.getpid(),
        "frameworks": list(frameworks) if frameworks else None,
    }
    if _app["id"] is not None:
        info["replaces"] = _app["id"]
    _app["info"] = {k: v for k, v in info.items() if v is not None}
    ok = _announce_now()
    _app["info"].pop("replaces", None)
    with _worker_lock:
        if _live_thread is None or not _live_thread.is_alive():
            _live_thread = threading.Thread(target=_live_loop, name="wittgenstein-live", daemon=True)
            _live_thread.start()
            atexit.register(_stopped)
    return _app["id"] if ok else None


def event(kind: str, text: str = "", **data: Any) -> None:
    """Report one step as it happens: kind is "question", "retrieved", "packed", "answered",
    or anything else; text is what a person watching should read. Returns at once."""
    if _app["info"] is None:
        return
    with contextlib.suppress(queue.Full):
        _events.put_nowait((kind, text, data))


def _live_loop() -> None:
    last_beat = 0.0
    while True:
        try:
            item = _events.get(timeout=1.0)
        except queue.Empty:
            item = ("heartbeat", "", {}) if time.monotonic() - last_beat >= HEARTBEAT_SECONDS else None
            if item is None:
                continue
        if item is None:
            return
        kind, text, data = item
        if kind == "__audit__":
            _enqueue_audit(data)
            continue
        last_beat = time.monotonic()
        try:
            if _app["id"] is None and not _announce_now():
                continue
            try:
                _send(f"/v1/apps/{_app['id']}/events", {"kind": kind, "text": text, "data": data})
            except urllib.error.HTTPError as e:
                if e.code == 404 and _announce_now():  # the server restarted: announce again
                    _send(f"/v1/apps/{_app['id']}/events", {"kind": kind, "text": text, "data": data})
        except Exception:  # noqa: BLE001 -- the live view must never break the app
            pass


def _stopped() -> None:
    if _app["id"] is not None:
        with contextlib.suppress(Exception):
            _send(f"/v1/apps/{_app['id']}/events", {"kind": "stopped", "text": "stopped"}, timeout=1.0)
