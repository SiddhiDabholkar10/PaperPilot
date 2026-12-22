"""
Writer probe (plan 4.7 step 2d): the writer's current prompt on an earlier run's exact stored writer
requests, without running the rest of the agent.

    python -m eval.writer_probe --report REPORT.json --cache CACHE.sqlite                     # free: checks, estimate
    python -m eval.writer_probe --report REPORT.json --cache CACHE.sqlite --paid --label pass1  # PAID: one pass

For each question it takes the run's first writer request (attempt 1), found by its request key in
the run's cache, where requests are stored in full. Only the system prompt in that request is
replaced by the synthesizer's current SYSTEM_PROMPT; the rest of the request is unchanged. The
reply goes through the synthesizer's own attempt loop and citation cleanup (write_with_retries,
_check_reply), so a retry happens exactly as in the agent.

Inputs replayed separately (review of the 2d plan): the prompt is the stored request (the writer's
excerpts, as shown); the citation cleanup validates IDs against every paper retrieved for the
question, rebuilt from the report's evidence.retrieved, as production does. The writer is shown
fewer papers than are retrieved, so a shown-only cleanup would overstate the prompt's precision.

Checked before anything is paid, per question: answered in the report; exactly one first writer
attempt; its request is in the cache and hashes to its key; it is the writer's first-try message;
its endpoint, model and settings equal the writer's current ones; retrieved evidence is present.
The output path is checked first.

Each pass records every live attempt and applies the existing writer gate (agent_eval.writer_gate):
any live try that is not "stop", any error, or an answer not accepted misses it, even with ten
usable replies at the end. A pass stops at the first miss (no further question is sent) and saves
what ran. A fatal provider error (401, 402, 403) stops it too. Only a probe of exactly the ten
dev-set questions, unfiltered, qualifies. With temperature 0.1, two passes show repeatability on
fixed inputs; a difference from the run's single answers can include sampling variation.

Gates (each pass): qualifying; the writer gate; inline precision on citing answers >= 0.30; inline
recall over all >= 0.80; Q085 cites 2311.13475. Checked by reading the sentences the report lists:
Q085 names the missing link to interpretable alignment and states its cited formality result on
its own; Q067 states ToolFactory's documented motivation without asserting the IOI link, the
opening included. Use the report and cache of the run whose writer requests are to be replayed
(the IDs and settings alone do not identify the run).

Exit codes: 0 every automatic gate passed; 1 the output path is refused (nothing called); 2 a check
failed (nothing paid); 3 a gate missed, or the pass stopped at a writer-gate miss (report saved);
4 the output path appeared during the run (kept under a new name); 5 a dry run (nothing paid);
6 a diagnostic probe done (it cannot pass); 7 stopped on a fatal provider error (report saved).
"""
import argparse
import hashlib
import json
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from eval import agent_eval
from eval.retrieval_eval import check_output, publish
from eval.verifier_probe import qualifying
from src.agents import llm_client, synthesizer
from src.agents.citations import cited_ids
from src.agents.verifier import split_sentences

RESULTS_DIR = Path("eval/results")
Q085_ID, Q085_FORMALITY = "Q085", "2311.13475"
Q067_ID, Q067_TOOLFACTORY = "Q067", "2501.16945"
PRECISION_GATE, RECALL_GATE = 0.30, 0.80


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def load_requests(report: dict, cache_path, only=None):
    """Per question, the run's stored first writer request and the cleanup inputs; and every check that failed."""
    conn = sqlite3.connect(f"file:{Path(cache_path).as_posix()}?mode=ro", uri=True)
    items, problems = [], []
    current = synthesizer.writer_llm()
    for q in report["questions"]:
        if only and q["id"] not in only:
            continue
        if agent_eval.classify(q) not in ("answered", "withdrawn"):
            problems.append(f"{q['id']}: no written answer in the report")
            continue
        writer_calls = [c for c in q.get("llm_calls", []) if c.get("node") == "synthesizer"]
        first = [c for c in writer_calls if c.get("attempt") == 1]
        if len(first) != 1 or not first[0].get("request_key"):
            problems.append(f"{q['id']}: not exactly one first writer attempt with a request key")
            continue
        key = first[0]["request_key"]
        row = conn.execute("SELECT request FROM responses WHERE key = ?", (key,)).fetchone()
        if row is None:
            problems.append(f"{q['id']}: request {key[:12]} is not in the cache")
            continue
        request = json.loads(row[0])
        if llm_client.request_fingerprint(request) != key:
            problems.append(f"{q['id']}: the stored request does not hash to its key {key[:12]}")
            continue
        msgs = request.get("messages") or []
        if (len(msgs) != 2 or msgs[0].get("role") != "system" or msgs[1].get("role") != "human"
                or not msgs[1].get("content", "").startswith(synthesizer.FIRST_ASK)):
            problems.append(f"{q['id']}: the stored request is not the writer's first-try message")
            continue
        context = msgs[1]["content"][len(synthesizer.FIRST_ASK):]
        now = current.request(synthesizer.writer_messages(context)[0])
        bad = [f for f in ("v", "base_url", "model", "settings") if request.get(f) != now.get(f)]
        if bad:
            problems.append(f"{q['id']}: {', '.join(bad)} differ from the writer's current request")
            continue
        retrieved_ids = (q.get("evidence") or {}).get("retrieved") or {}
        if not any(retrieved_ids.values()):
            problems.append(f"{q['id']}: no retrieved evidence in the report (needed for the citation cleanup)")
            continue
        items.append({
            "id": q["id"], "question": q["question"], "gold_papers": q["gold_papers"],
            "gold_in_corpus": q.get("gold_in_corpus"), "context": context,
            # every retrieved paper, for the cleanup (production validates against these)
            "retrieved": {sq: [SimpleNamespace(arxiv_id=c["arxiv_id"]) for c in chunks]
                          for sq, chunks in retrieved_ids.items()},
            "shown": sorted({c["arxiv_id"] for g in (q["evidence"].get("synthesizer") or []) for c in g["chunks"]}),
            "run_answer": q.get("answer", ""), "request_key_old": key, "prompt_old": _sha(msgs[0]["content"]),
            "cost": sum(c.get("cost") or 0.0 for c in writer_calls),
        })
    return items, problems


