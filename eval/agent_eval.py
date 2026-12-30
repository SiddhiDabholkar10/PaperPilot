"""
Agent eval (plan 4.0): citation quality of the full agent on a gold set.

    python -m eval.agent_eval --index v2 --gold dev10                 # free dry run: what would run, est. cost
    python -m eval.agent_eval --index v2 --gold dev10 --paid          # PAID: runs the agent (LLM calls)
    python -m eval.agent_eval --index v2 --gold dev10 --paid --llm-cache data/cache/llm_cache.sqlite
    python -m eval.agent_eval --index v2 --gold dev10 --paid --llm-cache-write data/cache/llm_cache.sqlite
                                                                      # measure, and save replies for later
    python -m eval.agent_eval --index v2 --gold dev10 --paid --llm-cache data/cache/llm_cache.sqlite \
        --llm-cache-read decomposer,critic,reformulator               # replay those; synthesizer, verifier fresh
    python -m eval.agent_eval --index v2 --gold dev10 --llm-cache-replay data/cache/llm_cache.sqlite
                                                                      # free: every call must be a cache hit
    python -m eval.agent_eval --index v2 --gold dev10 --paid --llm-cache COPY.sqlite \
        --llm-cache-read decomposer --llm-cache-require-hits --expect-decomposition STEP5.json
                                                                      # plan 4.5: step 5's sub-questions, rest live
    python -m eval.agent_eval --compare NEW.json OLD.json            # free: same evidence, answers, outcomes?
    python -m eval.agent_eval ... --synth-reasoning none            # plan 4.3 variant B (default: config)
    python -m eval.agent_eval --index v2 --gold expanded100 --paid --trace none    # a checkpoint run
    python -m eval.agent_eval --rescore eval/baseline_v1/agent_eval_results.json   # free: new metrics, old file
    python -m eval.agent_eval --rescore REPORT.json --citation-rule inline   # free: plan 4.2's inline-only rule

Nothing calls an LLM without --paid. Importing this module does nothing (the old script made
paid calls on import).

What it measures, per question and averaged:
- **outcome**: answered / withdrawn / synthesis_failed / no_evidence / agent_error. A synthesis
  failure ("Unable to synthesize") is not a verifier verdict: it is reported as an outcome, and the
  verifier's verdicts are counted separately for answered and unanswered questions. "withdrawn"
  (plan 4.7): the verifier found no supported cited sentence, so the answer was withdrawn; it is
  not answered and earns no citation credit.
- **verifier** (plan 4.7): `summary.verifier` counts the verdicts and what was done to each cited
  sentence, and scores each draft (inline) next to its final answer: the verifier on vs off on
  the same answers. Each record keeps the verifier's record (`verification`, with the draft).
- **citation recall** = |cited ∩ gold| / |gold|; **citation precision** = |cited ∩ gold| / |cited|.
  The "_all" averages are over every question, with a question that cites nothing (a failed
  synthesis, an agent error) counted as 0, so failures can't raise an average by dropping out.
  Precision is also given over the answers that cite anything (`citation_precision_citing`):
  on the frozen v1 run these are 0.195 (all 100) and 0.253 (77 citing answers).
- **cost and calls** from the LLM client's usage ledger: provider calls, cache hits (cost 0),
  surfaced errors and surfaced 429s (the OpenAI SDK first retries by itself, unseen; the report
  records how often, llm_sdk_max_retries), tokens (incl. reasoning), finish_reason per node.
- **cache**: --llm-cache answers repeated requests from the cache (development runs), and
  --llm-cache-read limits that to the named nodes (the others are paid and saved); a change
  upstream alters the prompts after it, so a node whose code didn't change can still miss.
  --llm-cache-write only saves replies, so a measuring run is never answered from the cache.
  --llm-cache-replay needs no --paid: every call must be a cache hit, and the first miss stops
  the run before any paid call (exit 6). --llm-cache-require-hits makes a miss on a node named
  in --llm-cache-read stop the run before that request is paid for (exit 6) instead of calling
  the provider; earlier questions of the run may already have been paid for, so their records
  are kept in the .partial.jsonl. The cache holds LLM replies only: retrieval still runs
  live, so a replay is checked against the original report with --compare (the synthesizer's
  ordered evidence, answers, citations, outcomes, verdicts, LLM calls per node).
- **writer gate** (plan 4.3): synthesis failures, and the live synthesizer attempts (not cache
  hits) that did not end with finish_reason "stop"; the synthesizer's budget, retry budget and
  reasoning setting are in the report's run block.
- **degraded**: every fallback a node took (plan 4.1), per question and counted per node.
  A provider error that retrying can't fix and that ends a run's usefulness (401, 402, 403:
  a bad key or the credit cap) stops the eval after that question (exit 7).
- A question that isn't answered (a failed or blank synthesis, no evidence, an agent error)
  earns no citation credit, whatever citation list came back (`returned_citations`).
- **evidence**: exactly what the synthesizer was shown (per sub-question, chunk IDs and the
  excerpts sent) and the IDs of everything retrieved, so faithfulness can later be judged on
  the evidence the answer was written from. Retrieved texts are not stored in the report
  (their chunk IDs resolve in the index's database).

The index is chosen on the command line (--index sets PAPERPILOT_INDEX for this process). The
corpus is read from that index's database, not config.DB_PATH. Reports go to eval/results/,
never overwrite, and are refused in eval/baseline_v1/.

Gold sets: original20, reviewed20, expanded100, and dev10, the fixed 10-question Phase 4 dev
set (eval/dev_set_phase4.json, built by build_dev_set from the 100 and the frozen v1 run).

Exit codes: 0 done; 2 a gold set refused; 3 spans wrong for some question (with --trace);
4 the report path appeared during the run (kept under a new name); 5 a dry run (no --paid);
6 a replay found a call missing from the cache (nothing paid); 7 stopped on a fatal provider
error (401/402/403); 8 --compare found differences; 9 --expect-evidence: the run is not
comparable (different synthesizer evidence, or a replayed node's call missed the cache), or
--expect-decomposition: the run does not count (other questions or sub-questions than the
reference, a decomposer call that was not one cache hit, or a cache hit outside the decomposer);
6 also: a read node missed with --llm-cache-require-hits.
"""
import argparse
import json
import os
import random
import sqlite3
import sys
import time
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from opentelemetry.sdk.trace import SpanProcessor

from eval.retrieval_eval import (
    FROZEN_DIR, GOLD_SETS, RESULTS_DIR, GoldSetError, _rel, check_output, load_gold, publish,
)
from src.agents.citations import cited_ids
from src.config import (
    EVAL_DIR, INDEX_LAYOUTS, LLM_MODELS, SYNTHESIZER_MAX_TOKENS, SYNTHESIZER_REASONING_CHOICES,
    SYNTHESIZER_RETRY_MAX_TOKENS, TRACING_EXPORTER, agent_retrieval, synthesizer_reasoning, verifier_policy,
)

