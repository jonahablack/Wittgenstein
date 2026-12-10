"""Live self-aware pipeline API (docs/live-pipeline-plan.md §7).

- GET  /live/config                         presets, providers available here, embedders
- GET  /live/corpora                        loaded corpora and their warm-up status
- POST /live/corpora                        upload .txt / .md / .pdf files as a new corpus
- GET  /live/corpora/{id}                   one corpus
- GET  /live/corpora/{id}/documents/{doc}   full document text, for "Show me"
- POST /live/runs                           run a question; streams Server-Sent Events
- GET  /live/runs/{run_id}                  a stored run (events + outcomes), for replay
- POST /live/check                          check an EXTERNAL pipeline's run (docs/integration.md)
- POST /live/check/batch                    up to MAX_BATCH such checks (e.g. replaying logs)
- POST /v1/check, /v1/check/batch           the same, under a stable versioned path
- GET  /v1/blind-spots                      the evidence-confidence model card and its known blind spots
- POST /v1/audits                           check AND record, for the local "Your pipeline" feed
- GET  /v1/audits, /v1/audits/{id}          the recorded feed (DELETE /v1/audits clears it)
- POST /v1/apps, /v1/apps/{id}/events      an app announces itself and reports what it is doing
- GET  /v1/apps                             connected apps and their live activity (`wittgenstein watch`)
- POST /v1/attach {"url"}                   follow a running app by its address (live/attach.py)

Integration endpoints require an API key when the server sets WITTGENSTEIN_API_KEYS
(comma-separated): send it as `Authorization: Bearer <key>` or `X-API-Key: <key>`.
Requests that spend the server's own API keys have a free daily limit (api/quota.py).
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import threading
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse

from wittgenstein.api.quota import check_cost, quota, run_cost
from wittgenstein.core.enums import LiveEventType
from wittgenstein.live.app_registry import app_registry
from wittgenstein.live.audit_log import audit_log
from wittgenstein.live.embedding import (
    DEFAULT_EMBEDDER,
    EMBEDDER_CHOICES,
    CachingEmbedder,
    EmbedCallbackError,
    HttpEmbedder,
)
from wittgenstein.live.events import LiveEvent
from wittgenstein.live.evidence_confidence import blind_spots as evidence_blind_spots
from wittgenstein.live.external import ExternalCheckRequest, GeneratorCallbackError, check_external
from wittgenstein.live.generate import PROVIDER_CHOICES, available_providers
from wittgenstein.live.pipelines import DEFAULT_PIPELINE, PRESETS
from wittgenstein.live.runner import run_query
from wittgenstein.live.store import corpora, extract_text, runs, slug

router = APIRouter(prefix="/live", tags=["live"])
v1 = APIRouter(prefix="/v1", tags=["v1"])
MAX_BATCH = 50
API_VERSION = "1.1"


def require_api_key(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
) -> None:
    _check_key(authorization, x_api_key, allow_free=True)


def _check_key(authorization: str | None, x_api_key: str | None, *, allow_free: bool) -> None:
    """No-op unless WITTGENSTEIN_API_KEYS is set; then one of its keys is required, except
    that with WITTGENSTEIN_FREE_PER_DAY also set, a request with no key at all is let
    through on the free tier, which api/quota.py limits. A wrong key is always refused."""
    keys = [k.strip() for k in os.environ.get("WITTGENSTEIN_API_KEYS", "").split(",") if k.strip()]
    if not keys:
        return
    given = x_api_key or (
        authorization[7:].strip() if authorization and authorization.lower().startswith("bearer ") else None
    )
    if not given and allow_free and os.environ.get("WITTGENSTEIN_FREE_PER_DAY", "").strip() not in {"", "0"}:
        return
    if not given or not any(hmac.compare_digest(given, k) for k in keys):
        raise HTTPException(401, "A valid API key is required (Authorization: Bearer <key> or X-API-Key).")


_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


def local_or_keyed(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
) -> None:
    """The audit feed holds a user's own pipeline traffic. Without API keys configured it
    is served only to this machine; with keys, a valid key is required."""
    if os.environ.get("WITTGENSTEIN_API_KEYS", "").strip():
        _check_key(authorization, x_api_key, allow_free=False)
        return
    host = request.client.host if request.client else ""
    if host not in _LOCAL_HOSTS:
        raise HTTPException(403, "The audit feed is only available from this machine unless API keys are set.")


MAX_UPLOAD_BYTES = 40 * 1024 * 1024
MAX_QUERY_CHARS = 2000


@router.get("/config")
def config() -> dict[str, Any]:
    return {
        "pipelines": [
            {
                "pipeline_id": p.pipeline_id,
                "label": p.label,
                "description": p.description,
                "chunker": p.chunker,
                "channels": [c.value for c in p.channels],
                "embedder": p.embedder,
                "k_policy": p.k_policy.value,
                "k": p.k,
                "token_budget": p.token_budget,
            }
            for p in PRESETS.values()
        ],
        "default_pipeline": DEFAULT_PIPELINE,
        "providers": {name: available_providers().get(name, False) for name in PROVIDER_CHOICES},
        "embedders": sorted(EMBEDDER_CHOICES),
        "default_embedder": DEFAULT_EMBEDDER,
        "meaning_checks": _nli_status(),
    }


def _nli_status() -> dict[str, Any]:
    from wittgenstein.live import nli

    return nli.status()


@router.get("/corpora")
def list_corpora() -> list[dict[str, Any]]:
    return [r.summary() for r in corpora.list()]


@router.post("/corpora")
async def upload_corpus(title: str = Form(...), files: list[UploadFile] = File(...)) -> dict[str, Any]:
    docs: dict[str, str] = {}
    titles: dict[str, str] = {}
    total = 0
    for f in files:
        data = await f.read()
        total += len(data)
        if total > MAX_UPLOAD_BYTES:
            raise HTTPException(413, f"Upload exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.")
        name = f.filename or "document"
        if not name.lower().endswith((".txt", ".md", ".markdown", ".pdf")):
            raise HTTPException(415, f"{name}: only .txt, .md and .pdf files are supported.")
        try:
            text = extract_text(name, data)
        except Exception as e:  # noqa: BLE001 -- a malformed file is a client error, reported as such
            raise HTTPException(422, f"{name}: couldn't read text ({type(e).__name__}).") from e
        doc_id = slug(name.rsplit(".", 1)[0])
        while doc_id in docs:
            doc_id += "-2"
        docs[doc_id] = text
        titles[doc_id] = name
    try:
        rec = corpora.add(title.strip() or "Untitled", docs, "upload", titles=titles)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    return rec.summary()


def _record(corpus_id: str):  # noqa: ANN202
    rec = corpora.get(corpus_id)
    if rec is None:
        raise HTTPException(404, f"No corpus {corpus_id!r}.")
    return rec


@router.get("/corpora/{corpus_id}")
def get_corpus(corpus_id: str) -> dict[str, Any]:
    return _record(corpus_id).summary()


@router.get("/corpora/{corpus_id}/documents/{document_id}")
def get_document(corpus_id: str, document_id: str) -> dict[str, Any]:
    rec = _record(corpus_id)
    if document_id not in rec.documents:
        raise HTTPException(404, f"No document {document_id!r} in {corpus_id!r}.")
    return {
        "document_id": document_id,
        "title": rec.titles.get(document_id, document_id),
        "text": rec.documents[document_id],
    }


class RunRequest(BaseModel):
    corpus_id: str
    query: str = Field(..., min_length=2, max_length=MAX_QUERY_CHARS)
    pipelines: list[str] = Field(default_factory=lambda: [DEFAULT_PIPELINE], min_length=1, max_length=6)
    provider: str = "extractive"
    counterfactual: bool = Field(
        default=False,
        description="Also test whether the model answers from the passages (LLM providers only; up to 2 extra "
        "generations).",
    )


@router.post("/runs")
async def start_run(req: RunRequest, request: Request) -> EventSourceResponse:
    rec = _record(req.corpus_id)
    if rec.status != "ready" or rec.corpus is None:
        raise HTTPException(
            409, f"Corpus {req.corpus_id!r} is {rec.status}" + (f": {rec.error}" if rec.error else ".")
        )
    unknown = [p for p in req.pipelines if p not in PRESETS]
    if unknown:
        raise HTTPException(422, f"Unknown pipeline(s): {unknown}")
    if req.provider not in PROVIDER_CHOICES:
        raise HTTPException(422, f"Unknown provider {req.provider!r}")
    if not available_providers().get(req.provider):
        raise HTTPException(422, f"Provider {req.provider!r} isn't configured on this server.")
    quota.spend(request, run_cost(req.provider, req.counterfactual))

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[LiveEvent | None] = asyncio.Queue()
    corpus = rec.corpus

    def forward(ev: LiveEvent) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, ev)

    def work() -> None:
        try:
            result = run_query(
                corpus,
                req.query,
                req.pipelines,
                req.provider,
                sink=forward,
                counterfactual=req.counterfactual,
            )
            runs.put(result)
        except Exception:  # noqa: BLE001 -- the runner already emitted an ERROR event on the stream
            pass
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    threading.Thread(target=work, daemon=True, name="live-run").start()

    async def events() -> AsyncIterator[dict[str, str]]:
        while True:
            ev = await queue.get()
            if ev is None:
                return
            yield {"event": ev.type.value, "id": str(ev.seq), "data": json.dumps(ev.model_dump(mode="json"))}

    return EventSourceResponse(events(), ping=10)


_EMBEDDERS: dict[tuple[str, str | None], CachingEmbedder] = {}
_EMBEDDERS_LOCK = threading.Lock()


def _callback_embedder(url: str, model: str | None, headers: dict[str, str] | None) -> CachingEmbedder:
    """One measured embedder per callback URL, so a caller's model is characterized once
    per document rather than on every request."""
    key = (url, model)
    with _EMBEDDERS_LOCK:
        if key not in _EMBEDDERS:
            _EMBEDDERS[key] = CachingEmbedder(HttpEmbedder(url, model, headers))
        return _EMBEDDERS[key]


def _check_one(req: ExternalCheckRequest, typesafe_key: str | None = None) -> dict[str, Any]:
    corpus = None
    if req.corpus_id is not None:
        rec = _record(req.corpus_id)
        if rec.status != "ready" or rec.corpus is None:
            raise HTTPException(409, f"Corpus {req.corpus_id!r} is {rec.status}.")
        corpus = rec.corpus
    embedder = None
    if req.embed_url:
        try:
            embedder = _callback_embedder(req.embed_url, req.pipeline.embedding_model, req.embed_headers)
        except EmbedCallbackError as e:
            raise HTTPException(422 if "localhost" in str(e) else 502, str(e)) from e
    from wittgenstein.live import nli

    try:
        with nli.caller_key(typesafe_key):
            return {"api_version": API_VERSION, **check_external(req, corpus, embedder, typesafe_key=typesafe_key)}
    except EmbedCallbackError as e:
        raise HTTPException(502, str(e)) from e
    except GeneratorCallbackError as e:
        raise HTTPException(422, str(e)) from e


@router.post("/check", dependencies=[Depends(require_api_key)])
@v1.post("/check", dependencies=[Depends(require_api_key)])
def check(
    req: ExternalCheckRequest, request: Request, x_typesafe_key: str | None = Header(default=None)
) -> dict[str, Any]:
    """Check an external RAG pipeline's run: send the question, the ranked candidates,
    which went into the prompt, and the answer. See live/external.py and
    docs/integration.md. `summary.needs_review` is the one field most callers need.
    An X-TypeSafe-Key header runs the optional Jev checks (meaning-level and sufficiency) on
    the caller's key."""
    quota.spend(request, check_cost(1, x_typesafe_key))
    return _check_one(req, x_typesafe_key)


