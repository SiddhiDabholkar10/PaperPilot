"""
Year-band labels (plan item 1.2).

Rule: a non-seed paper's `year_band` is the YEAR_BANDS label whose years
contain its publication year. The curated seed papers (`is_seed: true`) keep
SEED_YEAR_BAND ("foundational") and are never relabelled.

v1 used two names for the first band ("2019-2020-foundational" and
"2020-foundational"). relabel_papers() performs only the renames listed in
APPROVED_RENAMES, and only for papers whose year falls in the target band.
Anything else that doesn't fit the rule (an unknown label, or a valid band that
disagrees with the year) is refused, because it needs a decision, not a rename.
"""
from src.config import SEED_YEAR_BAND, YEAR_BANDS

# The only relabel approved for plan 1.2: v1's second name for the first band.
APPROVED_RENAMES = {"2020-foundational": "2019-2020-foundational"}


class RelabelRefused(ValueError):
    """Relabelling would do more than rename labels, so nothing is changed."""


def is_seed(paper: dict) -> bool:
    return paper.get("is_seed") is True


def paper_year(paper: dict) -> int:
    return int(paper["published"][:4])


def band_for_year(year: int, bands: list[dict] = YEAR_BANDS) -> str:
    for band in bands:
        if int(band["start"]) <= year <= int(band["end"]):
            return band["label"]
    raise ValueError(f"no year band covers {year}")


def relabel_papers(
    papers: list[dict],
    renames: dict[str, str] = APPROVED_RENAMES,
    bands: list[dict] = YEAR_BANDS,
) -> tuple[list[dict], list[dict]]:
    """
    Return (relabelled copies, changes). `papers` is not modified.

    A non-seed label is changed only when `renames` maps it to the band of the
    paper's year. Raises RelabelRefused, changing nothing, if any non-seed paper
    has a year outside every band, or a label that neither fits its year nor is
    an approved rename to it.
    """
    valid = {b["label"] for b in bands}
    relabelled, changes, refused = [], [], []
    for position, paper in enumerate(papers):
        new = dict(paper)
        if not is_seed(paper):
            pid, old = paper.get("arxiv_id"), paper.get("year_band")
            try:
                year = paper_year(paper)
                target = band_for_year(year, bands)
            except ValueError as e:
                refused.append(f"{pid}: {e}")
            else:
                if old == target:
                    pass
                elif renames.get(old) == target:
                    new["year_band"] = target
                    changes.append({"position": position, "arxiv_id": pid, "old": old, "new": target})
                elif old in valid:
                    refused.append(f"{pid}: labelled {old!r} but published in {year} (band {target!r}). "
                                   f"Moving a paper between bands is not a rename")
                elif old in renames:
                    refused.append(f"{pid}: {old!r} is only renamed to {renames[old]!r}, "
                                   f"but the paper is from {year} (band {target!r})")
                else:
                    refused.append(f"{pid}: label {old!r} is not an approved rename")
        relabelled.append(new)
    if refused:
        raise RelabelRefused("relabel refused:\n  " + "\n  ".join(refused))
    return relabelled, changes


def check_year_bands(papers: list[dict], bands: list[dict] = YEAR_BANDS) -> list[str]:
    """Problems with the year-band labels. An empty list means the 1.2 rule holds."""
    valid = {b["label"] for b in bands}
    problems = []
    for p in papers:
        pid, label = p.get("arxiv_id"), p.get("year_band")
        if is_seed(p):
            if label != SEED_YEAR_BAND:
                problems.append(f"{pid}: seed labelled {label!r}, expected {SEED_YEAR_BAND!r}")
        elif label not in valid:
            problems.append(f"{pid}: label {label!r} is not a configured year band")
        else:
            try:
                expected = band_for_year(paper_year(p), bands)
            except ValueError as e:
                problems.append(f"{pid}: {e}")
            else:
                if label != expected:
                    problems.append(f"{pid}: labelled {label!r}, but its year is in {expected!r}")
    return problems
