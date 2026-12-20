import re
import json

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from src import tracing


def mark_degraded(updated_state: dict, state: dict, node: str, reason: str, kind: str = "fallback") -> dict:
    """
    Record that `node` fell back instead of doing its job (plan 4.1): a `degraded` entry
    {node, kind, reason} in the state (returned by run_agent), the same in the reasoning trace,
    and an error event on the node's span (agent.<node>). Returns the entry.

    The span event carries only the node and the kind; the reason, which can quote a query,
    a sub-question or an error message, goes on the span only when content capture is on
    (review of Stage B). The state and the result always keep the full reason.

    kind: "fallback" (the node used its fallback), "partial" (part of the job was defaulted,
    e.g. a sub-question the critic didn't judge), "retrieval_error", "empty_retrieval",
    "blank_answer".
    """
    entry = {"node": node, "kind": kind, "reason": str(reason)[:300]}
    updated_state["degraded"] = list(state.get("degraded", [])) + [entry]
    trace_so_far = updated_state.get("reasoning_trace", state.get("reasoning_trace", []))
    updated_state["reasoning_trace"] = list(trace_so_far) + [{"step": "degraded", **entry}]
    span = trace.get_current_span()
    event = {"agent.degraded.node": node, "agent.degraded.kind": kind}
    if tracing.capture_content():
        event["agent.degraded.reason"] = entry["reason"]
    span.add_event("degraded", event)
    span.set_attribute("agent.degraded", True)
    span.set_status(Status(StatusCode.ERROR, f"degraded: {kind}"))
    print(f"  DEGRADED [{node}/{kind}]: {entry['reason'][:120]}")
    return entry


def parse_json_robust(raw: str) -> dict:
    """
    Parse JSON with multiple fallback strategies.
    Handles: direct JSON, markdown fences, JSON embedded in text,
    and unterminated strings by truncating at last valid position.
    """
    raw = raw.strip()

    # Strategy 1: direct parse
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass

    # Strategy 2: strip markdown fences
    if "```" in raw:
        parts = raw.split("```")
        for part in parts:
            part = part.strip()
            if part.startswith("json"):
                part = part[4:].strip()
            try:
                return json.loads(part)
            except json.JSONDecodeError:
                continue

    # Strategy 3: find JSON object within surrounding text
    match = re.search(r'\{.*\}', raw, re.DOTALL)
    if match:
        try:
            return json.loads(match.group())
        except json.JSONDecodeError:
            pass

    # Strategy 4: truncate at last closing brace
    # handles unterminated strings from long outputs
    last_brace = raw.rfind('}')
    if last_brace > 0:
        truncated = raw[:last_brace + 1]
        try:
            return json.loads(truncated)
        except json.JSONDecodeError:
            pass

    # All strategies failed
    raise json.JSONDecodeError("Could not parse JSON from response", raw, 0)