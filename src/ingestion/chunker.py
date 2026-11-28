"""
The shared chunker (plan item 1.6), used for GROBID extractions and the PyMuPDF fallback.

Input: one paper's extraction, as both extractors produce it,
    {"arxiv_id", "extraction_method", "abstract",
     "sections": [{"heading", "section_num", "text", "paragraphs"}, ...]}
plus the paper's metadata record. Output: abstract, parent and child chunks, and the
paper's source-section record.

Text
- The only change made to the text is whitespace: every run of spaces, tabs and line breaks
  becomes one space (normalize()). Nothing else is removed or rewritten. v1 also deleted
  anything between a "<" and a later ">" (which cut real text such as "x < 50 ... >" and
  "<EOS>"), and dropped every chunk under 80 chars and every section under 100.
- Positions (char_start, char_end) count characters in the section's normalized text, the
  text the source-section record fingerprints. A chunk's text is exactly that slice, except
  that the space ending a paragraph is shown as a line break (also one character), so a
  chunk's length always equals char_end - char_start.

Sections and the source-section record
- Every section the extraction found is listed, in extraction order ("index", which is
  also how a section is identified: headings repeat), with its heading, a status and the
  length and SHA-256 of its normalized text:
    "retained"  it is chunked;
    "skipped"   with a reason from SKIP_POLICY;
    "empty"     no text at all.
- Only the PyMuPDF fallback skips anything: a reference list, because PDF text includes it.
  The section needs a standalone "References" or "Bibliography" heading *and* evidence that
  the text is the list itself (at least MIN_REFERENCE_ENTRIES entries): the fallback cuts the
  section where the list ends, and the text after it is a separate, retained section. GROBID
  files reference lists separately, so a GROBID body section headed like that is real
  content (in 1409.0473, "Reference" heads example translations). policy_status() is the
  whole policy; the validator re-applies it to every recorded section.
- The record is computed from each section's extracted text, not from the chunks, so the
  validator can check the chunks against it (plan 1.8).
- The abstract is GROBID's when it has one, otherwise the metadata abstract; the record
  says which, and fingerprints it.

Chunks
- Parents (target PARENT_CHUNK_SIZE, at most PARENT_MAX_CHARS) never cross a section
  boundary and never overlap. Whole paragraphs are packed; a paragraph that is too long is
  split by sentences, a sentence by words, and a single oversized token by characters.
  Pieces are balanced so there are no tiny leftovers, and a short leftover parent is merged
  into the one before it. A short section is a parent of its own (never dropped).
- Children (target CHILD_CHUNK_SIZE of new text) are cut the same way inside their parent
  and never leave it. A child may start by repeating the end of the previous child
  ("overlap_chars", at most CHUNK_OVERLAP), and the repeated text counts toward its size:
    at a sentence boundary:       the previous sentence, if it is at most CHUNK_OVERLAP chars;
                                  otherwise no overlap;
    inside a long sentence:       up to CHUNK_OVERLAP chars, starting at a word;
    inside one oversized token:   no overlap.
"""
import hashlib
import math
import re
from dataclasses import dataclass

from src.config import (
    CHILD_CHUNK_SIZE, CHILD_P90_MAX_CHARS, CHUNK_OVERLAP, PARENT_CHUNK_SIZE, PARENT_MAX_CHARS,
)
from src.ingestion.ids import make_abstract_id, make_child_id, make_parent_id, require_clean_id

EXTRACTION_METHODS = ("grobid", "pymupdf_fallback")
SECTION_STATUSES = ("retained", "skipped", "empty")

# A standalone reference-list heading, optionally numbered ("References", "7 References").
REFERENCE_LIST = re.compile(r"^(?:\d+(?:\.\d+)*\.?\s+)?(?:references|bibliography)$", re.IGNORECASE)
# The explicit skip policy: per extraction method, (reason, heading pattern) pairs. A
# "reference_list" skip also needs evidence from the extraction: the section must hold at
# least MIN_REFERENCE_ENTRIES recognised entries (pymupdf_fallback.split_reference_lists),
# because a heading alone doesn't say where the list ends.
SKIP_POLICY = {
    "grobid": [],
    "pymupdf_fallback": [("reference_list", REFERENCE_LIST)],
}
MIN_REFERENCE_ENTRIES = 5

