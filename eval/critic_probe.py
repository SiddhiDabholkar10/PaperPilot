"""
Critic probe (plan 4.5, review of Stage C step 2): the critic's current prompt on the exact
requests an earlier run's critic was sent, without running the rest of the agent.

    python -m eval.critic_probe --report REPORT.json --cache CACHE.sqlite            # free: checks, estimate
    python -m eval.critic_probe --report REPORT.json --cache CACHE.sqlite --paid     # PAID: one critic call per question
    ... --baseline PROBE.json                        # compared with an earlier probe's verdicts

For each question it takes one critic round (default: round 1): the report's request_key for that
round (critic_rounds), looked up in the run's cache, where every request is stored in full. A
request is fixed by its key, so the stored one is exactly what the critic was sent (the cache's
first-reply caveat concerns replies, not requests).

Checked before anything is paid, for every question: the round has a request; the stored request
hashes to its key; its sub-questions are the round's `judged` list, in order; its endpoint, model
and settings are the critic's current ones. The paid probe replaces only the system prompt with
the critic's current SYSTEM_PROMPT, sends each request live (the response cache is off), parses
and validates the reply with the critic's own functions, and compares the new verdicts with the
run's recorded ones. Flips count only explicit, valid new verdicts; sub-questions a reply leaves
without one (unjudged), whose call failed, or that were not sent after a stop are counted apart,
against all the round's sub-questions. A fatal provider error (401, 402, 403) stops the probe;
the entries so far and the reason are saved.

--baseline compares with an earlier probe's verdicts instead of the run's: a probe of the same
round's same requests that sent the stored message unchanged with the current system prompt
(its own request key is checked), every sub-question judged.

Exit codes: 0 done; 1 the output path is refused (exists, or the frozen baseline folder; nothing
called); 2 a check failed (nothing paid); 4 the output path appeared during the run (kept under a
new name); 5 a dry run (nothing paid); 7 stopped on a fatal provider error (report saved).
"""
import argparse
import hashlib
import json
import re
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from langchain_core.messages import HumanMessage, SystemMessage

from eval.retrieval_eval import check_output, publish
from src.agents import critic, llm_client

RESULTS_DIR = Path("eval/results")
SENT = re.compile(r"^\[(\d+)\] Sub-question: (.*)$", re.M)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def load_requests(report: dict, cache_path, round_no: int = 1, only=None):
    """Per question, round `round_no`'s stored critic request, and every check that failed."""
    conn = sqlite3.connect(f"file:{Path(cache_path).as_posix()}?mode=ro", uri=True)
    items, problems = [], []
    for q in report["questions"]:
        if only and q["id"] not in only:
            continue
        rounds = q.get("critic_rounds") or []
        if len(rounds) < round_no:
            problems.append(f"{q['id']}: no critic round {round_no} in the report")
            continue
        rnd = rounds[round_no - 1]
        key = rnd.get("request_key")
        if not key:
            problems.append(f"{q['id']}: round {round_no} sent no request whose reply was used (all carried, or a fallback)")
            continue
        row = conn.execute("SELECT request FROM responses WHERE key = ?", (key,)).fetchone()
        if row is None:
            problems.append(f"{q['id']}: request {key[:12]} is not in the cache")
            continue
        request = json.loads(row[0])
        if llm_client.request_fingerprint(request) != key:
            problems.append(f"{q['id']}: the stored request does not hash to its key {key[:12]}")
            continue
        system, user = request["messages"][0]["content"], request["messages"][-1]["content"]
        sent = [text for _, text in SENT.findall(user)]
        if sent != rnd.get("judged"):
            problems.append(f"{q['id']}: the request's sub-questions {sent} are not the round's judged list {rnd.get('judged')}")
            continue
        items.append({"id": q["id"], "round": rnd, "request": request, "system": system, "user": user, "sent": sent,
                      "old": {sq: rnd["per_question_results"][sq]["decision"] for sq in sent},
                      "cost": sum(c.get("cost") or 0.0 for c in q.get("llm_calls", []) if c.get("request_key") == key)})
    return items, problems