FROZEN_AGENT_RESULTS = FROZEN_DIR / "agent_eval_results.json"   # the June 4 v1 agent baseline
DEV_SET_FILE = EVAL_DIR / "dev_set_phase4.json"
DEV_SET_SEED = 4
# The two questions whose synthesis failed on both attempts in Experiment 2 (plan, Experiment results)
DEV_SET_FORCED = ("Q059", "Q067")
EST_COST_PER_QUESTION = 0.007   # USD, the 2026-11-28 probe (plan, Budget); replaced by measured costs
SYNTHESIS_FAILED_PREFIX = "Unable to synthesize"
AGENT_FAILED_PREFIX = "Agent execution failed"

OUTCOMES = ("answered", "withdrawn", "synthesis_failed", "no_evidence", "agent_error")
GOLD_CHOICES = (*GOLD_SETS, "dev10")


# ── Dev set ──────────────────────────────────────────────────────────────────

def v1_synthesis_failed(record: dict) -> bool:
    return (record.get("answer") or "").startswith(SYNTHESIS_FAILED_PREFIX)


def build_dev_set(gold: list[dict], v1_records: list[dict], seed: int = DEV_SET_SEED,
                  forced=DEV_SET_FORCED) -> list[str]:
    """
    The Phase 4 dev set: for each question type (sorted), one question whose synthesis failed
    in the frozen v1 run and one whose didn't, so 4.3 is visible on 10 questions. The forced
    IDs fill their own slot; every other slot is random.Random(seed).choice over the sorted IDs
    of its group, drawn in type order, failed slot first.
    """
    failed = {r["id"] for r in v1_records if v1_synthesis_failed(r)}
    known = {r["id"] for r in v1_records}
    by_id = {q["id"]: q for q in gold}
    if not set(forced) <= set(by_id) or not set(forced) <= failed:
        raise GoldSetError(f"forced dev questions {forced} must be in the gold set and failed in v1")
    rng = random.Random(seed)
    chosen = []
    for qtype in sorted({q["type"] for q in gold}):
        for want_failed in (True, False):
            group = sorted(q["id"] for q in gold if q["type"] == qtype and q["id"] in known
                           and (q["id"] in failed) == want_failed)
            pick = [i for i in forced if i in group]
            if len(pick) > 1:
                raise GoldSetError(f"two forced questions share the slot {qtype}/{want_failed}")
            if not group:
                raise GoldSetError(f"no question for the slot {qtype}/{'failed' if want_failed else 'answered'}")
            chosen.append(pick[0] if pick else rng.choice(group))
    return chosen


def load_dev_set(path: Path = DEV_SET_FILE) -> tuple[list[dict], dict]:
    """The dev set's questions (from the 100), checked against the file it was drawn from."""
    spec = json.loads(Path(path).read_text(encoding="utf-8"))
    gold, sha = load_gold(GOLD_SETS[spec["source"]])
    if sha != spec["source_sha256"]:
        raise GoldSetError(f"{Path(path).name}: {spec['source']} changed since the dev set was drawn")
    by_id = {q["id"]: q for q in gold}
    missing = [i for i in spec["ids"] if i not in by_id]
    if missing or len(set(spec["ids"])) != len(spec["ids"]):
        raise GoldSetError(f"{Path(path).name}: unknown or repeated IDs {missing}")
    return [by_id[i] for i in spec["ids"]], spec


def load_questions(name: str) -> tuple[list[dict], dict]:
    if name == "dev10":
        questions, spec = load_dev_set()
        return questions, {"name": name, "path": _rel(DEV_SET_FILE), "source": spec["source"],
                           "source_sha256": spec["source_sha256"], "ids": spec["ids"]}
    questions, sha = load_gold(GOLD_SETS[name])
    return questions, {"name": name, "path": _rel(GOLD_SETS[name]), "sha256": sha,
                       "ids": [q["id"] for q in questions]}


# ── Scoring ──────────────────────────────────────────────────────────────────

def classify(result: dict) -> str:
    """
    The question's outcome. Uses synthesis_status when present, else the answer text (v1 files).
    A blank answer is a synthesis failure whatever its status (review of Stage A: citation
    cleanup can empty an answer while its citation list survives).
    """
    if result.get("error") or result.get("verification_status") == "error":
        return "agent_error"
    status = result.get("synthesis_status")
    if status == "not_run":
        return "agent_error"
    if status == "no_evidence":
        return "no_evidence"
    if (result.get("verification") or {}).get("withdrawn"):
        # Plan 4.7: the verifier found no supported cited sentence; not answered (no credit), and
        # not a synthesis failure either: the writer did answer
        return "withdrawn"
    answer = result.get("answer") or ""
    if not answer.strip() or status == "failed":
        return "synthesis_failed"
    if status == "ok":
        return "answered"
    if answer.startswith(SYNTHESIS_FAILED_PREFIX):
        return "synthesis_failed"
    if answer.startswith(AGENT_FAILED_PREFIX):
        return "agent_error"
    return "answered"


CITATION_RULES = ("listed", "inline")


def inline_citations(answer: str) -> list:
    """
    The arXiv IDs an answer cites in its text: every ID inside square brackets, one or several
    per bracket ("[2404.10636]", "[2404.10636, 2305.03210]"), version suffix dropped. Plan 4.2's
    inline-only rule scores these, what a reader sees, not the reply's separate citation list.
    The synthesizer reads its answers with the same definition (src/agents/citations.py).
    """
    return cited_ids(answer)


def credited_citations(outcome: str, cited, answer: str = "", rule: str = "listed") -> list:
    """
    The citations a question is scored on; only an answered question earns citation credit.
    "listed" (v1's rule, the default): the returned citation list. "inline" (plan 4.2): the IDs
    cited in the answer text, whether or not the list has them.
    """
    if rule not in CITATION_RULES:
        raise ValueError(f"citation rule {rule!r}; choose one of {CITATION_RULES}")
    if outcome != "answered":
        return []
    return inline_citations(answer) if rule == "inline" else sorted(set(cited or []))


def score_citations(cited, gold, gold_in_corpus=None) -> dict:
    cited, gold = set(cited), set(gold)
    hits = cited & gold
    in_corpus = set(gold_in_corpus) if gold_in_corpus is not None else gold
    return {
        "hits": sorted(hits),
        "citation_recall": len(hits) / len(gold) if gold else 0.0,
        "citation_precision": len(hits) / len(cited) if cited else None,   # None: nothing cited
        "adjusted_recall": len(hits & in_corpus) / len(in_corpus) if in_corpus else 0.0,
        "perfect_recall": bool(gold) and hits == gold,
    }