MIN_PARENT_TAIL = 200  # a last parent shorter than this joins the previous one (if it fits PARENT_MAX_CHARS)
MIN_CHILD_TAIL = 100   # a last child with less new text than this joins the previous one (if it stays
                       # within CHILD_P90_MAX_CHARS, so merging can never push the p90 over its limit)

_WS = re.compile(r"\s+")
_PARAGRAPH_BREAK = re.compile(r"\n[ \t\r\f\v]*\n")
# Words that end in "." without ending a sentence ("Fig. 2", "et al. (2020)", "e.g. BERT").
ABBREVIATIONS = {
    "fig", "figs", "eq", "eqs", "eqn", "sec", "secs", "tab", "tabs", "al", "e.g", "i.e", "cf", "vs",
    "no", "nos", "ref", "refs", "resp", "approx", "dr", "mr", "mrs", "ms", "prof", "st", "vol", "pp",
    "ch", "app", "appx", "thm", "lem", "def", "prop", "alg", "ex", "etc",
}
_SENTENCE_END = re.compile(r"[.!?][\"')\]”’]*(?= )")
_OPENERS = "\"'([“‘"


def normalize(text: str | None) -> str:
    """Every run of whitespace becomes one space; leading and trailing whitespace goes."""
    return _WS.sub(" ", text or "").strip()


def text_sha256(normalized_text: str) -> str:
    return hashlib.sha256(normalized_text.encode("utf-8")).hexdigest()


def fingerprint(text: str | None) -> str:
    """SHA-256 of the normalized text: a line wrap doesn't change it, a lost space or letter does."""
    return text_sha256(normalize(text))


def section_label(heading: str, section_num: str) -> str:
    h = normalize(heading)
    if h:
        return h.upper()
    return f"SECTION_{section_num}" if section_num else "BODY"


# --- the source-section record --------------------------------------------------------------

def policy_status(method: str, heading: str, chars: int, reference_entries: int = 0) -> tuple[str, str | None]:
    """
    The skip policy as one function of what the source-section record holds, so the
    validator can re-apply it to every recorded section: (status, reason).
    """
    if method not in SKIP_POLICY:
        raise ValueError(f"unknown extraction method {method!r}")
    if chars == 0:
        return "empty", None
    for reason, pattern in SKIP_POLICY[method]:
        if pattern.match(normalize(heading)) and reference_entries >= MIN_REFERENCE_ENTRIES:
            return "skipped", reason
    return "retained", None


def section_status(heading: str, text: str, method: str, reference_entries: int = 0) -> tuple[str, str | None]:
    return policy_status(method, heading, len(normalize(text)), reference_entries)


def abstract_source(paper: dict, metadata: dict) -> tuple[str, str | None]:
    """(text, source): the extracted (GROBID) abstract, else the metadata abstract, else ("", None)."""
    if normalize(paper.get("abstract")):
        return paper["abstract"], "grobid"
    if normalize(metadata.get("abstract")):
        return metadata["abstract"], "metadata"
    return "", None


def source_record(paper: dict, metadata: dict) -> dict:
    """Every section the extraction found, with its status, length and fingerprint (from its text)."""
    method = paper.get("extraction_method", "grobid")
    sections = []
    for i, s in enumerate(paper.get("sections") or []):
        entries = s.get("reference_entries", 0)
        status, reason = section_status(s.get("heading", ""), s.get("text", ""), method, entries)
        text = normalize(s.get("text", ""))
        entry = {"index": i, "heading": s.get("heading", ""), "section_num": s.get("section_num", ""),
                 "status": status, "reason": reason, "chars": len(text), "sha256": text_sha256(text)}
        if "reference_entries" in s:  # the evidence for a reference-list skip (fallback only)
            entry["reference_entries"] = entries
        sections.append(entry)
    text, source = abstract_source(paper, metadata)
    abstract = None if source is None else {"source": source, "chars": len(normalize(text)),
                                            "sha256": fingerprint(text)}
    return {"arxiv_id": paper["arxiv_id"], "extraction_method": method, "abstract": abstract,
            "sections": sections}


