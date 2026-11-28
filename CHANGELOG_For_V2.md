# PaperPilot v2 changelog

The record of **what changed in v2, why, and how we know it worked**. The plan ([paperpilot-v2-plan.md](paperpilot-v2-plan.md)) says what we *will* do; this file says what we *did*.

**Format:** one entry per phase, newest first. Each entry has:
- **Status**
- **What changed**
- **Why**
- **Evidence**
- **Decisions**
- **Deferred**

---

## Phase 1: Ingestion (plan revised; work not started)

**Status:** 2026-11-28. Plan revised after two reviews; Stage A cleared to start. **No code changed yet.**

### What changed (plan only)
- **New goal:** every paper we intend to keep survives ingestion with all its retained text. Before, the goal was only "correctly sized chunks".
- **Implementation order:** Stage A (IDs and corpus membership) → B (target list, retries, safe publishing) → C (shared chunker + validator, built together with tests) → D (enrichment cleanup). The first full-corpus run happens only after the Stage C tests pass.
- **1.5:**
  - one target list chosen *before* download;
  - a recorded outcome for every paper;
  - an **approved exclusion list**: a correct error report alone doesn't permit losing a working paper;
  - runs build in staging, and a validated full run is published as **one generation**, with chunk files and reports switched together through an atomic pointer.
- **1.6:**
  - explicit pass/fail rules: child ≤ 600 chars, child p90 ≤ 500, parent ≤ 2,000;
  - every child contained in its parent;
  - **no text lost**, checked against an independent **source-section record** (v1 silently dropped sections under 100/150 chars).
- **1.8:** the validator gets critical checks for each of those rules, each proven by a failing test fixture. That includes "every child under 600 but p90 over 500" and "a short meaningful conclusion went missing".
- **Checkpoint 1** is now four checks: per-paper outcomes, size + text preservation, identical output for identical inputs, and safe publication.

### Why
The review showed the old checkpoint could pass after losing papers or text. The current validator reports **0 critical issues on an empty corpus** (verified).

### Measured starting point (v1)
| Item | Count | Detail |
|---|---|---|
| Metadata records | 805 | Dedup on all 805: **805 kept**, 0 duplicates |
| PDFs on disk | 803 | Missing: `2505.15075`, `2508.06944` |
| Papers with body chunks | 803 | 801 GROBID + 2 PyMuPDF fallback |
| Papers with abstract chunks | 800 | The 2 missing PDFs, plus `2311.17301`, `2404.05656`, `2509.05006` (empty GROBID abstract; each has a 1,000+ char metadata abstract) |
| Largest chunk | 64,700 chars | "Verbatim Extracted Text" section of `2311.17035`, now a regression case |

### Decisions
- **Dedup:** nothing to delete (805/805). Dedup becomes report-only.
- **Seeds:** the 24 curated seeds keep their `foundational` label and `is_seed` flag. Only non-seed labels get normalized.
- **Three mislabelled seeds** ("DPR" = SimpleTOD, "InstructGPT" = WebGPT, "Natural Questions" = ORQA) **stay in the corpus** with corrected labels. Adding the intended papers is deferred to Phase 9, as a corpus change kept separate from chunking changes.
- **`s2_topics`** will be removed: nothing reads it.
- **Size limits** 600 / 500 / 2,000: proposed, then endorsed in review.

---

## Phase 0: Foundation

**Status:** ✅ Done and signed off, 2026-11-28. Commit `34c1262` (local, branch `v2/phase-0-foundation`, not pushed). The v1 code is tagged `v1-baseline` (`29f7d76`).

### What changed
| Item | Change |
|---|---|
| 0.1 | Removed a hardcoded personal email from `openalex_enricher.py`. It now reads an optional `OPENALEX_MAILTO` from `.env` |
| 0.2 | `requirements.txt` pinned to the working venv. `requests` is left to `arxiv` (which pins 2.31.0). New `requirements-eval.txt` (records 2 known conflicts) and `requirements-dev.txt` |
| 0.3 | New `src/config.py`: every path, model name, key and shared setting in one place. **Values copied unchanged**, including the BGE prefix `"BGE query: "` |
| 0.4 | Package imports across 38 files, no `sys.path` hacks. Everything runs from the repo root with `python -m …`; the API runs with `uvicorn app:app` |
| 0.5 | Deleted the legacy `fetcher.py`, `text_extractor.py`, `chunker.py`, `debug_output.txt` and the empty `src/api/`. Recoverable from tag `v1-baseline` |
| 0.6 | `eval/baseline_v1/` holds every v1 number with a trust rating. `scripts/artifacts.py` freezes the v1 data: a checksummed bundle (git-ignored) plus a **pinned manifest in git** (`data/manifests/paperpilot-v1-artifacts.json`). Restore and strict verify included |
| 0.7 | `src/tracing.py` (OpenTelemetry, off by default, content capture opt-in, no-op when off) and `scripts/smoke_tracing.py`. Local trace viewer: Arize Phoenix |
| Safety | `pytest.ini` limits test collection to `tests/`. `eval/agent_eval_test.py` was renamed to `agent_eval_spot_check.py`, because pytest would have run it and made **paid LLM calls** |

