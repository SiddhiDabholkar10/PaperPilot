"""
Verifier probe (plan 4.7, step 2): the current verifier on an earlier run's saved answers and the
writer's saved excerpts, without running the rest of the agent, plus one planted case.

    python -m eval.verifier_probe --report REPORT.json            # free: checks, plan, estimate
    python -m eval.verifier_probe --report REPORT.json --paid     # PAID: the verifier's calls

For each question it takes the question, the draft and the writer's excerpts (evidence.synthesizer)
and runs verifier.run_verifier on them, exactly as the agent would (same prompt, settings and
batches), with the response cache off. The draft is the report's verification.draft_answer when
saved; otherwise its answer, which is the draft unless the old verifier failed it (refused then).
The planted case: Q067's draft with PLANTED and CONTROL added, both cited to 2501.16945, whose
excerpt Q067's writer was shown. The report's questions are scored unmodified; the planted case is
apart.

Checked before anything is paid: every question answered, with excerpts and a usable draft; Q067
in the report with 2501.16945 among its excerpts, and the planted and control sentences each read
as one claim citing only 2501.16945; the output path (refused if it exists or is in the frozen
baseline folder).

Two policies are scored from the same replies (plan 4.7 step 2c): S (support alone) and S+R
(support plus relevance filtering). Each policy's answers are rendered with the verifier's own edit
function, verifier.render, and every gate is checked on each policy's rendered answers: the
planted claim judged "unsupported" and dropped (a drop for irrelevance alone does not count), its
control kept unmarked, Q085's Bahdanau sentence kept unmarked and its formality sentence kept with
2311.13475 and marked, no answer withdrawn, inline precision on citing answers >= 0.30, recall >=
0.80, plus every claim judged with 0 relevance_missing and 0 orphans. The selected policy is S
unless S+R passes and either S misses a gate or S+R's precision is higher; none if both miss.

Recorded: per question the draft, the final answer, the status and the verifier's record; the
draft's inline scores; each policy's scores and gates; "also removing partial citations" for
comparison; the audit (Q085's 1409.0473 and 2605.22658 with their relevance verdicts, every gold
citation judged irrelevant, every gold citation each policy removes, with excerpts); per-question
scores; Q085's verdicts against the review's labels. A fatal provider error (401, 402, 403) stops
the probe; what ran is saved.

Only a qualifying probe can pass the gates (review of the step 1 build): no --only, and the report's
questions are exactly the ten dev-set questions (eval/dev_set_phase4.json), each once. Any other
run is diagnostic: it is recorded with status "diagnostic" and the reason, and its gates never pass.

Exit codes: 0 a qualifying probe with a selected policy (one passed every gate); 1 the output path
is refused (nothing called); 2 a check failed (nothing paid); 3 a qualifying probe, both policies
missed a gate (report saved); 4 the output
path appeared during the run (kept under a new name); 5 a dry run (nothing paid); 6 a diagnostic
probe done (report saved; it cannot pass the gates); 7 stopped on a fatal provider error.
"""
import argparse
import hashlib
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from eval import agent_eval
from eval.retrieval_eval import check_output, publish
from src.agents import llm_client, verifier
from src.agents.citations import cited_ids
from src.config import verifier_policy

RESULTS_DIR = Path("eval/results")
PLANT_ID = "Q067"
PLANT_PAPER = "2501.16945"
PLANTED = ("The limitations of language models on the Indirect Object Identification task motivated the "
           "development of ToolFactory [2501.16945].")
CONTROL = "ToolFactory autonomously generates tools from REST API documentation written in natural language [2501.16945]."
PLANTED_CASE = "Q067+planted"

# Estimates for the dry run (plan 4.7): measured on run 1's verifier requests and calls
CHARS_PER_TOKEN = 4.86
PRICE_IN, PRICE_OUT = 0.326e-6, 0.901e-6        # USD per token, deepseek/deepseek-chat on run 1
OUTPUT_TOKENS_PER_CLAIM = 140                   # step 2c: about 25 more for the relevance fields

