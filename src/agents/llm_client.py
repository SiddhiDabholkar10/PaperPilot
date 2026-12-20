"""
LLM access for the agent nodes, through OpenRouter (plan 4.0).

Each node gets its client from get_llm(node, ...). The model comes from config.LLM_MODELS:
today `deepseek/deepseek-chat` for the decomposer, critic, reformulator and verifier, and
`deepseek/deepseek-v4-flash` for the synthesizer (plan 4.8: the old docstring said Flash for all).

The client keeps the `.invoke(messages)` the nodes already call, and adds three things:

1. **One OpenTelemetry span per call** (`llm.call`), a child of the node's span: the node,
   model, request settings, which attempt this is on the node's client, the cache status, and
   from the response `finish_reason`, token usage (including reasoning tokens) and cost. A call
   that raises records the error on its span. Prompt and answer text are attached only when
   tracing.capture_content() is on (off by default).
2. **A usage record per call** in the ledger opened by track_usage(), so an eval can report the
   cost of each question and tell cache hits from paid calls, with or without tracing.
3. **An optional response cache** for development runs. It is off unless set_llm_cache(path) is
   called (the agent eval's --llm-cache, or --llm-cache-write for write-only); nothing turns it
   on from the environment, so the API and checkpoint runs never use it. In write-only mode
   every call goes to the provider and its response is stored but never read, so a measuring
   run can fill the cache without any of its own calls being answered from it (review of
   Stage A: a later identical request in the same run would otherwise be a hit). The key is the SHA-256 of the whole request: endpoint,
   model, every generation setting (temperature, max_tokens, extra_body such as a reasoning
   setting) and every message's role and text. The same settings build the real request, so the
   key can't describe a request other than the one sent. Only a completed response is stored:
   a call that raises (HTTP 429, 5xx, a timeout) stores nothing, and a node's local fallback
   never passes through this client.

Errors in the ledger and on spans are the ones that reach this client. The OpenAI SDK first
retries 429s and 5xx by itself (sdk_max_retries(), 2 by default), so a rate limit it recovers
from is not seen: counts of 429s here are surfaced 429s.
"""
import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from langchain_core.messages import AIMessage
from opentelemetry.trace import Status, StatusCode

from src.config import (
    OPENROUTER_API_KEY, OPENROUTER_BASE_URL,
    LLM_MODELS as MODELS, DEFAULT_LLM_MODEL,
)
from src.tracing import capture_content, get_tracer

CACHE_KEY_VERSION = 1          # bump if the key's contents change, so old entries can't match
CACHE_OFF, CACHE_MISS, CACHE_HIT, CACHE_WRITE = "off", "miss", "hit", "write"   # write: stored, never read

_cache: Optional["LLMCache"] = None
_ledger: ContextVar[Optional[list]] = ContextVar("paperpilot_llm_ledger", default=None)


# ── Cache ─────────────────────────────────────────────────────────────────────

def request_fingerprint(request: dict) -> str:
    """SHA-256 of a request in canonical JSON (sorted keys, no whitespace)."""
    text = json.dumps(request, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class LLMCache:
    """Completed LLM responses keyed by request fingerprint, in one SQLite file."""

    def __init__(self, path, write_only: bool = False):
        self.path = Path(path)
        self.write_only = write_only
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS responses ("
                " key TEXT PRIMARY KEY, request TEXT NOT NULL, response TEXT NOT NULL, created TEXT NOT NULL)"
            )

    def _connect(self):
        return sqlite3.connect(self.path, timeout=30)

    def get(self, key: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT response FROM responses WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, key: str, request: dict, response: dict) -> None:
        """Store a response; the first one stored for a key is kept."""
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO responses (key, request, response, created) VALUES (?, ?, ?, ?)",
                (key, json.dumps(request, sort_keys=True, ensure_ascii=False),
                 json.dumps(response, ensure_ascii=False), datetime.now(timezone.utc).isoformat()),
            )

    def __len__(self) -> int:
        with self._connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM responses").fetchone()[0]


def set_llm_cache(path, write_only: bool = False) -> Optional[LLMCache]:
    """Turn the response cache on (a file path) or off (None); write_only stores responses
    without ever answering from them. Returns the active cache."""
    global _cache
    _cache = LLMCache(path, write_only=write_only) if path else None
    return _cache


def get_llm_cache() -> Optional[LLMCache]:
    return _cache


# ── Usage ledger ──────────────────────────────────────────────────────────────

@contextmanager
def track_usage():
    """
    Collect one record per LLM call made inside the block (see TracedLLM.invoke):
        with track_usage() as calls:
            run_agent(question)
    """
    calls: list = []
    token = _ledger.set(calls)
    try:
        yield calls
    finally:
        _ledger.reset(token)


def _record(entry: dict) -> None:
    calls = _ledger.get()
    if calls is not None:
        calls.append(entry)


def usage_from_metadata(metadata: dict) -> dict:
    """finish_reason, tokens (incl. reasoning) and cost from a response's metadata (OpenRouter's usage)."""
    usage = (metadata or {}).get("token_usage") or {}
    details = usage.get("completion_tokens_details") or {}
    return {
        "finish_reason": (metadata or {}).get("finish_reason"),
        "response_model": (metadata or {}).get("model_name"),
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "reasoning_tokens": details.get("reasoning_tokens"),
        "cost": usage.get("cost"),
    }


