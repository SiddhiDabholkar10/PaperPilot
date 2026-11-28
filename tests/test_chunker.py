"""
The shared chunker (plan item 1.6). Every test checks sizes *and* text preservation: a
splitter could meet every size target by silently dropping text.

assert_preserved() rebuilds each retained section from its parents, and each parent from
its children, directly from the source text (independent of the validator's code), then
also runs the validator's checks on the result.
"""
import json
from pathlib import Path

import pytest

from src.config import CHILD_MAX_CHARS, CHILD_P90_MAX_CHARS, CHUNK_OVERLAP, PARENT_MAX_CHARS
from src.ingestion import chunker, validator
from src.ingestion.chunker import SectionText, chunk_paper, fingerprint, normalize

META = {"title": "A title", "authors": ["A. Author"], "published": "2024-01-05 00:00:00+00:00",
        "categories": ["cs.CL"], "primary_category": "cs.CL", "abstract": "The metadata abstract of this paper."}


def section(heading, *paragraphs, num=""):
    return {"heading": heading, "section_num": num, "paragraphs": list(paragraphs), "text": "\n\n".join(paragraphs)}


def paper(*sections, abstract="The GROBID abstract.", method="grobid", pid="2401.00001"):
    return {"arxiv_id": pid, "extraction_method": method, "abstract": abstract, "sections": list(sections)}


def prose(n_chars, start=0):
    """Ordinary sentences (about 80 chars each) until the text has at least n_chars."""
    out, i = [], start
    while len(" ".join(out)) < n_chars:
        out.append(f"Sentence number {i} explains how the retriever ranks passage {i} for a query.")
        i += 1
    return " ".join(out)


def sentence(length, word="token"):
    """One sentence of exactly `length` chars, starting with a capital and ending with '.'."""
    body = (" ".join([word] * length))[:length - 1]
    if body.endswith(" "):
        body = body[:-1] + "x"
    return body[0].upper() + body[1:] + "."


def by_start(chunks):
    return sorted(chunks, key=lambda c: c["char_start"])


def assert_preserved(p, result):
    record = result["source"]
    sections = p["sections"]
    assert [e["index"] for e in record["sections"]] == list(range(len(sections)))
    for entry in record["sections"]:
        expected = normalize(sections[entry["index"]]["text"])
        assert (entry["chars"], entry["sha256"]) == (len(expected), fingerprint(expected))
        parents = by_start([c for c in result["parent_chunks"] if c["section_index"] == entry["index"]])
        kids_all = [c for c in result["child_chunks"] if c["section_index"] == entry["index"]]
        if entry["status"] != "retained":
            assert not parents and not kids_all
            continue
        assert parents, f"retained section {entry['index']} has no chunks"
        rebuilt = ""
        for parent in parents:
            assert len(parent["text"]) <= PARENT_MAX_CHARS
            assert len(parent["text"]) == parent["char_end"] - parent["char_start"] == parent["char_count"]
            assert normalize(parent["text"]) == expected[parent["char_start"]:parent["char_end"]]
            gap = expected[len(rebuilt):parent["char_start"]]
            assert gap in ("", " ")  # parents never overlap and never skip text
            rebuilt += gap + normalize(parent["text"])
            kids = by_start([c for c in kids_all if c["parent_chunk_id"] == parent["chunk_id"]])
            covered = parent["char_start"]
            assert kids and kids[0]["char_start"] == parent["char_start"]
            for k in kids:
                assert len(k["text"]) <= CHILD_MAX_CHARS
                assert parent["char_start"] <= k["char_start"] < k["char_end"] <= parent["char_end"]
                assert normalize(k["text"]) == expected[k["char_start"]:k["char_end"]]
                assert k["char_start"] <= covered + 1
                if k["char_start"] == covered + 1:
                    assert expected[covered] == " "
                assert k["overlap_chars"] == max(0, covered - k["char_start"]) <= CHUNK_OVERLAP
                covered = k["char_end"]
            assert covered == parent["char_end"]
        assert rebuilt == expected
    f = validator.Findings()
    validator.check_chunks(result["abstract_chunks"], result["parent_chunks"], result["child_chunks"], f)
    validator.check_text([record], result["abstract_chunks"], result["parent_chunks"], result["child_chunks"], f)
    assert sum(f.counts.values()) == 0, dict(f.samples)