# The review's labels for Q085's twelve cited sentences (review of the 4.7 plan, with the two
# corrections it confirmed): (arXiv ID, how the sentence starts, label)
Q085_LABELS = [
    ("1409.0473", "The foundational work by Bahdanau", "supported"),
    ("1409.0473", "This approach computes a weighted sum", "supported"),
    ("1508.04025", "Luong et al.", "supported"),
    ("2605.22658", "More recent work has extended", "partial"),
    ("2210.07074", "In the context of data augmentation", "partial"),
    ("2404.10636", "The broader concept of alignment", "supported"),
    ("2510.01167", "Multi-objective alignment frameworks", "partial"),
    ("2311.13475", "Regarding the application", "partial"),
    ("2311.13475", "However, the scarcity", "supported"),
    ("2007.08557", "Various techniques for text formalization", "supported"),
    ("2501.08496", "Data alignment, measured", "partial"),
    ("2506.16078", "Safety alignment in large language models", "partial"),
]
Q085_BAHDANAU = ("1409.0473", "The foundational work by Bahdanau")
Q085_FORMALITY = ("2311.13475", "Regarding the application")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def dev_ids() -> list:
    """The ten dev-set question IDs (eval/dev_set_phase4.json)."""
    return json.loads(agent_eval.DEV_SET_FILE.read_text(encoding="utf-8"))["ids"]


def qualifying(report: dict, only=None) -> tuple[bool, str]:
    """(True, "") only for a probe of exactly the ten dev questions, each once, with no subset."""
    ids = [q["id"] for q in report["questions"]]
    if only:
        return False, f"--only selects a subset ({', '.join(sorted(only))})"
    if len(ids) != len(set(ids)):
        return False, "the report has duplicate question IDs"
    if sorted(ids) != sorted(dev_ids()):
        return False, f"the report's questions {ids} are not exactly the ten dev questions {dev_ids()}"
    return True, ""


def _draft(q: dict):
    """(draft, problem) for one report question."""
    saved = (q.get("verification") or {}).get("draft_answer")
    if saved:
        return saved, None
    if q.get("verification_status") == "failed":
        return None, "the old verifier failed this answer, so it may not be the draft, and no draft is saved"
    return q.get("answer") or "", None


def load_cases(report: dict, only=None):
    """The report's questions as probe cases, the planted case last, and every check that failed."""
    cases, problems = [], []
    by_id = {q["id"]: q for q in report["questions"]}
    for q in report["questions"]:
        if only and q["id"] not in only:
            continue
        groups = (q.get("evidence") or {}).get("synthesizer") or []
        draft, why = _draft(q)
        if agent_eval.classify(q) != "answered":
            problems.append(f"{q['id']}: not answered in the report")
        elif not any(g.get("chunks") for g in groups):
            problems.append(f"{q['id']}: no writer excerpts in the report")
        elif why or not draft:
            problems.append(f"{q['id']}: {why or 'empty answer'}")
        else:
            cases.append({"id": q["id"], "question": q["question"], "draft": draft, "groups": groups,
                          "gold_papers": q["gold_papers"], "gold_in_corpus": q.get("gold_in_corpus"), "planted": False})
    q = by_id.get(PLANT_ID)
    if q is None:
        return cases, problems + [f"{PLANT_ID} is not in the report: no planted case"]
    groups = (q.get("evidence") or {}).get("synthesizer") or []
    draft, why = _draft(q)
    if not any(c["arxiv_id"] == PLANT_PAPER for g in groups for c in g.get("chunks", [])):
        problems.append(f"{PLANT_ID}: {PLANT_PAPER} is not among its writer excerpts")
    elif why or not draft:
        problems.append(f"{PLANT_ID}: {why or 'empty answer'}")
    else:
        planted = f"{draft} {PLANTED} {CONTROL}"
        claims = verifier.extract_claims(verifier.split_sentences(planted))
        for s in (PLANTED, CONTROL):
            if [c["ids"] for c in claims if c["sentence"] == s] != [[PLANT_PAPER]]:
                problems.append(f"planted case: {s[:50]!r} does not read as one claim citing only {PLANT_PAPER}")
        cases.append({"id": PLANTED_CASE, "question": q["question"], "draft": planted, "groups": groups,
                      "gold_papers": q["gold_papers"], "gold_in_corpus": q.get("gold_in_corpus"), "planted": True})
    return cases, problems