def _set_attributes(span, prefix: str, values: dict) -> None:
    for name, value in values.items():
        if value is not None:
            span.set_attribute(f"{prefix}{name}", value)


# ── Client ────────────────────────────────────────────────────────────────────

def sdk_max_retries() -> int:
    """
    How often the OpenAI SDK under ChatOpenAI retries a call by itself (429, 5xx, timeouts)
    before the node sees anything: 2 by default, unchanged for the Stage A baseline. Those
    retries are invisible here, so the ledger's errors are *surfaced* errors only (review of
    Stage A); plan 4.1 takes retries over.
    """
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(api_key="unused", base_url=OPENROUTER_BASE_URL, model="unused").root_client.max_retries


def _chat_model(model: str, settings: dict):
    """The real OpenRouter client (tests replace this factory)."""
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(api_key=OPENROUTER_API_KEY, base_url=OPENROUTER_BASE_URL, model=model, **settings)


class TracedLLM:
    """A node's LLM client: `.invoke(messages)` with a span, a usage record and the optional cache."""

    def __init__(self, node: str, model: str, settings: dict):
        self.node = node
        self.model = model
        self.settings = dict(settings)
        self.calls = 0                      # invoke() calls on this client = the node's attempts
        self._chat = _chat_model(model, self.settings)

    def request(self, messages) -> dict:
        """Everything that decides the response: the cache key's contents."""
        return {
            "v": CACHE_KEY_VERSION,
            "base_url": OPENROUTER_BASE_URL,
            "model": self.model,
            "settings": self.settings,
            "messages": [{"role": m.type, "content": m.content} for m in messages],
        }

    def invoke(self, messages):
        self.calls += 1
        request = self.request(messages)
        key = request_fingerprint(request)
        cache = _cache
        entry = {"node": self.node, "model": self.model, "attempt": self.calls,
                 "max_tokens": self.settings.get("max_tokens"),
                 "cache": CACHE_OFF if cache is None else CACHE_WRITE if cache.write_only else CACHE_MISS,
                 "request_key": key}

        with get_tracer(__name__).start_as_current_span("llm.call") as span:
            _set_attributes(span, "llm.", {
                "node": self.node, "model": self.model, "attempt": self.calls,
                "request.temperature": self.settings.get("temperature"),
                "request.max_tokens": self.settings.get("max_tokens"),
                "request.key": key,
            })
            if "extra_body" in self.settings:
                span.set_attribute("llm.request.extra_body", json.dumps(self.settings["extra_body"], sort_keys=True))
            if capture_content():
                span.set_attribute("llm.prompt", json.dumps(request["messages"], ensure_ascii=False))

            started = time.perf_counter()
            stored = cache.get(key) if cache is not None and not cache.write_only else None
            if stored is not None:
                response = AIMessage(content=stored["content"], response_metadata=stored["response_metadata"])
                usage = usage_from_metadata(stored["response_metadata"])
                entry.update(usage, cache=CACHE_HIT, cost=0.0, cost_saved=usage["cost"])
            else:
                try:
                    response = self._chat.invoke(messages)
                except Exception as exc:
                    entry.update(error=f"{type(exc).__name__}: {exc}"[:500],
                                 elapsed_ms=round((time.perf_counter() - started) * 1000, 1))
                    span.set_attribute("llm.cache", entry["cache"])
                    span.record_exception(exc)
                    span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
                    _record(entry)
                    raise
                metadata = dict(getattr(response, "response_metadata", None) or {})
                usage = usage_from_metadata(metadata)
                entry.update(usage)
                if cache is not None:
                    cache.put(key, request, {
                        "content": response.content,
                        "response_metadata": {k: metadata.get(k) for k in ("finish_reason", "model_name", "token_usage")},
                    })

            entry["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
            content = response.content if isinstance(response.content, str) else json.dumps(response.content)
            entry["content_chars"] = len(content)
            span.set_attribute("llm.cache", entry["cache"])
            _set_attributes(span, "llm.", {
                "finish_reason": entry.get("finish_reason"),
                "response.model": entry.get("response_model"),
                "usage.prompt_tokens": entry.get("prompt_tokens"),
                "usage.completion_tokens": entry.get("completion_tokens"),
                "usage.reasoning_tokens": entry.get("reasoning_tokens"),
                "cost_usd": entry.get("cost"),
                "cost_saved_usd": entry.get("cost_saved"),
                "content_chars": entry["content_chars"],
            })
            if capture_content():
                span.set_attribute("llm.answer", content)
            _record(entry)
            return response


def get_llm(
    node: str,
    temperature: float = 0.1,
    max_tokens: int = 1024,
    extra_body: Optional[dict] = None,
) -> TracedLLM:
    """
    The LLM client for an agent node.

    Args:
        node: one of decomposer, critic, reformulator, synthesizer, verifier
        temperature: sampling temperature
        max_tokens: max output tokens (on reasoning models this includes the hidden reasoning)
        extra_body: extra request fields for OpenRouter (e.g. a reasoning setting); part of the cache key
    """
    if not OPENROUTER_API_KEY:
        raise ValueError("OPENROUTER_API_KEY not found in .env")

    settings = {"temperature": temperature, "max_tokens": max_tokens}
    if extra_body is not None:
        settings["extra_body"] = extra_body
    return TracedLLM(node, MODELS.get(node, DEFAULT_LLM_MODEL), settings)