def summarize_calls(calls: list[dict]) -> dict:
    """One question's (or one run's) LLM usage from the client's ledger."""
    finish = defaultdict(Counter)
    cache_by_node = defaultdict(Counter)
    for c in calls:
        cache_by_node[c["node"]][c.get("cache", "off")] += 1
        if not c.get("error"):
            finish[c["node"]][str(c.get("finish_reason"))] += 1
    provider = [c for c in calls if c.get("cache") != "hit"]
    return {
        "calls": len(calls),
        "provider_calls": len(provider),
        "cache_hits": sum(1 for c in calls if c.get("cache") == "hit"),
        # Errors that reached the client; the SDK's own retries are not seen (llm_client.sdk_max_retries)
        "surfaced_errors": sum(1 for c in calls if c.get("error")),
        "surfaced_429": sum(1 for c in calls if c.get("error") and ("429" in c["error"] or "RateLimit" in c["error"])),
        "fatal_errors": sum(1 for c in calls if c.get("fatal")),
        "retry_wait_s": round(sum(c.get("retry_wait_s") or 0.0 for c in calls), 3),
        "cost_usd": round(sum(c.get("cost") or 0.0 for c in provider), 6),
        "cost_saved_usd": round(sum(c.get("cost_saved") or 0.0 for c in calls), 6),
        "calls_without_cost": sum(1 for c in provider if c.get("cost") is None and not c.get("error")),
        "prompt_tokens": sum(c.get("prompt_tokens") or 0 for c in calls),
        "completion_tokens": sum(c.get("completion_tokens") or 0 for c in calls),
        "reasoning_tokens": sum(c.get("reasoning_tokens") or 0 for c in calls),
        "finish_reasons": {node: dict(counts) for node, counts in sorted(finish.items())},
        # Which calls were replayed (review of Stage A sign-off): a change upstream alters the
        # prompts after it, so a node whose code is unchanged can still miss the cache.
        "cache_by_node": {node: dict(counts) for node, counts in sorted(cache_by_node.items())},
    }


def _mean(values):
    values = list(values)
    return round(sum(values) / len(values), 4) if values else None


def summarize(records: list[dict]) -> dict:
    """Averages over the records. '_all' means every question, a question citing nothing scoring 0."""
    citing = [r for r in records if r["cited_papers"]]
    answered = [r for r in records if r["outcome"] == "answered"]
    unanswered = [r for r in records if r["outcome"] != "answered"]
    by_type = defaultdict(list)
    for r in records:
        by_type[r.get("type", "unknown")].append(r)
    summary = {
        "questions": len(records),
        "outcomes": {o: sum(1 for r in records if r["outcome"] == o) for o in OUTCOMES},
        "citation_recall_all": _mean(r["citation_recall"] for r in records),
        "citation_precision_all": _mean(r["citation_precision"] or 0.0 for r in records),
        "citation_precision_citing": _mean(r["citation_precision"] for r in citing),
        "citing_answers": len(citing),
        "citation_recall_answered": _mean(r["citation_recall"] for r in answered),
        "adjusted_recall_all": _mean(r["adjusted_recall"] for r in records),
        "perfect_recall_all": sum(1 for r in records if r["perfect_recall"]),
        "papers_cited_per_citing_answer": _mean(len(r["cited_papers"]) for r in citing),
        "gold_papers_per_question": _mean(len(r["gold_papers"]) for r in records),
        # The verifier's verdicts, kept apart from the outcome: a failed synthesis is not a verdict
        "verification_answered": dict(Counter(r.get("verification_status", "unknown") for r in answered)),
        "verification_unanswered": dict(Counter(r.get("verification_status", "unknown") for r in unanswered)),
        "iterations_used": {str(k): v for k, v in sorted(Counter(r.get("iterations_used", 0) for r in records).items())},
        # Plan 4.1: fallbacks are visible; a run with any is "degraded"
        "degraded_runs": sum(1 for r in records if r.get("degraded")),
        "degraded_by_node": dict(sorted(Counter(f"{d['node']}/{d['kind']}" for r in records
                                                for d in r.get("degraded", [])).items())),
        "by_type": {
            t: {"questions": len(rs),
                "citation_recall_all": _mean(r["citation_recall"] for r in rs),
                "citation_precision_all": _mean(r["citation_precision"] or 0.0 for r in rs),
                "not_answered": sum(1 for r in rs if r["outcome"] != "answered")}
            for t, rs in sorted(by_type.items())
        },
    }
    with_rounds = [r for r in records if r.get("critic_rounds")]
    if with_rounds:
        # Plan 4.5's recorded diagnostics: the first round's verdicts, rounds, repeat rounds
        first = [r["critic_rounds"][0]["per_question_results"] for r in with_rounds]
        summary["critic"] = {
            "questions": len(with_rounds),
            "round1_sufficient": sum(1 for f in first for v in f.values() if v.get("decision") == "sufficient"),
            "round1_sub_questions": sum(len(f) for f in first),
            "rounds_per_question": {str(k): v for k, v in sorted(Counter(len(r["critic_rounds"]) for r in with_rounds).items())},
            "questions_with_at_most_1_repeat_round": sum(1 for r in with_rounds if r.get("iterations_used", 0) <= 1),
            "incomplete_rounds": sum(1 for r in with_rounds for c in r["critic_rounds"] if c.get("complete") is False),
        }
    verifier = verifier_summary(records)
    if verifier:
        summary["verifier"] = verifier
    if any("llm" in r for r in records):
        summary["llm"] = summarize_calls([c for r in records for c in r.get("llm_calls", [])])
        summary["writer_gate"] = writer_gate(records)
    return summary


def _inline_scores(rows) -> dict:
    """Inline citation scores for (outcome, answer, record) rows, averaged as in summarize."""
    scored = []
    for outcome, answer, r in rows:
        cited = credited_citations(outcome, [], answer, "inline")
        scored.append((cited, score_citations(cited, r["gold_papers"], r.get("gold_in_corpus"))))
    return {"citation_recall_all": _mean(s["citation_recall"] for _, s in scored),
            "citation_precision_citing": _mean(s["citation_precision"] for c, s in scored if c),
            "citing_answers": sum(1 for c, _ in scored if c),
            "papers_cited": sum(len(c) for c, _ in scored),
            "gold_papers_cited": sum(len(s["hits"]) for _, s in scored)}