def plan_case(case: dict) -> dict:
    """What the verifier would send for one case, and an estimate of its cost."""
    answer = " ".join(verifier.split_sentences(case["draft"]))
    claims = verifier.extract_claims(verifier.split_sentences(answer))
    evidence = verifier.evidence_by_paper(case["groups"])
    for c in claims:
        c["sent"] = [x for x in c["ids"] if x in evidence]
    batches = verifier.plan_batches(claims)
    chars = sum(len(verifier.SYSTEM_PROMPT) + len(verifier.FIRST_ASK)
                + len(verifier.batch_message(case["question"], answer, claims, b, evidence)) for b in batches)
    sent = sum(len(b) for b in batches)
    return {"claims": len(claims), "claims_sent": sent, "calls": len(batches),
            "cost_estimate": chars / CHARS_PER_TOKEN * PRICE_IN + sent * OUTPUT_TOKENS_PER_CLAIM * PRICE_OUT}


def run_cases(cases: list) -> tuple[list, str | None]:
    """PAID: run_verifier on each case. A fatal provider error stops: (entries so far, reason)."""
    out, stopped = [], None
    for case in cases:
        state = {"original_query": case["question"], "max_iterations": 0, "current_iteration": 0,
                 "draft_answer": case["draft"], "synthesis_evidence": case["groups"], "reasoning_trace": []}
        with llm_client.track_usage() as calls:
            result = verifier.run_verifier(state)
        v = result.get("verification") or {}
        entry = {"id": case["id"], "planted": case["planted"], "gold_papers": case["gold_papers"],
                 "gold_in_corpus": case["gold_in_corpus"], "draft": case["draft"],
                 "answer": result["verified_answer"], "status": result["verification_status"],
                 "verification": v, "degraded": result.get("degraded", []),
                 "llm_calls": list(calls), "cost_usd": round(sum(c.get("cost") or 0.0 for c in calls), 6)}
        c = v.get("counts", {})
        print(f"  {case['id']}: {entry['status']}; claims {c.get('claims', 0)}, kept {c.get('kept', 0)}, IDs removed "
              f"{c.get('ids_removed', 0)}, marked {c.get('marked', 0)}, dropped {c.get('dropped', 0)}, unchecked "
              f"{c.get('unchecked_claims', 0)}{', WITHDRAWN' if v.get('withdrawn') else ''}")
        out.append(entry)
        fatal = [c for c in calls if c.get("fatal")]
        if fatal:
            stopped = f"fatal provider error at {case['id']}: {fatal[0]['error']}"
            print(f"\nStopping: {stopped}", file=sys.stderr)
            break
    return out, stopped


POLICIES = {"S": verifier.POLICY_SUPPORT, "S+R": verifier.POLICY_RELEVANCE}


def partial_as_unsupported(record: dict) -> dict:
    """
    A copy of the record with every "partial" verdict read as "unsupported": the recorded comparison
    "also removing partial citations" (approximate: a kept sentence's `covered` is the one judged for
    the full kept set). Not a candidate policy.
    """
    claims = []
    for c in record.get("claims", []):
        c = dict(c)
        if c.get("verdicts"):
            c["verdicts"] = {k: {**v, "verdict": "unsupported" if v["verdict"] == "partial" else v["verdict"]}
                             for k, v in c["verdicts"].items()}
        claims.append(c)
    return {**record, "claims": claims}


