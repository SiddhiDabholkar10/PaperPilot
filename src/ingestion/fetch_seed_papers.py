"""
The curated seed papers: hand-picked classics added on top of the sampled corpus.

Each seed lists the arXiv ID **and the exact title of the paper we mean**. In v1
three IDs pointed at different papers than their labels said, and nothing noticed.
Now the titles are checked (plan item 1.2):
- check_seeds() checks the seed records already in the local data (no network);
- fetch_seed_papers() refuses to start if a local seed record disagrees, and
  refuses to add a fetched paper whose title isn't the expected one.

Run from the repo root:
    python -m src.ingestion.fetch_seed_papers --check   # local data only, no network
    python -m src.ingestion.fetch_seed_papers           # fetch missing seeds from arXiv
"""
import argparse
import json
import time
from pathlib import Path

import arxiv

from src.config import ENRICHED_FILE, METADATA_FILE, SEED_YEAR_BAND
from src.ingestion.ids import clean_id

SEED_PAPERS = [
    {"id": "1706.03762", "label": "Attention is All You Need",
     "title": "Attention Is All You Need"},
    {"id": "1810.04805", "label": "BERT",
     "title": "BERT: Pre-training of Deep Bidirectional Transformers for Language Understanding"},
    {"id": "1910.10683", "label": "T5",
     "title": "Exploring the Limits of Transfer Learning with a Unified Text-to-Text Transformer"},
    {"id": "1910.13461", "label": "BART",
     "title": "BART: Denoising Sequence-to-Sequence Pre-training for Natural Language Generation, "
              "Translation, and Comprehension"},
    {"id": "1907.11692", "label": "RoBERTa",
     "title": "RoBERTa: A Robustly Optimized BERT Pretraining Approach"},
    {"id": "1901.02860", "label": "Transformer-XL",
     "title": "Transformer-XL: Attentive Language Models Beyond a Fixed-Length Context"},
    {"id": "2005.14165", "label": "GPT-3",
     "title": "Language Models are Few-Shot Learners"},
    {"id": "2005.11401", "label": "RAG",
     "title": "Retrieval-Augmented Generation for Knowledge-Intensive NLP Tasks"},
    # v1 labelled 2005.00796 "Dense Passage Retrieval", 2112.09332 "InstructGPT" and
    # 1906.00300 "Natural Questions". The IDs really are the three papers below, which are
    # in the v1 corpus, so they stay. Adding the intended papers is a Phase 9 corpus change.
    {"id": "2005.00796", "label": "SimpleTOD",
     "title": "A Simple Language Model for Task-Oriented Dialogue"},
    {"id": "2112.09332", "label": "WebGPT",
     "title": "WebGPT: Browser-assisted question-answering with human feedback"},
    {"id": "1904.10509", "label": "Sparse Transformers",
     "title": "Generating Long Sequences with Sparse Transformers"},
    {"id": "1809.09600", "label": "HotpotQA",
     "title": "HotpotQA: A Dataset for Diverse, Explainable Multi-hop Question Answering"},
    {"id": "1704.00051", "label": "DrQA",
     "title": "Reading Wikipedia to Answer Open-Domain Questions"},
    {"id": "1906.00300", "label": "ORQA",
     "title": "Latent Retrieval for Weakly Supervised Open Domain Question Answering"},
    {"id": "1606.05250", "label": "SQuAD",
     "title": "SQuAD: 100,000+ Questions for Machine Comprehension of Text"},
    {"id": "1806.03822", "label": "SQuAD 2.0",
     "title": "Know What You Don't Know: Unanswerable Questions for SQuAD"},
    {"id": "1901.04085", "label": "Passage Re-ranking with BERT",
     "title": "Passage Re-ranking with BERT"},
    {"id": "1906.02916", "label": "Multi-hop QA through Question Decomposition",
     "title": "Multi-hop Reading Comprehension through Question Decomposition and Rescoring"},
    {"id": "1409.0473", "label": "Neural Machine Translation Attention",
     "title": "Neural Machine Translation by Jointly Learning to Align and Translate"},
    {"id": "1409.3215", "label": "Sequence to Sequence Learning",
     "title": "Sequence to Sequence Learning with Neural Networks"},
    {"id": "1508.04025", "label": "Effective Approaches to Attention-based NMT",
     "title": "Effective Approaches to Attention-based Neural Machine Translation"},
    {"id": "1412.6980", "label": "Adam Optimizer",
     "title": "Adam: A Method for Stochastic Optimization"},
    {"id": "1502.03167", "label": "Batch Normalization",
     "title": "Batch Normalization: Accelerating Deep Network Training by Reducing Internal Covariate Shift"},
    {"id": "1512.03385", "label": "ResNet",
     "title": "Deep Residual Learning for Image Recognition"},
]


class SeedCheckError(RuntimeError):
    """The local seed records disagree with SEED_PAPERS."""


def normalize_title(title: str) -> str:
    """Ignore case and whitespace differences (arXiv titles can wrap across lines)."""
    return " ".join(title.split()).casefold()


def title_matches(expected: str, actual: str) -> bool:
    return normalize_title(expected) == normalize_title(actual or "")


