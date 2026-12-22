"""
The verifier (plan 4.7): checks every cited sentence of the writer's answer against the excerpts
the writer was shown, with a verdict per citation, and edits the answer in code.

- Claims: every sentence that cites an arXiv ID (citations.cited_ids, so every ID of a group), no
  cap. A cited gap sentence is checked too; the gap keywords only classify uncited sentences.
- Sentences: split_sentences is context-sensitive (review of the 4.7 plan): "e.g.", "i.e.", "cf.",
  "vs." never end a sentence; after "et al.", "Fig.", "Eq." the sentence goes on only if a
  lowercase word or a digit follows, or a citation bracket followed by a lowercase word; a citation
  bracket right after a sentence end belongs to that sentence only if the text ends after it or a
  capitalized word follows, else it is the subject of the next sentence. No sentence ends inside a
  citation bracket ("[2501.16945, Sec. 2; 2605.22719]"), and every citation occurrence in the draft
  must land in a claim's sentence; one that does not is recorded (orphan_citations), keeps the
  answer from passing or being withdrawn, and degrades the run (review of the step 1 build).
- Evidence: for each cited paper, all of its writer excerpts (synthesis_evidence, every
  sub-question, de-duplicated by chunk ID, in the writer's order), rendered by render_excerpt, so
  the text is the writer's. A cited ID with no excerpt shown to the writer is unsupported without
  a call (no_excerpt).
- The reply: per (sentence, ID) "supported" / "partial" / "unsupported"; per sentence with a kept ID
  (supported or partial), `covered` (the kept IDs' excerpts support every material assertion,
  introductory framing included) and otherwise `unsupported_part`. Per citation, a relevance
  verdict judged apart from support (step 2c): `relevant` with the `question_part` it answers
  (copied from the question), or false with "". When some kept IDs are relevant and others not,
  `covered_relevant` / `unsupported_part_relevant` judge the relevant ones alone. At most
  BATCH_SIZE claims per call.
- Policies (src.config.verifier_policy): "support" edits on support alone; "support+relevance"
  also removes kept IDs judged irrelevant, marking by `covered_relevant` when that changes a
  non-empty set; where relevance could not be read, a sentence gets the support result and the run
  is degraded. render(record, policy) is the one edit function; the probe renders both policies.
- Edits, per sentence, only after a complete check (an explicit, valid verdict for every ID sent,
  and `covered` when an ID is kept): no ID kept -> the sentence is dropped; kept and covered -> the
  unsupported IDs are removed from that sentence only; kept and not covered -> those are removed
  and the sentence is visibly marked "(unverified: ...)". A `covered` from a single kept ID judged
  only "partial" counts as not covered. An incomplete check changes nothing: the sentence's
  citations are unchecked and the run is degraded.
- An answer with no cited sentence left is withdrawn (WITHDRAWN_ANSWER, no citations), never
  replaced by the draft (review of the 4.7 plan).
- A reply's citation entry names an ID only if it is a string that is exactly one ID. A fatal
  provider error (401/402/403) stops the batches: the rest are recorded as not sent, their claims
  unchecked (review of the step 1 build).
"""
import re
import time
from collections import Counter

from langchain_core.messages import HumanMessage, SystemMessage

from src.agents.agent_utils import mark_degraded, parse_json_robust
from src.agents.citations import _ARXIV_ID, _BRACKETS, cited_ids, remove_ids
from src.agents.critic import _valid_index
from src.agents.llm_client import LLMUnavailable, get_llm, request_fingerprint
from src.agents.state import AgentState
from src.agents.synthesizer import render_excerpt
from src.config import OPENROUTER_API_KEY, verifier_policy

VERIFIER_TEMPERATURE = 0.0
VERIFIER_MAX_TOKENS = 1500      # eval/verifier_probe.py sends through run_verifier, so these hold there too
BATCH_SIZE = 6                  # claims per call
MARK_MAX_CHARS = 200            # a longer quoted part gets the generic mark
VERDICTS = ("supported", "partial", "unsupported")
KEPT = ("supported", "partial")
NO_EXCERPT = "no_excerpt"

WITHDRAWN_ANSWER = ("No answer is shown: none of the draft's cited claims is supported by the "
                    "excerpts it was written from.")
GENERIC_MARK = "part of this sentence is not supported by the cited excerpts"

FIRST_ASK = "Verify these claims:\n\n"
RETRY_ASK = "Verify these claims. Return ONLY valid JSON with a claims array. No markdown.\n\n"

GAP_KEYWORDS = [
    "insufficient", "not found", "no evidence", "not available",
    "could not find", "not well-represented", "not fully explored",
    "remains insufficiently", "not well-covered", "not addressed"
]

