"""`wittgenstein watch`: the live feed of checked answers, in the terminal.

The same feed the Pipeline view shows (GET /v1/audits), without a browser: each answer
from the user's RAG app, whether it's worth a look, and for the selected one, every
sentence, every flag, and what to check. Keys: up/down (or j/k) to select, q to quit.
Without a terminal (piped to a file, a CI log) it prints each new answer as a line
instead (`--plain`).
"""

from __future__ import annotations

import contextlib
import json
import os
import select
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from rich.console import Console, Group
from rich.live import Live
from rich.padding import Padding
from rich.panel import Panel
from rich.segment import Segment, Segments
from rich.table import Table
from rich.text import Text

POLL_SECONDS = 0.7


def _get(url: str, timeout: float = 5.0) -> Any:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read())


class _Keys:
    """Single keypresses without Enter (POSIX: cbreak mode; Windows: msvcrt)."""

    def __init__(self) -> None:
        self.pressed: list[str] = []
        self._stop = threading.Event()
        self._fd: int | None = None
        self._old: Any = None

    def __enter__(self) -> _Keys:
        if os.name != "nt":
            import termios
            import tty

            self._fd = sys.stdin.fileno()
            self._old = termios.tcgetattr(self._fd)
            tty.setcbreak(self._fd)
        threading.Thread(target=self._read, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        if self._fd is not None:
            import termios

            termios.tcsetattr(self._fd, termios.TCSADRAIN, self._old)

    def _read(self) -> None:
        while not self._stop.is_set():
            if os.name == "nt":
                import msvcrt

                if msvcrt.kbhit():  # type: ignore[attr-defined]
                    ch = msvcrt.getwch()  # type: ignore[attr-defined]
                    if ch in ("\x00", "\xe0"):
                        ch = {"H": "up", "P": "down", "I": "pgup", "Q": "pgdn"}.get(msvcrt.getwch(), "")  # type: ignore[attr-defined]
                    self.pressed.append(ch)
                time.sleep(0.03)
                continue
            r, _, _ = select.select([sys.stdin], [], [], 0.1)
            if not r:
                continue
            ch = sys.stdin.read(1)
            if ch == "\x1b":
                seq = sys.stdin.read(2)
                if seq in ("[5", "[6"):
                    sys.stdin.read(1)  # the trailing "~"
                ch = {"[A": "up", "[B": "down", "[5": "pgup", "[6": "pgdn"}.get(seq, "")
            self.pressed.append(ch)


def _when(iso: str) -> str:
    return iso[11:19] if len(iso) >= 19 else iso


def _row_icon(a: dict[str, Any], cov: dict[str, Any] | None = None) -> Text:
    missing = any(g.get("effect") == "may answer this" for g in (cov or {}).get("gaps", []))
    if a.get("needs_review") or missing:
        return Text("⚠", style="bold yellow")
    return Text("✓", style="green")


def _list(audits: list[dict[str, Any]], sel: int, height: int, coverage: dict[str, Any] | None = None) -> Table:
    t = Table.grid(padding=(0, 1), expand=True)
    t.add_column(width=1)
    t.add_column(width=8, style="dim")
    t.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
    t.add_column(width=18, style="dim", no_wrap=True, overflow="ellipsis")
    start = max(0, min(sel - height // 2, len(audits) - height))
    for i, a in enumerate(audits[start : start + height], start):
        q = Text(a.get("query") or "", style="reverse" if i == sel else "")
        t.add_row(
            _row_icon(a, (coverage or {}).get(a["audit_id"])),
            _when(a.get("created", "")),
            q,
            a.get("source") or "",
        )
    return t


def _hang(text: Text, indent: int) -> Padding:
    """Indented, and wrapped lines keep the indent."""
    return Padding(text, (0, 0, 0, indent))


def _pipeline_line(p: dict[str, Any]) -> str:
    bits = []
    if p.get("chunking"):
        bits.append(str(p["chunking"]))
    if p.get("retriever"):
        bits.append(f"{p['retriever']} search")
    if p.get("embedding_model"):
        bits.append(str(p["embedding_model"]))
    if p.get("reranker"):
        bits.append("reranked")
    if p.get("top_k"):
        bits.append(f"top {p['top_k']}")
    if p.get("token_budget"):
        bits.append(f"{p['token_budget']}-token budget")
    if p.get("llm"):
        bits.append(f"answers: {p['llm']}")
    return " → ".join(bits)


def _apps_panel(apps: list[dict[str, Any]]) -> Any:
    lines: list[Any] = []

    def field(label: str, value: Text | str) -> Table:
        g = Table.grid(padding=(0, 1))
        g.add_column(width=12, style="dim")
        g.add_column(ratio=1)
        g.add_row(f"  {label}", value)
        return g

    for a in apps:
        live = a.get("live")
        dot = Text("● ", style="bold green") if live else Text("○ ", style="dim")
        state = "running" if live else ("stopped" if a.get("stopped") else "not responding")
        head = Text.assemble(dot, (a.get("source", "app"), "bold"), (f"   {state}", "green" if live else "dim"))
        if a.get("url"):
            head.append(f" · {a['url']}", style="dim")
        elif a.get("pid"):
            head.append(f" · pid {a['pid']}", style="dim")
        head.append(f" · since {_when(a.get('since', ''))}", style="dim")
        lines.append(head)
        docs = a.get("documents") or []
        if docs or a.get("passages"):
            names = ", ".join(str(d.get("name", "")) for d in docs[:6]) + (" …" if len(docs) > 6 else "")
            t = Text(f"{len(docs)} document{'s' if len(docs) != 1 else ''}" if docs else "")
            if names:
                t.append(f" ({names})")
            if a.get("passages"):
                t.append(f" · {a['passages']:,} passages")
            lines.append(field("Corpus", t))
        pl = _pipeline_line(a.get("pipeline") or {})
        if pl:
            lines.append(field("Pipeline", pl))
        mp = a.get("map")
        if mp:
            roles = " · ".join(f"{n} {r}" for r, n in mp.get("roles", {}).items())
            lines.append(
                field("Corpus map", f"{mp['regions']} regions ({roles}), built in {mp['build_seconds']}s")
            )
        if a.get("frameworks") and not pl:
            lines.append(field("Hooked", ", ".join(a["frameworks"])))
    if not lines:
        lines.append(
            Text(
                "No app connected yet. Point Wittgenstein at a running one:  wittgenstein attach http://127.0.0.1:5050",
                style="dim",
            )
        )
    return Group(*lines)


_ICONS = {
    "connected": ("●", "green"),
    "question": ("?", "bold cyan"),
    "retrieved": ("⌕", "cyan"),
    "packed": ("▤", "cyan"),
    "answered": ("✎", "cyan"),
    "checking": ("…", "magenta"),
    "map": ("◇", "blue"),
    "stopped": ("○", "dim"),
}


def _activity_panel(events: list[dict[str, Any]], height: int) -> Any:
    rows: list[Any] = []
    for e in events[-height:]:
        kind = e.get("kind", "")
        if kind == "checked":
            icon, style = ("⚠", "bold yellow") if e.get("data", {}).get("needs_review") else ("✓", "bold green")
            text = Text(f"Wittgenstein: {e.get('text', '')}", style="yellow" if icon == "⚠" else "green")
        elif kind == "coverage":
            gap = bool(e.get("data", {}).get("coverage", {}).get("gaps"))
            material = e.get("data", {}).get("material")
            icon, style = ("◆", "bold yellow") if material else (("◇", "cyan") if gap else ("◇", "green"))
            text = Text(e.get("text", ""), style="yellow" if material else ("cyan" if gap else "green"))
        else:
            icon, style = _ICONS.get(kind, ("·", "dim"))
            text = Text(e.get("text", ""), style="bold" if kind == "question" else "")
        rows.append(Text.assemble((f"{_when(e.get('at', ''))} ", "dim"), (f"{icon} ", style), text))
    if not rows:
        rows.append(Text("Waiting for a question…", style="dim"))
    return Group(*rows)


_FATE = {
    "selected": ("in prompt", "green"),
    "not_reached": ("left out", "dim"),
}


def _coverage_part(cov: dict[str, Any] | None) -> list[Any]:
    if not cov:
        return []
    parts: list[Any] = [Text("\nWhat the model didn't get (from the corpus map)", style="bold")]
    if cov.get("question_needs"):
        needs = ", ".join(cov.get("roles_needed") or []) or "the most relevant regions"
        parts.append(
            _hang(Text(f"This question asks for {cov['question_needs']}: it needs {needs}.", style="dim"), 2)
        )
    gaps = cov.get("gaps") or []
    if not gaps:
        parts.append(
            _hang(Text("✓ The evidence came from the parts of the corpus this question needs.", style="green"), 2)
        )
    for g in gaps:
        material = g.get("effect") == "may answer this"
        parts.append(
            _hang(
                Text.assemble(
                    ("◆ " if material else "◇ ", "yellow" if material else "cyan"),
                    (f"{g['document']} · {g['region']}", "bold"),
                    (f"  {g['effect']}", "yellow" if material else "cyan"),
                    (f"  · {g.get('status', '')} · {g['role']} section", "dim"),
                ),
                2,
            )
        )
        parts.append(_hang(Text(f"“{' '.join(g.get('passage', '').split())[:260]}…”", style="dim"), 4))
    return parts


def _detail(full: dict[str, Any] | None, cov: dict[str, Any] | None = None) -> Group:
    if not full:
        return Group(Text("Loading…", style="dim"))
    req, rep = full["request"], full["report"]
    parts: list[Any] = [Text.assemble(("Question  ", "dim"), (req.get("query", ""), "bold"))]
    sents = rep.get("summary", {}).get("sentences", [])
    if sents:
        parts.append(Text("Answer, sentence by sentence", style="dim"))
        for s in sents:
            ok = s.get("status") != "review"
            parts.append(
                _hang(Text.assemble(("✓ " if ok else "⚠ ", "green" if ok else "yellow"), s.get("text", "")), 2)
            )
            for f in s.get("flags", []):
                parts.append(_hang(Text(f.get("title", ""), style="yellow"), 6))
    else:
        parts.append(Text.assemble(("Answer  ", "dim"), req.get("answer") or "(none sent)"))

    # The evidence trail: every passage the retriever returned and what became of it.
    cands = {c["id"]: c for c in req.get("candidates", [])}
    order = req.get("context_ids") or list(cands)
    in_prompt = {cid: i for i, cid in enumerate(order, 1)}
    if cands:
        parts.append(Text("\nEvidence", style="bold"))
        t = Table.grid(padding=(0, 1), expand=True)
        t.add_column(width=4, style="dim", justify="right")
        t.add_column(width=9)
        t.add_column(no_wrap=True, overflow="ellipsis", width=34)
        t.add_column(width=6, style="dim", justify="right")
        t.add_column(ratio=1, no_wrap=True, overflow="ellipsis", style="dim")
        shown = 0
        for rank, (cid, c) in enumerate(cands.items(), 1):
            used = cid in in_prompt
            if not used and shown >= len(in_prompt) + 3:
                continue
            shown += 1
            fate = Text(f"[{in_prompt[cid]}] used", style="bold green") if used else Text("left out", style="dim")
            where = " · ".join(x for x in (c.get("document_id"), c.get("location")) if x) or cid
            score = f"{c['score']:.2f}" if isinstance(c.get("score"), int | float) else ""
            t.add_row(f"#{rank}", fate, where, score, " ".join(c.get("text", "").split())[:120])
        parts.append(t)
        rest = len(cands) - shown
        if rest > 0:
            parts.append(Text(f"     … {rest} more retrieved, not in the prompt", style="dim"))

    rc = rep.get("receipt", {})
    parts.append(
        Text(
            f"{rc.get('candidates', '?')} retrieved · {rc.get('in_prompt', '?')} in the prompt · "
            f"{rc.get('checks_passed', '?')}/{rc.get('checks_run', '?')} checks passed",
            style="dim",
        )
    )
    parts += _coverage_part(cov)
    look = [f for f in rep.get("flags", []) if f.get("disposition") == "needs_review"]
    note = [f for f in rep.get("flags", []) if f.get("disposition") == "informational"]
    if look:
        parts.append(Text("\nWorth a look", style="bold yellow"))
        for f in look:
            parts.append(_hang(Text.assemble(("⚠ ", "yellow"), (f.get("title", ""), "bold")), 2))
            if f.get("observation"):
                parts.append(_hang(Text(f["observation"]), 4))
            if f.get("what_to_check"):
                parts.append(_hang(Text.assemble(("Check: ", "dim"), f["what_to_check"]), 4))
    if note:
        parts.append(Text("\nGood to know", style="bold cyan"))
        for f in note:
            parts.append(Text.assemble(("  · ", "cyan"), f.get("title", "")))
    return Group(*parts)


def _scrolled(console: Console, renderable: Any, width: int, offset: int, height: int) -> tuple[Any, int]:
    """Render, then show `height` lines from `offset`. Returns the view and the line count."""
    lines = console.render_lines(renderable, console.options.update(width=max(20, width)), pad=False)
    offset = max(0, min(offset, max(0, len(lines) - height)))
    segs: list[Segment] = []
    for line in lines[offset : offset + height]:
        segs.extend(line)
        segs.append(Segment.line())
    return Segments(segs), len(lines)


def watch(base: str, plain: bool = False) -> None:
    console = Console()
    if plain or not sys.stdin.isatty() or not console.is_terminal:
        _watch_plain(base, console)
        return
    audits: list[dict[str, Any]] = []
    details: dict[str, dict[str, Any]] = {}
    apps: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    coverage: dict[str, Any] = {}
    last_seq = 0
    sel = 0
    scroll = 0
    error: str | None = None
    last_poll = 0.0

    def render() -> Group:
        width, height = console.size.width, console.size.height
        n_look = sum(1 for a in audits if str(_row_icon(a, coverage.get(a["audit_id"]))) == "⚠")
        head = Text.assemble(
            ("Wittgenstein", "bold"),
            ("  ·  watching ", "dim"),
            (base, "cyan"),
            ("  ·  ", "dim"),
            (f"{len(audits)} answers", ""),
            ("  ·  ", "dim"),
            (f"{n_look} worth a look", "yellow" if n_look else "dim"),
        )
        foot = Text("↑/↓ select answer   PgUp/PgDn or [ ] scroll   q quit", style="dim")
        if error:
            return Group(head, Text(f"\nCan't reach the server: {error}", style="red"), foot)
        app_lines = (
            sum(
                1
                + bool(a.get("documents") or a.get("passages"))
                + bool(a.get("pipeline"))
                + bool(a.get("frameworks") and not a.get("pipeline"))
                + bool(a.get("map"))
                for a in apps
            )
            or 1
        )
        act_h = 6
        list_h = max(1, min(5, len(audits)))
        used = 1 + (app_lines + 2) + (act_h + 2) + (list_h + 2) + 2 + 1
        detail_h = max(4, height - used)
        blocks: list[Any] = [
            head,
            Panel(_apps_panel(apps), title="Connected apps", title_align="left", border_style="dim"),
            Panel(
                _activity_panel(events, act_h),
                title="Live",
                title_align="left",
                border_style="dim",
                height=act_h + 2,
            ),
        ]
        if audits:
            a = audits[sel]
            view, total = _scrolled(
                console,
                _detail(details.get(a["audit_id"]), coverage.get(a["audit_id"])),
                width - 4,
                scroll,
                detail_h,
            )
            more = (
                f"  (lines {min(scroll + 1, total)}–{min(scroll + detail_h, total)} of {total})"
                if total > detail_h
                else ""
            )
            blocks += [
                Panel(
                    _list(audits, sel, list_h, coverage), title="Answers", title_align="left", border_style="dim"
                ),
                Panel(
                    view,
                    title=f"Selected answer{more}",
                    title_align="left",
                    border_style="dim",
                    height=detail_h + 2,
                ),
            ]
        return Group(*blocks, foot)

    with _Keys() as keys, Live(render(), console=console, screen=True, auto_refresh=False) as live:
        while True:
            now = time.time()
            if now - last_poll >= POLL_SECONDS:
                last_poll = now
                try:
                    new = _get(f"{base}/v1/audits")["audits"]
                    if audits and new and new[0]["audit_id"] != audits[0]["audit_id"]:
                        if sel > 0:
                            sel += sum(1 for x in new if x["audit_id"] not in {y["audit_id"] for y in audits})
                        else:
                            scroll = 0  # following the newest answer
                    audits = new
                    sel = min(sel, max(0, len(audits) - 1))
                    error = None
                except (OSError, ValueError) as e:
                    error = str(e)
                with contextlib.suppress(OSError, ValueError, KeyError):
                    live_view = _get(f"{base}/v1/apps?since={last_seq}")
                    apps = live_view["apps"]
                    if live_view["events"]:
                        events = (events + live_view["events"])[-200:]
                        last_seq = events[-1]["seq"]
                        for e in live_view["events"]:
                            d = e.get("data") or {}
                            if e.get("kind") == "coverage" and d.get("audit_id"):
                                coverage[d["audit_id"]] = d.get("coverage")
            while keys.pressed:
                k = keys.pressed.pop(0)
                if k in ("q", "Q", "\x03"):
                    return
                if k in ("up", "k"):
                    sel, scroll = max(0, sel - 1), 0
                elif k in ("down", "j"):
                    sel, scroll = min(max(0, len(audits) - 1), sel + 1), 0
                elif k in ("pgdn", "]", " "):
                    scroll += 8
                elif k in ("pgup", "["):
                    scroll = max(0, scroll - 8)
            if audits:
                aid = audits[sel]["audit_id"]
                if aid not in details:
                    with contextlib.suppress(OSError, ValueError):
                        details[aid] = _get(f"{base}/v1/audits/{aid}")
            live.update(render(), refresh=True)
            time.sleep(0.05)


def _watch_plain(base: str, console: Console) -> None:
    """One line per new answer, then its flags: for logs and pipes."""
    seen: set[str] = set()
    first = True
    while True:
        try:
            audits = _get(f"{base}/v1/audits")["audits"]
        except (OSError, ValueError, urllib.error.URLError) as e:
            console.print(f"can't reach {base}: {e}")
            time.sleep(POLL_SECONDS * 3)
            continue
        for a in reversed(audits):
            if a["audit_id"] in seen:
                continue
            seen.add(a["audit_id"])
            mark = "REVIEW" if a.get("needs_review") else "ok    "
            console.print(f"{_when(a.get('created', ''))} {mark} {a.get('query', '')}", highlight=False)
            if a.get("needs_review") and not first:
                with contextlib.suppress(OSError, ValueError):
                    full = _get(f"{base}/v1/audits/{a['audit_id']}")
                    for f in full["report"].get("flags", []):
                        if f.get("disposition") == "needs_review":
                            console.print(f"         - {f.get('title', '')}", highlight=False)
        first = False
        time.sleep(POLL_SECONDS)


__all__ = ["watch"]