def apply_baseline(items: list, baseline: dict, round_no: int) -> list:
    """
    Compare with an earlier probe's verdicts instead of the run's: the baseline must be a probe
    of the same round's same requests that sent the stored message unchanged with today's system
    prompt, every sub-question judged.
    """
    problems = []
    if baseline.get("kind") != "critic_probe" or baseline.get("round") != round_no:
        return [f"the baseline is not a critic probe of round {round_no}"]
    if baseline.get("prompt_new") != _sha(critic.SYSTEM_PROMPT):
        return [f"the baseline used prompt {baseline.get('prompt_new')}, not the current {_sha(critic.SYSTEM_PROMPT)}"]
    by_id = {e["id"]: e for e in baseline.get("questions", [])}
    llm = llm_client.get_llm("critic", temperature=critic.CRITIC_TEMPERATURE, max_tokens=critic.CRITIC_MAX_TOKENS)
    for it in items:
        e = by_id.get(it["id"])
        # What the baseline must have sent: today's system prompt on the stored message, nothing
        # added (review of the context change: a probe that changed the message shares the source key)
        expected = llm_client.request_fingerprint(
            llm.request([SystemMessage(content=critic.SYSTEM_PROMPT), HumanMessage(content=it["user"])]))
        if e is None or e.get("request_key_old") != it["round"]["request_key"] or e.get("sent") != it["sent"]:
            problems.append(f"{it['id']}: the baseline did not probe this request")
        elif e.get("request_key_new") != expected:
            problems.append(f"{it['id']}: the baseline did not send the stored message unchanged with the current prompt")
        elif set(e.get("new", {})) != set(it["sent"]):
            problems.append(f"{it['id']}: the baseline has no explicit verdict for every sub-question")
        else:
            it["old"] = {sq: e["new"][sq]["decision"] for sq in it["sent"]}
    return problems


def settings_problems(items: list) -> list:
    """Requests whose endpoint, model or settings differ from the critic's current ones."""
    llm = llm_client.get_llm("critic", temperature=critic.CRITIC_TEMPERATURE, max_tokens=critic.CRITIC_MAX_TOKENS)
    problems = []
    for it in items:
        now = llm.request([SystemMessage(content=critic.SYSTEM_PROMPT), HumanMessage(content=it["user"])])
        for field in ("v", "base_url", "model", "settings"):
            if it["request"].get(field) != now.get(field):
                problems.append(f"{it['id']}: {field} {it['request'].get(field)!r} differs from the critic's current {now.get(field)!r}")
    return problems


def probe(items: list) -> tuple[list, str | None]:
    """
    PAID: the current critic prompt on each stored request; the new verdicts beside the old.
    `new` holds only the verdicts the reply states explicitly and validly; the sub-questions it
    leaves without one are listed in `unjudged` (the critic would default them to insufficient,
    which must not read as the rule's doing). As in the agent eval, a fatal provider error (401,
    402, 403) stops the probe: returns (the entries so far, the stop reason).
    """
    llm = llm_client.get_llm("critic", temperature=critic.CRITIC_TEMPERATURE, max_tokens=critic.CRITIC_MAX_TOKENS)
    out, stopped = [], None
    for it in items:
        messages = [SystemMessage(content=critic.SYSTEM_PROMPT), HumanMessage(content=it["user"])]
        old = it["old"]
        entry = {"id": it["id"], "round": it["round"]["round"], "sent": it["sent"], "old": old,
                 "request_key_old": it["round"]["request_key"],
                 "request_key_new": llm_client.request_fingerprint(llm.request(messages))}
        with llm_client.track_usage() as calls:
            try:
                raw = llm.invoke(messages).content.strip()
                parsed = critic._parse_critic_response(raw)
                result = critic._validate_critic_output(parsed, it["sent"])
                unjudged = {it["sent"][i] for i in critic._unjudged(parsed, it["sent"])}
                entry["new"] = {sq: {"decision": r.decision, "reason": r.reason, "missing_evidence": r.missing_evidence}
                                for sq, r in result.results.items() if sq not in unjudged}
                entry["unjudged"] = [sq for sq in it["sent"] if sq in unjudged]
            except Exception as exc:  # noqa: BLE001 - recorded; only a fatal error stops the probe
                entry["error"] = f"{type(exc).__name__}: {exc}"[:300]
        entry["llm_calls"] = list(calls)
        entry["cost_usd"] = round(sum(c.get("cost") or 0.0 for c in calls), 6)
        new = entry.get("new", {})
        print(f"  {it['id']}: " + "; ".join(
            f"{sq[:40]}: {old[sq]} -> {new[sq]['decision'] if sq in new else 'error' if 'error' in entry else 'unjudged'}"
            for sq in it["sent"]))
        out.append(entry)
        fatal = [c for c in calls if c.get("fatal")]
        if fatal:
            stopped = f"fatal provider error at {it['id']}: {fatal[0]['error']}"
            print(f"\nStopping: {stopped}", file=sys.stderr)
            break
    return out, stopped