def _gate_miss(calls: list, accepted: bool):
    """Why this question misses the writer gate, or None: a live try not 'stop', an error, or no accepted answer."""
    for c in calls:
        if c.get("node") != "synthesizer" or c.get("cache") == "hit":
            continue
        if c.get("error"):
            return f"a live try failed ({c['error'][:120]})"
        if c.get("finish_reason") != "stop":
            return f"a live try ended '{c.get('finish_reason')}'"
    return None if accepted else "no accepted answer"


def run_pass(items: list) -> tuple[list, str | None, bool]:
    """PAID: one pass. Stops at the first writer-gate miss or fatal error: (entries, reason, fatal)."""
    out = []
    for it in items:
        llm = synthesizer.writer_llm()
        first, strict = synthesizer.writer_messages(it["context"])
        entry = {"id": it["id"], "request_key_old": it["request_key_old"],
                 "request_key_new": llm_client.request_fingerprint(llm.request(first)),
                 "gold_papers": it["gold_papers"], "gold_in_corpus": it["gold_in_corpus"], "shown": it["shown"]}
        with llm_client.track_usage() as calls:
            output, problem, error, attempts = synthesizer.write_with_retries(llm, first, strict, it["retrieved"])
        accepted = output is not None
        entry.update(accepted=accepted, answer=output.answer if accepted else "", problem=problem,
                     error=error if not accepted else "", attempts=attempts,
                     unretrieved_ids_removed=output.removed_unretrieved if accepted else [],
                     llm_calls=list(calls), cost_usd=round(sum(c.get("cost") or 0.0 for c in calls), 6))
        cited = cited_ids(entry["answer"])
        entry["cited"] = cited
        entry.update(agent_eval.score_citations(cited if accepted else [], it["gold_papers"], it["gold_in_corpus"]))
        out.append(entry)
        print(f"  {it['id']}: {'accepted' if accepted else 'NOT accepted'}; {len(attempts)} attempt(s); "
              f"cited {len(cited)} (gold {len(entry['hits'])}/{len(it['gold_papers'])}); ${entry['cost_usd']:.5f}")
        fatal = [c for c in calls if c.get("fatal")]
        if fatal:
            return out, f"fatal provider error at {it['id']}: {fatal[0]['error']}", True
        miss = _gate_miss(calls, accepted)
        if miss:
            return out, f"writer gate missed at {it['id']}: {miss}", False
    return out, None, False


