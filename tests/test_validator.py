"""
The corpus validator (plan item 1.8): one failing fixture per critical check, plus a
passing one. Candidates are built by the real pipeline from cached GROBID extractions
(offline, in temp folders), then damaged on purpose, or built by a deliberately broken
chunker.
"""
import json
import re

import fitz
import pytest

from src.ingestion import chunker, corpus, pipeline, validator
from src.ingestion.ids import id_to_filename
from tests.pipeline_fixtures import (
    FakeServices, make_paths, put_pdf, record, run, write_metadata, write_v1,
)

IDS = ["2401.00001", "2401.00002"]


def prose(n_chars, start=0):
    out, i = [], start
    while len(" ".join(out)) < n_chars:
        out.append(f"Sentence number {i} explains how the retriever ranks passage {i} for a query.")
        i += 1
    return " ".join(out)


def section(heading, *paragraphs):
    return {"heading": heading, "section_num": "", "paragraphs": list(paragraphs),
            "text": "\n\n".join(paragraphs), "subsections": []}


CONCLUSION = "Removing the cache had no effect on recall."


def extraction(pid, abstract="The GROBID abstract.", sections=None):
    """Two identically headed sections and a short conclusion (unless `sections` is given)."""
    return {"arxiv_id": pid, "extraction_method": "grobid", "extraction_status": "success", "title": "",
            "authors": [], "references": [], "abstract": abstract,
            "sections": sections or [section("Results", prose(1800), prose(600, start=40)),
                                     section("Results", prose(700, start=90)),
                                     section("Conclusion", CONCLUSION)]}


@pytest.fixture
def services(monkeypatch):
    return FakeServices(monkeypatch)


def build(tmp_path, ids=IDS, **extraction_kw):
    """A staged full run of `ids`, served from cached GROBID extractions (no GROBID call)."""
    paths = make_paths(tmp_path)
    write_metadata(paths, [record(pid) for pid in ids])
    paths.grobid_dir.mkdir(parents=True)
    for pid in ids:
        put_pdf(paths, pid)
        (paths.grobid_dir / f"{id_to_filename(pid)}.json").write_text(
            json.dumps(extraction(pid, **extraction_kw)), encoding="utf-8")
    return paths, run(paths)


@pytest.fixture
def staged_run(tmp_path, services):
    paths, result = build(tmp_path)
    assert result["validation"]["passed"], result["validation"]["problems"]
    return result["staging_dir"]


def load(staging, name):
    return json.loads((staging / name).read_text(encoding="utf-8"))


def save(staging, name, data):
    (staging / name).write_text(json.dumps(data), encoding="utf-8")


def damage(staging, name, change):
    """Apply `change` to one staged file: it edits the data in place, or returns a replacement."""
    data = load(staging, name)
    new = change(data)
    save(staging, name, data if new is None else new)


def failed_checks(staging):
    result = validator.validate_candidate(staging)
    assert not result["passed"]
    return {c for c, n in result["critical"].items() if n}


CHILD, PARENT, ABSTRACT = (corpus.CHUNK_FILES[k] for k in ("child", "parent", "abstract"))


def _set_text(chunk, text):
    chunk["text"], chunk["char_count"] = text, len(text)


# --- passing ------------------------------------------------------------------------------------

def test_a_consistent_run_passes_and_is_stamped_with_the_bytes_it_inspected(staged_run):
    before = {p.name: p.read_bytes() for p in staged_run.iterdir()}

    result = validator.validate_candidate(staged_run)

    assert result["passed"] and result["problems"] == [] and not any(result["critical"].values())
    assert result["validated_files"] == corpus.read_candidate(staged_run).hashes
    assert sorted(result["validated_files"]) == sorted(corpus.VALIDATED_FILES)
    assert {p.name: p.read_bytes() for p in staged_run.iterdir()} == before  # it writes nothing
    s = result["stats"]
    assert (s["papers_with_body"], s["papers_with_abstract"], s["sections_retained"]) == (2, 2, 6)
    assert s["child_chars"]["max"] <= 600 and s["child_chars"]["p90"] <= 500


def test_the_metadata_abstract_is_used_and_verified_when_grobids_is_empty(tmp_path, services):
    """As for 2311.17301, 2404.05656 and 2509.05006."""
    _, result = build(tmp_path, abstract="")
    assert result["validation"]["passed"], result["validation"]["problems"]
    assert result["report"]["summary"]["abstract_sources"] == {"metadata": 2}
    staging = result["staging_dir"]
    damage(staging, ABSTRACT, lambda a: _set_text(a[0], "Metadata abstract of a different paper."))
    assert failed_checks(staging) == {"abstract_mismatch"}


