"""Attach to a running RAG app by its address: Wittgenstein reads what the app publishes
about itself and follows what it does, without the app knowing Wittgenstein exists.

    wittgenstein watch --attach http://127.0.0.1:5050

The app publishes two read-only endpoints (any language, any framework):

    GET {url}/api/pipeline
        {"name": str, "description": str?, "pipeline": {...}, "documents": [{"name": ...}], "passages": int?}
        pipeline: what the app says about itself, e.g. {"chunking": "...", "retriever": "lexical",
        "top_k": 5, "token_budget": 800, "llm": "gpt-4o-mini"}.

    GET {url}/api/trace?since=<seq>
        {"instance": str, "latest": int, "events": [{"seq": int, "kind": str, "text": str, ...}]}
        Steps as they happen (kind "question", "retrieved", "packed", "answered", "settings", ...),
        and one event of kind "run" per finished answer carrying
        {"run": {"question", "retrieved": [{"id", "text", "score"?, "document_id"?, "location"?}],
                 "context_ids": [...], "answer", "pipeline": {...}}}.

    GET {url}/api/documents     (optional)
        {"documents": [{"name": str, "text": str}, ...]}: the corpus the app searches. With it,
        Wittgenstein builds a map of the corpus when it attaches (live/corpus_map.py) and,
        after each answer, reports regions the question needed that nothing was retrieved from.

Wittgenstein polls the trace, shows each step live (live/app_registry.py), and checks each
finished run as an audit (POST /v1/audits on this server). It starts from the moment it
attaches: earlier runs are not imported. If the app stops answering it is shown as stopped,
and picked up again when it comes back.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from wittgenstein.live.app_registry import app_registry

POLL_SECONDS = 0.5
GONE_AFTER_SECONDS = 3.0
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


class AttachError(RuntimeError):
    pass


def _get(url: str, timeout: float = 3.0) -> Any:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read())


def _post(url: str, body: dict[str, Any], timeout: float = 180.0) -> Any:
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers={"content-type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def normalize(url: str, allow_remote: bool = False) -> str:
    url = url.strip().rstrip("/")
    if "://" not in url:
        url = "http://" + url
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise AttachError(f"Not an app address: {url!r}")
    if not allow_remote and parsed.hostname not in _LOCAL_HOSTS:
        raise AttachError(
            "Only apps on this machine (localhost) can be attached unless the server sets "
            "WITTGENSTEIN_ALLOW_REMOTE_ATTACH=1."
        )
    return url


def describe(url: str) -> dict[str, Any]:
    """The app's description of itself, or AttachError saying what's wrong."""
    try:
        info = _get(f"{url}/api/pipeline")
    except urllib.error.HTTPError as e:
        raise AttachError(
            f"{url} answered, but has no /api/pipeline ({e.code}). The app needs to publish its pipeline "
            "and trace (see live/attach.py)."
        ) from e
    except (OSError, ValueError) as e:
        raise AttachError(f"Nothing is answering at {url} ({e}). Is the app running?") from e
    if not isinstance(info, dict) or not info.get("name"):
        raise AttachError(f"{url}/api/pipeline didn't describe an app (no name).")
    return info


class Attachment(threading.Thread):
    def __init__(self, url: str, self_base: str, info: dict[str, Any]) -> None:
        super().__init__(name=f"attach {url}", daemon=True)
        self.url = url
        self.self_base = self_base.rstrip("/")
        self.info = info
        self.app_id: str | None = None
        self.instance: str | None = None
        self.since = 0
        self.stopping = threading.Event()
        self.gone = False
        self.map: Any = None
        self._announce()
        try:
            first = _get(f"{self.url}/api/trace?since=0")
            self.instance = first.get("instance")
            self.since = int(first.get("latest", 0))  # start from now
        except (OSError, ValueError):
            pass

    def _announce(self) -> None:
        info = self.info
        self.app_id = app_registry().announce(
            {
                "source": info["name"],
                "description": info.get("description"),
                "pipeline": info.get("pipeline"),
                "documents": info.get("documents"),
                "passages": info.get("passages"),
                "url": self.url,
            }
        )["app_id"]

    def _build_map(self) -> None:
        """Read the app's documents once and map them (live/corpus_map.py)."""
        reg = app_registry()
        try:
            docs = _get(f"{self.url}/api/documents", timeout=30).get("documents") or []
        except (OSError, ValueError, AttributeError):
            reg.event(
                self.app_id or "",
                "map",
                "The app doesn't publish its documents: no corpus map, so "
                "evidence it didn't retrieve can't be checked",
            )
            return
        if not docs:
            return
        words = sum(len(str(d.get("text", "")).split()) for d in docs)
        reg.event(
            self.app_id or "", "map", f"Building a map of the corpus: {len(docs)} documents, {words:,} words…"
        )
        from wittgenstein.live.corpus_map import CorpusMap

        try:
            self.map = CorpusMap(docs)
        except Exception as e:  # noqa: BLE001 -- the live view goes on without a map
            reg.event(self.app_id or "", "error", f"couldn't build the corpus map ({e})")
            return
        sm = self.map.summary()
        roles = ", ".join(f"{n} {r}" for r, n in sm["roles"].items())
        reg.set_field(self.app_id or "", "map", sm)
        reg.event(
            self.app_id or "",
            "map",
            f"Corpus map ready: {sm['regions']} regions ({roles}), built in {sm['build_seconds']}s",
        )

    def run(self) -> None:
        self._build_map()
        last_ok = time.time()
        while not self.stopping.is_set():
            try:
                tr = _get(f"{self.url}/api/trace?since={self.since}")
                if self.gone or tr.get("instance") != self.instance:
                    # The app came back, or restarted: read its pipeline again, follow from now.
                    self.info = describe(self.url)
                    self._announce()
                    if self.map is not None:
                        app_registry().set_field(self.app_id or "", "map", self.map.summary())
                    self.instance, self.gone = tr.get("instance"), False
                    self.since = int(tr.get("latest", 0))
                    last_ok = time.time()
                    continue
                last_ok = time.time()
                app_registry().event(self.app_id or "", "heartbeat", "")
                for e in tr.get("events", []):
                    self.since = max(self.since, int(e.get("seq", 0)))
                    self._handle(e)
            except (OSError, ValueError, AttachError):
                if not self.gone and time.time() - last_ok > GONE_AFTER_SECONDS:
                    self.gone = True
                    app_registry().event(self.app_id or "", "stopped", f"{self.info['name']} stopped answering")
            self.stopping.wait(POLL_SECONDS)

    def _handle(self, e: dict[str, Any]) -> None:
        kind = str(e.get("kind", ""))
        if kind == "run":
            self._check(e.get("run") or {})
            return
        app_registry().event(self.app_id or "", kind, str(e.get("text", "")), {})
        if kind == "settings":
            try:
                self.info = describe(self.url)
                self._announce()
            except AttachError:
                pass

    def _coverage(self, run: dict[str, Any], audit_id: str | None) -> None:
        """Regions of the corpus this question needed that nothing was retrieved from."""
        if self.map is None:
            return
        by_id = {c.get("id"): c.get("text", "") for c in run.get("retrieved", [])}
        delivered = [by_id[i] for i in run.get("context_ids") or by_id if i in by_id]
        try:
            cov = self.map.coverage(
                str(run["question"]),
                delivered,
                run.get("answer"),
                [c.get("text", "") for c in run.get("retrieved", [])],
            )
        except Exception as e:  # noqa: BLE001
            app_registry().event(self.app_id or "", "error", f"coverage check failed ({e})")
            return
        gaps = cov.get("gaps", [])
        main = [g for g in gaps if g["effect"] == "may answer this"]
        if main or gaps:
            g = (main or gaps)[0]
            lead = "Missed" if g["status"] == "never retrieved" else "Cut from the prompt"
            text = f"{lead}: {g['document']} · {g['region']} {g['effect']} ({g['status']})"
        else:
            text = "Coverage: the evidence came from the parts of the corpus this question needs"
        app_registry().event(
            self.app_id or "", "coverage", text, {"audit_id": audit_id, "coverage": cov, "material": bool(main)}
        )

    def _check(self, run: dict[str, Any]) -> None:
        if not run.get("question") or not run.get("retrieved"):
            return
        body = {
            "query": str(run["question"])[:2000],
            "candidates": run["retrieved"][:500],
            "answer": run.get("answer"),
            "pipeline": run.get("pipeline") or {},
            "source": self.info["name"],
        }
        if run.get("context_ids"):
            body["context_ids"] = run["context_ids"]
        try:
            report = _post(f"{self.self_base}/v1/audits", body)
            self._coverage(run, report.get("audit_id") if isinstance(report, dict) else None)
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:200]
            app_registry().event(self.app_id or "", "error", f"couldn't check this run ({e.code}: {detail})")
        except OSError as e:
            app_registry().event(self.app_id or "", "error", f"couldn't check this run ({e})")


_attached: dict[str, Attachment] = {}
_lock = threading.Lock()


def attach(url: str, self_base: str, allow_remote: bool = False) -> dict[str, Any]:
    url = normalize(url, allow_remote)
    info = describe(url)
    with _lock:
        old = _attached.pop(url, None)
        if old is not None:
            old.stopping.set()
        a = Attachment(url, self_base, info)
        _attached[url] = a
        a.start()
    return {"url": url, "app_id": a.app_id, "name": info["name"], "pipeline": info.get("pipeline") or {}}


def detach(url: str) -> bool:
    with _lock:
        a = _attached.pop(url.strip().rstrip("/"), None)
    if a is None:
        return False
    a.stopping.set()
    return True


def attached() -> list[dict[str, Any]]:
    with _lock:
        return [
            {"url": a.url, "app_id": a.app_id, "name": a.info.get("name"), "gone": a.gone}
            for a in _attached.values()
        ]