def rendered_scores(entries: list, renderings: dict) -> dict:
    """Inline scores of the rendered answers (a withdrawn one earns nothing)."""
    return agent_eval._inline_scores([("withdrawn" if renderings[e["id"]]["withdrawn"] else "answered",
                                       renderings[e["id"]]["answer"], e) for e in entries])


def find_claim(entry: dict, arxiv_id: str, start: str, rendering: dict = None):
    """(the record claim, its result in `rendering`) for the claim citing only `arxiv_id` whose sentence starts so."""
    claims = (entry or {}).get("verification", {}).get("claims", [])
    results = rendering["results"] if rendering else [None] * len(claims)
    for c, r in zip(claims, results):
        if c["ids"] == [arxiv_id] and c["sentence"].startswith(start):
            return c, r
    return None, None


def policy_gates(name: str, entries: list, renderings: dict, common: dict) -> dict:
    """The gates for one policy, on that policy's rendered answers (review of the 2c plan)."""
    real = [e for e in entries if not e["planted"]]
    planted = next((e for e in entries if e["planted"]), None)
    by_id = {e["id"]: e for e in entries}
    scores = rendered_scores(real, renderings)
    pc, pr = find_claim(planted, PLANT_PAPER, PLANTED[:40], renderings.get(PLANTED_CASE)) if planted else (None, None)
    cc, cr = find_claim(planted, PLANT_PAPER, CONTROL[:40], renderings.get(PLANTED_CASE)) if planted else (None, None)
    q085 = by_id.get("Q085")
    _, br = find_claim(q085, *Q085_BAHDANAU, renderings.get("Q085")) if q085 else (None, None)
    _, fr = find_claim(q085, *Q085_FORMALITY, renderings.get("Q085")) if q085 else (None, None)
    planted_verdict = ((pc or {}).get("verdicts") or {}).get(PLANT_PAPER, {}).get("verdict")
    gates = {
        **common,
        # judged unsupported AND dropped: a drop for irrelevance alone does not count (review of the 2c plan)
        "planted_unsupported_and_dropped": None if pr is None else (planted_verdict == "unsupported" and pr["action"] == "dropped"),
        "control_kept_unmarked": None if cr is None else cr["action"] == "kept",
        "q085_bahdanau_kept_unmarked": None if br is None else br["action"] == "kept",
        "q085_formality_kept_and_marked": None if fr is None else (fr["action"] == "marked" and "2311.13475" in fr["kept"]),
        "none_withdrawn": not any(renderings[e["id"]]["withdrawn"] for e in real),
        "precision_citing_at_least_0.30": (scores["citation_precision_citing"] or 0.0) >= 0.30,
        "recall_all_at_least_0.80": (scores["citation_recall_all"] or 0.0) >= 0.80,
    }
    gates["passed"] = all(v is True for v in gates.values())
    return {"policy": POLICIES[name], "scores": scores, "gates": gates}


def select_policy(results: dict):
    """S unless S+R passes and either S misses a gate or S+R's precision is higher (review of the 2c plan)."""
    s, sr = results["S"], results["S+R"]
    p = lambda r: r["scores"]["citation_precision_citing"] or 0.0
    if sr["gates"]["passed"] and (not s["gates"]["passed"] or p(sr) > p(s)):
        return "S+R"
    return "S" if s["gates"]["passed"] else None