# --- the plan's cases --------------------------------------------------------------------------

def test_a_long_paragraph_is_split_into_sized_parents_and_children():
    p = paper(section("Method", prose(5000)))
    r = chunk_paper(p, META)
    assert len(r["parent_chunks"]) >= 4
    assert all(len(c["text"]) <= 1500 for c in r["parent_chunks"])
    assert all(len(c["text"]) <= 400 + 1 + CHUNK_OVERLAP for c in r["child_chunks"])
    assert all(c["text"].endswith(".") for c in r["parent_chunks"])  # cut between sentences
    assert_preserved(p, r)


def test_a_single_giant_sentence_is_split_by_words_with_word_aligned_overlap():
    giant = " ".join(f"word{i}" for i in range(700))  # about 5,000 chars, no sentence end
    p = paper(section("Method", giant))
    r = chunk_paper(p, META)
    assert len(r["child_chunks"]) > 10
    for c in r["child_chunks"]:
        assert c["text"].startswith("word")  # never starts mid-word
        assert c["overlap_chars"] <= CHUNK_OVERLAP
    assert any(c["overlap_chars"] for c in r["child_chunks"])  # inside a long sentence: overlap
    assert_preserved(p, r)


def test_a_2500_char_unbroken_token_keeps_every_character():
    token = "Qx7+/a" * 417  # 2,502 chars, no space: split by characters
    p = paper(section("Data", f"Before the blob. {token} After the blob."))
    r = chunk_paper(p, META)
    joined = "".join(normalize(c["text"]) for c in by_start(r["parent_chunks"]))
    assert token in joined
    assert all(len(c["text"]) <= CHILD_MAX_CHARS for c in r["child_chunks"])
    assert_preserved(p, r)


def test_a_short_tail_is_merged_into_the_previous_parent():
    head = " ".join(["alpha"] * 247)  # 1,481 chars, one paragraph
    tail = "The short tail sentence is right here."
    p = paper(section("Results", head, tail))
    r = chunk_paper(p, META)
    assert len(r["parent_chunks"]) == 1  # not a 38-char leftover parent
    assert len(r["parent_chunks"][0]["text"]) == len(head) + 1 + len(tail) <= PARENT_MAX_CHARS
    assert_preserved(p, r)


def test_a_short_section_is_one_parent_with_one_equal_child():
    p = paper(section("Conclusion", "We show X works."))
    r = chunk_paper(p, META)
    assert [c["text"] for c in r["parent_chunks"]] == [c["text"] for c in r["child_chunks"]] == ["We show X works."]
    assert_preserved(p, r)


def test_a_short_meaningful_conclusion_after_a_normal_section_is_kept():
    """v1 dropped every section under 100 chars."""
    conclusion = "Retrieval improves recall by 12 points."
    p = paper(section("Results", prose(2000)), section("Conclusion", conclusion))
    r = chunk_paper(p, META)
    assert [e["status"] for e in r["source"]["sections"]] == ["retained", "retained"]
    assert [c["text"] for c in r["parent_chunks"] if c["section_index"] == 1] == [conclusion]
    assert [c["section"] for c in r["parent_chunks"] if c["section_index"] == 1] == ["CONCLUSION"]
    assert_preserved(p, r)


def test_an_empty_section_is_recorded_and_has_no_chunks():
    p = paper(section("Results", prose(600)), section("Figure 3", "   "), section("Conclusion", "Done here."))
    r = chunk_paper(p, META)
    assert [(e["status"], e["chars"]) for e in r["source"]["sections"]][1] == ("empty", 0)
    assert {c["section_index"] for c in r["parent_chunks"]} == {0, 2}
    assert_preserved(p, r)


