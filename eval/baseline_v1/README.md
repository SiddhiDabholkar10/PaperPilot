# PaperPilot v1 baseline

Frozen on 2026-11-28 (plan item 0.6). Code snapshot: git tag **`v1-baseline`** (commit `29f7d76`).

Every v2 change is compared against these numbers. Each number has a **trust** rating: use ✅ numbers as the baseline, treat ⚠️ numbers with care, and don't use ❌ numbers at all.

## Corpus and index (measured from the data files)

| Item | Value |
|---|---|
| Papers | 805 (800 with an abstract chunk) |
| Chunks | 800 abstract · 25,977 parent · 44,999 child = 71,776 |
| Pinecone vectors (index `paperpilot`) | 45,799 (children + abstracts) |
| BM25 documents | 44,999 (children only) |
| GROBID | 801 success, 2 × HTTP 500 (PyMuPDF fallback) |
| Child chunk length | median 460 chars, p90 1,077, max **64,700** |
| Children identical to their parent | **32%** (the chunker never splits long paragraphs; plan 1.6) |

## Retrieval (✅ use these)

Hybrid recall@10 on the **current 805-paper index**, measured 2026-11-28 with the same `retrieve(question, top_k=10, include_abstracts=True)` call as `eval/retrieval_eval.py`. Query prefix: the v1 `"BGE query: "`.

| Gold set | Hybrid recall@10 | Perfect | Zero | Dense-only recall@30 |
|---|---|---|---|---|
| 20 hand-written questions (`gold_questions.json`) | **0.550** | 5 | 3 | 0.625 |
| 100 generated questions (`gold_questions_expanded.json`) | **0.738** | 48 | 4 | 0.718 |

❌ **Don't use 0.675.** `retrieval_eval_results.json` in this folder (dated May 24) was measured on the old **274-paper** corpus. That stale value is hardcoded in `eval/agent_eval.py` and `eval/check_recall.py`.

## Agent (⚠️ partly valid)

### Which run is the baseline

This folder holds **two different agent runs**. They share question IDs but not answers: 93 of the 100 answer texts differ.

| File | Run (file timestamp) | Synthesis failures | Use it for |
|---|---|---|---|
| `agent_eval_results.json` | **2026-06-04 13:35** | 23 | ✅ **The agent baseline.** Every agent number below comes from this run |
| `agent_eval_results_with_ragas.json` + `ragas_eval_results.json` | 2026-06-02 14:55 (earlier run) | 18 | ⚠️ A separate answer snapshot. The RAGAS scores apply only to these June 2 answers. Never mix its numbers with the June 4 run |

### Metrics (June 4 run, 100 generated questions)

| Metric | Value | Trust |
|---|---|---|
| Citation recall | 0.627 | ⚠️ Inflated: the synthesizer is told to cite every retrieved paper |
| Citation precision, **answers that cite anything** (77 of 100); mean of cited ∩ gold ÷ cited | **0.253** | ✅ Citation quality *when an answer exists* |
| Citation precision, **all 100 questions** (the 23 synthesis failures count as 0) | **0.195** | ✅ End-to-end quality, including failures |
| Papers cited per answer vs gold papers | 7.8 vs 2.5 | ✅ |
| Synthesis failures ("Unable to synthesize…") | **23 / 100** | ✅ (but counted as `needs_revision`, not as errors) |
| Verification: passed / needs_revision / failed | 28 / 72 / **0** | ❌ The verifier can't return `failed` (plan 4.7) |
| Runs that used the maximum 2 iterations | **100 / 100** | ✅ |
| Runs silently degraded by rate-limit fallbacks | unknown | ❌ Not recorded in v1 (plan 4.1) |

## RAGAS (❌ invalid)

`ragas_eval_results.json`: faithfulness **0.011** (75 of 82 scored 0), answer relevancy 0.828. ❌ Two separate problems:
- Faithfulness was scored against the wrong contexts (the first parent chunks of each cited paper, not the evidence the agent used; plan 5.1).
- It scores the **June 2** answer snapshot, not the June 4 agent baseline above.

Don't compare against it.

## Data artifacts (✅ restorable)

The v1 BM25 index, chunks and SQLite DB are frozen in two places:

| File | Where | What it is |
|---|---|---|
| `data/snapshots/paperpilot-v1-artifacts.zip` | Git-ignored, 40 MB | The data itself |
| `data/manifests/paperpilot-v1-artifacts.json` | **Tracked in git** | The frozen identity: SHA-256 of every file and of the bundle |

They match Pinecone index `paperpilot` (45,799 vectors). The version is immutable: `snapshot --version v1` refuses to run again.

To restore them into any checkout, from the repo root:

    python -m scripts.artifacts restore --bundle data/snapshots/paperpilot-v1-artifacts.zip
    python -m scripts.artifacts verify --version v1 --pinecone

`restore` refuses any bundle whose SHA-256 differs from the pinned identity. `verify` requires every file to be present and match its pinned digest *before* the BM25 pickle is loaded. It then checks the BM25 document count, that each BM25 document holds exactly the terms of the child chunk at the same position (all 44,999 match), and that SQLite and Pinecone agree.

Verified 2026-11-28 on a simulated clean checkout:
- Before restoring, the retriever fails (no BM25 index).
- After restoring, `verify` passes and the retriever returns results.
- Deleting `bm25_index.pkl` and `chunks_child.json` makes `verify` exit 1.

The bundle currently exists only on this machine. Hosting it for other machines is an open decision (plan 7.5).

## Cost (✅)

About **$0.007 per question** on OpenRouter (critic ~$0.0028 over 3 calls, synthesizer ~$0.0005, other nodes ~$0.003 estimated), so about $0.70 per 100-question eval.

## Experiments run on 2026-11-28 (`experiments_2026-11-28/`)

| File | What it measured | Key result |
|---|---|---|
| `bge_prefix_ab.py`, `bge_prefix_results.json` | 3 BGE query prefixes × both gold sets | Prefix effect is within noise. Revealed the 274-paper baseline mistake |
| `agent_probe.py`, `agent_probe_results.json` | 5 failed questions re-run with logging of every critic and synthesizer call, plus a shadow critic | Synthesis fails when V4 Flash's hidden reasoning tokens use up `max_tokens=800`. Critic: 8/36 sufficient with 2×500 chars vs 17/36 with 5×1,500. HTTP 429 caused silent decomposer and critic fallbacks |

These scripts were written for the v1 import layout. To re-run them exactly, check out tag `v1-baseline`. Full write-up: "Experiment results" in `paperpilot-v2-plan.md`.