SYSTEM_PROMPT = """You are a citation checker for a scientific question-answering system.

An answer writer was shown excerpts from papers and wrote an answer that cites them as [arxiv_id]. You check, for each claim (one sentence of the answer), whether each paper it cites supports that sentence.

You will receive:
- The user's question and the full answer, for context only
- The claims to check: each with its index, the sentence, and the arXiv IDs it cites
- For each cited paper, the excerpts the writer was shown (arXiv ID, title, year, section, text)

For every citation of every claim, judge ONLY from that paper's excerpts and title:
- "supported": the excerpts state what the sentence says (paraphrase is fine)
- "partial": the excerpts state the core of the sentence, but the sentence adds something they do not state (a detail, a result, a framing or a connection)
- "unsupported": the excerpts do not state what the sentence says

Rules:
1. Use only the excerpts shown, not your own knowledge of the paper.
2. A shared word or topic is not support: the excerpts must state the specific content of the sentence.
3. A sentence that links two things (one motivated, caused, explains, led to, enabled or influenced the other) needs an excerpt that states that link. Evidence about each thing on its own does not support the link.
4. Judge each citation on its own: another paper's excerpts never count for it.
5. For each claim with at least one citation you marked "supported" or "partial", set "covered": true only if those citations' excerpts, together, support every material assertion in the sentence, including its introductory framing. An opening such as "Regarding the application of X to Y, research has shown Z" or "This explains why ..." asserts a connection, and that connection needs support too. Otherwise set "covered": false and "unsupported_part" to the exact words of the sentence that none of them supports (for an unsupported framing, the framing itself), copied from the sentence, without citations.
6. Relevance, for every citation, judged separately from support: set "relevant": true if this paper, as shown in its excerpts and as used in this sentence, helps answer some part of the user's question, and set "question_part" to the words of the question it helps answer, copied exactly from the question. Otherwise set "relevant": false and "question_part": "". A shared word is not relevance: a paper about "transfer" in reinforcement learning does not answer a question about style transfer in text. Relevance never changes the support verdict.
7. If, in one claim, you marked some "supported" or "partial" citations relevant and others not relevant, also set "covered_relevant" and "unsupported_part_relevant": the judgement of rule 5 made again using only the "supported" or "partial" citations you marked relevant.
8. Keep each reason short and specific (at most 25 words).
9. Return ONLY valid JSON, no preamble, no markdown.

Return this exact structure, with one entry for every claim you receive, identified by claim_index (integer); add "covered_relevant" and "unsupported_part_relevant" only when rule 7 applies:
{
  "claims": [
    {
      "claim_index": 0,
      "citations": [
        {"arxiv_id": "2401.00001", "verdict": "supported", "reason": "the excerpt states the result",
         "relevant": true, "question_part": "words copied from the question"}
      ],
      "covered": true,
      "unsupported_part": ""
    }
  ]
}"""

POLICY_SUPPORT, POLICY_RELEVANCE = "support", "support+relevance"   # src.config.VERIFIER_POLICIES


# ── Sentences and claims ─────────────────────────────────────────────────────

_ALWAYS_ABBREV = {"e.g.", "i.e.", "cf.", "vs."}        # never end a sentence
_CONTEXT_ABBREV = {"al.", "fig.", "eq."}               # end one only before a capitalized word ("al." after "et")
_END = re.compile(r"[.!?][\"'”’)]*$")
_HAS_ID = re.compile(r"(?<![\d.])\d{4}\.\d{4,5}(?:v\d+)?(?!\d)")
_OPENERS = "([\"'“‘"


def _bare(word: str) -> str:
    return word.lstrip(_OPENERS).lower()


def _is_abbrev(words: list, i: int, kinds: set) -> bool:
    w = _bare(words[i])
    if w == "al.":
        return "al." in kinds and i > 0 and _bare(words[i - 1]) == "et"
    return w in kinds


def _lower_or_digit(word: str) -> bool:
    """The word starts lowercase or with a digit (after an opening quote or parenthesis). A bracket
    is not looked into: "[1409.0473]" is a citation, handled by _citation_group_end."""
    c = word.lstrip(_OPENERS.replace("[", ""))[:1]
    return bool(c) and (c.islower() or c.isdigit())


def _citation_group_end(words: list, j: int):
    """If words[j] opens a bracket that cites an arXiv ID, the index of the word that closes it; else None."""
    if not words[j].startswith("["):
        return None
    for k in range(j, len(words)):
        if "]" in words[k]:
            group = " ".join(words[j:k + 1])
            inner = group[1:group.index("]")]
            return k if "[" not in inner and _HAS_ID.search(inner) else None
    return None


def _inside_citations(text: str, words: list) -> set:
    """
    Indexes i whose following space lies inside a citation bracket (one the shared reader
    recognizes: it cites an arXiv ID). No sentence ends there, so "[2501.16945, Sec. 2; 2605.22719]"
    stays whole (review of the step 1 build).
    """
    spans = [(m.start(), m.end()) for m in _BRACKETS.finditer(text) if _ARXIV_ID.search(m.group(1))]
    inside, pos = set(), 0
    for i, w in enumerate(words[:-1]):
        pos += len(w)                       # the space after words[i]
        if any(a < pos < b for a, b in spans):
            inside.add(i)
        pos += 1
    return inside


