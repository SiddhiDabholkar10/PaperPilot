"""
Experiments 2 + 3: why does synthesis fail, and is the critic starved or strict?
Re-runs the real agent graph on 5 questions whose eval answer was
"Unable to synthesize...". Instrumentation only (monkeypatching, no edits):
  - logs every critic + synthesizer LLM call: raw output, finish_reason, token usage
  - at every critic step, also runs a SHADOW critic on the same evidence but shown
    5 chunks x 1500 chars instead of 2 x 500. The shadow result is only logged;
    the graph still follows the original critic, so the run matches production.
"""
import sys, json, time
from pathlib import Path

BASE = Path(r"c:/Users/dhrup/OneDrive/Desktop/PaperPilot")
sys.path.insert(0, str(BASE / "src" / "agents"))
sys.path.insert(0, str(BASE / "src" / "retrieval"))

import llm_client, critic, synthesizer, graph  # noqa: E402

OUT = Path(sys.argv[1])
N = int(sys.argv[2]) if len(sys.argv) > 2 else 5

LOG, SHADOW, RUNS = [], [], []
CTX = {"qid": None, "tag": "main"}


class LoggingLLM:
    def __init__(self, inner, node):
        self.inner, self.node = inner, node

    def invoke(self, messages):
        t = time.time()
        entry = {"qid": CTX["qid"], "node": self.node, "tag": CTX["tag"],
                 "prompt_chars": sum(len(m.content) for m in messages)}
        try:
            resp = self.inner.invoke(messages)
        except Exception as e:
            entry["error"] = repr(e)
            LOG.append(entry)
            raise
        md = getattr(resp, "response_metadata", {}) or {}
        entry.update({
            "content": resp.content,
            "content_chars": len(resp.content),
            "finish_reason": md.get("finish_reason"),
            "usage": md.get("token_usage"),
            "model": md.get("model_name"),
            "secs": round(time.time() - t, 1),
        })
        LOG.append(entry)
        return resp


_orig_get_llm = llm_client.get_llm


def logged_get_llm(node, **kw):
    return LoggingLLM(_orig_get_llm(node, **kw), node)


critic.get_llm = logged_get_llm
synthesizer.get_llm = logged_get_llm

_orig_run_critic = critic.run_critic
_orig_fmt = critic._format_chunks_for_critic


def _expanded_fmt(index, sub_question, chunks, top_n_full=5, max_chars=1500):
    return _orig_fmt(index, sub_question, chunks, top_n_full=5, max_chars=1500)


def critic_with_shadow(state):
    CTX["tag"] = "baseline"
    out = _orig_run_critic(state)
    rec = {"qid": CTX["qid"], "retrieval_iteration": state.get("retrieval_iterations"),
           "baseline": out.get("critic_decision"),
           "baseline_per_sq": {sq: r["decision"] for sq, r in out.get("critic_results", {}).items()},
           "baseline_reasons": {sq: r["reason"] for sq, r in out.get("critic_results", {}).items()}}
    CTX["tag"] = "shadow_5x1500"
    critic._format_chunks_for_critic = _expanded_fmt
    try:
        sh = _orig_run_critic(state)
        rec.update({"shadow": sh.get("critic_decision"),
                    "shadow_per_sq": {sq: r["decision"] for sq, r in sh.get("critic_results", {}).items()},
                    "shadow_reasons": {sq: r["reason"] for sq, r in sh.get("critic_results", {}).items()}})
    except Exception as e:
        rec["shadow_error"] = repr(e)
    finally:
        critic._format_chunks_for_critic = _orig_fmt
        CTX["tag"] = "main"
    SHADOW.append(rec)
    return out  # graph follows the ORIGINAL critic decision


graph.run_critic = critic_with_shadow

# Pick N failed questions, spread across question types
results = json.load(open(BASE / "eval/agent_eval_results.json", encoding="utf-8"))
failed = [r for r in results if r["answer"].startswith("Unable to synthesize")]
picked, seen_types = [], set()
for r in failed:
    if r["question_type"] not in seen_types:
        picked.append(r); seen_types.add(r["question_type"])
for r in failed:
    if len(picked) >= N:
        break
    if r not in picked:
        picked.append(r)
picked = picked[:N]


def save():
    json.dump({"runs": RUNS, "shadow_critic": SHADOW, "llm_log": LOG},
              open(OUT, "w", encoding="utf-8"), indent=2, ensure_ascii=False)


for r in picked:
    CTX["qid"] = r["id"]
    t = time.time()
    try:
        res = graph.run_agent(r["query"])
        RUNS.append({"id": r["id"], "type": r["question_type"],
                     "synth_failed_again": res["answer"].startswith("Unable to synthesize"),
                     "verification_status": res["verification_status"],
                     "iterations_used": res["iterations_used"],
                     "citations": len(res["citations"]),
                     "answer_chars": len(res["answer"]),
                     "secs": round(time.time() - t)})
    except Exception as e:
        RUNS.append({"id": r["id"], "error": repr(e)})
    save()
    print(f"=== PROBE DONE {r['id']} ({time.time()-t:.0f}s)", flush=True)

save()
print("=== ALL PROBES DONE")