def summarize(entries: list, items: list) -> dict:
    """
    Counted against every sub-question the probe was to send (the original round's), each in
    exactly one of: judged (an explicit, valid new verdict), unjudged (a reply without one),
    failed (no usable reply) or not_sent (after a stop). Flips count judged ones only.
    """
    done = {e["id"]: e for e in entries}
    total = [(it["id"], sq, it["old"][sq]) for it in items for sq in it["sent"]]
    pairs = [(o, done[q]["new"][sq]["decision"]) for q, sq, o in total if q in done and sq in done[q].get("new", {})]
    return {
        "questions": len(items),
        "questions_sent": len(entries),
        "errors": sum(1 for e in entries if "error" in e),
        "sub_questions": len(total),
        "judged": len(pairs),
        "unjudged": sum(len(e.get("unjudged", [])) for e in entries),
        "failed": sum(len(e["sent"]) for e in entries if "error" in e),
        "not_sent": sum(1 for q, _, _ in total if q not in done),
        "sufficient_old": sum(1 for _, _, o in total if o == "sufficient"),
        "sufficient_old_judged": sum(1 for o, _ in pairs if o == "sufficient"),
        "sufficient_new": sum(1 for _, n in pairs if n == "sufficient"),
        "sufficient_to_insufficient": sum(1 for o, n in pairs if o == "sufficient" and n == "insufficient"),
        "insufficient_to_sufficient": sum(1 for o, n in pairs if o == "insufficient" and n == "sufficient"),
        "cost_usd": round(sum(c.get("cost") or 0.0 for e in entries for c in e.get("llm_calls", [])), 6),
    }


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--report", type=Path, required=True, help="an agent eval report with critic_rounds")
    p.add_argument("--cache", type=Path, required=True, help="that run's LLM cache (holds its critic requests)")
    p.add_argument("--round", type=int, default=1, help="which critic round to probe (default 1)")
    p.add_argument("--only", help="comma-separated question IDs (default: all)")
    p.add_argument("--paid", action="store_true", help="actually call the critic (costs money)")
    p.add_argument("--out", type=Path, help="report path (default: a new file in eval/results/)")
    p.add_argument("--baseline", type=Path,
                   help="an earlier probe of the same requests with the current prompt: compare with its verdicts")
    args = p.parse_args(argv)
    if args.round < 1:
        p.error("--round must be at least 1")
    args.only = {i.strip() for i in args.only.split(",") if i.strip()} if args.only else None
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    # Refused here, before any check or call; publish() below still never replaces a file
    out = check_output(args.out or RESULTS_DIR / f"critic_probe_{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}_{uuid.uuid4().hex[:6]}.json")
    report = json.loads(args.report.read_text(encoding="utf-8"))
    items, problems = load_requests(report, args.cache, args.round, args.only)
    if args.baseline:
        problems += apply_baseline(items, json.loads(args.baseline.read_text(encoding="utf-8")), args.round)
    problems += settings_problems(items)
    old_prompts = sorted({_sha(it["system"]) for it in items})
    print(f"{len(items)} stored critic request(s) from round {args.round}; recorded prompt(s) {old_prompts}, "
          f"current prompt {_sha(critic.SYSTEM_PROMPT)}; "
          f"compared with {args.baseline or 'the run'}")
    if problems:
        print("Checks failed; nothing called:\n  " + "\n  ".join(problems), file=sys.stderr)
        return 2
    estimate = sum(it["cost"] for it in items)
    if not args.paid:
        print(f"Dry run: checks passed, nothing called. A paid probe makes {len(items)} critic call(s), "
              f"about ${estimate:.4f} (what these requests cost in the run). Add --paid to run.")
        return 5
    llm_client.set_llm_cache(None)          # every call live, nothing stored
    entries, stopped = probe(items)
    summary = summarize(entries, items)
    where, taken = publish(out, json.dumps({
        "kind": "critic_probe", "source_report": str(args.report), "cache": str(args.cache), "round": args.round,
        "prompt_old": old_prompts, "prompt_new": _sha(critic.SYSTEM_PROMPT), "stopped": stopped,
        "baseline": str(args.baseline) if args.baseline else None,
        "summary": summary, "questions": entries}, indent=2))
    print(f"Summary: {summary}\nReport: {where}")
    if stopped:
        return 7
    return 4 if taken else 0


if __name__ == "__main__":
    sys.exit(main())