def split_sentences(text: str) -> list:
    """
    The answer's sentences, in order. Lossless on a single-spaced text: " ".join(result) is the
    text with its whitespace collapsed (the writer's answers are single-spaced). The rules are
    context-sensitive, and a citation bracket is never split; see the module docstring.
    """
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text:
        return []
    words = text.split(" ")
    n = len(words)
    inside = _inside_citations(text, words)
    sentences, start, i = [], 0, 0
    while i < n - 1:
        if i in inside or not _END.search(words[i]) or _is_abbrev(words, i, _ALWAYS_ABBREV):
            i += 1
            continue
        nxt = i + 1
        if _is_abbrev(words, i, _CONTEXT_ABBREV):
            if _lower_or_digit(words[nxt]):
                i += 1
                continue
            k = _citation_group_end(words, nxt)
            if k is not None and (k == n - 1 or _lower_or_digit(words[k + 1])):
                i = k                               # "Bahdanau et al. [1409.0473] introduced": one sentence
                continue
        k = _citation_group_end(words, nxt)
        if k is not None and (k == n - 1 or words[k + 1][:1].isupper()):
            sentences.append(" ".join(words[start:k + 1]))   # "X holds. [A] Next": [A] is X's
            start = i = k + 1
            continue
        sentences.append(" ".join(words[start:i + 1]))       # incl. "X holds. [A] investigated Y": [A] starts the next
        start = i = i + 1
    if start < n:
        sentences.append(" ".join(words[start:]))
    return sentences


def extract_claims(sentences: list) -> list:
    """One claim per distinct sentence that cites an arXiv ID: its text, its positions, its IDs."""
    claims, by_text = [], {}
    for i, s in enumerate(sentences):
        ids = cited_ids(s)
        if not ids:
            continue
        if s in by_text:
            claims[by_text[s]]["sentences"].append(i)
            continue
        by_text[s] = len(claims)
        claims.append({"sentence": s, "sentences": [i], "ids": ids})
    return claims


def is_gap_sentence(sentence: str) -> bool:
    return any(kw in sentence.lower() for kw in GAP_KEYWORDS)


def uncited_factual_sentences(sentences: list, longer_than: int = 0) -> list:
    """
    Sentences without a citation that are not gap statements, of any length by default (the
    diagnostic count, plan 4.7; not checked; review of the step 1 build: "The model failed." counts).
    The no-citation status keeps the inherited cutoff: longer than 20 characters.
    """
    return [s for s in sentences if not cited_ids(s) and not is_gap_sentence(s) and len(s.strip()) > longer_than]


def citation_occurrences(text: str) -> Counter:
    """Every cited arXiv ID occurrence in `text` (an ID cited twice counts twice), by the shared reader."""
    return Counter(i for group in _BRACKETS.findall(text or "") for i in _ARXIV_ID.findall(group))


# ── Evidence and requests ────────────────────────────────────────────────────

def evidence_by_paper(groups: list) -> dict:
    """Per paper, the writer's excerpts of it from every sub-question, de-duplicated by chunk ID, in order."""
    papers = {}
    for g in groups or []:
        for c in g.get("chunks", []):
            papers.setdefault(c["arxiv_id"], {}).setdefault(c["chunk_id"], c)
    return {pid: list(chunks.values()) for pid, chunks in papers.items()}


def plan_batches(claims: list) -> list:
    """The claims sent to the LLM (those citing a paper with an excerpt), BATCH_SIZE per call, in order."""
    sendable = [i for i, c in enumerate(claims) if c["sent"]]
    return [sendable[k:k + BATCH_SIZE] for k in range(0, len(sendable), BATCH_SIZE)]


def batch_message(question: str, answer: str, claims: list, batch: list, evidence: dict) -> str:
    """The user message for one batch: the question and answer for context, the claims, the excerpts."""
    lines = [f"User's question (context only): {question}", "", f"Answer (context only):\n{answer}", "",
             "Claims to check:"]
    papers = []
    for local, ci in enumerate(batch):
        c = claims[ci]
        lines.append(f"[{local}] Sentence: {c['sentence']}")
        lines.append(f"    Citations: {', '.join(c['sent'])}")
        papers += [x for x in c["sent"] if x not in papers]
    lines += ["", "Excerpts the writer was shown, per cited paper:"]
    for pid in papers:
        lines.append(f"\n=== Paper {pid} ===")
        lines.extend(render_excerpt(ch) for ch in evidence[pid])
    return "\n".join(lines)


def verifier_messages(content: str, attempt: int) -> list:
    return [SystemMessage(content=SYSTEM_PROMPT),
            HumanMessage(content=(FIRST_ASK if attempt == 0 else RETRY_ASK) + content)]


# ── Reading a reply ──────────────────────────────────────────────────────────

_REPLY_ID = re.compile(r"(\d{4}\.\d{4,5})(?:v\d+)?|\[\s*(\d{4}\.\d{4,5})(?:v\d+)?\s*\]")