def verifier_summary(records: list[dict]):
    """
    Plan 4.7: the verifier's counts over the run, and the draft's inline scores next to the final
    answer's (verifier on vs off on the same answers). An answered or withdrawn question's draft is
    scored as an answer; the final answer by its own outcome (a withdrawn one earns nothing).
    None when no record carries a verification.
    """
    with_v = [r for r in records if (r.get("verification") or {}).get("draft_answer")]
    if not with_v:
        return None
    counts = Counter()
    for r in with_v:
        counts.update(r["verification"].get("counts") or {})
    draft_rows, final_rows = [], []
    removed_gold = removed_other = 0
    for r in records:
        v = r.get("verification") or {}
        draft_outcome = "answered" if r["outcome"] in ("answered", "withdrawn") else r["outcome"]
        draft = v.get("draft_answer") or r.get("answer", "")
        draft_rows.append((draft_outcome, draft, r))
        final_rows.append((r["outcome"], r.get("answer", ""), r))
        lost = (set(credited_citations(draft_outcome, [], draft, "inline"))
                - set(credited_citations(r["outcome"], [], r.get("answer", ""), "inline")))
        removed_gold += len(lost & set(r["gold_papers"]))
        removed_other += len(lost - set(r["gold_papers"]))
    return {"questions": len(with_v), **dict(counts),
            "withdrawn": sum(1 for r in with_v if r["verification"].get("withdrawn")),
            "uncited_sentences": sum(r["verification"].get("uncited_sentences") or 0 for r in with_v),
            "papers_removed_gold": removed_gold, "papers_removed_not_gold": removed_other,
            "writer_unretrieved_ids_removed": sum(len(r.get("synthesis_unretrieved_ids") or []) for r in records),
            "draft_inline": _inline_scores(draft_rows), "final_inline": _inline_scores(final_rows)}


def _live_synthesis_ok(record: dict) -> bool:
    """Answered, and the reply accepted (the last synthesizer call) came live from the provider with "stop"."""
    calls = [c for c in record.get("llm_calls", []) if c["node"] == "synthesizer"]
    # a withdrawn answer was written (the verifier withdrew it): the writer's reply still counts here
    if record["outcome"] not in ("answered", "withdrawn") or not calls:
        return False
    last = calls[-1]
    return last.get("cache") != "hit" and not last.get("error") and last.get("finish_reason") == "stop"


def writer_gate(records: list[dict]) -> dict:
    """
    Plan 4.3's gate. It passes only if every question has a successful live synthesis (answered,
    accepted from a live "stop" reply) and no live synthesizer try ended any other way: a
    transport error counts as not "stop" even when the client's retry recovered, and a question
    that never reached the writer, or got its reply from the cache, fails it (review of the 4.3 build).
    """
    tries = [c for r in records for c in r.get("llm_calls", []) if c["node"] == "synthesizer"]
    live = [c for c in tries if c.get("cache") != "hit"]
    replies = [c for c in tries if not c.get("error")]
    live_ok = sum(1 for r in records if _live_synthesis_ok(r))
    not_stop = sum(1 for c in live if c.get("error") or c.get("finish_reason") != "stop")
    failures = sum(1 for r in records if r["outcome"] == "synthesis_failed")
    return {
        "passed": bool(records) and live_ok == len(records) and not_stop == 0 and failures == 0,
        "questions": len(records),
        "questions_with_live_synthesis": live_ok,
        "synthesis_failures": failures,
        "outcomes_not_answered": sum(1 for r in records if r["outcome"] != "answered"),
        "writer_tries": len(tries),
        "live_writer_tries": len(live),
        "live_tries_not_stop": not_stop,             # errors included
        "live_errors": sum(1 for c in live if c.get("error")),
        "cached_writer_replies": sum(1 for c in tries if c.get("cache") == "hit"),
        "bigger_budget_attempts": sum(1 for c in replies if (c.get("max_tokens") or 0) > SYNTHESIZER_MAX_TOKENS),
        "reasoning_tokens_live": sum(c.get("reasoning_tokens") or 0 for c in live),
        "max_completion_tokens_live": max((c.get("completion_tokens") or 0 for c in live), default=0),
    }


def reference_ids(reference: dict) -> list[str]:
    return [q["id"] for q in reference["questions"]]


def evidence_check(records: list[dict], reference: dict, read_nodes) -> dict:
    """
    Whether a run is comparable with the run it replays (review of the 4.3 build). All of:
    - it completed exactly the reference's questions, in its order (a partial run never counts);
    - every question gives the synthesizer the same ordered excerpts (chunk IDs and text). Before
      plan 4.5 the critic saw only 2 chunks x 500 chars, so its cache hits couldn't show that the
      synthesizer's 6 x 800-char excerpts were unchanged; the writer's evidence is still compared
      directly, so the check doesn't depend on what the critic is shown;
    - every call of a replayed node is a cache hit, and there are as many of them as the
      reference made (Run 1: 60 for the decomposer, critic and reformulator).
    """
    ref = {q["id"]: q for q in reference["questions"]}
    expected_ids, done_ids = reference_ids(reference), [r["id"] for r in records]
    mismatched = [r["id"] for r in records if r["id"] not in ref or _synth_view(r) != _synth_view(ref[r["id"]])]
    not_replayed = {}
    hits = 0
    for r in records:
        for c in r.get("llm_calls", []):
            if read_nodes and c["node"] in read_nodes:
                if c.get("cache") == "hit":
                    hits += 1
                else:
                    not_replayed[c["node"]] = not_replayed.get(c["node"], 0) + 1
    expected_upstream = sum(1 for q in reference["questions"] for c in q.get("llm_calls", [])
                            if read_nodes and c["node"] in read_nodes)
    same_questions = done_ids == expected_ids
    return {"against_run_id": (reference.get("run") or {}).get("run_id"),
            "questions_expected": len(expected_ids),
            "questions_completed": len(done_ids),
            "missing_questions": [i for i in expected_ids if i not in done_ids],
            "extra_questions": [i for i in done_ids if i not in ref],
            "same_questions_in_order": same_questions,
            "questions_same_evidence": len(records) - len(mismatched),
            "evidence_mismatches": mismatched,
            "replayed_nodes": sorted(read_nodes) if read_nodes else None,
            "replayed_calls_expected": expected_upstream,
            "replayed_calls_hit": hits,
            "replayed_calls_not_hit": not_replayed,
            "comparable": (same_questions and not mismatched and not not_replayed
                           and bool(read_nodes) and hits == expected_upstream)}


def decomposition_check(records: list[dict], reference: dict) -> dict:
    """
    Whether a run starts from the reference run's decomposition (plan 4.5, Stage C step 2): it
    counts only if all of these hold:
    - it completed exactly the reference's questions, in its order;
    - every question has the reference's sub-questions, in the same order;
    - every question made exactly one decomposer call, and it was a cache hit;
    - no other call was a cache hit (everything after the decomposer ran live).
    """
    ref = {q["id"]: q for q in reference["questions"]}
    expected_ids, done_ids = reference_ids(reference), [r["id"] for r in records]
    different = [r["id"] for r in records
                 if r["id"] not in ref or r.get("sub_questions") != ref[r["id"]].get("sub_questions")]
    decomposer_not_one_hit = [r["id"] for r in records
                              if [c.get("cache") for c in r.get("llm_calls", []) if c["node"] == "decomposer"] != ["hit"]]
    hits_elsewhere = {}
    for r in records:
        for c in r.get("llm_calls", []):
            if c["node"] != "decomposer" and c.get("cache") == "hit":
                hits_elsewhere[c["node"]] = hits_elsewhere.get(c["node"], 0) + 1
    same_questions = done_ids == expected_ids
    return {"against_run_id": (reference.get("run") or {}).get("run_id"),
            "questions_expected": len(expected_ids),
            "questions_completed": len(done_ids),
            "missing_questions": [i for i in expected_ids if i not in done_ids],
            "same_questions_in_order": same_questions,
            "questions_same_sub_questions": len(records) - len(different),
            "sub_question_mismatches": different,
            "decomposer_not_one_hit": decomposer_not_one_hit,
            "cache_hits_outside_decomposer": hits_elsewhere,
            "counts": same_questions and not different and not decomposer_not_one_hit and not hits_elsewhere}