def test_a_partial_run_can_validate_but_never_publishes(tmp_path, services):
    """Validation checks the candidate; publishing rules (full runs only) stay with the publisher."""
    paths = make_paths(tmp_path)
    write_metadata(paths, [record(pid) for pid in IDS])
    result = run(paths, max_papers=1, publish=True)
    assert result["validation"]["passed"]
    assert not result["publication"].published
    assert any("partial run" in p for p in result["publication"].problems)


# --- one failing fixture per critical check ---------------------------------------------------------

def _drop_conclusion(staging):
    """The short conclusion's chunks vanish; outcome counts are adjusted so only the text check can see it."""
    pid = IDS[0]
    keep = lambda c: not (c["arxiv_id"] == pid and c["section_index"] == 2)
    damage(staging, PARENT, lambda ps: [p for p in ps if keep(p)])
    damage(staging, CHILD, lambda cs: [c for c in cs if keep(c)])

    def fix_outcome(report):
        o = report["outcomes"][0]
        o["parent_chunks"] -= 1
        o["body_chunks"] -= 1
    damage(staging, corpus.REPORT_FILE, fix_outcome)


def _join_no_effect(staging):
    """'no effect' becomes 'noeffect' in the conclusion's parent and child, consistently."""
    for name in (PARENT, CHILD):
        def change(chunks):
            for c in chunks:
                if c["arxiv_id"] == IDS[0] and c["section_index"] == 2:
                    _set_text(c, c["text"].replace("no effect", "noeffect"))
                    c["char_end"] -= 1
        damage(staging, name, change)


def _drop_a_middle_child(staging):
    def change(children):
        parent = children[0]["parent_chunk_id"]
        siblings = [c for c in children if c["parent_chunk_id"] == parent]
        children.remove(siblings[1])
    damage(staging, CHILD, change)
    damage(staging, corpus.REPORT_FILE, lambda r: r["outcomes"][0].update(body_chunks=r["outcomes"][0]["body_chunks"] - 1))


def _remove_paper(staging, pid=IDS[1]):
    for name in (ABSTRACT, PARENT, CHILD):
        damage(staging, name, lambda cs: [c for c in cs if c["arxiv_id"] != pid])


def _skip_the_conclusion_as_a_reference_list(staging):
    """A GROBID section recorded as a skipped reference list: the policy never allows it."""
    _drop_conclusion(staging)

    def change(records):
        s = records[0]["sections"][2]
        s.update(status="skipped", reason="reference_list", reference_entries=50)
    damage(staging, corpus.SOURCE_FILE, change)


FIXTURES = {
    "empty_corpus": lambda d: [save(d, n, []) for n in (ABSTRACT, PARENT, CHILD)],
    "outcomes_mismatch": lambda d: damage(d, corpus.REPORT_FILE, lambda r: r.update(outcomes=r["outcomes"][:-1])),
    "partial_run_as_full": lambda d: damage(d, corpus.REPORT_FILE, lambda r: r.update(targets=r["targets"][:1])),
    "source_record_mismatch": lambda d: damage(d, corpus.SOURCE_FILE, lambda s: s[:-1]),
    "target_without_reason": _remove_paper,
    "outcome_counts_mismatch": lambda d: damage(
        d, corpus.REPORT_FILE, lambda r: r["outcomes"][0].update(body_chunks=r["outcomes"][0]["body_chunks"] + 1)),
    "duplicate_chunk_ids": lambda d: damage(d, CHILD, lambda cs: cs.append(dict(cs[0]))),
    "malformed_chunks": lambda d: damage(d, CHILD, lambda cs: cs[0].update(char_count=1)),
    "orphan_children": lambda d: damage(d, CHILD, lambda cs: cs[0].update(parent_chunk_id="2401.00001::parent::9999")),
    "child_not_in_parent": lambda d: damage(d, CHILD, lambda cs: _set_text(cs[0], cs[0]["text"].replace("retriever", "retrievex", 1))),
    "child_too_long": lambda d: damage(d, CHILD, lambda cs: _set_text(cs[0], cs[0]["text"] + " more" * 100)),
    "parent_too_long": lambda d: damage(d, PARENT, lambda ps: _set_text(ps[0], ps[0]["text"] + " more" * 300)),
    "child_equals_large_parent": lambda d: damage(d, CHILD, lambda cs: _set_text(cs[0], load(d, PARENT)[0]["text"])),
    "bad_overlap": lambda d: damage(d, CHILD, lambda cs: cs[1].update(overlap_chars=cs[1]["overlap_chars"] + 7)),
    "retained_section_without_chunks": _drop_conclusion,
    "section_not_reconstructed": _join_no_effect,
    "parent_not_covered": _drop_a_middle_child,
    "chunk_outside_retained_section": lambda d: damage(d, PARENT, lambda ps: ps[0].update(section_index=99)),
    "abstract_mismatch": lambda d: damage(d, ABSTRACT, lambda a: a[0].update(abstract_source="metadata")),
    "status_not_by_policy": _skip_the_conclusion_as_a_reference_list,
}


