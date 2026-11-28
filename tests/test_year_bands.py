"""Tests for year-band relabelling (plan item 1.2). Synthetic data in temp folders only."""
import copy
import json
from pathlib import Path

import pytest

from scripts import relabel_year_bands as rl
from src.config import SEED_YEAR_BAND, YEAR_BANDS
from src.ingestion import year_bands as yb
from src.ingestion.fetch_seed_papers import SEED_PAPERS

FIRST, SECOND, THIRD, LAST = (b["label"] for b in YEAR_BANDS)


def _p(arxiv_id, year, band, **extra):
    return {"arxiv_id": arxiv_id, "title": f"Paper {arxiv_id}", "published": f"{year}-03-01 00:00:00+00:00",
            "year_band": band, **extra}


def _seeds():
    # Seeds published 2014-2021: years outside or inside the bands must not matter.
    return [{"arxiv_id": s["id"], "title": s["title"], "published": "2014-09-01 00:00:00+00:00",
             "year_band": SEED_YEAR_BAND, "is_seed": True} for s in SEED_PAPERS]


def _corpus():
    return [
        _p("2001.00001", 2020, "2020-foundational"),   # v1 alias: must be renamed
        _p("2001.00002", 2020, FIRST),
        _p("1901.00003", 2019, FIRST),
        _p("2201.00004", 2022, SECOND),
        _p("2301.00005", 2023, THIRD),
        _p("2601.00006", 2026, LAST),
        _p("2002.00007", 2020, "2020-foundational"),
    ] + _seeds()


# --- the rule ---------------------------------------------------------------------

@pytest.mark.parametrize("year,label", [(2019, FIRST), (2020, FIRST), (2021, SECOND), (2024, THIRD), (2026, LAST)])
def test_band_for_year(year, label):
    assert yb.band_for_year(year) == label


@pytest.mark.parametrize("year", [2018, 2027])
def test_band_for_year_outside_all_bands(year):
    with pytest.raises(ValueError):
        yb.band_for_year(year)


def test_relabel_renames_alias_and_never_touches_seeds():
    papers = _corpus()
    before = copy.deepcopy(papers)

    new, changes = yb.relabel_papers(papers)

    assert papers == before  # input not modified
    assert [(c["arxiv_id"], c["old"], c["new"]) for c in changes] == [
        ("2001.00001", "2020-foundational", FIRST),
        ("2002.00007", "2020-foundational", FIRST),
    ]
    seeds_after = [p for p in new if p.get("is_seed")]
    assert seeds_after == _seeds()
    assert yb.check_year_bands(new) == []


def test_relabel_is_idempotent():
    new, _ = yb.relabel_papers(_corpus())
    again, changes = yb.relabel_papers(new)
    assert changes == []
    assert again == new


def test_relabel_refuses_to_move_between_valid_bands():
    papers = _corpus() + [_p("2301.09999", 2023, SECOND)]  # valid label, wrong band
    with pytest.raises(yb.RelabelRefused, match="2301.09999"):
        yb.relabel_papers(papers)


def test_relabel_refuses_year_outside_all_bands():
    with pytest.raises(yb.RelabelRefused, match="1701.00001"):
        yb.relabel_papers([_p("1701.00001", 2017, "old-label")])


def test_relabel_refuses_a_label_that_is_not_the_approved_rename():
    """Only '2020-foundational' -> '2019-2020-foundational' is approved; an unknown label is refused."""
    with pytest.raises(yb.RelabelRefused, match="2401.07777"):
        yb.relabel_papers(_corpus() + [_p("2401.07777", 2024, "unexpected-label")])


def test_relabel_refuses_the_approved_alias_on_a_paper_from_another_band():
    with pytest.raises(yb.RelabelRefused, match="2301.08888"):
        yb.relabel_papers(_corpus() + [_p("2301.08888", 2023, "2020-foundational")])


def test_approved_renames_are_exactly_the_planned_one():
    assert yb.APPROVED_RENAMES == {"2020-foundational": FIRST}


def test_check_year_bands_flags_each_problem():
    papers = [
        _p("2001.00001", 2020, "2020-foundational"),                          # not a configured band
        _p("2301.00002", 2023, SECOND),                                       # band disagrees with year
        {**_seeds()[0], "year_band": FIRST},                                  # seed lost its label
        _p("2101.00003", 2021, SEED_YEAR_BAND),                               # non-seed using the seed label
    ]
    problems = yb.check_year_bands(papers)
    assert len(problems) == 4
    for pid in ["2001.00001", "2301.00002", SEED_PAPERS[0]["id"], "2101.00003"]:
        assert any(pid in p for p in problems)