def rescore(path: Path, rule: str = "listed") -> dict:
    """
    The new metrics on an existing results file. Free: no LLM. Reads v1's results list (e.g. the
    frozen run) or an agent report from this script (its "questions"; the returned list is its
    "returned_citations", as its "cited_papers" are already credited). `rule` picks the citations
    scored (credited_citations); every record also keeps both lists and how far they differ.
    """
    old = json.loads(Path(path).read_text(encoding="utf-8"))
    report = isinstance(old, dict)
    records = []
    for r in (old["questions"] if report else old):
        outcome = classify(r)
        returned = sorted(set(r["returned_citations"] if report else r.get("cited_papers", [])))
        inline = inline_citations(r.get("answer", ""))
        cited = credited_citations(outcome, returned, r.get("answer", ""), rule)
        answered = outcome == "answered"           # the list-vs-text gaps mean nothing for a fallback
        record = {"id": r["id"], "type": r.get("question_type") or r.get("type", "unknown"),
                  "outcome": outcome, "verification_status": r.get("verification_status", "unknown"),
                  "iterations_used": r.get("iterations_used", 0),
                  "returned_citations": returned, "inline_citations": inline,
                  "listed_not_inline": sorted(set(returned) - set(inline)) if answered else [],
                  "inline_not_listed": sorted(set(inline) - set(returned)) if answered else [],
                  "cited_papers": cited, "gold_papers": sorted(r["gold_papers"]),
                  # the source's fallbacks (plan 4.1), so the summary's degraded counts survive a
                  # re-score (review of 4.2 part 1); v1 files have none
                  "degraded": r.get("degraded", []),
                  # the critic's rounds (plan 4.5), so the summary's critic diagnostics survive too
                  "critic_rounds": r.get("critic_rounds", []),
                  # plan 4.7: the answer, the verifier's record (with the draft) and the writer's
                  # removed unretrieved IDs, so the outcome and summary.verifier survive too
                  "answer": r.get("answer", ""),
                  "verification": r.get("verification", {}),
                  "synthesis_unretrieved_ids": r.get("synthesis_unretrieved_ids", [])}
        record.update(score_citations(cited, r["gold_papers"], r.get("gold_in_corpus")))
        records.append(record)
    summary = summarize(records)
    summary["citation_rule"] = rule
    summary["listed_not_inline"] = sum(len(r["listed_not_inline"]) for r in records)
    summary["inline_not_listed"] = sum(len(r["inline_not_listed"]) for r in records)
    return {"source": _rel(path), "citation_rule": rule, "summary": summary, "questions": records}


# ── Running ──────────────────────────────────────────────────────────────────

class SpanCollector(SpanProcessor):
    """Keeps finished spans in memory (agent.*, llm.call) so each question's trace can be checked."""

    def __init__(self):
        self.spans = []

    def on_end(self, span):
        if span.name.startswith(("agent.", "llm.")):
            self.spans.append(span)

    def take(self):
        spans, self.spans = self.spans, []
        return spans


def check_question_spans(spans, ledger_calls: int) -> list[str]:
    """One agent.run root; every node and LLM span in its trace; every llm.call under a node span."""
    roots = [s for s in spans if s.name == "agent.run"]
    if len(roots) != 1:
        return [f"{len(roots)} agent.run spans"]
    root = roots[0]
    by_id = {s.context.span_id: s for s in spans}
    problems = []
    for s in spans:
        if s is root:
            continue
        if s.context.trace_id != root.context.trace_id:
            problems.append(f"{s.name} outside the question's trace")
        parent = by_id.get(s.parent.span_id) if s.parent else None
        if s.name == "llm.call" and (parent is None or not parent.name.startswith("agent.") or parent is root):
            problems.append("llm.call not under a node span")
        if s.name.startswith("agent.") and s.name != "agent.run" and parent is not root:
            problems.append(f"{s.name} not under agent.run")
    llm_spans = sum(1 for s in spans if s.name == "llm.call")
    if llm_spans != ledger_calls:
        problems.append(f"{llm_spans} llm.call spans but {ledger_calls} ledger calls")
    return problems


def evidence_for_report(evidence: dict) -> dict:
    """The synthesizer's evidence exactly; the retrieved chunks by ID (no text)."""
    keep = ("chunk_id", "arxiv_id", "parent_chunk_id", "retrieval_method", "rrf_score")
    return {
        "synthesizer": evidence.get("synthesizer", []),
        "retrieved": {sq: [{k: c.get(k) for k in keep} for c in chunks]
                      for sq, chunks in (evidence.get("retrieved") or {}).items()},
    }


def critic_rounds_for_report(trace: list) -> list[dict]:
    """
    The critic's rounds from the agent's reasoning trace (plan 4.5, review of Stage C step 1): per
    round, the verdicts actually used (carried or judged), what each sub-question was judged on
    (chunk IDs and evidence key), whether the round was complete, the upgrades, and the request
    key of the reply that gave the verdicts (it matches a critic call's request_key in llm_calls).
    The report keeps these because the cache keeps only the first reply to a repeated request.
    """
    rounds = [t for t in trace or [] if t.get("step") == "critic"]
    return [{"round": i + 1, **{k: v for k, v in t.items() if k != "step"}} for i, t in enumerate(rounds)]


def evaluate_question(item: dict, run_agent, track_usage, corpus_ids: set, run_id: str) -> dict:
    gold = item["required_papers"]
    gold_in_corpus = sorted(set(gold) & corpus_ids)
    started = time.perf_counter()
    with track_usage() as calls:
        try:
            result = run_agent(item["question"], run_id=run_id)
        except Exception as exc:  # noqa: BLE001 - recorded as the question's outcome
            result = {"error": f"{type(exc).__name__}: {exc}", "citations": [], "answer": ""}
    returned = sorted(set(result.get("citations") or []))
    outcome = classify(result)
    cited = credited_citations(outcome, returned)        # a failed answer earns no citation credit
    record = {
        "id": item["id"], "question": item["question"], "type": item["type"],
        "difficulty": item["difficulty"], "hops": item["hops"],
        "outcome": outcome,
        "synthesis_status": result.get("synthesis_status"),
        "synthesis_error": result.get("synthesis_error") or "",
        "verification_status": result.get("verification_status", "unknown"),
        "error": result.get("error"),
        "gold_papers": sorted(gold), "gold_in_corpus": gold_in_corpus,
        "gold_not_in_corpus": sorted(set(gold) - corpus_ids),
        "returned_citations": returned,
        "cited_papers": cited,
        **score_citations(cited, gold, gold_in_corpus),
        "answer": result.get("answer", ""),
        "unsupported_claims": result.get("unsupported_claims", []),
        "degraded": result.get("degraded", []),
        "evidence_gaps": result.get("evidence_gaps", ""),
        "iterations_used": result.get("iterations_used", 0),
        "critic_rounds": critic_rounds_for_report(result.get("reasoning_trace")),
        "verification": result.get("verification", {}),                       # plan 4.7
        "synthesis_unretrieved_ids": result.get("synthesis_unretrieved_ids", []),
        "sub_questions": result.get("sub_questions", []),
        "predicted_type": result.get("question_type", ""),
        "evidence": evidence_for_report(result.get("evidence") or {}),
        "llm": summarize_calls(calls),
        "llm_calls": list(calls),
        "seconds": round(time.perf_counter() - started, 1),
    }
    return record