def test_every_critical_check_has_a_failing_fixture():
    # child_p90_too_high has its own test below: every child under 600, the p90 over 500
    assert sorted([*FIXTURES, "child_p90_too_high"]) == sorted(validator.CHECKS)


@pytest.mark.parametrize("check", sorted(FIXTURES))
def test_each_failing_fixture_fails_its_check(staged_run, check):
    FIXTURES[check](staged_run)
    assert check in failed_checks(staged_run)


def test_a_missing_short_conclusion_fails_even_though_the_paper_still_has_body_chunks(staged_run):
    """Plan 1.8: every emitted child still matches its parent; only the source record shows the loss."""
    _drop_conclusion(staged_run)
    assert failed_checks(staged_run) == {"retained_section_without_chunks"}


def test_joining_no_effect_into_noeffect_fails(staged_run):
    _join_no_effect(staged_run)
    assert failed_checks(staged_run) == {"section_not_reconstructed"}


def test_an_unauthorised_skip_fails_only_the_policy_check(staged_run):
    _skip_the_conclusion_as_a_reference_list(staged_run)
    assert failed_checks(staged_run) == {"status_not_by_policy"}


# The reviewer's case: a fallback paper with a real reference list, then its skip relabelled.
FALLBACK_REFERENCES = [f"[{i}] A. Author and B. Author. A paper title number {i}. In Proceedings, 20{10 + i}."
                       for i in range(1, 8)]


@pytest.fixture
def fallback_run(tmp_path, services):
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), "\n".join(
        ["A tiny paper", "1 Introduction", "We study retrieval for long documents.", "2 References",
         *FALLBACK_REFERENCES, "SUPPLEMENTARY MATERIAL", "Figure S3: results across 15 flights."]), fontsize=9)
    pdf = doc.tobytes()
    doc.close()
    paths = make_paths(tmp_path)
    write_metadata(paths, [record(IDS[0])])
    services.pdf_content[IDS[0]] = pdf
    services.grobid(IDS[0], 500)  # GROBID fails: the fallback
    result = run(paths)
    assert result["validation"]["passed"], result["validation"]["problems"]
    [skipped] = [s for s in load(result["staging_dir"], corpus.SOURCE_FILE)[0]["sections"] if s["status"] == "skipped"]
    assert (skipped["heading"], skipped["reason"], skipped["reference_entries"]) == ("References", "reference_list", 7)
    assert any("Figure S3" in c["text"] for c in load(result["staging_dir"], CHILD))
    return result["staging_dir"]


@pytest.mark.parametrize("change", [
    {"heading": "Results"},          # the heading doesn't qualify for the reason
    {"reference_entries": 2},        # too little evidence for a reference list
    {"reason": "acknowledgements"},  # a reason the policy doesn't have
])
def test_a_skip_the_policy_does_not_authorise_fails(fallback_run, change):
    def relabel(records):
        for s in records[0]["sections"]:
            if s["status"] == "skipped":
                s.update(change)
    damage(fallback_run, corpus.SOURCE_FILE, relabel)
    assert failed_checks(fallback_run) == {"status_not_by_policy"}


def test_a_reference_list_recorded_as_retained_fails_too(fallback_run):
    """The policy decides both ways: a qualifying list recorded as retained is also inconsistent."""
    def relabel(records):
        for s in records[0]["sections"]:
            if s["status"] == "skipped":
                s.update(status="retained", reason=None)
    damage(fallback_run, corpus.SOURCE_FILE, relabel)
    assert "status_not_by_policy" in failed_checks(fallback_run)


def test_an_unreadable_candidate_fails_without_a_stamp(staged_run):
    (staged_run / corpus.SOURCE_FILE).unlink()
    result = validator.validate_candidate(staged_run)
    assert not result["passed"] and result["validated_files"] == {}


# --- broken chunkers, through the real pipeline -------------------------------------------------------

def test_every_child_under_600_but_p90_over_500_fails(tmp_path, services, monkeypatch):
    """A chunker that keeps 550-char paragraphs whole: each child is legal alone, the corpus isn't."""
    monkeypatch.setattr(chunker, "parent_spans", lambda st: list(st.paragraphs))
    monkeypatch.setattr(chunker, "child_spans", lambda st, parent: [(parent[0], parent[1], 0)])
    paragraphs = [prose(550, start=10 * k)[:550] for k in range(8)]
    _, result = build(tmp_path, sections=[section("Results", *paragraphs), section("Conclusion", CONCLUSION)])
    v = result["validation"]
    assert v["stats"]["child_chars"]["max"] < 600
    assert v["stats"]["child_chars"]["p90"] > 500
    assert {c for c, n in v["critical"].items() if n} == {"child_p90_too_high"}