def check_seeds(papers: list[dict], require_all: bool = True) -> list[str]:
    """
    Check the seed records in `papers` against SEED_PAPERS. Returns a list of
    problems; empty means every seed is the paper we meant, has is_seed: true
    and keeps the SEED_YEAR_BAND label.

    require_all=False skips seeds that are absent (fetch_seed_papers adds them).
    """
    by_id = {}
    for p in papers:
        by_id.setdefault(clean_id(p["arxiv_id"]), p)  # a stored version suffix is still the same paper
    seed_ids = {s["id"] for s in SEED_PAPERS}

    problems = []
    for s in SEED_PAPERS:
        p = by_id.get(s["id"])
        name = f"{s['id']} ({s['label']})"
        if p is None:
            if require_all:
                problems.append(f"{name}: not in the data")
            continue
        if not title_matches(s["title"], p.get("title", "")):
            problems.append(f"{name}: title is {p.get('title')!r}, expected {s['title']!r}")
        if p.get("is_seed") is not True:
            problems.append(f"{name}: missing is_seed: true")
        if p.get("year_band") != SEED_YEAR_BAND:
            problems.append(f"{name}: year_band is {p.get('year_band')!r}, expected {SEED_YEAR_BAND!r}")
    for p in papers:
        if p.get("is_seed") is True and clean_id(p["arxiv_id"]) not in seed_ids:
            problems.append(f"{p['arxiv_id']}: marked is_seed but not in SEED_PAPERS")
    return problems


def fetch_seed_papers(metadata_file: Path = METADATA_FILE) -> list[dict]:
    with open(metadata_file, "r", encoding="utf-8") as f:
        existing = json.load(f)  # written back unchanged below, so not normalized here
    existing_ids = {clean_id(p["arxiv_id"]) for p in existing}

    print(f"Existing corpus: {len(existing)} papers")
    print(f"Seed papers to check: {len(SEED_PAPERS)}")

    # The seeds already in the data must be the papers we meant, before anything is added.
    problems = check_seeds(existing, require_all=False)
    if problems:
        raise SeedCheckError("local seed records disagree with SEED_PAPERS:\n  " + "\n  ".join(problems))

    client = arxiv.Client(
        page_size=10,
        delay_seconds=3,
        num_retries=5
    )

    new_papers = []
    rejected = []

    for seed in SEED_PAPERS:
        paper_id = clean_id(seed["id"])

        if paper_id in existing_ids:
            print(f"  Already in corpus (title checked): {seed['label']} ({paper_id})")
            continue

        print(f"  Fetching: {seed['label']} ({paper_id})...")

        try:
            search = arxiv.Search(id_list=[seed["id"]])
            results = list(client.results(search))

            if not results:
                print(f"    Not found on arXiv")
                continue

            paper = results[0]
            if not title_matches(seed["title"], paper.title):
                print(f"    Refused: arXiv returned {paper.title!r}, expected {seed['title']!r}")
                rejected.append(seed["id"])
                continue

            paper_id = clean_id(paper.entry_id.split("/abs/")[-1])

            paper_data = {
                "arxiv_id": paper_id,
                "title": paper.title,
                "authors": [a.name for a in paper.authors],
                "published": str(paper.published),
                "updated": str(paper.updated),
                "categories": paper.categories,
                "primary_category": paper.primary_category,
                "pdf_url": paper.pdf_url,
                "abstract": paper.summary,
                "comment": paper.comment,
                "year_band": SEED_YEAR_BAND,
                "is_seed": True
            }

            new_papers.append(paper_data)
            existing_ids.add(paper_id)
            print(f"    Added: {paper.title[:60]}")
            time.sleep(3)

        except Exception as e:
            print(f"    Failed: {e}")

    if new_papers:
        combined = existing + new_papers
        with open(metadata_file, "w", encoding="utf-8") as f:
            json.dump(combined, f, ensure_ascii=False, indent=2)
        print(f"\nAdded {len(new_papers)} seed papers")
        print(f"Total corpus: {len(combined)} papers")
    else:
        print("\nNo new papers added — all already in corpus or failed")
    if rejected:
        print(f"Refused (title mismatch): {rejected}")

    return new_papers


def check_local_files(files: list[Path]) -> int:
    """Check the seeds in each file. Returns the number of problems; a missing file counts as one."""
    total = 0
    for path in files:
        if not path.exists():
            print(f"{path.name}: MISSING ({path}); it is a required input")
            total += 1
            continue
        with open(path, encoding="utf-8") as f:
            problems = check_seeds(json.load(f))
        total += len(problems)
        status = "OK, all 24 seeds match their expected titles" if not problems else f"{len(problems)} problem(s)"
        print(f"{path.name}: {status}")
        for p in problems:
            print(f"  {p}")
    return total


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Curated seed papers.")
    parser.add_argument("--check", action="store_true",
                        help="only check the seed records in the local files (no network)")
    args = parser.parse_args(argv)
    if args.check:
        return 1 if check_local_files([METADATA_FILE, ENRICHED_FILE]) else 0
    fetch_seed_papers()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