@router.get("/blind-spots")
@v1.get("/blind-spots")
def blind_spots() -> dict[str, Any]:
    """What `evidence_confidence` in a check result estimates, what it was evaluated on,
    and the retrieval patterns under which it is known to miss failures."""
    return {"api_version": API_VERSION, **evidence_blind_spots()}


class AdmissionsCheckRequest(BaseModel):
    documents: dict[str, str] = Field(
        ..., min_length=1, max_length=40, description='The application\'s parts: {"experiences.md": "...", ...}.'
    )
    summary: str = Field(..., min_length=2, max_length=20_000, description="The AI-written summary to check.")
    citations: list[str] = Field(
        ...,
        min_length=1,
        max_length=60,
        description='What the summary\'s [n] markers point to, in order: a file name, or "file#Section heading".',
    )


@router.post("/admissions/check", dependencies=[Depends(require_api_key)])
@v1.post("/admissions/check", dependencies=[Depends(require_api_key)])
def admissions_check(req: AdmissionsCheckRequest, request: Request) -> dict[str, Any]:
    """Check an AI summary of one application against the application itself
    (wittgenstein/admissions.py). Flags go to a person; nothing is scored or decided."""
    quota.spend(request, check_cost(1, None))
    from wittgenstein.admissions import check_summary, sections

    refs = [r for r, _ in sections(req.documents)]
    resolved = []
    for c in req.citations:
        match = next((r for r in refs if r == c), None) or next((r for r in refs if r.startswith(c)), None)
        if match is None:
            raise HTTPException(422, f"Citation {c!r} matches no part of the application. Parts: {refs}")
        resolved.append(match)
    if sum(len(t) for t in req.documents.values()) > 400_000:
        raise HTTPException(413, "The application is too long to check in one request (400,000 characters).")
    return check_summary(req.documents, req.summary, resolved)