# --- the script -------------------------------------------------------------------------

def _write(path, papers, newline="\r\n"):
    path.write_bytes(rl.dump(papers, newline))


def _enriched(papers):
    return [{**p, "citation_count": 7, "s2_status": "found"} for p in papers]


@pytest.fixture
def files(tmp_path):
    meta, enr = tmp_path / "papers_metadata.json", tmp_path / "papers_enriched.json"
    _write(meta, _corpus())
    _write(enr, _enriched(_corpus()))
    return meta, enr, tmp_path / "backups"


def test_dry_run_writes_nothing(files):
    meta, enr, backups = files
    before = (meta.read_bytes(), enr.read_bytes())

    assert rl.run([meta, enr], backups, apply=False) == 0

    assert (meta.read_bytes(), enr.read_bytes()) == before
    assert not backups.exists()


def test_apply_backs_up_then_changes_only_labels(files):
    meta, enr, backups = files
    before = {f: f.read_bytes() for f in (meta, enr)}

    assert rl.run([meta, enr], backups, apply=True) == 0

    for f in (meta, enr):
        assert (backups / (f.stem + rl.BACKUP_SUFFIX)).read_bytes() == before[f]
        assert rl.changed_lines(before[f], f.read_bytes()) == 2
        old, new = json.loads(before[f]), json.loads(f.read_bytes())
        assert [{k: v for k, v in p.items() if k != "year_band"} for p in old] == \
               [{k: v for k, v in p.items() if k != "year_band"} for p in new]
        assert yb.check_year_bands(new) == []
        assert b"\r\n" in f.read_bytes()  # line endings kept


def test_second_apply_writes_nothing(files):
    meta, enr, backups = files
    assert rl.run([meta, enr], backups, apply=True) == 0
    after_first = (meta.read_bytes(), enr.read_bytes(), sorted(p.name for p in backups.iterdir()))

    assert rl.run([meta, enr], backups, apply=True) == 0

    assert (meta.read_bytes(), enr.read_bytes(), sorted(p.name for p in backups.iterdir())) == after_first


def test_interrupted_apply_can_be_finished(files):
    """One file already relabelled, the other not: a re-run completes the second."""
    meta, enr, backups = files
    assert rl.run([meta], backups, apply=True) == 0

    assert rl.run([meta, enr], backups, apply=True) == 0

    assert yb.check_year_bands(json.loads(enr.read_bytes())) == []


def test_refuses_to_overwrite_a_different_backup(files):
    meta, enr, backups = files
    backups.mkdir()
    (backups / (meta.stem + rl.BACKUP_SUFFIX)).write_bytes(b"[]")
    before = (meta.read_bytes(), enr.read_bytes())

    assert rl.run([meta, enr], backups, apply=True) == 1

    assert (meta.read_bytes(), enr.read_bytes()) == before
    assert (backups / (meta.stem + rl.BACKUP_SUFFIX)).read_bytes() == b"[]"


def test_refuses_when_files_list_different_papers(files):
    meta, enr, backups = files
    _write(enr, _enriched(_corpus()[1:]))
    before = (meta.read_bytes(), enr.read_bytes())

    assert rl.run([meta, enr], backups, apply=True) == 1

    assert (meta.read_bytes(), enr.read_bytes()) == before
    assert not backups.exists()


@pytest.mark.parametrize("apply", [False, True])
def test_refuses_a_duplicate_id_even_when_the_id_sets_match(files, apply):
    """One extra, repeated row (31 vs 32 records) must not pass as 'the same papers'."""
    meta, enr, backups = files
    rows = _enriched(_corpus())
    _write(enr, rows + [rows[0]])
    before = (meta.read_bytes(), enr.read_bytes())

    assert rl.run([meta, enr], backups, apply=apply) == 1

    assert (meta.read_bytes(), enr.read_bytes()) == before
    assert not backups.exists()


def test_refuses_two_versions_of_one_paper_in_a_file(files):
    meta, enr, backups = files
    corpus = _corpus()
    corpus.append({**corpus[0], "arxiv_id": corpus[0]["arxiv_id"] + "v2"})
    _write(meta, corpus)
    assert rl.run([meta, enr], backups, apply=True) == 1
    assert not backups.exists()