def _synth_view(record: dict) -> list:
    return [(g["sub_question"], g["status"], [(c["chunk_id"], c["text"]) for c in g["chunks"]])
            for g in (record.get("evidence") or {}).get("synthesizer", [])]


def _calls_per_node(record: dict) -> dict:
    return dict(Counter(c["node"] for c in record.get("llm_calls", [])))


COMPARED = ("outcome", "synthesis_status", "verification_status", "answer", "returned_citations",
            "cited_papers", "sub_questions", "iterations_used")


def compare_reports(new: dict, old: dict) -> list[str]:
    """
    Differences between two agent reports on the same questions: the synthesizer's evidence
    (in order, with the excerpt text), the answer, citations, outcome, verdict, sub-questions,
    iterations and the LLM calls per node. Fields added later (degraded, trace) are not compared.
    """
    a = {q["id"]: q for q in new["questions"]}
    b = {q["id"]: q for q in old["questions"]}
    diffs = [f"{i}: only in the new report" for i in a if i not in b]
    diffs += [f"{i}: only in the old report" for i in b if i not in a]
    for i in [i for i in b if i in a]:
        if _synth_view(a[i]) != _synth_view(b[i]):
            diffs.append(f"{i}: synthesizer evidence differs")
        for field in COMPARED:
            if a[i].get(field) != b[i].get(field):
                diffs.append(f"{i}: {field} differs")
        if _calls_per_node(a[i]) != _calls_per_node(b[i]):
            diffs.append(f"{i}: LLM calls per node {_calls_per_node(a[i])} vs {_calls_per_node(b[i])}")
    return diffs


def corpus_ids_of(db_path) -> set:
    conn = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    try:
        return {row[0] for row in conn.execute("SELECT arxiv_id FROM papers")}
    finally:
        conn.close()


def default_output(index: str, gold: str, now: datetime) -> Path:
    return RESULTS_DIR / f"agent_{index}_{gold}_{now:%Y%m%dT%H%M%SZ}_{uuid.uuid4().hex[:6]}.json"


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--index", choices=sorted(INDEX_LAYOUTS), help="index version (required unless --rescore)")
    p.add_argument("--gold", choices=GOLD_CHOICES, default="dev10")
    p.add_argument("--paid", action="store_true", help="actually run the agent (LLM calls cost money)")
    cache_opts = p.add_mutually_exclusive_group()
    cache_opts.add_argument("--llm-cache", metavar="PATH",
                            help="response cache for development runs: answer from it, save new replies (off by default)")
    cache_opts.add_argument("--llm-cache-write", metavar="PATH",
                            help="save every reply to this cache but never answer from it (a measuring run)")
    cache_opts.add_argument("--llm-cache-replay", metavar="PATH",
                            help="free replay: every call must be a cache hit; the first miss stops the run (exit 6)")
    p.add_argument("--llm-cache-read", metavar="NODES",
                   help="with --llm-cache: only these nodes (comma-separated) answer from the cache")
    p.add_argument("--llm-cache-require-hits", action="store_true",
                   help="with --llm-cache-read: a miss on a read node stops the run before that request is "
                        "paid for (exit 6), instead of calling the provider")
    p.add_argument("--expect-decomposition", type=Path, metavar="REPORT",
                   help="the run only counts if every question has REPORT's sub-questions, with one decomposer "
                        "cache hit per question and every other call live (exit 9 otherwise)")
    p.add_argument("--expect-evidence", type=Path, metavar="REPORT",
                   help="the run only counts if the synthesizer sees the same ordered excerpts as in REPORT "
                        "for every question, and every replayed node hits the cache (exit 9 otherwise)")
    p.add_argument("--synth-reasoning", choices=SYNTHESIZER_REASONING_CHOICES,
                   help="the synthesizer's reasoning effort for this run (plan 4.3; default: config)")
    p.add_argument("--limit", type=int, help="only the first N questions")
    p.add_argument("--max-iterations", type=int, default=None, help="agent loop budget (default: the agent's)")
    p.add_argument("--pause", type=float, default=3.0, help="seconds between questions (default 3)")
    p.add_argument("--trace", choices=("none", "console", "otlp"),
                   help="turn tracing on with this exporter, and check every question's spans")
    p.add_argument("--out", type=Path, help="report path (default: a new file in eval/results/)")
    p.add_argument("--rescore", type=Path, metavar="RESULTS", help="score an existing results file and exit")
    p.add_argument("--citation-rule", choices=CITATION_RULES, default="listed",
                   help="with --rescore: score the returned citation list (listed, v1's rule) or the IDs "
                        "cited in the answer text (inline, plan 4.2)")
    p.add_argument("--compare", type=Path, nargs=2, metavar=("NEW", "OLD"),
                   help="compare two agent reports question by question and exit (8 if they differ)")
    args = p.parse_args(argv)
    if args.rescore is None and args.compare is None and args.index is None:
        p.error("--index is required")
    if args.llm_cache_read is not None:
        if not args.llm_cache:
            p.error("--llm-cache-read needs --llm-cache")
        args.llm_cache_read = [n.strip() for n in args.llm_cache_read.split(",") if n.strip()]
        unknown = set(args.llm_cache_read) - set(LLM_MODELS)
        if unknown or not args.llm_cache_read:
            p.error(f"--llm-cache-read: unknown nodes {sorted(unknown)}; choose from {sorted(LLM_MODELS)}")
    if args.limit is not None and args.limit < 1:
        p.error("--limit must be at least 1")
    if args.expect_evidence is not None and args.llm_cache_read is None:
        p.error("--expect-evidence needs --llm-cache with --llm-cache-read (the replayed nodes)")
    if args.llm_cache_require_hits and args.llm_cache_read is None:
        p.error("--llm-cache-require-hits needs --llm-cache with --llm-cache-read (the nodes that must hit)")
    if args.expect_decomposition is not None and "decomposer" not in (args.llm_cache_read or []):
        p.error("--expect-decomposition needs --llm-cache with --llm-cache-read including decomposer")
    if args.citation_rule != "listed" and args.rescore is None:
        p.error("--citation-rule applies to --rescore only (live runs score the listed citations)")
    try:
        verifier_policy()          # plan 4.7 step 2c: an invalid setting stops here, before any call or dry run
    except ValueError as exc:
        p.error(str(exc))
    return args