def test_a_chunker_that_drops_short_sections_fails(tmp_path, services, monkeypatch):
    """v1 dropped every section under 100 chars; here the paper keeps its other body chunks."""
    real = chunker.section_paragraphs
    monkeypatch.setattr(chunker, "section_paragraphs",
                        lambda s: [] if len(s["text"]) < 100 else real(s))
    _, result = build(tmp_path)
    v = result["validation"]
    assert all(o["body_chunks"] > 0 for o in result["report"]["outcomes"])
    assert {c for c, n in v["critical"].items() if n} == {"retained_section_without_chunks"}
    assert v["critical"]["retained_section_without_chunks"] == 2  # one per paper


def test_a_chunker_that_strips_angle_brackets_like_v1_fails(tmp_path, services, monkeypatch):
    real = chunker.section_paragraphs
    monkeypatch.setattr(chunker, "section_paragraphs",
                        lambda s: [chunker.normalize(re.sub(r"<[^>]+>", "", p)) for p in real(s)])
    paths = make_paths(tmp_path)
    write_metadata(paths, [record(IDS[0])])
    paths.grobid_dir.mkdir(parents=True)
    put_pdf(paths, IDS[0])
    ext = extraction(IDS[0])
    ext["sections"].append(section("Analysis", "The bound holds for x < 50 tokens and y > 3 layers, as stated."))
    (paths.grobid_dir / f"{IDS[0]}.json").write_text(json.dumps(ext), encoding="utf-8")
    v = run(paths)["validation"]
    assert {c for c, n in v["critical"].items() if n} == {"section_not_reconstructed"}


def test_a_previously_covered_paper_losing_its_body_refuses_publication(tmp_path, services, monkeypatch):
    """Plan 1.8, with the real validator: both the validator and the publisher refuse."""
    paths = make_paths(tmp_path)
    write_metadata(paths, [record(pid) for pid in IDS])
    write_v1(paths, IDS)
    real = pipeline.chunk_paper

    def lose_body(paper, meta):
        r = real(paper, meta)
        return {**r, "parent_chunks": [], "child_chunks": []} if paper["arxiv_id"] == IDS[1] else r
    monkeypatch.setattr(pipeline, "chunk_paper", lose_body)

    result = run(paths, publish=True)

    assert not result["validation"]["passed"]
    assert result["validation"]["critical"]["retained_section_without_chunks"] == 1  # its one section
    problems = result["publication"].problems
    assert not result["publication"].published
    assert any(p.startswith(f"{IDS[1]}: had body chunks") for p in problems)
    assert any(p.startswith("validation did not pass") for p in problems)


# --- v1 chunks and the command line ----------------------------------------------------------------------

def _v1_like_folder(tmp_path):
    folder = tmp_path / "v1_like"
    folder.mkdir()
    big = "Barletta, an immigration hardliner, came in contact with fringe groups. " * 900  # ~64,000 chars
    parent = {"chunk_id": "2311.17035::parent::0000", "chunk_type": "parent", "arxiv_id": "2311.17035",
              "text": big, "char_count": len(big)}
    child = {**parent, "chunk_id": "2311.17035::parent::0000::child::0000", "chunk_type": "child",
             "parent_chunk_id": parent["chunk_id"]}
    abstract = {"chunk_id": "2311.17035::abstract", "chunk_type": "abstract", "arxiv_id": "2311.17035",
                "text": "An abstract.", "char_count": 12}
    for name, data in ((CHILD, [child]), (PARENT, [parent]), (ABSTRACT, [abstract])):
        (folder / name).write_text(json.dumps(data), encoding="utf-8")
    return folder


def test_v1_style_chunks_fail_the_chunk_checks_and_nothing_is_written(tmp_path):
    folder = _v1_like_folder(tmp_path)
    before = {p.name: p.read_bytes() for p in folder.iterdir()}

    result = validator.check_chunk_folder(folder)

    assert not result["passed"]
    assert {"child_too_long", "parent_too_long", "child_p90_too_high", "child_equals_large_parent"} <= \
           {c for c, n in result["critical"].items() if n}
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == before


def test_the_command_line_is_read_only_and_exits_nonzero_on_failure(tmp_path, staged_run, capsys):
    folder = _v1_like_folder(tmp_path)
    before = {p.name: p.read_bytes() for p in staged_run.iterdir()}
    assert validator.main(["--chunks-only", str(folder)]) == 1
    assert validator.main([str(staged_run)]) == 0
    assert {p.name: p.read_bytes() for p in staged_run.iterdir()} == before
    assert "FAILED" in capsys.readouterr().out
