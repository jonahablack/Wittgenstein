# Wittgenstein

A review layer for retrieval-augmented generation (RAG). It runs beside the pipeline you
already have, checks every answer against the passages it came from, and points a
person to the few sentences worth a look: a dose that isn't in the source, a patient
group or condition that was dropped, a citation to the wrong passage, an answer that
says nothing at all.

It also knows the pipeline it is watching: how the documents were split, what the
search returned, and what never reached the model. So a flag can say whether the model
misread a passage or was never given the right one.

## Install and run

```bash
pip install wittgenstein-rag
wittgenstein start               # runs in the background
wittgenstein autostart enable    # optional: start at every login
```

Then watch your app's answers being checked, in the terminal or in a window:

```bash
wittgenstein watch               # in the terminal (also works over SSH; --plain for logs)
pip install "wittgenstein-rag[app]" && wittgenstein app    # in its own window
```

`wittgenstein status` and `wittgenstein stop` do what they say. Everything runs on your
machine; the first run downloads a small English language model (about 12 MB).

## Connect your app

Wittgenstein runs as its own process beside your app. It sees each request and checks
the answer afterwards, so it never adds latency or blocks a response.

**Any language: the model proxy.** Point your model client's base URL at Wittgenstein:

```
OpenAI-compatible   http://127.0.0.1:8100/proxy/openai/v1
Anthropic           http://127.0.0.1:8100/proxy/anthropic
```

Requests go on to the real API unchanged, streamed or not, with your own API key. Use
`wittgenstein start --openai-upstream http://localhost:11434` for Ollama or any other
OpenAI-compatible server.

**Python, no code changes:**

```bash
wittgenstein run python app.py
```

LangChain and LlamaIndex are hooked automatically; nothing is installed into your app's
environment.

**Or in code:**

```python
import wittgenstein.monitor as wm
wm.instrument()                                     # LangChain / LlamaIndex
wm.record(question, retrieved_chunks, answer)       # anything else
```

## Or point it at a running app

If your RAG app already publishes what it does (as many expose for observability),
Wittgenstein can follow it by address without touching the app's code:

```bash
wittgenstein watch --attach http://127.0.0.1:5050    # open the live view and follow the app
wittgenstein attach http://127.0.0.1:5050            # or attach without opening the view
```

It reads the app's description of its pipeline, then follows each question as the app
answers it: the passages retrieved, how many fit in the prompt, the answer, and its check.
If the app stops, it is shown as stopped and picked up again when it comes back. Only
apps on the same machine can be attached unless the server sets
`WITTGENSTEIN_ALLOW_REMOTE_ATTACH=1`.

The app publishes read-only JSON endpoints, in any language:

```
GET /api/pipeline          {"name", "pipeline": {"retriever", "top_k", "token_budget", "llm", ...}}
GET /api/trace?since=N     {"instance", "latest", "events": [{"seq", "kind", "text"}, ...]}
                           one event of kind "run" per answer: {"question", "retrieved",
                           "context_ids", "answer", "pipeline"}
GET /api/documents         optional: {"documents": [{"name", "text"}, ...]}
```

**Evidence that was never retrieved.** When the app publishes its documents, Wittgenstein
maps them once on attaching (sections, and the kind of information each holds: what
something is, amounts, exceptions, patient groups, interactions). After each answer it
reports sections the question needed that nothing was retrieved from, and whether one was
never retrieved or retrieved but cut from the prompt. It works best on documents with
headings; on plain text it falls back to comparing the question with blocks of the text.
These are pointers for a reviewer, not verdicts.

Apps that use the Python hook can also name themselves and report their own steps:
`wm.announce(source="My assistant", pipeline={...})` and `wm.event("retrieved", "5 passages")`.

## Or call the API

```bash
curl -X POST http://127.0.0.1:8100/v1/check -H "content-type: application/json" -d '{
  "query": "What is the starting dose of metformin extended-release?",
  "candidates": [{"id": "c1", "text": "The recommended starting dosage is 500 mg once daily with the evening meal."}],
  "answer": "Start at 850 mg once daily. [1]"
}'
```

`summary.needs_review` in the response says whether a person should look, and each
flagged sentence says why. Full documentation is in the running app under **API**.

## Meaning-level checks: local or hosted

Contradiction and paraphrase checks use a small language-inference model that runs on
your computer (downloaded once, about 280 MB of memory). To use TypeSafe's hosted Jev
model instead (no model in memory, one request per answer sentence, about $0.04 per
million input tokens), set:

```bash
export WITTGENSTEIN_NLI=jev
export TYPESAFE_API_KEY=...   # from console.typesafe.ai
```

With Jev, the passages and answer sentences being compared are sent to TypeSafe. On the
planted-error evaluation it matched the local model (0/240 false alarms, 332/340 errors
flagged). `WITTGENSTEIN_NLI=off` turns these checks off; every report says so.

## Limits

Flags mean "a person should look", not "this is wrong". The checks are tuned on drug
labels; citation, empty-answer, document and context checks work in any domain. See the
[repository](https://github.com/jonahablack/Wittgenstein) for the evaluation behind it.

Supported by a grant from the [Cosmos Institute](https://www.cosmos-institute.org/).