def empty_record(arxiv_id: str, method: str | None = None) -> dict:
    """The record of a target that has no extraction (no PDF, or the fallback couldn't read it)."""
    return {"arxiv_id": arxiv_id, "extraction_method": method, "abstract": None, "sections": []}


# --- splitting one section ------------------------------------------------------------------------

@dataclass(frozen=True)
class Piece:
    start: int
    end: int
    after: str       # the boundary after it: "para", "sent", "word", "char" or "end"
    sent_start: int  # the sentence it belongs to (for the overlap rule)
    sent_end: int


class SectionText:
    """A section's normalized text, with its paragraph and sentence boundaries (computed once)."""

    def __init__(self, paragraphs: list[str]):
        self.text = " ".join(paragraphs)
        self.paragraphs, pos = [], 0
        for p in paragraphs:
            self.paragraphs.append((pos, pos + len(p)))
            pos += len(p) + 1
        self.breaks = [end for _, end in self.paragraphs[:-1]]  # the space between two paragraphs
        self.sentences = [self._sentences(s, e) for s, e in self.paragraphs]

    def _sentences(self, start: int, end: int) -> list[tuple[int, int]]:
        spans, s = [], start
        for m in _SENTENCE_END.finditer(self.text, start, end):
            space = m.end()
            if space + 1 >= end or not self._starts_sentence(space + 1) or self._abbreviation(m.start()):
                continue
            spans.append((s, space))
            s = space + 1
        spans.append((s, end))
        return spans

    def _starts_sentence(self, i: int) -> bool:
        c = self.text[i]
        if c in _OPENERS and i + 1 < len(self.text):
            c = self.text[i + 1]
        return c.isupper()

    def _abbreviation(self, dot: int) -> bool:
        word_start = self.text.rfind(" ", 0, dot) + 1
        word = self.text[word_start:dot].lstrip(_OPENERS).lower()
        return word in ABBREVIATIONS or (len(word) == 1 and word.isalpha())

    def render(self, start: int, end: int) -> str:
        """The chunk text for [start, end): the normalized slice, paragraph ends shown as line breaks."""
        out, pos = [], start
        for b in self.breaks:
            if start <= b < end:
                out.append(self.text[pos:b])
                out.append("\n")
                pos = b + 1
        out.append(self.text[pos:end])
        return "".join(out)

    # Pieces, each at most `limit` chars: sentences, else words, else characters.
    def sentence_pieces(self, start: int, end: int, limit: int, mark_end: bool = True) -> list[Piece]:
        pieces = []
        for p_index, (ps, pe) in enumerate(self.paragraphs):
            if pe <= start or ps >= end:
                continue
            for ss, se in self.sentences[p_index]:
                s, e = max(ss, start), min(se, end)
                if s >= e:
                    continue
                after = "para" if e == pe else "sent"
                pieces.extend(self._word_pieces(s, e, limit, after, (ss, se)))
        return self._mark_end(pieces, end) if mark_end else pieces

    def paragraph_pieces(self, limit: int) -> list[Piece]:
        pieces = []
        for ps, pe in self.paragraphs:
            if pe - ps <= limit:
                pieces.append(Piece(ps, pe, "para", ps, pe))
            else:
                pieces.extend(self.sentence_pieces(ps, pe, limit, mark_end=False))
        return self._mark_end(pieces, len(self.text))

    def _word_pieces(self, s: int, e: int, limit: int, after: str, sentence: tuple[int, int]) -> list[Piece]:
        if e - s <= limit:
            return [Piece(s, e, after, *sentence)]
        words, pos = [], s
        while pos < e:
            space = self.text.find(" ", pos, e)
            w_end = e if space == -1 else space
            if w_end - pos <= limit:
                words.append(Piece(pos, w_end, "word", *sentence))
            else:  # one oversized token: cut into equal character pieces
                n = math.ceil((w_end - pos) / limit)
                cuts = [pos + round(k * (w_end - pos) / n) for k in range(n + 1)]
                words.extend(Piece(a, b, "char", *sentence) for a, b in zip(cuts, cuts[1:]))
                words[-1] = Piece(words[-1].start, words[-1].end, "word", *sentence)
            pos = w_end + 1
        groups = pack(words, limit)
        out = [Piece(g[0].start, g[-1].end, g[-1].after, *sentence) for g in groups]
        out[-1] = Piece(out[-1].start, out[-1].end, after, *sentence)
        return out

    @staticmethod
    def _mark_end(pieces: list[Piece], end: int) -> list[Piece]:
        if pieces and pieces[-1].end == end:
            last = pieces[-1]
            pieces[-1] = Piece(last.start, last.end, "end", last.sent_start, last.sent_end)
        return pieces


