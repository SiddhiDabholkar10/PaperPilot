"""
LLM access for the agent nodes, through OpenRouter (plans 4.0 and 4.1).

Each node gets its client from get_llm(node, ...). The model comes from config.LLM_MODELS:
today `deepseek/deepseek-chat` for the decomposer, critic, reformulator and verifier, and
`deepseek/deepseek-v4-flash` for the synthesizer (plan 4.8: the old docstring said Flash for all).

The client keeps the `.invoke(messages)` the nodes already call, and adds:

1. **One retry policy for every node (plan 4.1).** A transient failure (HTTP 429, 408, 409,
   5xx, the same codes reported inside a reply's body, a connection error or timeout) is retried with exponential backoff and jitter: up to
   RETRY_TRIES tries, waiting about 2 → 4 → 8 → 16 s (capped at RETRY_MAX_WAIT, or the
   server's Retry-After when it is longer, up to RETRY_AFTER_CAP). The OpenAI SDK's own
   retries are turned off (SDK_MAX_RETRIES = 0), so every try is visible. When the tries are
   used up, or the error can't be helped by retrying (400, 401, 402, 403, 404 ...), the client
   raises LLMUnavailable. Nodes catch it and fall back at once, recording the fallback as
   `degraded`; they keep their own second attempt only for malformed replies, so a node never
   doubles the retry budget. 401/402/403 are marked fatal (a bad key or an exhausted credit
   cap), and the agent eval stops on them.
2. **One OpenTelemetry span per try** (`llm.call`), a child of the node's span: the node,
   model, request settings, the node's attempt and the client's try, the cache status, and from
   the response `finish_reason`, token usage (including reasoning tokens) and cost. A failed try
   records the error on its span. Prompt and answer text are attached only when
   tracing.capture_content() is on (off by default).
3. **A usage record per try** in the ledger opened by track_usage(), so an eval can report the
   cost of each question, every surfaced error, and cache hits apart from paid calls.
4. **An optional response cache** for development runs. It is off unless set_llm_cache() is
   called (the agent eval's --llm-cache, --llm-cache-write or --llm-cache-replay); nothing turns
   it on from the environment, so the API and checkpoint runs never use it. Modes:
   - read-write: a request seen before is answered from the cache; `read_nodes` can limit
     reading to some nodes (the others are paid and stored), e.g. replay the decomposer and
     critic while the synthesizer and verifier are fresh;
   - write-only: every call is paid and stored, nothing is read (a measuring run);
   - replay (strict): every call must be answered from the cache; a miss raises
     CacheMissInReplay *before* any paid call, and nodes can't catch it (review of Stage B).
   - required hits (plan 4.5, Stage C step 2): read-write with `read_nodes`, but a read node's
     miss raises CacheMissInReplay before that request is paid for, instead of calling the
     provider and storing the reply. Calls of the other nodes are live (and stored). Earlier
     questions of the same run may already have been paid for.
   The key is the SHA-256 of the whole request: endpoint, model, every generation setting
   (temperature, max_tokens, extra_body such as a reasoning setting) and every message's role
   and text. The same settings build the real request, so the key can't describe a request
   other than the one sent. Client-side retry settings are not part of the request, so they
   are not in the key. Only a completed response is stored: a failed try stores nothing, and a
   node's local fallback never passes through this client.
"""
import hashlib
import json
import random
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from langchain_core.messages import AIMessage

from src.config import (
    OPENROUTER_API_KEY, OPENROUTER_BASE_URL,
    LLM_MODELS as MODELS, DEFAULT_LLM_MODEL,
)
from src.tracing import capture_content, get_tracer, record_error

CACHE_KEY_VERSION = 1          # bump if the key's contents change, so old entries can't match
CACHE_OFF, CACHE_MISS, CACHE_HIT, CACHE_WRITE = "off", "miss", "hit", "write"   # write: stored, not read

# Plan 4.1: one retry policy, in the client
SDK_MAX_RETRIES = 0            # the OpenAI SDK's own retries: off, so every try is seen here
RETRY_TRIES = 5
RETRY_BASE_WAIT = 2.0          # seconds before the 2nd try; doubled each time
RETRY_MAX_WAIT = 30.0
RETRY_AFTER_CAP = 60.0         # a server's Retry-After is honoured up to this
RETRYABLE_STATUS = {408, 409, 429}          # plus every 5xx
FATAL_STATUS = {401, 402, 403}              # bad key, no credit (the project key's cap), forbidden

_cache: Optional["LLMCache"] = None
_ledger: ContextVar[Optional[list]] = ContextVar("paperpilot_llm_ledger", default=None)
_sleep = time.sleep            # replaced in tests
_jitter = random.uniform       # replaced in tests


class LLMUnavailable(Exception):
    """The provider couldn't give a reply: tries used up, or an error retrying can't help."""

    def __init__(self, node: str, tries: int, error: str, status: Optional[int] = None,
                 retryable: bool = False, fatal: bool = False):
        super().__init__(f"{node}: no reply after {tries} tr{'y' if tries == 1 else 'ies'}: {error}")
        self.node, self.tries, self.error, self.status = node, tries, error, status
        self.retryable, self.fatal = retryable, fatal


