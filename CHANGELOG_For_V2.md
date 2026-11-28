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

## Phase 1: Ingestion (in progress)

**Status:** 2026-11-28. **Stage A (1.1–1.3): ✅ done and signed off** after two review rounds (5 of 5, then 3 of 3 findings confirmed and fixed). **Stage B (1.4–1.5): ✅ done and signed off** after two review rounds (5 of 5, then 1 of 1 findings confirmed and fixed). The reviewer approved the two revised exclusions. Stages C–D not started.

### Stage B: target selection, retries, safe publishing (1.4–1.5)

#### What changed
| Item | Change |
|---|---|
| 1.4 | `grobid_extractor.extract_with_grobid()`:<br>• a cached extraction is reused **only if it succeeded**; a cached failure is retried in every run;<br>• temporary errors are retried, up to 3 attempts with 5 s and 15 s waits: timeout, connection error, and HTTP 429 / 502 / 503 ("GROBID busy") / 504 (gateway and throttling responses say nothing about the PDF);<br>• a definite failure (e.g. HTTP 500) gets one try per run;<br>• definite answers are cached atomically; temporary errors aren't cached.<br>Every outcome records its source and, for a fallback, why: `grobid_failed` (a real result) or `grobid_transient` / `grobid_unavailable` (the run's inputs are incomplete). `summarize()` counts real outcomes |
| 1.5 pipeline | `pipeline.run_ingestion()`:<br>• one ordered **target list** from the metadata, chosen **before** any download (all papers = full run; `--max-papers N` = partial run, N ≥ 1, checked before anything starts);<br>• records the generation that was current when the run began (`base_generation`);<br>• per paper: PDF → GROBID policy → chunks, or the fallback → **one outcome**. If the PDF can't be had, a successful cached GROBID extraction is still used;<br>• chunks are written in target order;<br>• everything goes to `data/staging/<run_id>/` with `ingestion_report.json` (one outcome per target, a summary, the metadata SHA-256).<br>`--preview` is read-only. Removed `chunk_all`, `extract_all_with_grobid`, `run_pymupdf_fallback` and the old `run_full_pipeline`: they listed files on disk, and the chunker and old pipeline wrote straight into `data/chunks` (the frozen v1 files) |
| 1.5 publishing | [corpus.py](src/ingestion/corpus.py): generations live in `data/corpus/<generation>/`, with a `CURRENT` pointer and **one shared lock**. Publishing, while holding the lock:<br>1. the generation the run **began on must still be current**, so an older run can never replace newer content;<br>2. read every candidate file once, as bytes; everything below comes from those bytes. Check: a full run, complete inputs, one outcome per target, not empty, validated, and no coverage lost without an approved exclusion. "Validated" means the validator's own stamp covers every file, and the files still match it byte for byte;<br>3. write `generation.json`, move the folder in (one rename), **re-check the moved files** against the stamp (moving them back to staging on any change), then switch `CURRENT` (atomic write).<br>Readers call `resolve_corpus()` once per read: v1 when there's no `CURRENT`, an error when `CURRENT` is broken. `manifest` and `sanity_check` read through it |
| 1.5 exclusions | [data/corpus_exclusions.json](data/corpus_exclusions.json), committed: the two withdrawn papers, reason `pdf_not_found`, covering body and abstract, scope `missing`. An entry matches **ID + recorded reason + missing kind**, and has a **scope**:<br>• `missing`: the paper may stay without coverage the current corpus doesn't have either. Once a generation gains that coverage, the entry stops applying;<br>• `loss`: the paper may lose coverage the named `baseline` generation has, so every loss is a fresh, generation-specific decision.<br>Body and abstract are checked independently |
| 1.5 validator | Until Stage C, validation never passes (`stage_c_validator_missing`), so a real run always stays in staging. The contract for the Stage C validator: inspect the candidate through `corpus.read_candidate()` and return its `hashes` as `validated_files`. The pipeline keeps that stamp exactly as returned |
| Downloads | `pdf_downloader.download_pdf()`: one paper at a time; atomic write, so an interrupted download can't later pass for a cached PDF. Each download ends as:<br>• `not_found` (HTTP 404/410, a confirmed answer: needs an approved exclusion);<br>• `unavailable` (connection error, timeout, any other HTTP error, or a response that isn't a PDF: inputs incomplete);<br>• or success.<br>`--ids` downloads named papers |
| Also | The lock and atomic-write helpers moved from `scripts/artifacts.py` to [src/fileutils.py](src/fileutils.py); `artifacts` keeps its names, and its 22 tests pass. `python -m src.ingestion.grobid_extractor <ids>` extracts named papers. `data/staging/` and `data/corpus/` are git-ignored |