def pack(pieces: list[Piece], limit: int) -> list[list[Piece]]:
    """
    Consecutive pieces (each <= limit) into groups of at most `limit` chars, balanced around
    total / ceil(total / limit) so the last group isn't a tiny leftover.
    """
    total = pieces[-1].end - pieces[0].start
    goal = total / max(1, math.ceil(total / limit))
    groups = [[pieces[0]]]
    for p in pieces[1:]:
        cur = groups[-1]
        now, with_p = cur[-1].end - cur[0].start, p.end - cur[0].start
        if with_p <= goal or (with_p <= limit and with_p - goal < goal - now):
            cur.append(p)
        else:
            groups.append([p])
    return groups


def _span(group: list[Piece]) -> tuple[int, int]:
    return group[0].start, group[-1].end


def parent_spans(st: SectionText) -> list[tuple[int, int]]:
    groups = pack(st.paragraph_pieces(PARENT_CHUNK_SIZE), PARENT_CHUNK_SIZE)
    if len(groups) > 1:
        last, prev = _span(groups[-1]), _span(groups[-2])
        if last[1] - last[0] < MIN_PARENT_TAIL and last[1] - prev[0] <= PARENT_MAX_CHARS:
            groups[-2:] = [groups[-2] + groups[-1]]
    return [_span(g) for g in groups]


def _overlap_start(st: SectionText, prev: list[Piece]) -> int | None:
    """Where the next child starts repeating the end of `prev` (the previous child), or None."""
    last, prev_start = prev[-1], prev[0].start
    if last.after in ("sent", "para"):
        s = max(last.sent_start, prev_start)
        return s if last.end - s <= CHUNK_OVERLAP and s == last.sent_start else None
    if last.after == "word":  # inside a long sentence: up to CHUNK_OVERLAP chars, from a word start
        lo = max(prev_start, last.sent_start, last.end - CHUNK_OVERLAP)
        if lo > prev_start and st.text[lo - 1] != " ":
            space = st.text.find(" ", lo, last.end)
            lo = -1 if space == -1 else space + 1
        return lo if 0 <= lo < last.end else None
    return None  # inside one oversized token


def child_spans(st: SectionText, parent: tuple[int, int]) -> list[tuple[int, int, int]]:
    """(char_start, char_end, overlap_chars) of each child of one parent."""
    groups = pack(st.sentence_pieces(parent[0], parent[1], CHILD_CHUNK_SIZE), CHILD_CHUNK_SIZE)

    def starts(gs):
        out = [gs[0][0].start]
        for prev, g in zip(gs, gs[1:]):
            o = _overlap_start(st, prev)
            out.append(g[0].start if o is None else o)
        return out

    if len(groups) > 1:
        tail_new = groups[-1][-1].end - groups[-1][0].start
        merged_start = starts(groups[:-1])[-1]
        if tail_new < MIN_CHILD_TAIL and groups[-1][-1].end - merged_start <= CHILD_P90_MAX_CHARS:
            groups[-2:] = [groups[-2] + groups[-1]]
    out = []
    for i, (s, g) in enumerate(zip(starts(groups), groups)):
        overlap = groups[i - 1][-1].end - s if i and s < g[0].start else 0
        out.append((s, g[-1].end, overlap))
    return out