def test_an_edit_made_while_running_is_never_overwritten(files, monkeypatch):
    """Someone (e.g. the enricher) changes a file after it was read and backed up."""
    meta, enr, backups = files
    meta_before = meta.read_bytes()
    real_backup = rl.backup_once

    def backup_then_edit(plan, backup_dir):
        out = real_backup(plan, backup_dir)
        if plan.path == enr:
            rows = json.loads(enr.read_bytes())
            rows[0]["citation_count"] = 999999
            _write(enr, rows)
        return out
    monkeypatch.setattr(rl, "backup_once", backup_then_edit)

    assert rl.run([meta, enr], backups, apply=True) == 1

    assert json.loads(enr.read_bytes())[0]["citation_count"] == 999999  # the edit survives
    assert meta.read_bytes() == meta_before  # and nothing else was written either


def test_recovery_after_an_edit_uses_a_fresh_backup_dir(files, monkeypatch, capsys):
    """Refused run -> a plain re-run refuses too (backup has the old bytes) -> a fresh
    --backup-dir works, keeps the edit, and leaves the original backup untouched."""
    meta, enr, backups = files
    original = {f: f.read_bytes() for f in (meta, enr)}
    real_backup = rl.backup_once

    def backup_then_edit(plan, backup_dir):
        out = real_backup(plan, backup_dir)
        if plan.path == enr:
            rows = json.loads(enr.read_bytes())
            rows[0]["citation_count"] = 999999
            _write(enr, rows)
        return out
    monkeypatch.setattr(rl, "backup_once", backup_then_edit)
    assert rl.run([meta, enr], backups, apply=True) == 1
    assert "--backup-dir" in capsys.readouterr().err
    monkeypatch.setattr(rl, "backup_once", real_backup)

    assert rl.run([meta, enr], backups, apply=True) == 1  # plain re-run
    assert "--backup-dir" in capsys.readouterr().err

    retry = backups / "retry-1"
    assert rl.run([meta, enr], retry, apply=True) == 0

    rows = json.loads(enr.read_bytes())
    assert rows[0]["citation_count"] == 999999
    assert yb.check_year_bands(rows) == []
    for f in (meta, enr):  # the first backups still hold the true starting contents
        assert (backups / (f.stem + rl.BACKUP_SUFFIX)).read_bytes() == original[f]


def test_files_are_matched_by_clean_id(files):
    """A versioned ID in one file and the clean ID in the other are the same paper."""
    meta, enr, backups = files
    corpus = _corpus()
    corpus[0] = {**corpus[0], "arxiv_id": corpus[0]["arxiv_id"] + "v1"}
    _write(meta, corpus)
    assert rl.run([meta, enr], backups, apply=False) == 0


def test_an_edit_just_before_the_swap_is_never_overwritten(files, monkeypatch):
    """The last check runs after the temp file is written, right before the swap."""
    meta, enr, backups = files
    real_write_bytes = Path.write_bytes

    def write_bytes(self, data):
        n = real_write_bytes(self, data)
        if self.name == meta.name + ".relabel-tmp":  # someone edits meta while the temp file is written
            real_write_bytes(meta, meta.read_bytes().replace(b'"Paper 2001.00002"', b'"Edited title"'))
        return n
    monkeypatch.setattr(Path, "write_bytes", write_bytes)

    assert rl.run([meta, enr], backups, apply=True) == 1

    assert b'"Edited title"' in meta.read_bytes()
    assert not list(meta.parent.glob("*.relabel-tmp"))


def test_missing_file_is_refused_cleanly(tmp_path):
    assert rl.run([tmp_path / "missing.json"], tmp_path / "backups", apply=False) == 1


def test_refuses_a_file_that_would_be_reformatted(files):
    meta, enr, backups = files
    meta.write_text(json.dumps(_corpus(), indent=4), encoding="utf-8")
    before = meta.read_bytes()

    assert rl.run([meta, enr], backups, apply=True) == 1

    assert meta.read_bytes() == before


def test_refuses_when_a_seed_title_is_wrong(files):
    meta, enr, backups = files
    corpus = _corpus()
    seed = next(p for p in corpus if p["arxiv_id"] == "2005.00796")
    seed["title"] = "Dense Passage Retrieval for Open-Domain Question Answering"
    _write(meta, corpus)
    _write(enr, _enriched(corpus))
    before = (meta.read_bytes(), enr.read_bytes())

    assert rl.run([meta, enr], backups, apply=True) == 1

    assert (meta.read_bytes(), enr.read_bytes()) == before


def test_failed_swap_leaves_original_intact(files, monkeypatch):
    meta, enr, backups = files
    before = meta.read_bytes()

    def boom(*a, **k):
        raise OSError("simulated crash during swap")
    monkeypatch.setattr(rl.os, "replace", boom)

    with pytest.raises(OSError):
        rl.run([meta, enr], backups, apply=True)

    assert meta.read_bytes() == before
    assert not list(meta.parent.glob("*.relabel-tmp"))