def summarize(entries: list, items: list, qualifies: tuple, stopped) -> dict:
    by_item = {it["id"]: it for it in items}
    records = [{"id": e["id"], "outcome": "answered" if e["accepted"] else "synthesis_failed",
                "llm_calls": e["llm_calls"]} for e in entries]
    gate = agent_eval.writer_gate(records)
    scores = agent_eval._inline_scores([("answered" if e["accepted"] else "synthesis_failed", e["answer"], e)
                                        for e in entries])
    run_scores = agent_eval._inline_scores([("answered", by_item[e["id"]]["run_answer"], e) for e in entries])
    q085 = next((e for e in entries if e["id"] == Q085_ID), None)
    q085_sentences = split_sentences(q085["answer"]) if q085 else []
    q067 = next((e for e in entries if e["id"] == Q067_ID), None)
    q067_sentences = split_sentences(q067["answer"]) if q067 else []
    complete = qualifies[0] and len(entries) == len(items) and not stopped
    gates = {
        "qualifying_case_set": complete,
        "writer_gate": gate["passed"] and not stopped,
        f"precision_citing_at_least_{PRECISION_GATE:.2f}": (scores["citation_precision_citing"] or 0.0) >= PRECISION_GATE,
        f"recall_all_at_least_{RECALL_GATE:.2f}": (scores["citation_recall_all"] or 0.0) >= RECALL_GATE,
        "q085_cites_2311_13475": None if q085 is None else Q085_FORMALITY in q085["cited"],
    }
    gates["passed_automatic"] = all(v is True for v in gates.values())
    return {
        "status": "qualifying" if qualifies[0] else "diagnostic", "diagnostic_reason": qualifies[1],
        "questions": len(items), "questions_run": len(entries), "stopped": stopped,
        "writer_gate": gate, "inline": scores, "run_inline_same_questions": run_scores,
        "gates": gates,
        "q085_for_reading": {
            "formality_sentences": [s for s in q085_sentences if Q085_FORMALITY in cited_ids(s)],
            "uncited_sentences": [s for s in q085_sentences if not cited_ids(s)],
            "missing_link_named": "check by reading (not automatic)",
            # review of the framing diagnostic: the cited formality result stated on its own, no unsupported framing
            "formality_stated_on_its_own": "check by reading (not automatic)",
        },
        # review of the framing diagnostic: ToolFactory's documented motivation, without asserting the IOI link anywhere
        "q067_for_reading": {
            "opening": q067_sentences[0] if q067_sentences else "",
            "toolfactory_sentences": [s for s in q067_sentences if Q067_TOOLFACTORY in cited_ids(s)],
            "uncited_sentences": [s for s in q067_sentences if not cited_ids(s)],
            "ioi_link_not_asserted": "check by reading (not automatic)",
        },
        "per_question": [{"id": e["id"], "papers_cited": len(e["cited"]), "gold_shown": len(set(e["gold_papers"]) & set(e["shown"])),
                          "gold_cited": len(e["hits"]), "papers_shown": len(e["shown"]),
                          "citation_precision": e["citation_precision"], "citation_recall": e["citation_recall"],
                          "uncited_sentences": sum(1 for s in split_sentences(e["answer"]) if not cited_ids(s)),
                          "attempts": len(e["attempts"])} for e in entries],
        "cost_usd": round(sum(c.get("cost") or 0.0 for e in entries for c in e["llm_calls"]), 6),
    }


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--report", type=Path, required=True, help="an agent eval report (writer calls and evidence)")
    p.add_argument("--cache", type=Path, required=True, help="that run's LLM cache (holds its writer requests)")
    p.add_argument("--only", help="comma-separated question IDs (diagnostic only)")
    p.add_argument("--label", default="", help="a name for this pass (e.g. pass1), recorded in the report")
    p.add_argument("--paid", action="store_true", help="actually call the writer (costs money)")
    p.add_argument("--out", type=Path, help="report path (default: a new file in eval/results/)")
    args = p.parse_args(argv)
    args.only = {i.strip() for i in args.only.split(",") if i.strip()} if args.only else None
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    out = check_output(args.out or RESULTS_DIR / f"writer_probe_{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}_{uuid.uuid4().hex[:6]}.json")
    report = json.loads(args.report.read_text(encoding="utf-8"))
    items, problems = load_requests(report, args.cache, args.only)
    qualifies = qualifying(report, args.only)
    print(f"{len(items)} stored writer request(s); recorded prompt(s) {sorted({it['prompt_old'] for it in items})}, "
          f"current prompt {_sha(synthesizer.SYSTEM_PROMPT)}; "
          f"{'qualifying' if qualifies[0] else 'DIAGNOSTIC only (cannot pass the gates): ' + qualifies[1]}")
    if problems:
        print("Checks failed; nothing called:\n  " + "\n  ".join(problems), file=sys.stderr)
        return 2
    estimate = sum(it["cost"] for it in items)
    if not args.paid:
        print(f"Dry run: checks passed, nothing called. A paid pass makes {len(items)} writer call(s) (more on a retry), "
              f"about ${estimate:.4f} (what these requests cost in the run). Add --paid to run.")
        return 5
    llm_client.set_llm_cache(None)          # every call live, nothing stored
    entries, stopped, fatal = run_pass(items)
    summary = summarize(entries, items, qualifies, stopped)
    where, taken = publish(out, json.dumps({
        "kind": "writer_probe", "label": args.label, "source_report": str(args.report), "cache": str(args.cache),
        "prompt_old": sorted({it["prompt_old"] for it in items}), "prompt_new": _sha(synthesizer.SYSTEM_PROMPT),
        "stopped": stopped, "summary": summary, "questions": entries}, indent=2))
    print(f"Writer gate: {summary['writer_gate']}\nInline: {summary['inline']}\n(run, same questions: "
          f"{summary['run_inline_same_questions']})\nGates: {summary['gates']}\nCost ${summary['cost_usd']:.6f}\nReport: {where}")
    if stopped:
        print(f"Stopped: {stopped}", file=sys.stderr)
    if fatal:
        return 7
    if taken:
        return 4
    if not qualifies[0]:
        return 6
    return 0 if summary["gates"]["passed_automatic"] else 3


if __name__ == "__main__":
    sys.exit(main())