def _one_id(value) -> str:
    """
    The arXiv ID a reply's citation entry names, or "". Only a string that is exactly one ID counts:
    "2501.16945", "2501.16945v1", or either in one pair of brackets. Anything else (an object, a
    list, a number, an ID inside other words) names no ID, so the claim is unchecked and its
    sentence kept (review of the step 1 build).
    """
    if not isinstance(value, str):
        return ""
    m = _REPLY_ID.fullmatch(value.strip())
    return (m.group(1) or m.group(2)) if m else ""


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def read_relevance(entry: dict, question: str):
    """
    One citation's relevance verdict (plan 4.7 step 2c, review of its plan): (True, part) for
    `relevant: true` with a non-empty `question_part` found in the question (whitespace
    normalized); (False, "") for `relevant: false` with `question_part` present and exactly "";
    (None, None) for anything else (missing, non-bool, a negative naming a question part, a part
    not in the question), which never filters anything.
    """
    rel, part = entry.get("relevant"), entry.get("question_part")
    if rel is True and isinstance(part, str):
        p = _norm(part).strip("\"'“”‘’")
        if p and p in _norm(question):
            return True, p
    if rel is False and part == "":
        return False, ""
    return None, None


# What a claim decided without a call (every ID lacks an excerpt) and an unchecked claim record
NO_CALL_JUDGEMENT = {"verdicts": {}, "covered": None, "unsupported_part": "", "covered_relevant": None,
                     "unsupported_part_relevant": "", "relevance_ok": True, "relevance_problem": None,
                     "relevance_missing": 0}
UNCHECKED = {"verdicts": None, "covered": None, "unsupported_part": "", "covered_relevant": None,
             "unsupported_part_relevant": "", "relevance_ok": None, "relevance_problem": None,
             "relevance_missing": 0}


def _read_claim(item: dict, sent: list, question: str = ""):
    """
    (judgement, None) for an entry whose support verdicts are complete for a claim citing `sent`,
    else (None, why). The support check is complete without relevance; relevance is read beside it:
    `relevance_ok` says whether the support+relevance policy can be applied to this sentence (every
    kept citation has a valid relevance verdict, and `covered_relevant` is given when rule 7 requires
    it), and `relevance_missing` counts the invalid or missing relevance verdicts.
    """
    cits = item.get("citations")
    if not isinstance(cits, list):
        return None, "no citations list"
    verdicts, relevance_conflicts = {}, set()
    for c in cits:
        if not isinstance(c, dict):
            return None, "a malformed citation entry"
        aid = _one_id(c.get("arxiv_id"))
        if aid not in sent:
            return None, f"a verdict for {c.get('arxiv_id')!r}, which this sentence was not sent with"
        verdict = c.get("verdict")
        if verdict not in VERDICTS:
            return None, f"an invalid verdict {verdict!r} for {aid}"
        relevant, part = read_relevance(c, question)
        if aid in verdicts:
            # Support and relevance conflicts are resolved apart (review of the 2c build): differing
            # support verdicts make the claim incomplete; agreeing support with differing relevance
            # keeps the support verdict and treats the relevance as missing
            if verdicts[aid]["verdict"] != verdict:
                return None, f"conflicting verdicts for {aid}"
            if aid not in relevance_conflicts and (verdicts[aid]["relevant"], verdicts[aid]["question_part"]) != (relevant, part):
                verdicts[aid]["relevant"] = verdicts[aid]["question_part"] = None
                relevance_conflicts.add(aid)
            continue
        verdicts[aid] = {"verdict": verdict, "reason": str(c.get("reason") or "")[:300],
                         "relevant": relevant, "question_part": part}
    missing = [x for x in sent if x not in verdicts]
    if missing:
        return None, f"no verdict for {missing}"
    kept = [x for x in sent if verdicts[x]["verdict"] in KEPT]
    covered = item.get("covered")
    if kept and not isinstance(covered, bool):
        return None, "no covered judgement"
    return _judgement(verdicts, sent, covered, item.get("unsupported_part"),
                      item.get("covered_relevant"), item.get("unsupported_part_relevant")), None


def _judgement(verdicts: dict, sent: list, covered, part, cr, upr) -> dict:
    """A claim's judgement from complete support verdicts, with its relevance state beside them."""
    kept = [x for x in sent if verdicts[x]["verdict"] in KEPT]
    # Relevance (step 2c): never part of the support check's completeness
    bad = [x for x in sent if verdicts[x]["relevant"] is None]
    kept_bad = [x for x in kept if verdicts[x]["relevant"] is None]
    kept_rel = [x for x in kept if verdicts[x]["relevant"] is True]
    kept_irr = [x for x in kept if verdicts[x]["relevant"] is False]
    needs_cr = bool(kept_rel and kept_irr) and not kept_bad
    # Complete only as a bool, and when false only with the unsupported part named (review of the 2c build)
    cr_ok = isinstance(cr, bool) and (cr or (isinstance(upr, str) and upr.strip() != ""))
    cr_missing = needs_cr and not cr_ok
    problem = (f"no valid relevance verdict for kept {kept_bad}" if kept_bad
               else "no complete covered_relevant (with unsupported_part_relevant when false) for the relevant citations"
               if cr_missing else None)
    return {"verdicts": verdicts, "covered": covered if kept else None,
            "unsupported_part": part if isinstance(part, str) else "",
            "covered_relevant": cr if needs_cr and cr_ok else None,
            "unsupported_part_relevant": upr if needs_cr and cr_ok and isinstance(upr, str) else "",
            "relevance_ok": problem is None, "relevance_problem": problem,
            "relevance_missing": len(bad) + int(cr_missing)}