def _print_summary(s: dict) -> None:
    o = s["outcomes"]
    print(f"Questions: {s['questions']}  answered {o['answered']}  withdrawn {o.get('withdrawn', 0)}"
          f"  synthesis failed {o['synthesis_failed']}  no evidence {o['no_evidence']}  agent errors {o['agent_error']}")
    print(f"Citation recall (all):     {s['citation_recall_all']}")
    print(f"Citation precision (all):  {s['citation_precision_all']}")
    print(f"Citation precision (citing answers, n={s['citing_answers']}): {s['citation_precision_citing']}")
    print(f"Papers cited per citing answer: {s['papers_cited_per_citing_answer']} "
          f"(gold per question {s['gold_papers_per_question']})")
    if "citation_rule" in s:
        print(f"Citation rule: {s['citation_rule']}  listed but not in the text: {s['listed_not_inline']}"
              f"  in the text but not listed: {s['inline_not_listed']}")
    print(f"Verifier, answered: {s['verification_answered']}  unanswered: {s['verification_unanswered']}")
    print(f"Iterations used: {s['iterations_used']}")
    if "critic" in s:
        c = s["critic"]
        print(f"Critic: round 1 sufficient {c['round1_sufficient']} of {c['round1_sub_questions']} sub-questions; "
              f"rounds per question {c['rounds_per_question']}; at most 1 repeat round: "
              f"{c['questions_with_at_most_1_repeat_round']} of {c['questions']}; incomplete rounds {c['incomplete_rounds']}")
    print(f"Degraded runs: {s['degraded_runs']}  by node: {s['degraded_by_node']}")
    if "verifier" in s:
        v = s["verifier"]
        print(f"Verifier: claims {v.get('claims', 0)} (complete {v.get('claims_complete', 0)}, unchecked citations "
              f"{v.get('unchecked_citations', 0)}); kept {v.get('kept', 0)}, IDs removed {v.get('ids_removed', 0)}, "
              f"marked {v.get('marked', 0)}, dropped {v.get('dropped', 0)}, withdrawn {v['withdrawn']}; papers removed "
              f"gold {v['papers_removed_gold']} / other {v['papers_removed_not_gold']}")
        print(f"  inline draft {v['draft_inline']}\n  inline final {v['final_inline']}")
    if "writer_gate" in s:
        print(f"Writer gate: {s['writer_gate']}")
    if "llm" in s:
        l = s["llm"]
        print(f"LLM: {l['calls']} calls ({l['provider_calls']} to OpenRouter, {l['cache_hits']} cache hits, "
              f"{l['surfaced_errors']} surfaced errors, {l['surfaced_429']} of them 429), cost ${l['cost_usd']:.4f}, saved by cache ${l['cost_saved_usd']:.4f}")
        print(f"finish_reason per node: {l['finish_reasons']}")
        print(f"cache per node: {l['cache_by_node']}")