### Why
- The project couldn't be installed reliably. Settings were duplicated across ~20 files, and scripts only ran from specific folders.
- There was no trustworthy "before" to compare v2 against.
- At the time, the plan had Phase 1 rebuilding `data/chunks` and `data/index` in place, so the only copy of the v1 data had to be protected first. (The revised plan publishes chunks into generation folders, and Phase 2 rebuilds the index.)

### Evidence
- A **fresh venv** installs `requirements.txt` with `pip check` clean, and every module imports.
- A **clean checkout** restores the v1 bundle, `verify --version v1 --pinecone` passes, and a retrieval query returns results. Deleting a required file makes `verify` exit 1.
- **v1 data verified end to end:** BM25 ↔ child chunks (term frequencies of all 44,999 documents match) ↔ SQLite ↔ Pinecone (45,799 vectors).
- **Tracing:** `smoke_tracing --check-phoenix` delivered a trace, and Phoenix confirmed it by trace ID.
- **29 tests pass:** 7 tracing, 22 artifacts.

### v1 baseline (frozen)
| Metric | Value | Trust |
|---|---|---|
| Retrieval recall@10, 20 / 100 questions | **0.550 / 0.738** | ✅ Measured on today's 805-paper index. The old "0.675" came from the 274-paper corpus ❌ |
| Citation precision | **0.253** (77 answers that cite something) / **0.195** (all 100) | ✅ |
| Synthesis failures | 23 / 100 | ✅ |
| Verifier "failed" | 0 / 100 | ❌ It can't fail (plan 4.7) |
| RAGAS faithfulness | 0.011 | ❌ Wrong contexts, and a different (earlier) run |
| Cost | about $0.007 per question | ✅ |

### Experiments (2026-11-28)
1. **BGE query prefix:** the effect is within noise; downgraded to a cleanup (3.1). This is also how the stale-baseline mistake was found.
2. **Synthesis failures:** V4 Flash's hidden reasoning tokens (603–991) use up `max_tokens=800`, leaving an empty or cut-off answer (4.3).
3. **Critic:** it's starved of evidence (8/36 sub-questions sufficient → 17/36 when shown more), and the all-or-nothing rule blocks early stopping (4.5).
4. **Found along the way:** HTTP 429 rate limits caused **silent** decomposer and critic fallbacks (new item 4.1).

### Reviews
- **Round 1:**
  - the clean checkout couldn't run → artifact bundle;
  - the smoke test broke pytest and reported success after failure → fixed;
  - content capture defaulted on and tracing leaked through a host provider → off by default, no-op when off;
  - baseline denominators and run identities → labelled;
  - eval requirement conflicts → recorded.
- **Round 2:**
  - a second snapshot could overwrite v1 → versions made immutable;
  - `verify` passed with files missing → strict verify, pinned in git.
- **Round 3:**
  - the manifest wasn't committed → committed;
  - the BM25 order check only compared token counts → compares term frequencies;
  - an interrupted publication could strand a version → the pin is the commit point, an OS lock reserves the version, and recovery is possible.

### Decisions
- **Legacy files stay deleted**; git history keeps them.
- **Phoenix** runs locally only: bound to `127.0.0.1`, login and telemetry off. Anything shared must keep login on.
- **LLM models are unchanged** until the model-switch gate (5.0).
- **OpenRouter:** a dedicated key capped at $3.
- **Privacy:** the OpenRouter account ID was redacted from the committed experiment log.

### Deferred (each has a checkpoint in the plan)
- **2.5:** a v2 artifact bundle, restorable from a clean checkout.
- **5.1:** runtime + eval requirements installable together (two conflicts: ragas/langchain-core and arxiv/datasets over `requests`).
- **7.5:** where to host the artifact bundles for other machines.

### Not included in the commit (by choice)
- `INGESTION.md`: your own earlier edit.
- `CLAUDE.md`: stale, to be rewritten.