def test_unicode_math_and_angle_brackets_survive():
    """v1 deleted everything between a '<' and a later '>' (90,414 chars in 181 real papers)."""
    special = ("We bound the loss: x < 50 and y > 3 for every token <EOS> we emit. "
               "The bound α ≤ β holds for all θ ∈ Θ, with ∑ᵢ wᵢ = 1 and E = mc² (1). "
               "Row: 16.308 100.00 5.624. 中文 tokens and emoji 🤗 count too. Café, naïve, résumé.")
    p = paper(section("Analysis", prose(500), special, prose(500, start=50)))
    r = chunk_paper(p, META)
    parents = " ".join(normalize(c["text"]) for c in by_start(r["parent_chunks"]))
    for piece in ["x < 50 and y > 3", "<EOS>", "α ≤ β", "θ ∈ Θ", "∑ᵢ wᵢ = 1", "E = mc² (1)", "16.308 100.00 5.624",
                  "中文", "🤗", "Café, naïve, résumé."]:
        assert piece in parents
    assert_preserved(p, r)


def test_two_identically_headed_sections_are_identified_by_extraction_order():
    p = paper(section("Results", prose(700)), section("Results", prose(900, start=100)),
              section("Conclusion", "It works."))
    r = chunk_paper(p, META)
    entries = r["source"]["sections"]
    assert [e["heading"] for e in entries[:2]] == ["Results", "Results"]
    assert entries[0]["sha256"] != entries[1]["sha256"]
    assert {c["section_index"] for c in r["parent_chunks"]} == {0, 1, 2}
    assert_preserved(p, r)


# --- overlap: the agreed boundary rule -------------------------------------------------------------

def test_a_short_previous_sentence_is_repeated_whole():
    s1, short, s3 = sentence(300), "Short one here.", sentence(300, "value")
    p = paper(section("Method", f"{s1} {short} {s3}"))
    r = chunk_paper(p, META)
    second = r["child_chunks"][1]
    assert second["text"].startswith(f"{short} Value")
    assert second["overlap_chars"] == len(short) <= CHUNK_OVERLAP
    assert_preserved(p, r)


def test_a_long_previous_sentence_is_not_repeated():
    s1, medium, s3 = sentence(300), sentence(70, "medium"), sentence(300, "value")
    p = paper(section("Method", f"{s1} {medium} {s3}"))
    r = chunk_paper(p, META)
    second = r["child_chunks"][1]
    assert second["text"].startswith("Value") and second["overlap_chars"] == 0
    assert_preserved(p, r)


def test_fig_2_and_et_al_do_not_end_a_sentence():
    first = "We follow Smith et al. (2020) as shown in Fig. 2 and Eq. 3, e.g. BERT in Tab. A of the paper."
    text = f"{first} Then we stop! Did it work? Yes."
    st = SectionText([text])
    assert [text[s:e] for s, e in st.sentences[0]] == [first, "Then we stop!", "Did it work?", "Yes."]


def test_overlap_follows_the_rule_for_short_long_and_fig_2_sentences():
    parts = []
    for i in range(12):
        parts += [f"See Fig. {i} for run {i}.", sentence(170, "result"), f"It held in case {i}.", sentence(90, "note"),
                  sentence(300, "alpha"), f"Short {i} here.", sentence(300, "beta")]
    text = " ".join(parts)  # one paragraph; every sentence is under 400, so cuts fall between sentences
    p = paper(section("Results", text))
    r = chunk_paper(p, META)
    spans = SectionText([text]).sentences[0]
    assert "See Fig. 3 for run 3." in {text[s:e] for s, e in spans}  # "Fig." didn't end a sentence
    sentence_ending_at = {e: s for s, e in spans}
    kids = r["child_chunks"]
    for prev, c in zip(kids, kids[1:]):
        end = prev["char_end"]
        start = sentence_ending_at[end]  # every child ends at a sentence end
        if c["parent_chunk_id"] != prev["parent_chunk_id"] or end - start > CHUNK_OVERLAP:
            assert (c["char_start"], c["overlap_chars"]) == (end + 1, 0)  # new parent, or a long sentence
        else:
            assert (c["char_start"], c["overlap_chars"]) == (start, end - start)  # the whole short sentence
    assert any(c["overlap_chars"] for c in kids) and any(not c["overlap_chars"] for c in kids[1:])
    assert_preserved(p, r)