class BatchRequest(BaseModel):
    items: list[ExternalCheckRequest] = Field(..., min_length=1, max_length=MAX_BATCH)


@router.post("/check/batch", dependencies=[Depends(require_api_key)])
@v1.post("/check/batch", dependencies=[Depends(require_api_key)])
def check_batch(
    req: BatchRequest, request: Request, x_typesafe_key: str | None = Header(default=None)
) -> dict[str, Any]:
    """Several checks in one call, in order. One item's failure doesn't fail the batch:
    it comes back as {"error": {"status", "detail"}} in its place."""
    quota.spend(request, check_cost(len(req.items), x_typesafe_key))
    results: list[dict[str, Any]] = []
    for item in req.items:
        try:
            results.append(_check_one(item, x_typesafe_key))
        except HTTPException as e:
            results.append({"error": {"status": e.status_code, "detail": e.detail}})
    return {
        "api_version": API_VERSION,
        "results": results,
        "needs_review": sum(1 for r in results if r.get("summary", {}).get("needs_review")),
        "retrieval_needs_review": sum(1 for r in results if r.get("summary", {}).get("retrieval_needs_review")),
        "errors": sum(1 for r in results if "error" in r),
    }


class AuditRequest(ExternalCheckRequest):
    source: str | None = Field(
        default=None, max_length=200, description="Which pipeline sent it, e.g. 'langchain' or your app's name."
    )