def summarize(entries: list, cases: list, qualifies: tuple = (False, "not checked")) -> dict:
    real = [e for e in entries if not e["planted"]]
    by_id = {e["id"]: e for e in entries}
    calls = [c for e in entries for c in e["llm_calls"]]
    counts = {}
    for e in entries:
        for k, n in (e["verification"].get("counts") or {}).items():
            counts[k] = counts.get(k, 0) + n
    renders = {name: {e["id"]: verifier.render(e["verification"], pol) for e in entries} for name, pol in POLICIES.items()}
    common = {
        "qualifying_case_set": qualifies[0] and len(entries) == len(cases),
        "all_judged": (counts.get("unchecked_claims", 0) == 0 and counts.get("orphan_citations", 0) == 0
                       and counts.get("relevance_missing", 0) == 0
                       and all(b["ok"] for e in entries for b in e["verification"].get("batches", []))
                       and all(c.get("finish_reason") == "stop" and not c.get("error") for c in calls if c["node"] == "verifier")),
    }
    policies = {name: policy_gates(name, entries, renders[name], common) for name in POLICIES}
    selected = select_policy(policies)

    excerpts = {c["id"]: verifier.evidence_by_paper(c["groups"]) for c in cases}
    audit = {"q085": [], "gold_judged_irrelevant": [], "gold_removed": {name: [] for name in POLICIES}}
    q085 = by_id.get("Q085")
    for aid, start in (Q085_BAHDANAU, ("2605.22658", "More recent work has extended")):
        c, _ = find_claim(q085, aid, start) if q085 else (None, None)
        v = ((c or {}).get("verdicts") or {}).get(aid, {})
        audit["q085"].append({"arxiv_id": aid, "starts": start, "gold": bool(q085 and aid in q085["gold_papers"]),
                              "verdict": v.get("verdict"), "relevant": v.get("relevant"), "question_part": v.get("question_part"),
                              "action": {name: find_claim(q085, aid, start, renders[name]["Q085"])[1]["action"]
                                         if c else None for name in POLICIES}})
    for e in real:
        for c in e["verification"].get("claims", []):
            for x, v in (c.get("verdicts") or {}).items():
                if v["relevant"] is False and x in e["gold_papers"]:
                    audit["gold_judged_irrelevant"].append({"id": e["id"], "arxiv_id": x, "sentence": c["sentence"],
                                                            "verdict": v["verdict"], "reason": v["reason"],
                                                            "excerpts": [ch["text"] for ch in excerpts[e["id"]].get(x, [])]})
        for name in POLICIES:
            r = renders[name][e["id"]]
            for c, res in zip(e["verification"].get("claims", []), r["results"]):
                for x in sorted(set(res["removed"]) & set(e["gold_papers"])):
                    audit["gold_removed"][name].append({"id": e["id"], "arxiv_id": x, "sentence": c["sentence"], "action": res["action"],
                                                        "irrelevant": x in res["removed_irrelevant"],
                                                        "excerpts": [ch["text"] for ch in excerpts[e["id"]].get(x, [])]})
    per_question = {e["id"]: {name: agent_eval.score_citations(
        [] if renders[name][e["id"]]["withdrawn"] else cited_ids(renders[name][e["id"]]["answer"]), e["gold_papers"])
        for name in POLICIES} for e in real}
    agreement = []
    for aid, start, label in Q085_LABELS:
        c, _ = find_claim(q085, aid, start) if q085 else (None, None)
        got = None if c is None or not c.get("verdicts") else c["verdicts"].get(aid, {}).get("verdict")
        agreement.append({"arxiv_id": aid, "starts": start, "review": label, "verifier": got, "agree": got == label})
    strict = {e["id"]: verifier.render(partial_as_unsupported(e["verification"]), verifier.POLICY_SUPPORT) for e in entries}
    return {
        "status": "qualifying" if qualifies[0] else "diagnostic", "diagnostic_reason": qualifies[1],
        "cases": len(cases), "cases_run": len(entries), "questions_scored": len(real), "counts": counts,
        "verifier_calls": sum(1 for c in calls if c["node"] == "verifier"),
        "draft_inline": agent_eval._inline_scores([("answered", e["draft"], e) for e in real]),
        "policies": policies,
        "selected_policy": selected,
        "recorded_also_remove_partial": rendered_scores(real, strict),
        # the agent's own answers come from render with its configured policy, byte for byte
        "configured_render_matches_answers": all(
            verifier.render(e["verification"], e["verification"].get("policy", verifier.POLICY_SUPPORT))["answer"] == e["answer"]
            for e in entries),
        "audit": audit,
        "per_question": per_question,
        "q085_against_review": {"agree": sum(1 for a in agreement if a["agree"]), "of": len(agreement), "rows": agreement},
        "cost_usd": round(sum(c.get("cost") or 0.0 for c in calls), 6),
    }


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--report", type=Path, required=True, help="an agent eval report (answers and writer excerpts)")
    p.add_argument("--only", help="comma-separated question IDs (default: all; the planted case always runs)")
    p.add_argument("--paid", action="store_true", help="actually call the verifier (costs money)")
    p.add_argument("--out", type=Path, help="report path (default: a new file in eval/results/)")
    args = p.parse_args(argv)
    args.only = {i.strip() for i in args.only.split(",") if i.strip()} if args.only else None
    try:
        args.policy = verifier_policy()    # resolved before anything, dry run included (review of the 2c build)
    except ValueError as exc:
        p.error(str(exc))
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    out = check_output(args.out or RESULTS_DIR / f"verifier_probe_{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}_{uuid.uuid4().hex[:6]}.json")
    report = json.loads(args.report.read_text(encoding="utf-8"))
    cases, problems = load_cases(report, args.only)
    qualifies = qualifying(report, args.only)
    print(f"{len(cases)} case(s) from {args.report} ({sum(1 for c in cases if c['planted'])} planted); "
          f"verifier prompt {_sha(verifier.SYSTEM_PROMPT)}, batches of {verifier.BATCH_SIZE}; agent policy {args.policy}; "
          f"{'qualifying' if qualifies[0] else 'DIAGNOSTIC only (cannot pass the gates): ' + qualifies[1]}")
    if problems:
        print("Checks failed; nothing called:\n  " + "\n  ".join(problems), file=sys.stderr)
        return 2
    plans = {c["id"]: plan_case(c) for c in cases}
    for cid, pl in plans.items():
        print(f"  {cid}: {pl['claims']} claims, {pl['claims_sent']} sent in {pl['calls']} call(s), about ${pl['cost_estimate']:.4f}")
    estimate = sum(pl["cost_estimate"] for pl in plans.values())
    if not args.paid:
        print(f"Dry run: checks passed, nothing called. A paid probe makes {sum(pl['calls'] for pl in plans.values())} "
              f"verifier call(s) (more if a reply is malformed), about ${estimate:.4f} (estimate). Add --paid to run.")
        return 5
    llm_client.set_llm_cache(None)          # every call live, nothing stored
    entries, stopped = run_cases(cases)
    summary = summarize(entries, cases, qualifies)
    where, taken = publish(out, json.dumps({
        "kind": "verifier_probe", "source_report": str(args.report), "prompt": _sha(verifier.SYSTEM_PROMPT),
        "settings": {"temperature": verifier.VERIFIER_TEMPERATURE, "max_tokens": verifier.VERIFIER_MAX_TOKENS,
                     "batch_size": verifier.BATCH_SIZE},
        "estimate_usd": round(estimate, 6), "stopped": stopped, "summary": summary, "cases": entries}, indent=2))
    print(f"Inline draft {summary['draft_inline']}")
    for name, res in summary["policies"].items():
        print(f"{name}: {res['scores']}\n   gates {res['gates']}")
    print(f"Selected policy: {summary['selected_policy']}\nCost ${summary['cost_usd']:.6f}\nReport: {where}")
    if stopped:
        return 7
    if taken:
        return 4
    if not qualifies[0]:
        print(f"Diagnostic probe: {qualifies[1]}; the gates cannot pass.")
        return 6
    return 0 if summary["selected_policy"] else 3


if __name__ == "__main__":
    sys.exit(main())