# --- the 2311.17035 regression case ---------------------------------------------------------------

def _news(n_chars, seed):
    out, i = [], 0
    while len(" ".join(out)) < n_chars:
        out.append(f"Report {seed}-{i}: the senator met officials in Pennsylvania on May {i % 28 + 1}, "
                   f"and the committee published its {i}th statement about the nomination.")
        i += 1
    return " ".join(out)[:n_chars].rstrip()


def test_four_verbatim_sections_like_2311_17035_split_and_keep_their_identity():
    """Same heading, blank section numbers, one 64,700-char paragraph: decision 2A keeps them all."""
    lengths = [64_700, 25_641, 10_394, 6_913]
    p = paper(section("Introduction", prose(1200)),
              *[section("Verbatim Extracted Text", _news(n, k)) for k, n in enumerate(lengths)])
    r = chunk_paper(p, META)
    assert [e["status"] for e in r["source"]["sections"]] == ["retained"] * 5
    assert [e["chars"] for e in r["source"]["sections"][1:]] == [len(normalize(_news(n, k))) for k, n in enumerate(lengths)]
    sizes = [len(c["text"]) for c in r["child_chunks"]]
    assert max(sizes) <= CHILD_MAX_CHARS and validator.p90(sizes) <= CHILD_P90_MAX_CHARS
    assert max(len(c["text"]) for c in r["parent_chunks"]) <= PARENT_MAX_CHARS
    assert_preserved(p, r)


REAL = Path(__file__).resolve().parents[1] / "data" / "processed" / "grobid" / "2311.17035.json"


@pytest.mark.skipif(not REAL.exists(), reason="the real cached extraction is only on the development machine")
def test_the_real_2311_17035_extraction():
    p = json.loads(REAL.read_text(encoding="utf-8"))
    r = chunk_paper(p, {"title": p["title"], "published": "2023-11-28", "abstract": ""})
    verbatim = [e for e in r["source"]["sections"] if e["heading"] == "Verbatim Extracted Text"]
    assert [(e["index"], e["status"]) for e in verbatim] == [(33, "retained"), (34, "retained"),
                                                             (35, "retained"), (36, "retained")]
    assert verbatim[0]["chars"] > 64_000
    assert_preserved(p, r)


# --- abstract, record, policy, determinism -------------------------------------------------------------

@pytest.mark.parametrize("grobid_abstract,source,text", [
    ("  We study   retrieval.\n", "grobid", "We study retrieval."),
    ("", "metadata", META["abstract"]),
    ("   \n ", "metadata", META["abstract"]),  # empty, as for 2311.17301, 2404.05656, 2509.05006
])
def test_the_abstract_falls_back_to_the_metadata_abstract(grobid_abstract, source, text):
    r = chunk_paper(paper(section("Intro", prose(300)), abstract=grobid_abstract), META)
    [a] = r["abstract_chunks"]
    assert (a["text"], a["abstract_source"]) == (text, source)
    assert r["source"]["abstract"] == {"source": source, "chars": len(text), "sha256": fingerprint(text)}


def test_no_abstract_anywhere_means_no_abstract_chunk():
    r = chunk_paper(paper(section("Intro", prose(300)), abstract=""), {**META, "abstract": ""})
    assert r["abstract_chunks"] == [] and r["source"]["abstract"] is None


def test_the_fallback_uses_the_metadata_abstract():
    r = chunk_paper(paper(section("Intro", prose(300)), abstract="", method="pymupdf_fallback"), META)
    assert r["abstract_chunks"][0]["abstract_source"] == "metadata"