def _merge_entries(items: list, sent: list, question: str):
    """
    Several entries for one claim (review of the 2c build re-review): support and relevance are
    resolved apart, as for a repeated citation. Every entry must be complete and agree on the
    support verdicts, `covered` and `unsupported_part`, or the claim is incomplete. Relevance that
    differs between them (a citation's verdict or question part, or `covered_relevant` /
    `unsupported_part_relevant`) is treated as missing. Identical entries count once.
    """
    read = [_read_claim(i, sent, question) for i in items]
    for j, why in read:
        if j is None:
            return None, f"an incomplete entry among {len(items)} for this claim: {why}"
    first = read[0][0]

    def support(j):
        return ({a: v["verdict"] for a, v in j["verdicts"].items()}, j["covered"], _norm(j["unsupported_part"]))
    if any(support(j) != support(first) for j, _ in read[1:]):
        return None, "conflicting support judgements among entries for this claim"
    verdicts = {a: dict(v) for a, v in first["verdicts"].items()}
    for a, v in verdicts.items():
        if any((j["verdicts"][a]["relevant"], j["verdicts"][a]["question_part"]) != (v["relevant"], v["question_part"])
               for j, _ in read[1:]):
            v["relevant"] = v["question_part"] = None

    def raw_cr(i):
        cr, upr = i.get("covered_relevant"), i.get("unsupported_part_relevant")
        return (cr if isinstance(cr, bool) else None, _norm(upr) if isinstance(upr, str) else None)
    same_cr = len({raw_cr(i) for i in items}) == 1
    cr, upr = (items[0].get("covered_relevant"), items[0].get("unsupported_part_relevant")) if same_cr else (None, None)
    return _judgement(verdicts, sent, first["covered"], first["unsupported_part"], cr, upr), None


def read_reply(parsed: dict, sent_per_claim: list, question: str = "") -> list:
    """
    Per claim of the batch (by local index): (judgement, None) if the reply's entries are complete,
    else (None, why). An index the critic's rules reject fills no slot; an index given more than
    once is merged by _merge_entries (agreeing support kept, differing relevance missing,
    differing support incomplete).
    """
    raw = parsed.get("claims") if isinstance(parsed, dict) else None
    by_index = {}
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict):
            idx = _valid_index(item.get("claim_index"), len(sent_per_claim))
            if idx is not None:
                by_index.setdefault(idx, []).append(item)
    out = []
    for idx, sent in enumerate(sent_per_claim):
        items = by_index.get(idx, [])
        if not items:
            out.append((None, "no entry for this claim"))
        elif len(items) > 1:
            out.append(_merge_entries(items, sent, question))
        else:
            out.append(_read_claim(items[0], sent, question))
    return out


# ── Edits ────────────────────────────────────────────────────────────────────

def _tidy(text: str) -> str:
    text = re.sub(r"\s+([.,;:!?])", r"\1", text)
    return re.sub(r"\s{2,}", " ", text).strip()


def mark_sentence(sentence: str, part: str) -> str:
    """
    The sentence with a visible mark before its final punctuation: the quoted unsupported part if
    it is an exact substring of the sentence (arXiv IDs stripped, at most MARK_MAX_CHARS), else the
    generic mark.
    """
    plain = _tidy(remove_ids(sentence, cited_ids(sentence)))
    quote = _tidy(_HAS_ID.sub("", remove_ids(part or "", cited_ids(part or "")))).strip(" \"'“”‘’")
    if quote and len(quote) <= MARK_MAX_CHARS and (quote in sentence or quote in plain):
        note = 'unverified: "' + quote.replace('"', "'") + '"'
    else:
        note = "unverified: " + GENERIC_MARK
    end = _END.search(sentence)
    if end:
        return sentence[:end.start()].rstrip() + f" ({note})" + sentence[end.start():]
    return f"{sentence} ({note})"