def section_paragraphs(section: dict) -> list[str]:
    raw = section.get("paragraphs")
    if raw is None:
        raw = _PARAGRAPH_BREAK.split(section.get("text", ""))
    return [p for p in (normalize(x) for x in raw) if p]


# --- one paper ---------------------------------------------------------------------------------------

def chunk_paper(paper: dict, metadata: dict) -> dict:
    """
    One paper's extraction -> its abstract, parent and child chunks and its source-section
    record. Deterministic: identical inputs give identical chunks, in the same order.
    """
    arxiv_id = require_clean_id(paper["arxiv_id"])  # same ID for chunk fields and chunk IDs
    method = paper.get("extraction_method", "grobid")
    if method not in EXTRACTION_METHODS:
        raise ValueError(f"unknown extraction method {method!r}")
    record = source_record({**paper, "extraction_method": method}, metadata)
    base_meta = {
        "arxiv_id": arxiv_id,
        "title": metadata.get("title", paper.get("title", "")),
        "authors": metadata.get("authors", paper.get("authors", [])),
        "published": metadata.get("published", ""),
        "year": metadata.get("published", "")[:4],
        "categories": metadata.get("categories", []),
        "primary_category": metadata.get("primary_category", ""),
        "extraction_method": method,
    }

    abstract_chunks = []
    abstract_text, source = abstract_source(paper, metadata)
    if source is not None:
        text = normalize(abstract_text)
        abstract_chunks.append({**base_meta, "chunk_id": make_abstract_id(arxiv_id), "chunk_type": "abstract",
                                "section": "ABSTRACT", "section_heading": "Abstract", "abstract_source": source,
                                "text": text, "parent_chunk_id": None, "char_count": len(text)})

    parent_chunks, child_chunks = [], []
    sections = paper.get("sections") or []
    for entry in record["sections"]:
        if entry["status"] != "retained":
            continue
        section = sections[entry["index"]]
        st = SectionText(section_paragraphs(section))
        if not st.text:  # nothing to chunk; the validator reports the retained section as missing
            continue
        heading, num = section.get("heading", ""), section.get("section_num", "")
        where = {"section": section_label(heading, num), "section_heading": heading, "section_num": num,
                 "section_index": entry["index"]}
        for ps, pe in parent_spans(st):
            parent_id = make_parent_id(arxiv_id, len(parent_chunks))
            text = st.render(ps, pe)
            parent_chunks.append({**base_meta, "chunk_id": parent_id, "chunk_type": "parent", **where,
                                  "char_start": ps, "char_end": pe, "text": text, "parent_chunk_id": None,
                                  "char_count": len(text)})
            for cs, ce, overlap in child_spans(st, (ps, pe)):
                text = st.render(cs, ce)
                child_chunks.append({**base_meta, "chunk_id": make_child_id(parent_id, len(child_chunks)),
                                     "chunk_type": "child", **where, "char_start": cs, "char_end": ce,
                                     "overlap_chars": overlap, "text": text, "parent_chunk_id": parent_id,
                                     "char_count": len(text)})

    statuses = [e["status"] for e in record["sections"]]
    return {
        "arxiv_id": arxiv_id,
        "abstract_chunks": abstract_chunks,
        "parent_chunks": parent_chunks,
        "child_chunks": child_chunks,
        "source": record,
        "stats": {
            "abstract_chunks": len(abstract_chunks),
            "parent_chunks": len(parent_chunks),
            "child_chunks": len(child_chunks),
            "sections_found": len(statuses),
            "sections_retained": statuses.count("retained"),
            "sections_skipped": statuses.count("skipped"),
            "references": len(paper.get("references", [])),
        },
    }
