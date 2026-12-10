"""Free-use limits for requests that spend the server operator's own API keys.

A public deployment (the demo site) may hold an OpenAI or Anthropic key for answers and a
TypeSafe key for the meaning-level checks. Anyone can reach it, so every request that would
spend one of those keys counts against two daily limits:

- per caller (client IP): WITTGENSTEIN_FREE_PER_DAY, default 20 units a day;
- for the whole server:   WITTGENSTEIN_SERVER_PER_DAY, default 500 units a day, which bounds
  the operator's bill even if callers rotate addresses.

A demo question is 1 unit (3 with "Test the model", which asks the model up to 3 more
times); an API check is 1 unit per item. Callers holding a key from WITTGENSTEIN_API_KEYS
(the paid plan) and requests from this machine are not limited. Nothing is limited when the
request spends no server key: the installed version on someone's own machine, or a check
that uses only the caller's own callbacks and keys.

Counts are kept in memory and reset at midnight UTC and when the server restarts.
"""

from __future__ import annotations

import hmac
import os
import threading
from datetime import UTC, datetime

from fastapi import HTTPException, Request

LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}
PAID_PROVIDERS = {"openai", "claude"}

INSTALL_HINT = (
    "Install Wittgenstein to run it without limits on your own machine and keys "
    "(pip install wittgenstein-rag), or ask for an API key."
)


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, "").strip()))
    except ValueError:
        return default


def per_caller_limit() -> int:
    return _env_int("WITTGENSTEIN_FREE_PER_DAY", 20)


def server_limit() -> int:
    return _env_int("WITTGENSTEIN_SERVER_PER_DAY", 500)


def api_keys() -> list[str]:
    return [k.strip() for k in os.environ.get("WITTGENSTEIN_API_KEYS", "").split(",") if k.strip()]


def has_valid_key(request: Request) -> bool:
    keys = api_keys()
    if not keys:
        return False
    auth = request.headers.get("authorization") or ""
    given = request.headers.get("x-api-key") or (auth[7:].strip() if auth.lower().startswith("bearer ") else "")
    return bool(given) and any(hmac.compare_digest(given, k) for k in keys)


def client_id(request: Request) -> str:
    """The caller's address. Behind Render's proxy the socket address is the proxy's, so use
    the header the edge sets (CF-Connecting-IP), else the last X-Forwarded-For hop (the one
    the proxy appended, which a caller can't forge), else the socket address."""
    cf = request.headers.get("cf-connecting-ip")
    if cf:
        return cf.strip()
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


# --- what spends a server key -------------------------------------------------------------


def server_nli_paid() -> bool:
    """Meaning-level checks run on TypeSafe with the server's key."""
    from wittgenstein.live import nli

    return not nli.disabled() and nli.backend() == "jev"


def server_evidence_paid(caller_typesafe_key: str | None) -> bool:
    from wittgenstein.live.evidence_confidence import jev_enabled

    return not caller_typesafe_key and jev_enabled()


def run_cost(provider: str, counterfactual: bool) -> int:
    """Units a demo question spends on server keys (0 when it spends none)."""
    llm = provider in PAID_PROVIDERS
    if llm:
        return 3 if counterfactual else 1
    return 1 if server_nli_paid() or server_evidence_paid(None) else 0


def check_cost(items: int, caller_typesafe_key: str | None) -> int:
    return items if server_nli_paid() or server_evidence_paid(caller_typesafe_key) else 0


# --- the counter --------------------------------------------------------------------------


class Quota:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._day = ""
        self._by_caller: dict[str, int] = {}
        self._total = 0

    def _roll(self) -> None:
        today = datetime.now(UTC).strftime("%Y-%m-%d")
        if today != self._day:
            self._day, self._by_caller, self._total = today, {}, 0

    def spend(self, request: Request, units: int) -> None:
        """Count `units` against the caller and the server, or raise 429 if either daily
        limit would be passed. Free when units is 0, for keyed callers, and locally."""
        if units <= 0 or has_valid_key(request):
            return
        if request.client and request.client.host in LOCAL_HOSTS and not request.headers.get("x-forwarded-for"):
            return
        who = client_id(request)
        with self._lock:
            self._roll()
            used = self._by_caller.get(who, 0)
            if used + units > per_caller_limit():
                raise HTTPException(
                    429,
                    f"Free limit reached: this server allows {per_caller_limit()} free checks a day per "
                    f"person, because each one is paid for with the operator's API keys. It resets at "
                    f"midnight UTC. {INSTALL_HINT}",
                )
            if self._total + units > server_limit():
                raise HTTPException(
                    429,
                    "This server has used today's free allowance for everyone. It resets at midnight UTC. "
                    + INSTALL_HINT,
                )
            self._by_caller[who] = used + units
            self._total += units

    def reset(self) -> None:
        with self._lock:
            self._day, self._by_caller, self._total = "", {}, 0


quota = Quota()