def apply_judgement(claim: dict, policy: str = POLICY_SUPPORT) -> dict:
    """
    What happens to one claim's sentence under `policy` (a record claim; `verdicts` None means
    unchecked). Support: the unsupported IDs (and those without an excerpt) are removed; no kept ID
    left -> dropped; kept and covered -> as written; else marked. Support+relevance (step 2c), only
    where `relevance_ok`: the kept IDs judged irrelevant are removed too, and the coverage of what
    survives is `covered_relevant` (review of the 2c plan); where relevance could not be read, the
    sentence gets the support result (`relevance_applied` False; the run is degraded by the caller).
    """
    if claim["verdicts"] is None:
        return {"action": "unchecked", "removed": [], "removed_irrelevant": [], "kept": list(claim["ids"]),
                "final": claim["sentence"], "relevance_applied": None}
    v = claim["verdicts"]
    removed = list(claim["no_excerpt"]) + [x for x in claim["sent"] if v[x]["verdict"] == "unsupported"]
    kept = [x for x in claim["sent"] if v[x]["verdict"] in KEPT]
    covered, part, irrelevant, applied = claim["covered"], claim["unsupported_part"], [], None
    if policy == POLICY_RELEVANCE and kept:
        applied = bool(claim["relevance_ok"])
        if applied:
            irrelevant = [x for x in kept if v[x]["relevant"] is False]
            if irrelevant:
                kept = [x for x in kept if x not in irrelevant]
                removed = removed + irrelevant
                if kept:      # a changed, non-empty set: its own coverage judgement
                    covered, part = claim["covered_relevant"], claim["unsupported_part_relevant"]
    result = {"removed": removed, "removed_irrelevant": irrelevant, "kept": kept, "relevance_applied": applied}
    if not kept:
        return {**result, "action": "dropped", "final": None}
    text = _tidy(remove_ids(claim["sentence"], removed)) if removed else claim["sentence"]
    lone_partial = len(kept) == 1 and v[kept[0]]["verdict"] == "partial"
    if covered and not lone_partial:
        return {**result, "action": "ids_removed" if removed else "kept", "final": text}
    return {**result, "action": "marked", "final": mark_sentence(text, part)}


def status_of(results: list, withdrawn: bool, orphans: int = 0) -> str:
    if withdrawn or any(r["action"] == "dropped" or r["removed"] for r in results):
        return "failed"
    if orphans or any(r["action"] in ("marked", "unchecked") for r in results):
        return "needs_revision"
    return "passed"


def render(record: dict, policy: str = POLICY_SUPPORT) -> dict:
    """
    The final answer under `policy`, from the verifier's record (its sentences, each claim's
    positions and judgements, the orphan citations): the answer, its citations, each claim's result,
    withdrawal, status and flagged sentences. The one edit function: the agent renders with the
    configured policy, the probe renders each policy (review of the 2c plan).
    """
    if policy not in (POLICY_SUPPORT, POLICY_RELEVANCE):
        raise ValueError(f"verifier policy {policy!r}")
    claims = record.get("claims", [])
    orphans = record.get("orphan_citations", [])
    final = list(record.get("sentences", []))
    results = []
    for c in claims:
        r = apply_judgement(c, policy)
        results.append(r)
        for i in c["positions"]:
            final[i] = r["final"]
    left = [s for s in final if s is not None]
    withdrawn = bool(claims) and not orphans and not any(cited_ids(s) for s in left)
    answer = WITHDRAWN_ANSWER if withdrawn else " ".join(left)
    # The agent's statuses for the paths without claims (review of the 2c build): an empty draft
    # fails; an uncited one gets the no-citation status
    if not record.get("sentences"):
        status = "failed"
    elif not claims and not orphans:
        status = _check_no_citation_answer(answer)[0]
    else:
        status = status_of(results, withdrawn, len(orphans))
    return {"policy": policy, "answer": answer, "citations": cited_ids(answer), "withdrawn": withdrawn,
            "status": status, "results": results,
            "flagged": [c["sentence"] for c, r in zip(claims, results) if r["action"] in ("dropped", "marked")],
            "relevance_not_applied": sum(1 for r in results if r["relevance_applied"] is False)}


def counts_of(claims: list, results: list) -> dict:
    """The verdicts (from the record) and what the rendering did (from its results)."""
    cits = [v for c in claims if c["verdicts"] for v in c["verdicts"].values()]
    judged = [v["verdict"] for v in cits]
    actions = [r["action"] for r in results]
    return {
        "claims": len(claims),
        "claims_complete": sum(1 for a in actions if a != "unchecked"),
        "citations": sum(len(c["ids"]) for c in claims),
        "supported": judged.count("supported"),
        "partial": judged.count("partial"),
        "unsupported": judged.count("unsupported"),
        "relevant": sum(1 for v in cits if v["relevant"] is True),
        "irrelevant": sum(1 for v in cits if v["relevant"] is False),
        "relevance_missing": sum(c["relevance_missing"] for c in claims),
        "no_excerpt": sum(len(c["no_excerpt"]) for c, a in zip(claims, actions) if a != "unchecked"),
        "unchecked_claims": actions.count("unchecked"),
        "unchecked_citations": sum(len(c["ids"]) for c, a in zip(claims, actions) if a == "unchecked"),
        "removed_citations": sum(len(r["removed"]) for r in results),
        "removed_irrelevant": sum(len(r["removed_irrelevant"]) for r in results),
        "relevance_not_applied": sum(1 for r in results if r["relevance_applied"] is False),
        "kept": actions.count("kept"),
        "ids_removed": actions.count("ids_removed"),
        "marked": actions.count("marked"),
        "dropped": actions.count("dropped"),
    }


# ── The check ────────────────────────────────────────────────────────────────