def main(argv=None, hooks=None) -> int:
    """`hooks` replaces the agent, the corpus and the run description in tests."""
    args = parse_args(argv)
    hooks = hooks or {}

    if args.compare is not None:
        new, old = (json.loads(Path(f).read_text(encoding="utf-8")) for f in args.compare)
        diffs = compare_reports(new, old)
        for name, rep in (("new", new), ("old", old)):
            l = rep["summary"].get("llm", {})
            print(f"{name}: {len(rep['questions'])} questions, {l.get('calls')} LLM calls, "
                  f"{l.get('cache_hits')} cache hits, {l.get('provider_calls')} to OpenRouter")
        print(f"{len(diffs)} difference(s)" + "".join(f"\n  {d}" for d in diffs))
        return 8 if diffs else 0

    if args.rescore is not None:
        scored = rescore(args.rescore, args.citation_rule)
        _print_summary(scored["summary"])
        if args.out:
            where, taken = publish(check_output(args.out), json.dumps(scored, indent=2))
            print(f"Saved to {where}")
            return 4 if taken else 0
        return 0

    try:
        questions, gold_meta = load_questions(args.gold)
    except GoldSetError as exc:
        print(f"gold set refused: {exc}", file=sys.stderr)
        return 2
    if args.limit:
        questions = questions[:args.limit]
        gold_meta["ids"] = [q["id"] for q in questions]

    # A comparable run must cover the reference's questions: checked before anything is paid for
    reference = None
    if args.expect_evidence is not None:
        reference = json.loads(Path(args.expect_evidence).read_text(encoding="utf-8"))
        if [q["id"] for q in questions] != reference_ids(reference):
            print(f"--expect-evidence: the selected questions {[q['id'] for q in questions]} are not the "
                  f"reference's {reference_ids(reference)}; nothing run", file=sys.stderr)
            return 9
    decomposition_reference = None
    if args.expect_decomposition is not None:
        decomposition_reference = json.loads(Path(args.expect_decomposition).read_text(encoding="utf-8"))
        if [q["id"] for q in questions] != reference_ids(decomposition_reference):
            print(f"--expect-decomposition: the selected questions {[q['id'] for q in questions]} are not the "
                  f"reference's {reference_ids(decomposition_reference)}; nothing run", file=sys.stderr)
            return 9

    os.environ["PAPERPILOT_INDEX"] = args.index        # the agent's retriever reads this (once)
    if args.synth_reasoning:
        os.environ["PAPERPILOT_SYNTH_REASONING"] = args.synth_reasoning   # read on every synthesizer call
    from src.agents import retriever_node

    now = datetime.now(timezone.utc)
    out = check_output(args.out or default_output(args.index, args.gold, now))
    db_path = hooks.get("db_path") or retriever_node.active_database()
    corpus_ids = hooks["corpus_ids"] if "corpus_ids" in hooks else corpus_ids_of(db_path)
    print(f"Index {args.index}: {len(corpus_ids)} papers in {_rel(db_path)}")
    print(f"Gold {args.gold}: {len(questions)} questions")

    if not args.paid and not args.llm_cache_replay:
        print(f"Dry run: nothing called. A paid run makes about {len(questions)} agent runs, "
              f"roughly ${len(questions) * EST_COST_PER_QUESTION:.2f} uncached "
              f"(at ${EST_COST_PER_QUESTION}/question, the November probe). Add --paid to run.")
        return 5

    from src import tracing
    from src.agents import llm_client

    if args.trace:
        tracing_on = tracing.init_tracing(enabled=True, exporter=args.trace)
    else:
        tracing_on = tracing.init_tracing()    # PAPERPILOT_TRACING decides
    collector = None
    if tracing_on:
        collector = SpanCollector()
        tracing.add_span_processor(collector)

    cache_path = args.llm_cache or args.llm_cache_write or args.llm_cache_replay
    if args.llm_cache_replay and not Path(args.llm_cache_replay).exists():
        print(f"replay: no cache file at {args.llm_cache_replay}", file=sys.stderr)
        return 6
    cache = llm_client.set_llm_cache(cache_path, write_only=bool(args.llm_cache_write),   # None: off
                                     read_nodes=args.llm_cache_read, replay=bool(args.llm_cache_replay),
                                     require_hits=args.llm_cache_require_hits)
    run_agent = hooks.get("run_agent")
    if run_agent is None:
        from src.agents.graph import run_agent as real_run_agent
        run_agent = real_run_agent
    if args.max_iterations is not None:
        base = run_agent
        run_agent = lambda q, run_id=None: base(q, max_iterations=args.max_iterations, run_id=run_id)  # noqa: E731

    run_id = uuid.uuid4().hex[:12]
    describe = hooks.get("describe_run")
    if describe is None:
        from eval.retrieval_eval import describe_run
        retriever = retriever_node.get_retriever()
        describe = lambda: describe_run(retriever, agent_retrieval(args.index)["first"]["top_k"])  # noqa: E731
    described = describe()
    # describe_run's top_k / top_k_dense / top_k_bm25 are the retriever's call defaults; the agent
    # passes its own budgets on every call (agent_retrieval). Kept, but labelled (review of Stage A).
    unused = {k: described.pop(k) for k in ("top_k", "top_k_dense", "top_k_bm25") if k in described}
    run = {
        "run_id": run_id,
        "created": now.isoformat(),
        **described,
        "retriever_call_defaults_not_used_by_agent": unused,
        "agent_retrieval": agent_retrieval(args.index),   # the budgets the agent uses (first pass, retry)
        "llm_models": dict(LLM_MODELS),
        "synthesizer": {"max_tokens": SYNTHESIZER_MAX_TOKENS, "retry_max_tokens": SYNTHESIZER_RETRY_MAX_TOKENS,
                        "reasoning": synthesizer_reasoning()},
        "verifier": {"policy": verifier_policy()},          # plan 4.7 step 2c: the edit policy used
        "llm_cache": ({"path": _rel(cache_path), "mode": cache.mode,
                       "read_nodes": sorted(cache.read_nodes) if cache.read_nodes is not None else None,
                       "entries_at_start": len(cache)} if cache is not None else None),
        "llm_sdk_max_retries": llm_client.sdk_max_retries(),   # 0 since 4.1: every try is in the ledger
        "llm_retry_policy": {"tries": llm_client.RETRY_TRIES, "base_wait_s": llm_client.RETRY_BASE_WAIT,
                             "max_wait_s": llm_client.RETRY_MAX_WAIT},
        "max_iterations": args.max_iterations,
        "tracing": args.trace or (TRACING_EXPORTER if collector else None),
    }

    partial = out.with_name(out.name + ".partial.jsonl")
    records, span_problems = [], {}
    mode = "" if cache is None else f" (cache {cache.mode})"
    print(f"Run {run_id}: {len(questions)} questions{mode}")
    stopped = None
    for i, item in enumerate(questions):
        print(f"\n[{i + 1}/{len(questions)}] {item['id']}: {item['question'][:70]}")
        try:
            record = evaluate_question(item, run_agent, llm_client.track_usage, corpus_ids, run_id)
        except llm_client.CacheMissInReplay as miss:
            if args.llm_cache_replay:
                print(f"\nReplay stopped at {item['id']}, before any paid call: {miss}", file=sys.stderr)
                print(f"{len(records)} question(s) replayed before it; no report written.", file=sys.stderr)
                partial.unlink(missing_ok=True)
            else:
                # Required hits: this request was not paid for, but earlier questions' calls may have been
                print(f"\nStopped at {item['id']} before paying for that request: {miss}", file=sys.stderr)
                print(f"{len(records)} question(s) ran before it (their live calls were paid); no report written; "
                      f"their records are kept in {_rel(partial)}.", file=sys.stderr)
            return 6
        if collector is not None:
            problems = check_question_spans(collector.take(), record["llm"]["calls"])
            record["span_problems"] = problems
            if problems:
                span_problems[item["id"]] = problems
        records.append(record)
        with open(partial, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        p = record["citation_precision"]
        print(f"  {record['outcome']} | verifier {record['verification_status']} | recall {record['citation_recall']:.2f}"
              f" | precision {'-' if p is None else f'{p:.2f}'} | ${record['llm']['cost_usd']:.4f}"
              f" ({record['llm']['cache_hits']} cache hits)")
        fatal = [c for c in record["llm_calls"] if c.get("fatal")]
        if fatal:
            stopped = f"fatal provider error at {item['id']}: {fatal[0]['error']}"
            print(f"\nStopping: {stopped}", file=sys.stderr)
            break
        if args.pause and i + 1 < len(questions):
            time.sleep(args.pause)

    summary = summarize(records)
    comparability = None
    if reference is not None:
        comparability = evidence_check(records, reference, cache.read_nodes if cache is not None else None)
        comparability["reference"] = _rel(args.expect_evidence)
    decomposition = None
    if decomposition_reference is not None:
        decomposition = decomposition_check(records, decomposition_reference)
        decomposition["reference"] = _rel(args.expect_decomposition)
    report = {"kind": "agent_eval", "gold": gold_meta, "run": run, "summary": summary,
              "span_problems": span_problems, "stopped": stopped, "comparability": comparability,
              "decomposition": decomposition, "questions": records}
    where, taken = publish(out, json.dumps(report, indent=2))
    partial.unlink(missing_ok=True)
    print()
    _print_summary(summary)
    print(f"\nReport: {where}")
    if stopped:
        return 7
    if span_problems:
        print(f"Span problems on {len(span_problems)} question(s): {span_problems}", file=sys.stderr)
        return 3
    if comparability is not None:
        print(f"Comparability with {comparability['reference']}: {comparability}")
        if not comparability["comparable"]:
            print("NOT COMPARABLE: this run does not count", file=sys.stderr)
            return 9
    if decomposition is not None:
        print(f"Decomposition check against {decomposition['reference']}: {decomposition}")
        if not decomposition["counts"]:
            print("DECOMPOSITION DIFFERS: this run does not count", file=sys.stderr)
            return 9
    return 4 if taken else 0


def console_never_fails(streams=None) -> None:
    """
    Make the run's printed output UTF-8 that never raises on a character (backslash escapes
    instead). Run as a script only, not from main(), so tests keep their own capture. Without it,
    Windows Python writes redirected output in cp1252, and a progress line with "→" or a
    sub-question with a Greek letter raises inside a node (Checkpoint 4, attempt 1, where it was
    worked around with PYTHONUTF8=1).
    """
    for stream in streams if streams is not None else (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (AttributeError, ValueError, OSError):   # not a reconfigurable text stream
            pass


if __name__ == "__main__":
    console_never_fails()
    sys.exit(main())