@v1.post("/audits", dependencies=[Depends(local_or_keyed)])
def create_audit(req: AuditRequest, x_typesafe_key: str | None = Header(default=None)) -> dict[str, Any]:
    """Check a run of the caller's pipeline and record it in the local feed (what
    wittgenstein.monitor sends). Returns the same report as /v1/check, plus audit_id."""
    app_registry().event_for_source(req.source, "checking", "Wittgenstein is checking the answer", {})
    report = _check_one(req, x_typesafe_key)  # the key is a header: never in the stored body
    body = req.model_dump(exclude={"source", "embed_headers", "generator_headers"}, exclude_none=True)
    item = audit_log().add(body, report, req.source)
    summary = report.get("summary", {})
    looks = sum(1 for f in report.get("flags", []) if f.get("disposition") == "needs_review")
    app_registry().event_for_source(
        req.source,
        "checked",
        f"{looks} worth a look" if summary.get("needs_review") else "nothing needs review",
        {"audit_id": item["audit_id"], "needs_review": bool(summary.get("needs_review")), "query": req.query},
    )
    return {"audit_id": item["audit_id"], **report}


@v1.get("/audits", dependencies=[Depends(local_or_keyed)])
def list_audits() -> dict[str, Any]:
    return {"api_version": API_VERSION, "audits": audit_log().list()}


@v1.get("/audits/{audit_id}", dependencies=[Depends(local_or_keyed)])
def get_audit(audit_id: str) -> dict[str, Any]:
    item = audit_log().get(audit_id)
    if item is None:
        raise HTTPException(404, f"No audit {audit_id!r}.")
    return item


@v1.delete("/audits", dependencies=[Depends(local_or_keyed)])
def clear_audits() -> dict[str, Any]:
    audit_log().clear()
    return {"cleared": True}


class AppAnnouncement(BaseModel):
    source: str = Field(..., min_length=1, max_length=200, description="The app's name, as in its audits.")
    description: str | None = Field(default=None, max_length=500)
    pipeline: dict[str, Any] | None = Field(
        default=None, description="What the app says about its pipeline: retriever, chunking, top_k, llm, ..."
    )
    documents: list[dict[str, Any]] | None = Field(default=None, max_length=500)
    passages: int | None = None
    pid: int | None = None
    frameworks: list[str] | None = None
    url: str | None = Field(default=None, max_length=500)
    replaces: str | None = Field(default=None, max_length=40, description="This process's earlier app id.")


class AppEvent(BaseModel):
    kind: str = Field(
        ..., min_length=1, max_length=40, description="question | retrieved | packed | answered | ..."
    )
    text: str = Field(default="", max_length=500)
    data: dict[str, Any] | None = None


@v1.post("/apps", dependencies=[Depends(local_or_keyed)])
def announce_app(req: AppAnnouncement) -> dict[str, Any]:
    """An app says it is running and what its pipeline is (live/app_registry.py)."""
    return app_registry().announce(req.model_dump(exclude_none=True))