def verify_answer(question: str, draft: str, groups: list) -> dict:
    """
    Check `draft` against the writer's evidence `groups` (synthesis_evidence). Returns the final
    answer, its citations, the status, the flagged sentences, the `verification` record, and the
    degraded entries to add ([(kind, reason)]). Calls the LLM once per batch (twice on a malformed reply).
    """
    # The policy is resolved before any provider call, so an invalid setting costs nothing (review of the 2c build)
    policy = verifier_policy()
    answer = re.sub(r"\s+", " ", draft or "").strip()
    sentences = split_sentences(answer)
    claims = extract_claims(sentences)
    evidence = evidence_by_paper(groups)
    for c in claims:
        c["positions"] = c.pop("sentences")
        c["sent"] = [x for x in c["ids"] if x in evidence]
        c["no_excerpt"] = [x for x in c["ids"] if x not in evidence]
        c["batch"], c["problem"] = None, None
        # Every ID without an excerpt: decided without a call (unsupported); otherwise unchecked until judged
        c.update({**UNCHECKED} if c["sent"] else {**NO_CALL_JUDGEMENT, "verdicts": {}})

    # Review of the step 1 build: every citation occurrence in the draft must sit in a claim's
    # sentence; one that does not (a split that cut a citation group) is never checked, so it is
    # recorded, keeps the answer from passing and from being withdrawn, and degrades the run
    orphans = sorted((citation_occurrences(answer)
                      - sum((citation_occurrences(s) for s in sentences), Counter())).elements())

    batches = plan_batches(claims)
    records = []
    fatal = None                    # a fatal provider error (401/402/403): no further batch is sent
    if batches:
        llm = get_llm("verifier", temperature=VERIFIER_TEMPERATURE, max_tokens=VERIFIER_MAX_TOKENS)
    for b, batch in enumerate(batches):
        record = {"batch": b, "claims": batch, "sent": fatal is None, "request_key": None, "attempt_keys": [],
                  "errors": [], "ok": False}
        for ci in batch:
            claims[ci]["batch"] = b
        if fatal is not None:
            for ci in batch:
                claims[ci]["problem"] = f"not sent: an earlier batch hit a fatal provider error ({fatal})"
            records.append(record)
            continue
        content = batch_message(question, answer, claims, batch, evidence)
        reply = None
        for attempt in range(2):
            messages = verifier_messages(content, attempt)
            key = request_fingerprint(llm.request(messages))      # the same key the client logs
            record["attempt_keys"].append(key)
            try:
                response = llm.invoke(messages)
                finish = (getattr(response, "response_metadata", None) or {}).get("finish_reason")
                if finish == "length":
                    raise ValueError("finish_reason=length: a cut-off reply is never accepted")
                raw = response.content.strip() if isinstance(response.content, str) else ""
                parsed = parse_json_robust(raw)
                if not isinstance(parsed, dict) or not isinstance(parsed.get("claims"), list):
                    raise ValueError("the reply has no claims list")
                reply, record["request_key"], record["ok"] = parsed, key, True
                break
            except LLMUnavailable as e:
                # The client already retried (plan 4.1): fall back now, without a second request;
                # a fatal one (bad key, credit cap) also stops the batches after this one
                record["errors"].append(str(e)[:300])
                print(f"  Verifier batch {b}: LLM unavailable [{type(e).__name__}]: {e}")
                if getattr(e, "fatal", False):
                    fatal = f"HTTP {e.status}" if getattr(e, "status", None) else "fatal"
                break
            except Exception as e:
                # A malformed or cut-off reply: one stricter retry
                record["errors"].append(f"{type(e).__name__}: {e}"[:300])
                print(f"  Verifier batch {b} attempt {attempt + 1} failed [{type(e).__name__}]: {e}")
                if attempt == 0:
                    time.sleep(1)
        if reply is None:
            for ci in batch:
                claims[ci]["problem"] = f"batch failed: {record['errors'][-1] if record['errors'] else 'no reply'}"
        else:
            for ci, (judgement, why) in zip(batch, read_reply(reply, [claims[ci]["sent"] for ci in batch], question)):
                if judgement is not None:
                    claims[ci].update(judgement)
                claims[ci]["problem"] = why
        records.append(record)

    # One edit function for every policy (review of the 2c plan): the agent renders the configured one
    rendered = render({"sentences": sentences, "claims": claims, "orphan_citations": orphans}, policy)
    for c, r in zip(claims, rendered["results"]):
        c.update(r)

    degraded = []
    failed = [r for r in records if r["sent"] and not r["ok"]]
    unsent = [r for r in records if not r["sent"]]
    if failed or unsent:
        lost = sum(len(r["claims"]) for r in failed + unsent)
        why = failed[-1]["errors"][-1:] if failed else []
        degraded.append(("fallback", f"{len(failed)} of {len(records)} batch(es) got no usable reply"
                                     f"{f', {len(unsent)} not sent after a fatal provider error' if unsent else ''}; "
                                     f"{lost} claim(s) left unchecked and unchanged: {why}"))
    partial = [c for c in claims if c["verdicts"] is None and c["batch"] is not None and records[c["batch"]]["ok"]]
    if partial:
        degraded.append(("partial", f"{len(partial)} claim(s) without a complete verdict, left unchecked and "
                                    f"unchanged: {partial[0]['problem']}"))
    if orphans:
        degraded.append(("partial", f"{len(orphans)} citation(s) outside any claim, never checked: {orphans}"))
    if rendered["relevance_not_applied"]:
        # Review of the 2c plan: the selected policy could not be fully applied; Stage C's 0-degraded gate sees it
        first = next(c for c in claims if c.get("relevance_applied") is False)
        degraded.append(("partial", f"relevance not applied to {rendered['relevance_not_applied']} sentence(s), "
                                    f"handled as support alone: {first['relevance_problem']}"))

    counts = counts_of(claims, rendered["results"])
    counts["orphan_citations"] = len(orphans)
    verification = {
        "draft_answer": answer,
        "policy": policy,
        "withdrawn": rendered["withdrawn"],
        "fatal": fatal,
        "orphan_citations": orphans,
        "sentences": sentences,
        "uncited_sentences": len(uncited_factual_sentences(sentences)),
        "claims": claims,           # per claim: the judgements, and the configured policy's result
        "batches": records,
        "counts": counts,
    }
    return {
        "answer": rendered["answer"],
        "citations": rendered["citations"],
        "status": rendered["status"],
        "flagged": rendered["flagged"],
        "verification": verification,
        "degraded": degraded,
    }