#### Why
- **Retries:** v1 counted a cached failure as a success and never retried it. Shown on the Stage A code: 0 requests and "Success: 1" for a cached HTTP 500.
- **Papers dropping out:** v1 picked its targets from PDFs on disk before downloading, so new papers silently dropped out. When GROBID was down, every paper went to the fallback, ignoring 801 good caches. `max_papers` selected different papers in different steps.
- **Half-written corpus:** v1 wrote the shared chunk files mid-run. `python -m src.ingestion.grobid_chunker`, or the old pipeline, would have overwritten the frozen v1 files in `data/chunks`.
- **Losses:** an accurate error report alone must not let a working paper vanish.

#### Evidence
- **Tests: 220 pass** (29 Phase 0 + 110 Stage A + 81 Stage B: GROBID retries 17, pipeline 26, corpus 38). The Stage A end-to-end ID tests now run through the new pipeline in **one run with no PDFs on disk**, so the download-first workaround is gone.
- **Retries:**
  - only a cached success is reused;
  - a cached failure is retried every run;
  - temporary errors are retried with 5 s / 15 s waits, then stop;
  - HTTP 500 gets one try;
  - with GROBID down, cached successes are used and nothing is requested;
  - a crash while caching leaves the old file;
  - a successful retry changes only that paper's chunks.
- **Pipeline:**
  - one run downloads and processes new papers;
  - targets follow the metadata order, and `--max-papers` takes a prefix;
  - every target gets exactly one outcome;
  - replaying identical cached inputs gives **byte-identical** chunk files;
  - a run writes only to its staging folder;
  - a non-PDF response is refused;
  - an interrupted download never looks cached.
- **Publishing:**
  - a valid full run publishes, with chunk files, report and validation all from the same run;
  - a broken `CURRENT` raises (5 kinds of damage) and never falls back to v1;
  - partial runs, incomplete inputs and failed validation don't publish;
  - files changed after validation don't publish;
  - **a previously covered paper losing its body on identical inputs refuses to publish**, even with its abstract kept;
  - an exclusion must match ID, reason and kind;
  - coverage gained in a published generation is protected;
  - two candidates built on the same older baseline can't both publish;
  - the shared lock blocks a second publisher;
  - a crash before the move, after the move, or on the first publication still leaves one complete generation (or v1) current.
- **Targeted real exercise** (approved):

  | Paper | Before | Attempt | Result |
  |---|---|---|---|
  | `2502.01456` | Cached HTTP 500; v1 used the fallback | GROBID retry, 1 try | HTTP 500 again. GROBID log: internal error `fromIndex(48) > toIndex(47)`. The fallback stays |
  | `2605.22748` | Same | Same | HTTP 500 again. GROBID's PDF reader `pdfalto` crashed (exit 139) on the 18 MB PDF. The fallback stays |
  | `2505.15075` | PDF missing | Download `…v5` | 404 Not Found. arXiv lists v5 as the latest revision, **withdrawn** by the author, "No PDF available". The pre-approved exclusion applies |
  | `2508.06944` | PDF missing | Download `…v3` | 404 Not Found. arXiv lists v3 as the latest revision, **withdrawn**, "No PDF available". The pre-approved exclusion applies |

  - The two failure records were backed up to `data/raw/backups/grobid-before-1.4/`; both caches are byte-identical after the retry.
  - The preview of all 805 targets was the same before and after: 801 reuse the cache, 2 retry GROBID, 2 need a download.
  - GROBID was run locally (bound to `127.0.0.1`) and stopped afterwards.
  - No staging or corpus folder was created, the metadata fingerprints are unchanged, and `verify --version v1` passes.