@v1.post("/apps/{app_id}/events", dependencies=[Depends(local_or_keyed)])
def app_event(app_id: str, req: AppEvent) -> dict[str, Any]:
    """One step of what the app is doing now, or a heartbeat (kind "heartbeat")."""
    if not app_registry().event(app_id, req.kind, req.text, req.data):
        raise HTTPException(404, f"No app {app_id!r}; announce it first (POST /v1/apps).")
    return {"ok": True}


@v1.get("/apps", dependencies=[Depends(local_or_keyed)])
def list_apps(since: int = 0) -> dict[str, Any]:
    """Connected apps, and their activity after event number `since`."""
    return {"api_version": API_VERSION, **app_registry().list(since)}


class AttachRequest(BaseModel):
    url: str = Field(..., min_length=3, max_length=500, description="The running app's address.")


@v1.post("/attach", dependencies=[Depends(local_or_keyed)])
def attach_app(req: AttachRequest, request: Request) -> dict[str, Any]:
    """Point Wittgenstein at a running RAG app: it reads the app's /api/pipeline and follows
    its /api/trace from now on (live/attach.py)."""
    from wittgenstein.live import attach

    allow = os.environ.get("WITTGENSTEIN_ALLOW_REMOTE_ATTACH", "").strip() in {"1", "true", "yes", "on"}
    try:
        return attach.attach(req.url, str(request.base_url), allow_remote=allow)
    except attach.AttachError as e:
        raise HTTPException(422, str(e)) from e


@v1.get("/attach", dependencies=[Depends(local_or_keyed)])
def list_attached() -> dict[str, Any]:
    from wittgenstein.live import attach

    return {"attached": attach.attached()}


@v1.delete("/attach", dependencies=[Depends(local_or_keyed)])
def detach_app(url: str) -> dict[str, Any]:
    from wittgenstein.live import attach

    return {"detached": attach.detach(url)}


class MeasureRequest(BaseModel):
    generator_url: str
    model: str = Field(..., min_length=1, max_length=200, description="Your model's name; match pipeline.llm.")
    generator_headers: dict[str, str] | None = None


@v1.post("/generator-profile", dependencies=[Depends(require_api_key)])
def measure_callback_generator(req: MeasureRequest) -> dict[str, Any]:
    """Measure your own answering model through its generator callback (60 generations).
    Afterwards, /v1/check requests with pipeline.llm = model are flagged when the prompt
    holds more passages than the model was measured to use reliably."""
    from dataclasses import asdict

    from wittgenstein.live.external import measure_callback

    try:
        prof = measure_callback(req.generator_url, req.model, req.generator_headers)
    except GeneratorCallbackError as e:
        raise HTTPException(422, str(e)) from e
    return asdict(prof)


@router.get("/generator-profile")
def get_generator_profile(provider: str) -> dict[str, Any]:
    """The last measurement of a provider's answering model, with every probe, passage
    list, answer and grade (live/generator_profile.py), for audit."""
    from dataclasses import asdict

    from wittgenstein.live import generator_profile as gp
    from wittgenstein.live.generate import get_provider

    if provider not in PROVIDER_CHOICES or provider == "extractive":
        raise HTTPException(404, "Only language-model providers are measured.")
    p = get_provider(provider)
    prof = gp.load(p.info.provider_id, p.info.model_identifier)
    if prof is None:
        raise HTTPException(404, f"{p.info.model_identifier or provider} hasn't been measured.")
    return asdict(prof)


@router.post("/generator-profile", dependencies=[Depends(local_or_keyed)])
def measure_generator(provider: str) -> dict[str, Any]:
    """Measure a provider's answering model now (len(probes) x len(SIZES) generations;
    paid for paid APIs). Local requests only."""
    from dataclasses import asdict

    from wittgenstein.live import generator_profile as gp
    from wittgenstein.live.generate import ProviderError, get_provider

    if provider not in PROVIDER_CHOICES or provider == "extractive":
        raise HTTPException(404, "Only language-model providers are measured.")
    if not available_providers().get(provider):
        raise HTTPException(409, f"{provider} isn't configured on this server.")
    try:
        p = get_provider(provider)
    except ProviderError as e:
        raise HTTPException(409, str(e)) from e
    prof = gp.measure(gp.with_provider(p), p.info.provider_id, p.info.model_identifier or provider)
    gp.save(prof)
    return {k: v for k, v in asdict(prof).items() if k != "records"}


@router.get("/runs/{run_id}")
def get_run(run_id: str) -> dict[str, Any]:
    run = runs.get(run_id)
    if run is None:
        raise HTTPException(404, f"No run {run_id!r}.")
    return run


__all__ = ["router", "v1", "LiveEventType"]