class CacheMissInReplay(BaseException):
    """
    A strict replay, or a read node with required hits, found no cached reply. A BaseException on
    purpose: the nodes' `except Exception` fallbacks can't swallow it, so the run stops before
    that request is paid for.
    """


# ── Cache ─────────────────────────────────────────────────────────────────────

def request_fingerprint(request: dict) -> str:
    """SHA-256 of a request in canonical JSON (sorted keys, no whitespace)."""
    text = json.dumps(request, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class LLMCache:
    """Completed LLM responses keyed by request fingerprint, in one SQLite file."""

    def __init__(self, path, write_only: bool = False, read_nodes=None, replay: bool = False,
                 require_hits: bool = False):
        if write_only and (replay or read_nodes is not None):
            raise ValueError("a write-only cache reads nothing: no replay, no read_nodes")
        if require_hits and (replay or not read_nodes):
            raise ValueError("required hits need read_nodes and no replay (a replay already requires every hit)")
        self.path = Path(path)
        self.write_only = write_only
        self.read_nodes = frozenset(read_nodes) if read_nodes is not None else None
        self.replay = replay
        self.require_hits = require_hits
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS responses ("
                " key TEXT PRIMARY KEY, request TEXT NOT NULL, response TEXT NOT NULL, created TEXT NOT NULL)"
            )

    @property
    def mode(self) -> str:
        if self.write_only:
            return "write-only"
        if self.replay:
            return "replay"
        return "read-write, read nodes must hit" if self.require_hits else "read-write"

    def can_read(self, node: str) -> bool:
        return not self.write_only and (self.read_nodes is None or node in self.read_nodes)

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


def set_llm_cache(path, write_only: bool = False, read_nodes=None, replay: bool = False,
                  require_hits: bool = False) -> Optional[LLMCache]:
    """
    Turn the response cache on (a file path) or off (None). write_only stores replies without
    reading; read_nodes limits reading to those nodes; replay makes every call a required hit;
    require_hits makes every call of a read node a required hit (the others are live).
    Returns the active cache.
    """
    global _cache
    _cache = (LLMCache(path, write_only=write_only, read_nodes=read_nodes, replay=replay, require_hits=require_hits)
              if path else None)
    return _cache


def get_llm_cache() -> Optional[LLMCache]:
    return _cache


# ── Usage ledger ──────────────────────────────────────────────────────────────

@contextmanager
def track_usage():
    """
    Collect one record per LLM try made inside the block (see TracedLLM.invoke):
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


# ── Retry policy (plan 4.1) ───────────────────────────────────────────────────

def error_status(exc: BaseException) -> Optional[int]:
    """
    The HTTP status of a provider error, if it has one.

    OpenRouter can also report an error inside a 200 reply's body, e.g. an upstream timeout:
    {'message': 'Provider timed out after 5788ms', 'code': 504, 'metadata': {...}}. LangChain
    then raises ValueError(<that dict>) with no HTTP status (langchain-openai 0.3.18,
    _create_chat_result). The body's integer `code` counts as the status, so the same retry and
    fatal rules apply (review of Checkpoint 4: four such 504s were not retried).
    """
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is None and isinstance(exc, ValueError) and len(exc.args) == 1 and isinstance(exc.args[0], dict):
        status = exc.args[0].get("code")
    return status if isinstance(status, int) and not isinstance(status, bool) else None


def is_retryable(exc: BaseException) -> bool:
    status = error_status(exc)
    if status is not None:
        return status in RETRYABLE_STATUS or status >= 500
    try:
        import openai
        return isinstance(exc, (openai.APIConnectionError, openai.APITimeoutError))
    except ImportError:  # pragma: no cover - openai comes with langchain-openai
        return False


def retry_after(exc: BaseException) -> Optional[float]:
    """The server's Retry-After in seconds, when it sent one."""
    headers = getattr(getattr(exc, "response", None), "headers", None)
    try:
        value = headers.get("retry-after") if headers is not None else None
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def backoff_wait(failed_try: int, exc: BaseException) -> float:
    """Seconds to wait after the `failed_try`-th try: 2, 4, 8, 16 ... capped, with jitter (50–100%)."""
    wait = min(RETRY_MAX_WAIT, RETRY_BASE_WAIT * 2 ** (failed_try - 1)) * _jitter(0.5, 1.0)
    server = retry_after(exc)
    if server is not None:
        wait = max(wait, min(server, RETRY_AFTER_CAP))
    return round(wait, 3)


# ── Client ────────────────────────────────────────────────────────────────────

def sdk_max_retries() -> int:
    """How often the OpenAI SDK under the client retries by itself: 0 since plan 4.1 (the client retries)."""
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(api_key="unused", base_url=OPENROUTER_BASE_URL, model="unused",
                      max_retries=SDK_MAX_RETRIES).root_client.max_retries


def _chat_model(model: str, settings: dict):
    """The real OpenRouter client (tests replace this factory). Its own retries are off (4.1)."""
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(api_key=OPENROUTER_API_KEY, base_url=OPENROUTER_BASE_URL, model=model,
                      max_retries=SDK_MAX_RETRIES, **settings)


class TracedLLM:
    """A node's LLM client: `.invoke(messages)` with retries, a span and a usage record per try, and the cache."""

    def __init__(self, node: str, model: str, settings: dict):
        self.node = node
        self.model = model
        self.settings = dict(settings)
        self.calls = 0                      # invoke() calls on this client = the node's attempts
        self._chat = _chat_model(model, self.settings)

    def with_max_tokens(self, max_tokens: int) -> "TracedLLM":
        """The same node's client with another output budget (4.3's bigger-budget retry). It
        continues this client's attempt count, so the ledger numbers the node's attempts 1, 2."""
        other = TracedLLM(self.node, self.model, {**self.settings, "max_tokens": max_tokens})
        other.calls = self.calls
        return other

    def request(self, messages) -> dict:
        """Everything that decides the response: the cache key's contents."""
        return {
            "v": CACHE_KEY_VERSION,
            "base_url": OPENROUTER_BASE_URL,
            "model": self.model,
            "settings": self.settings,
            "messages": [{"role": m.type, "content": m.content} for m in messages],
        }

    def _start_span(self, key: str, request: dict, try_no: int):
        span_cm = get_tracer(__name__).start_as_current_span("llm.call", record_exception=False, set_status_on_exception=False)
        span = span_cm.__enter__()
        _set_attributes(span, "llm.", {
            "node": self.node, "model": self.model, "attempt": self.calls, "try": try_no,
            "request.temperature": self.settings.get("temperature"),
            "request.max_tokens": self.settings.get("max_tokens"),
            "request.key": key,
        })
        if "extra_body" in self.settings:
            span.set_attribute("llm.request.extra_body", json.dumps(self.settings["extra_body"], sort_keys=True))
        if capture_content():
            span.set_attribute("llm.prompt", json.dumps(request["messages"], ensure_ascii=False))
        return span_cm, span

    def invoke(self, messages):
        self.calls += 1
        request = self.request(messages)
        key = request_fingerprint(request)
        cache = _cache
        reads = cache is not None and cache.can_read(self.node)
        status = CACHE_OFF if cache is None else CACHE_MISS if reads else CACHE_WRITE

        stored = cache.get(key) if reads else None
        if stored is None and reads and (cache.replay or cache.require_hits):
            what = "replay" if cache.replay else "required hit"
            raise CacheMissInReplay(f"{what}: no cached reply for {self.node} (attempt {self.calls}, key {key[:12]})")

        try_no = 0
        while True:
            try_no += 1
            entry = {"node": self.node, "model": self.model, "attempt": self.calls, "try": try_no,
                     "max_tokens": self.settings.get("max_tokens"), "cache": status, "request_key": key}
            if "extra_body" in self.settings:              # e.g. the synthesizer's reasoning setting (4.3)
                entry["extra_body"] = self.settings["extra_body"]
            span_cm, span = self._start_span(key, request, try_no)
            try:
                started = time.perf_counter()
                if stored is not None:
                    response = AIMessage(content=stored["content"], response_metadata=stored["response_metadata"])
                    usage = usage_from_metadata(stored["response_metadata"])
                    entry.update(usage, cache=CACHE_HIT, cost=0.0, cost_saved=usage["cost"],
                                 generation_id=stored["response_metadata"].get("id"))   # the original call's
                else:
                    try:
                        response = self._chat.invoke(messages)
                    except Exception as exc:
                        http = error_status(exc)
                        retryable = is_retryable(exc)
                        last = try_no >= RETRY_TRIES or not retryable
                        entry.update(error=f"{type(exc).__name__}: {exc}"[:500], status=http, retryable=retryable,
                                     fatal=http in FATAL_STATUS,
                                     elapsed_ms=round((time.perf_counter() - started) * 1000, 1))
                        if not last:
                            entry["retry_wait_s"] = backoff_wait(try_no, exc)
                        span.set_attribute("llm.cache", status)
                        _set_attributes(span, "llm.", {"error.status": http, "error.retryable": retryable,
                                                       "retry_wait_s": entry.get("retry_wait_s")})
                        record_error(span, exc)   # the type always; the message only with content capture
                        _record(entry)
                        if last:
                            raise LLMUnavailable(self.node, try_no, entry["error"], http, retryable,
                                                 fatal=http in FATAL_STATUS) from exc
                        continue
                    metadata = dict(getattr(response, "response_metadata", None) or {})
                    usage = usage_from_metadata(metadata)
                    entry.update(usage)
                    # OpenRouter's generation ID: its /generation record names the provider that served
                    # the call (review of the 4.3 probe); the ID is in the ledger, not on the span
                    entry["generation_id"] = metadata.get("id")
                    if cache is not None:
                        cache.put(key, request, {
                            "content": response.content,
                            "response_metadata": {k: metadata.get(k) for k in ("finish_reason", "model_name", "token_usage", "id")},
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
            finally:
                span_cm.__exit__(None, None, None)
                if entry.get("retry_wait_s"):
                    _sleep(entry["retry_wait_s"])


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