#### Decisions
- **Exclusions are strict:** an approved entry matching ID, reason and kind is needed for every target without chunks and for any lost coverage. Body and abstract are independent, and the baseline is the current generation (v1 if none). A `missing` approval never permits losing coverage a generation has gained; that needs a `loss` approval naming that exact generation.
- **Optimistic publishing:** a run may publish only on top of the generation it began on. If another generation was published meanwhile, the run is redone.
- **Readers:** only ingestion-side readers follow `CURRENT` for now. The index builders switch in Phase 2, inputs and outputs together.
- **Incomplete inputs block publishing:** GROBID unavailable, a temporary GROBID error (including 429/502/503/504), a download outage, or a PDF not fetched. A definite GROBID failure (HTTP 500) and a confirmed missing PDF (404/410) are outcomes; a missing PDF needs an approved exclusion.
- **One shared publication lock;** coverage is checked against the current generation while holding it.
- **No real run publishes until the Stage C validator passes that exact generation** (validation is tied to the files' SHA-256s). The first full-corpus run stays after Stage C.
- **Chunk order** follows the target list (metadata order), not v1's "GROBID first, then fallback". Phase 2 rebuilds the index anyway.

#### Review (round 1)
The reviewer re-ran all 185 tests and `verify --version v1` (both passed) and confirmed the real four-paper exercise. Each finding was then reproduced here on temporary corpora with fake services, and re-run after the fix.

| Finding (reviewer) | Reproduced | Fix | After the fix |
|---|---|---|---|
| 🔴 An older run can replace newer content (same coverage, different content) | ✅ The corrected run published, then the older one published too and brought back `'Old title'` | Each run records the generation it began on; under the lock, that must still be `CURRENT` | Refused; the title stays corrected |
| 🔴 A standing exclusion can remove a paper after it recovered | ✅ The PDF was gone, the download hit a connection error, the successful GROBID cache was ignored, the inputs were marked complete, and the paper was dropped | Exclusions get a scope (`missing` only while uncovered; `loss` needs the exact baseline). A cached success is used when the PDF can't be had. 404/410 (confirmed) is told apart from an outage (incomplete inputs) | The paper stays, rebuilt from the cache; a real loss needs a fresh, generation-specific approval |
| 🔴 The validation stamp can describe bytes the validator never checked | ✅ The pipeline hashed *after* validation, overwrote the validator's hashes, and the tampered text was published | Validators stamp the bytes they read (`read_candidate`); the pipeline keeps that stamp; the stamp must cover every file; the moved generation is re-checked before `CURRENT` switches | Refused at both points (before and after the move) |
| 🟠 A GROBID 504 counts as a definite failure | ✅ One try, cached as a failure, inputs "complete", fallback published | 429, 502 and 504 are temporary (retried, not cached; when retries run out, the run stays staged). HTTP 500 keeps the one-try policy | Retried; the run stays staged if it keeps failing |
| 🟡 `--max-papers 0` selects every paper; negative values drop the last few | ✅ `0` gave 3 of 3 papers, `-1` gave 2 | Must be ≥ 1, checked before any service check or download (function and command line) | Refused |
| arXiv: both latest revisions are withdrawn | ✅ Confirmed independently from both abstract pages | Exclusion reason `pdf_not_found`, with the withdrawal recorded as evidence | n/a |

#### Review (round 2)
The reviewer approved the two revised exclusions (`pdf_not_found`, scope `missing`): an outage can't activate them, and neither authorizes dropping coverage after a paper recovers. They independently re-ran all 217 tests and `verify --version v1`: all 7 pinned files match, with 0 BM25 term-frequency mismatches across 44,999 documents. The five round-1 cases pass.

| Finding (reviewer) | Reproduced | Fix | After the fix |
|---|---|---|---|
| 🔴 The publisher decided from one validation report but recorded the checksum of another | ✅ A passing report was replaced by a failing one before the lock. Publication succeeded, `CURRENT` named a generation whose saved report said `passed: false`, and the full checksum verification still passed. Cause: the report and validation were read **before** the lock, and the validation checksum was taken later from a fresh read | Under the lock, every candidate file is read **once** as bytes. The decision, the coverage, and the recorded checksums and sizes all come from those same bytes. A replacement after that read is caught by the check after the move | Refused, with the previous generation still current. Tested both before the lock and after the read |

#### Deferred and notes
- **The two withdrawn papers:** both latest revisions are withdrawn, with no PDF. Earlier revisions exist, but using one would be a separate corpus decision (Phase 9 at the earliest). The withdrawal note for `2505.15075` says v1 "mistakenly included a prompt injection phrase", another reason not to pull an older revision into a corpus that an LLM reads without review.
- **Validator contract (for Stage C):** inspect the candidate through `corpus.read_candidate()` and return its `hashes` as `validated_files`.
- **Orphan generation:** a crash after the move but before the pointer switch leaves a complete generation in `data/corpus/` that isn't current. It's harmless; there's no automatic cleanup or adoption.
- **OneDrive:** renaming a folder inside a synced folder can fail while OneDrive holds a file open. A failed rename leaves the run staged (tested as a crash before the move); just retry.
- **Old validator:** it still writes into `data/chunks` if run directly. No v2 code calls it, and Stage C (1.8) replaces it.
- **Phase 2 carry-overs** are recorded in the plan. Stages B–D not started. The plan revision that came before any code is recorded below Stage A.

### Stage A: corpus membership and IDs (1.1–1.3)

#### What changed
| Item | Change |
|---|---|
| 1.1 | [deduplicator.py](src/ingestion/deduplicator.py) is **report-only**. `find_duplicates()` has no file access; `write_dedup_report()` writes only the report and refuses to write over the metadata file. The report goes **beside the metadata file it checks** unless `--report` says otherwise. Near-duplicate rules and thresholds are unchanged from v1; exact duplicates now ignore the version suffix (`2401.12345v1` = `2401.12345v2`). The report records the input file's SHA-256, the thresholds, the time and the duplicate *candidates* (nothing is removed) |
| 1.2 | `YEAR_BANDS` and `SEED_YEAR_BAND` moved to `config.py`. New [year_bands.py](src/ingestion/year_bands.py) (the rule and its check) and [relabel_year_bands.py](scripts/relabel_year_bands.py), applied to **both** `papers_metadata.json` and `papers_enriched.json`. The script:<br>• is a dry run by default;<br>• performs only the approved rename (`APPROVED_RENAMES`: `2020-foundational` → `2019-2020-foundational`);<br>• refuses duplicate IDs, missing files, and any file that changed after it was read;<br>• with `--apply`, backs up each file, swaps it in, then re-checks it |
| 1.2 seeds | `SEED_PAPERS` lists the expected title of all 24 seeds. `check_seeds()` checks the local records (`python -m src.ingestion.fetch_seed_papers --check`, no network; a missing file is a failure). The fetcher refuses to start if a local seed disagrees, and refuses a fetched paper whose title differs. Labels corrected: SimpleTOD (`2005.00796`), WebGPT (`2112.09332`), ORQA (`1906.00300`); IDs unchanged |
| 1.3 | [ids.py](src/ingestion/ids.py): `clean_id()` strips only a trailing `v\d+`; `id_to_filename()` maps `/` → `_`, accepts only clean IDs and refuses `_` or unsafe characters, so it is always reversible; `filename_to_id()` reverses it. `make_paper_id` removed |
| 1.3 boundary | **One paper, one identity:** new [metadata.py](src/ingestion/metadata.py) `load_metadata()` is the one place IDs are cleaned. The pipeline, the downloader, the chunker, the fallback and the S2 enricher read metadata through it, and the versioned `pdf_url` is kept. Past it, `require_clean_id()` guards the extractors and chunkers, so a versioned ID can't become a second identity. Two versions of one paper in the metadata stop the run |
| 1.3 resume | Commands that resume from their own earlier output match it by clean ID:<br>• the **S2 enricher** matches its cached rows and the references file's keys this way, so a cached `found` result is reused, never refetched;<br>• the **diverse fetcher** checks "already in the corpus?" this way, so another version of a paper isn't added as a second row;<br>• the **relabel script** matches papers across the two files this way.<br>Existing rows are kept as they are |
| 1.3 callers | Fixed all 4 `split("v")` sites (`ids.py`, `diverse_fetcher`, `semantic_scholar`, `openalex_enricher`). Every per-paper path is built with `id_to_filename()`: PDF download, the pipeline's PDF check, the GROBID cache, the fallback. Both extractors take the ID as an argument. The two loops that still list files decode names with `filename_to_id()` until the target list (1.5) replaces them. A cached extraction holding a different ID than its file name now stops the run |
| Also | `grobid_chunker.chunk_all` crashed on runs with fewer than 11 child chunks (it printed chunk 11 as a sample); fixed. `data/raw/backups/` is git-ignored |

#### Why
- **Dedup:** v1 rewrote the metadata file on every run. Even with 0 removals the bytes changed: it re-saved 171 non-ASCII characters as escapes. With duplicates present it deleted records silently (shown on the old code: a 4-record test file became 2).
- **Year bands:** two names for one band. The enriched file holds its own copy of the labels, and the S2 enricher never refreshes records it has already found, so fixing only the metadata file would have left the copy wrong for good.
- **Seeds:** three IDs pointed at different papers than their labels said, and nothing compared the two.
- **IDs:** old-style IDs broke in three ways, all reproduced on the v1 code. `solv-int/9901001v2` became `"sol"`; the download failed because `solv-int/` turned into a missing sub-folder; the extractor would have read the ID from the path as `"9901001"`.

#### Evidence
- **Dedup (1.1 acceptance):** all 805 records checked; 0 exact and 0 near-duplicate candidates; the metadata SHA-256 was identical before and after the run. Re-run after the relabel gave the same result, and the report's `input_sha256` matches the current file.
- **Relabel:** dry run first (nothing written; both SHA-256 unchanged), then `--apply`.
  - In each file exactly **30 lines** changed, checked with plain `diff` against the backups: all `2020-foundational` → `2019-2020-foundational`.
  - Bands after: 130 / 150 / 300 / 201, plus 24 seeds with `foundational` and `is_seed`.
  - A second `--apply` found nothing to change.

  | File | SHA-256 before (= backup) | SHA-256 after |
  |---|---|---|
  | `papers_metadata.json` | `e71cb448dbe92b58…` | `b3083a74e39d3af9…` |
  | `papers_enriched.json` | `eb72610e80948178…` | `65a8ccc1e5e78111…` |
- **Relabel replay with the fixed script:** run on copies of the two pre-relabel backups, the stricter script makes the same 30 changes, and its output is **byte-identical** to the real relabelled files. The migration already applied holds under the corrected rules.
- **Seeds:** all 24 titles match in both files.
- **IDs on the real data:** 0 of 805 IDs change under `clean_id()` or `load_metadata()`, and none has a file name different from its ID, so **no file was renamed**. All 803 PDFs and 803 cached extractions map back to their IDs, and every cache holds the ID its name says.
- **End-to-end ID tests:** the metadata file holds the **raw** ID, version included. `solv-int/9901001v2`, `hep-th/9901001`, `cs/0112017v1`, `2401.12345v3` and `2401.12345` each go through download (faked) → GROBID extraction (faked) → the cached extraction → chunks, and through the PyMuPDF fallback. Each comes out as one clean ID in file names, chunk fields and chunk IDs, while the versioned URL is what gets downloaded. A further test runs `run_full_pipeline` itself on two versioned IDs, one via GROBID and one via the fallback.
- **v1 artifacts:** `verify --version v1` passes.
- **Real references file:** all 19,019 referenced arXiv IDs are well-formed, including 68 old-style ones (e.g. `cmp-lg/9602004`), so v1's `split("v")` bug never damaged real data.
- **Tests: 139 pass** (29 before + 110 new: dedup 12, year bands 32, seeds 14, IDs 47, resume 5).

#### Review (round 1)
Each claim was reproduced on temporary copies before fixing, then re-run on the fixed code.

| Finding (reviewer) | Reproduced | Fix | After the fix |
|---|---|---|---|
| 🔴 A versioned ID splits into two identities; the test pre-cleaned its input | ✅ PDF, cache and `arxiv_id` kept `v2`; `chunk_id` didn't | `load_metadata()` cleans once; `require_clean_id()` downstream; files only for clean IDs; tests write raw IDs; new pipeline test | One clean ID everywhere; URL keeps `v2` |
| 🔴 Relabel can overwrite an edit made meanwhile | ✅ A citation-count edit was lost and the run reported success | Every file must still match its planned bytes: checked for all files before writing, and again right before each swap | Exit 1, edit kept |
| 🟠 Dedup on a scratch file targets the real report | ✅ Both defaults pointed at `data/raw/dedup_report.json`. A regression from v1, which wrote beside the metadata; no harm done (the real report matched the real file) | Default: beside the metadata file; `--report` overrides | Scratch runs write beside the scratch file |
| 🟠 Relabel accepts inputs outside the approved change | ✅ 31 vs 32 records (hidden duplicate) accepted; an unexpected 2024 label rewritten | Duplicate IDs refused; full ID lists compared; only `APPROVED_RENAMES` | Both refused |
| 🟡 Seed check passes with both files missing | ✅ 0 problems, exit 0 | A missing file is a problem | Exit 1 |
| *Found while checking:* the same identity problem in dedup and the seed check | Dedup missed `v1`/`v2` of one paper; the seed check couldn't find a versioned seed | Both compare clean IDs | Covered by tests |
| *Found while checking:* relabel with a missing file | Raw traceback | Clean refusal, exit 1 | Covered by a test |

#### Review (round 2)
The reviewer confirmed the round-1 fixes independently:
- all tests pass;
- `verify --version v1` passes (0 BM25 term-frequency mismatches across 44,999 documents);
- the stricter relabel, replayed on the pre-migration backups, matches the live files byte for byte;
- dedup preserves the metadata bytes.

The real data needs no further changes. The reviewer agreed with both scope decisions: no file locking for the one-time migration, and download-before-selection left to 1.5.

| Finding (reviewer) | Reproduced | Fix | After the fix |
|---|---|---|---|
| 🟠 S2 resume refetches a cached versioned row and overwrites it | ✅ 1 API call; a `found` row with 37 citations replaced by `not_found` with 0; the references key stayed versioned. **Caused by the round-1 change**, which cleaned the incoming IDs but not the cached ones | Cached rows and reference keys are matched by clean ID; two entries for one paper raise | 0 API calls, 37 citations kept, clean key |
| 🟠 Diverse fetcher adds another version of a paper as a second row | ✅ `2401.12345v2` + `2401.12345` saved; the loader then refused the file | The "already in the corpus?" check uses clean IDs | One row; the file loads |
| 🟡 Relabel recovery message says "re-run", but a plain re-run refuses again | ✅ The backup from the refused run has the old bytes | The message names that backup and says to re-run with a fresh `--backup-dir`, keeping the original backup | Plain re-run refuses with the hint; a fresh `--backup-dir` succeeds, keeps the edit and leaves the original backup untouched |
| *Found while checking:* the relabel's cross-file comparison used stored IDs | Inconsistent with its own duplicate check | Uses clean IDs | Covered by a test |

#### Decisions
- **Relabel by rewriting both files** (backups and a dry run first), not by correcting labels when reading, so there's one version of the truth.
- **The relabel only renames.** It changes labels that aren't a configured band. Moving a paper from one valid band to another is refused, because that would change the band's membership.
- **Seed titles** are compared ignoring case and whitespace (arXiv titles can wrap across lines).
- **Commit history:** the `Co-Authored-By` lines were removed from the two local v2 commits, which changed their IDs: Phase 0 `34c1262` → `8f16b9f`, Phase 1 plan `5dccfdb` → `3efb683`. The plan's 3.8 section was committed on its own as `e1ac88f`.

#### Deferred and notes
- **Fetch top-up (Phase 9):** `diverse_fetcher` tops up each band until it reaches its target. The first band now counts 130 against a target of 120, so a future fetch would skip it (before, it counted 100).
- **1.5 (Stage B):** the extractor and chunker loops still list files on disk; the target list replaces them. Seen again while writing the pipeline test: the pipeline picks its targets from PDFs on disk *before* its download step, so one run that downloads processes nothing new.
- **Residual race (accepted):** the relabel's last "unchanged?" check happens immediately before the file swap. An edit landing in the instant between the two would still be lost; closing that fully needs file locking, which isn't worth it for a one-time migration.
- **`openalex_enricher`** still reads metadata and its own cache by stored ID; it is neutralized or removed in 1.9 (Stage D).
- **Phase 2:** `pinecone_store.load_enriched_map()` and `sanity_check.py` join the enriched file to chunks by stored ID. The real files hold no versioned IDs, so nothing is affected today. Switch them to clean IDs when Phase 2 rebuilds the index.
- **1.4 (Stage B):** the GROBID cache still counts cached failures as successes.
- **Phase 9:** chunk IDs of old-style papers contain `/` (e.g. `solv-int/9901001::abstract`). No current paper is old-style; confirm Pinecone and SQLite handle such IDs before adding any.
- **Backups** (git-ignored, on this machine only), in `data/raw/backups/`: `dedup_report.before-1.1.json`, `papers_metadata.before-1.2.json`, `papers_enriched.before-1.2.json`.

### Plan revision (2026-11-28, before any code)

#### What changed (plan only)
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

#### Why
The review showed the old checkpoint could pass after losing papers or text. The current validator reports **0 critical issues on an empty corpus** (verified).

#### Measured starting point (v1)
| Item | Count | Detail |
|---|---|---|
| Metadata records | 805 | Dedup on all 805: **805 kept**, 0 duplicates |
| PDFs on disk | 803 | Missing: `2505.15075`, `2508.06944` |
| Papers with body chunks | 803 | 801 GROBID + 2 PyMuPDF fallback |
| Papers with abstract chunks | 800 | The 2 missing PDFs, plus `2311.17301`, `2404.05656`, `2509.05006` (empty GROBID abstract; each has a 1,000+ char metadata abstract) |
| Largest chunk | 64,700 chars | "Verbatim Extracted Text" section of `2311.17035`, now a regression case |

#### Decisions
- **Dedup:** nothing to delete (805/805). Dedup becomes report-only.
- **Seeds:** the 24 curated seeds keep their `foundational` label and `is_seed` flag. Only non-seed labels get normalized.
- **Three mislabelled seeds** ("DPR" = SimpleTOD, "InstructGPT" = WebGPT, "Natural Questions" = ORQA) **stay in the corpus** with corrected labels. Adding the intended papers is deferred to Phase 9, as a corpus change kept separate from chunking changes.
- **`s2_topics`** will be removed: nothing reads it.
- **Size limits** 600 / 500 / 2,000: proposed, then endorsed in review.

---

## Phase 0: Foundation

**Status:** ✅ Done and signed off, 2026-11-28. Commit `8f16b9f` (local, branch `v2/phase-0-foundation`, not pushed; it was `34c1262` before the `Co-Authored-By` line was removed from its message). The v1 code is tagged `v1-baseline` (`29f7d76`).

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