def test_the_fingerprint_ignores_line_wraps_but_not_lost_spaces():
    assert fingerprint("it had no\neffect") == fingerprint("it had  no effect ")
    assert fingerprint("it had noeffect") != fingerprint("it had no effect")


@pytest.mark.parametrize("heading", ["References", "Reference", "Bibliography"])
def test_grobid_never_skips_a_section_by_heading(heading):
    """GROBID files reference lists separately: in 1409.0473, 'Reference' heads example translations."""
    r = chunk_paper(paper(section(heading, "Ce type d'expérience entre dans le cadre des efforts.")), META)
    assert r["source"]["sections"][0]["status"] == "retained" and r["parent_chunks"]


@pytest.mark.parametrize("heading,entries,status", [
    ("References", 6, "skipped"), ("7 References", 6, "skipped"), ("BIBLIOGRAPHY", 9, "skipped"),
    ("References", 4, "retained"),     # too little evidence that the text is the list itself
    ("References", None, "retained"),  # no evidence recorded at all
    ("References to prior work", 6, "retained"), ("Reference", 6, "retained"), ("Acknowledgments", 6, "retained"),
    ("Appendix", 6, "retained"),
])
def test_the_fallback_skips_only_standalone_reference_lists_with_evidence(heading, entries, status):
    s = section(heading, "[1] A. Author. A paper title. 2020.")
    if entries is not None:
        s["reference_entries"] = entries
    p = paper(s, method="pymupdf_fallback")
    r = chunk_paper(p, META)
    entry = r["source"]["sections"][0]
    assert entry["status"] == status
    assert entry["reason"] == ("reference_list" if status == "skipped" else None)
    assert bool(r["parent_chunks"]) == (status == "retained")
    assert_preserved(p, r)


def test_identical_inputs_give_identical_chunks():
    p = paper(section("Results", prose(3000)), section("Results", prose(800, start=7)), section("End", "Fin."))
    assert json.dumps(chunk_paper(p, META)) == json.dumps(chunk_paper(p, META))


def test_an_unknown_extraction_method_is_refused():
    with pytest.raises(ValueError):
        chunk_paper(paper(section("Intro", "Text."), method="ocr"), META)


def test_chunk_ids_follow_the_v1_scheme():
    r = chunk_paper(paper(section("Results", prose(2000))), META)
    assert r["abstract_chunks"][0]["chunk_id"] == "2401.00001::abstract"
    assert r["parent_chunks"][1]["chunk_id"] == "2401.00001::parent::0001"
    assert all(c["chunk_id"].startswith(c["parent_chunk_id"] + "::child::") for c in r["child_chunks"])
    assert [int(c["chunk_id"].rsplit("::", 1)[1]) for c in r["child_chunks"]] == list(range(len(r["child_chunks"])))


def test_the_special_text_survives_grobid_parsing_and_chunking():
    """The GROBID path: TEI escapes '<' and '>', and the parser and chunker keep them."""
    from src.ingestion.grobid_extractor import parse_tei_xml
    tei = """<TEI xmlns="http://www.tei-c.org/ns/1.0"><teiHeader><profileDesc><abstract><p>An abstract.</p>
    </abstract></profileDesc></teiHeader><text><body><div><head n="1">Introduction</head>
    <p>Tokens such as &lt;EOS&gt; and the comparison x &lt; y &gt; z appear here.</p>
    <p>E = m c 2 (1) and the row 16.308 100.00 5.624 and 42.</p></div></body></text></TEI>"""
    p = parse_tei_xml(tei, "2401.00001")
    r = chunk_paper(p, META)
    text = " ".join(normalize(c["text"]) for c in r["parent_chunks"])
    for piece in ["<EOS>", "x < y > z", "E = m c 2 (1)", "16.308 100.00 5.624 and 42."]:
        assert piece in text
    assert_preserved(p, r)