def _check_no_citation_answer(answer: str) -> tuple[str, str]:
    """An answer with no citations: needs_revision if it has factual content (a non-gap sentence
    longer than 20 characters, the inherited cutoff), else passed."""
    sentences = split_sentences(answer)
    if uncited_factual_sentences(sentences, longer_than=20):
        return "needs_revision", "factual content present but no citations found"
    return "passed", "answer consists only of gap acknowledgments"


def run_verifier(state: AgentState) -> AgentState:
    """
    Verify the synthesized answer against the excerpts the writer was shown (plan 4.7; see the
    module docstring). Updates state with verified_answer (always set, so run_agent never falls
    back to the draft after a verification), verification_status, unsupported_claims (the dropped
    and marked sentences), citations (the IDs left in the answer text), verification (the record)
    and a reasoning_trace entry; a failed batch or an incomplete verdict is marked degraded.
    """
    if not OPENROUTER_API_KEY:
        raise ValueError("OPENROUTER_API_KEY not found in .env")

    draft_answer = re.sub(r"\s+", " ", state.get("draft_answer", "") or "").strip()
    retrieval_iterations = state.get("retrieval_iterations", 0)
    updated = dict(state)

    if not draft_answer:
        print("  WARNING: No draft answer to verify")
        updated.update(verified_answer="", verification_status="failed", unsupported_claims=[],
                       verification={"draft_answer": "", "policy": verifier_policy(), "withdrawn": False,
                                     "orphan_citations": [], "sentences": [], "claims": [], "batches": []})
        return updated

    if not cited_ids(draft_answer):
        status, note = _check_no_citation_answer(draft_answer)
        print(f"  No cited claims found — {note}")
        sentences = split_sentences(draft_answer)
        updated.update(verified_answer=draft_answer, verification_status=status, unsupported_claims=[],
                       citations=[],
                       verification={"draft_answer": draft_answer, "policy": verifier_policy(), "withdrawn": False,
                                     "orphan_citations": [], "sentences": sentences,
                                     "uncited_sentences": len(uncited_factual_sentences(sentences)),
                                     "claims": [], "batches": [], "counts": counts_of([], [])})
        updated["reasoning_trace"] = state.get("reasoning_trace", []) + [{
            "step": "verify", "iteration": retrieval_iterations, "claims_checked": 0,
            "verification_status": status, "note": note}]
        return updated

    out = verify_answer(state.get("original_query", ""), draft_answer, state.get("synthesis_evidence") or [])
    v = out["verification"]
    updated.update(verified_answer=out["answer"], verification_status=out["status"],
                   unsupported_claims=out["flagged"], citations=out["citations"], verification=v)
    updated["reasoning_trace"] = state.get("reasoning_trace", []) + [{
        "step": "verify",
        "iteration": retrieval_iterations,
        "claims_checked": v["counts"]["claims_complete"],
        "claims": v["counts"]["claims"],
        "batches": len(v["batches"]),
        "verification_status": out["status"],
        "withdrawn": v["withdrawn"],
        "counts": v["counts"],
        "unsupported_count": len(out["flagged"]),
        "unsupported_claims": out["flagged"],
        "request_keys": [b["request_key"] for b in v["batches"]],
    }]
    for kind, reason in out["degraded"]:
        mark_degraded(updated, updated, "verifier", reason, kind=kind)

    c = v["counts"]
    icon = {"passed": "[OK]", "needs_revision": "[REV]"}.get(out["status"], "[FAIL]")
    print(f"  {icon} Verification: {out['status'].upper()}  claims {c['claims']} (complete {c['claims_complete']}), "
          f"kept {c['kept']}, IDs removed {c['ids_removed']}, marked {c['marked']}, dropped {c['dropped']}"
          f"{', WITHDRAWN' if v['withdrawn'] else ''}")
    return updated
