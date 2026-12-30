# PaperPilot v2 Plan

This plan fixes PaperPilot **in pipeline order**: foundation → ingestion → indexing → retrieval → agent → evaluation → serving → engineering → stale artifacts and docs. Each phase builds on the output of the one before it. Each phase ends with a **checkpoint** that has to pass before the next phase starts.

Where a fix depends on a measurement, the plan says so. See [Experiment results](#experiment-results) at the bottom.

**Legend:** 🔴 critical (distorts results) · 🟠 bug / logic error · 🟡 cleanup · 🟢 new capability

---

## Working rules (apply to every phase)

1. **Measure before and after.** Keep the v1 numbers. Every change is judged against them, not against a feeling.
2. **Write the unit test together with the fix.** Don't save all the tests for the end.
3. **Keep v1 runnable until v2 beats it.** Build into new outputs (a new Pinecone index, a new DB file) instead of overwriting. Where a step must write to a path v1 also uses (e.g. `data/index` when Phase 2 rebuilds BM25), make sure a checksummed snapshot exists first (`python -m scripts.artifacts snapshot`). The v1 snapshot was made in 0.6. Chunks are published as separate generations (1.5), so they never overwrite v1.
4. **Leave docs and reports for Phase 8.** Phases 0–7 change code and data. Phase 8 updates everything that describes them.
5. **Record every phase in [CHANGELOG_For_V2.md](CHANGELOG_For_V2.md)** as part of finishing it: what changed, why, the evidence, decisions and deferrals. The changelog is the history; this plan is the plan.

## Phase overview

| Phase | Name | Why it comes here | Checkpoint |
|---|---|---|---|
| 0 | Foundation | Nothing can be measured or rebuilt reliably until the project installs and runs cleanly | Fresh install runs; v1 baseline frozen |
| 1 | Ingestion | The chunks are the raw material for everything downstream | Every target paper accounted for; size, parent-link and text-preservation checks pass; only a validated full run publishes |
| 2 | Indexing | New chunks need new embeddings, vectors and BM25 | v2 index fully built; counts match |
| 3 | Retrieval | Search quality is fixed on the new index | Retrieval recall ≥ v1 on both gold sets |
| 4 | Agent | Answer quality depends on good retrieval | Synthesis failures ≈ 0, citation precision up |
| 5 | Evaluation | Full, trustworthy measurement of the fixed system; the **model-switch gate (5.0)** opens here | Models chosen; valid RAGAS; ablations done |
| 6 | Serving | The UI shows what the agent really does | Real streaming; UI shows verification |
| 7 | Engineering | Lock it in: one-command runs, CI, Docker | CI green; `docker compose up` works |
| 8 | Stale artifacts and docs | Describe the final system once, accurately | Every listed artifact refreshed |
| 9 | Corpus growth (after v2) | Add papers only once the pipeline is fixed and the eval can show the effect | Recall holds or improves at each growth step |

## Progress

| Phase | Status | Branch | Notes |
|---|---|---|---|
| 0 | ✅ Done and signed off; committed as `8f16b9f` (local, formerly `34c1262`; includes the pinned manifest `data/manifests/paperpilot-v1-artifacts.json`) | `v2/phase-0-foundation` | Legacy files stay deleted (recoverable from tag `v1-baseline`). Trace viewer: Arize Phoenix 22.1. Review: 4 items fixed in Phase 0; 3 parts deferred with checkpoints (2.5 v2 artifact bundle, 5.1 install conflicts, 7.5 bundle hosting). Follow-up reviews: artifact tooling hardened (immutable, git-pinned versions; strict verify with a term-frequency order check; lock-reserved, recoverable publication); 29 tests pass. Sign-off item closed: the manifest is committed in `8f16b9f` |
| 1 | ✅ Done and signed off (2026-11-28; the reviewer closed the phase). Checkpoint 1: all 4 items hold (see the changelog). Published corpus: generation `20261128T231808Z-def548`. **Stage A (1.1–1.3): ✅ done and signed off** (2026-11-28; review rounds 1 and 2: 5 of 5, then 3 of 3 findings confirmed and fixed). **Stage B (1.4–1.5): ✅ done and signed off** (review rounds 1 and 2: 5 of 5, then 1 of 1 findings confirmed and fixed); targeted real retry done: both GROBID retries failed again (HTTP 500), both downloads 404 (both papers withdrawn on arXiv), so the two pre-approved exclusions apply; 220 tests pass. **Stage C (1.6, 1.8): ✅ done and signed off (commit `79bd509`); review round 1: 2 of 2 findings confirmed and fixed** (the fallback's reference-list skips ran into supplementary results; the validator accepted an unauthorised skip). Shared chunker, source-section record and validator; 313 tests pass; the validator fails the v1 chunks; the offline dry run, re-run, passed (805 targets, 803 body + 803 abstract, 0 lost, Figure S3 / Figure 11 / Table 4 in the child chunks, 89,694 children, p90 380, max 499, 0 critical findings). **First real full run (7b): done and published** after approval, as generation `20261128T231808Z-def548`, now `data/corpus/CURRENT`: 805/805 outcomes, 803 body + 803 abstract, validation passed, publication rules 0 problems, byte-identical to the dry run, every v1 word kept. **Stage D (1.7, 1.9): ✅ done and signed off**: `s2_topics` is no longer written, and its 804 empty values were removed from `papers_enriched.json` (backup first); `openalex_enricher.py` and its config are deleted; 318 tests pass | `v2/phase-0-foundation` | Stage A: dedup report-only (805/805, metadata SHA-256 unchanged); non-seed bands relabelled in both metadata files (30 papers, approved rename only, backups + dry run); all 24 seed titles checked; IDs cleaned once at the metadata boundary, with clean-only file names (`clean_id` / `id_to_filename` / `filename_to_id`), and raw versioned and old-style IDs tested end to end, including the pipeline; the S2 enricher and diverse fetcher resume by clean ID; 139 tests pass. Plan revised after two reviews; decisions: dedup has nothing to delete; 3 mislabelled seeds stay, intended papers deferred to Phase 9; `s2_topics` to be removed |
| 2 | ✅ Done and signed off (2026-12-17; the reviewer closed the phase). Checkpoint 2 passed. Commits: Stage A `832eb63`, B `17d639e`, C `670b7cf`, D `4c23ebb`. History: Plan revised before any code; **plan review round 1: D1–D5 approved, 4 of 4 findings confirmed and written into the plan** (a published v2 generation is required before any write; resume identity covers the encoder revision and the whole record; the upload log is separate and reconciled with the remote index; verification checks the full ID set and tolerates identical-text ties). **Stage A (2.0): ✅ done and signed off; review round 1: 2 of 2 findings confirmed and fixed** (a stage is recorded only under the corpus publication lock; outputs may not overlap each other): index layouts (v1 frozen, v2 in `data/index_v2/`); builders require a published, hash-verified generation and write nothing otherwise; build manifest; v1 write code removed (builders stop until their Stage B/C rebuild); the retriever takes a layout, v1 by default; enriched joined by clean ID; 401 tests pass. **Stage B (2.1, 2.3, 2.4): ✅ done and signed off** (2026-12-17); **review round 1: 4 of 4 findings confirmed and fixed; review round 2: 1 of 1 confirmed and fixed** (a Ctrl+C right after the `build.json` switch no longer deletes the recorded version: cleanup asks the file on disk and keeps the folder when unsure); 481 tests pass (round 1: each run of a stage writes a version folder that `build.json` switches to, and readers open only recorded versions; folders are checked level by level against links; token counts are always counted again; the check opens the build read-only, with no lock): sharded float32 embeddings keyed by text fingerprint + pinned encoder; a fresh database with `child_chunks`, `abstract_chunks`, `build_info` and untruncated counts (new `database.py`); BM25 with v1's tokenizer; 473 tests pass. Real local build in `data/index_v2/`: 89,694 + 803 vectors in 14 min 40 s, the check's 128 re-embedded rows bit-identical, 4 abstracts over 512 tokens, every count equal to the enriched file (v1: 13 wrong), `verify --version v1` passes. Stage B committed as `17d639e`. **Stage C (2.2): code built and tested offline; review round 1: 5 of 5 findings confirmed and fixed (requests packed under 2 MB and split if rejected; replacement and retry costs counted, every attempt checked against the cap; the old verified upload unrecorded before the first write; verifier-found mismatches resent; failed checks re-checked within the settle time); review round 2: 4 of 4 confirmed and fixed (replaced records priced at their fetched remote size, or the largest possible; a failed verification unrecords the stage; records behind a failed self-query fetched and resent; `--limit K` for a trial); review round 3: 2 of 2 confirmed and fixed (logged records missing from a lagging listing priced as replacements; unrecord before writing repair entries; batches logged before they are sent); review round 4: 1 of 1 confirmed and fixed (an emptied index is confirmed empty before its records are priced as fresh inserts); **code signed off and committed as `670b7cf`; uploaded and verified: 90,497 vectors in `paperpilot-v2`** (Pinecone bills by stored size, settled by an 800-record trial). **Stage D (2.5): ✅ code signed off** (review round 1: 4 of 4 confirmed and fixed: link-safe restore, provenance and exact upload-log checks, locks on restore); v2 snapshot pinned; **Checkpoint 2 passed**; 595 tests pass. `paperpilot-v2` created, empty; deletion protection on `paperpilot` is on. Open: about 413,000 or about 2,103,000 write units, depending on whether Pinecone counts stored or JSON bytes (the latter is over the 2M monthly allowance)**: plan (default, writes nothing) / `--verify` / `--upload --max-write-units N` (refused over the cap before any write); records keyed by fingerprint (ID + vector + metadata); a separate upload log resumed only for records logged, unchanged and present remotely; verification of the full ID set, a 200-record sample and self-queries; a verified upload recorded as stage `pinecone`; 517 tests pass; the offline plan on the real build: 90,497 records, about 413,000 write units, about 413 MB. The real upload still needs a trial (`--limit 800 --max-write-units 20000`) to settle the write-unit basis, then approval | `v2/phase-0-foundation` | Plan committed as `1c6ba8e` |
| 3 | ✅ Done (2026-12-19). Checkpoint 3 passed; Stage C closed. **Stage A (3.0): ✅ done and signed off** (2026-12-18; review round 1: 4 of 4 findings confirmed and fixed: reports published fail-if-exists, frozen value only at recall@10, spans checked per question, gold values validated); 630 tests pass; committed as `df7bcdc`. v2 as-is: 0.492 / 0.683 vs v1 0.550 / 0.738 (v1 reproduced exactly). **Stage B:** diagnosis ✅ signed off; **item 1 (3.1–3.4, D4) ✅ signed off** (2026-12-19; review blocker, the v2 abstract fallback, fixed; commit `93e19cc`): real v2 0.533 / 0.730 (cap 2: 0.492 / 0.680), v1 0.550 / 0.738 matching the frozen baseline per question. **Reviewed 20-question key approved** (11 questions changed, Q015 confirmed); on `--gold checkpoint`: v1 0.708 / 0.738 (the gate), v2 0.658 / 0.730; 659 tests pass. **3.9 (parent BM25) ✅ signed off** (2026-12-19; review: 1 blocker + 1 nitpick fixed): real v2 0.533 / 0.658 / 0.760 (original / reviewed / 100; equal to the replay), BM25 median 252 vs 910 ms on the 100; snapshot `v2.1` pinned, restored into a clean folder and verified; 701 tests pass. **3.10 (equal-weight RRF, 30 dense / 10 BM25 parents; opt-in) built and measured live** after the Stage C diagnosis and the reviewer's approval: 0.575 / **0.725** / **0.785** (original / reviewed / 100) vs v1 0.550 / 0.708 / 0.738, live = replay on 140/140, v1 = frozen per question; 732 tests pass. **3.10 ✅ signed off; Checkpoint 3 passed** (2026-12-19). **Agent rollout ✅ signed off**: the agent uses the Checkpoint 3 configuration on v2 (first pass 30 / 10 / 10, retry 30 / 10 / 15), v1's agent settings unchanged; its v2 first pass = the 3.10 report on 120/120 with the v2.1 artifacts; 744 tests pass. **API fix ✅ signed off:** paper details, citation cards and stats read the active index's database (read-only; a missing or unopenable one is a 503), checked with only v2.1 restored; 753 tests pass; committed as `363ca81`. **Default switch to v2 ✅ signed off; committed as `138c227`** (Stage B done): `DEFAULT_INDEX = "v2"`, the v2.1 restore prerequisite documented in config, and the 503 names the restore command. Smoke-tested with `PAPERPILOT_INDEX` unset (v2: 803 / 27,877; agent first pass = 3.10 report 20/20) and `v1` (805 / 25,977; v1 settings unchanged). Checkpoint re-run unchanged at 0.725 / 0.785 (identical on 120/120). Switch review: commit held for 1 blocker (an invalid `PAPERPILOT_INDEX` gave a 500, now a 503 with the reason) and 1 nitpick (the "can't be opened" 503 names the restore command), both fixed; 756 tests pass. **Stage C (improvements), 🔄 in progress: 3.5 (cross-encoder reranker on the fused pool) measured offline, not kept** (2026-12-19; user decision): bge-reranker-v2-m3 as a third RRF vote reached 0.608 / 0.758 / 0.832 (original / reviewed / 100; +0.047 on the 100, 14 better / 1 worse) and cleared the three recall gates, but scoring alone took 1,389 ms median on the GPU against the +150 ms limit (MiniLM: +0.012 on the 100, below the +0.020 gate); the v2 ranking is unchanged and no code changed. **3.7 moved** to 4.10 / 6.4 and **3.8 skipped for now** (user, 2026-12-19). **3.6 checked offline, not pursued:** only 1 of 13 / 9 of 60 missed gold papers (reviewed 20 / 100) are 1 citation step from a retrieved paper (on the 100, 5 of the 9 were already in the pool, so 4 are newly reachable), and the expansion would add about 14 papers per question, about 0.2% of them correct. **Stage C closed; Phase 3 done** (2026-12-19). Next: Phase 4 | `v2/phase-0-foundation` | Three stages: A measure, B fixes + Checkpoint 3, C improvements |
| 4 | 🔄 In progress (started 2026-12-19). **Stage A (4.0; 4.8 compile-once and docstring): ✅ signed off**, reviewer's 3 sign-off requirements built in (exact synthesizer evidence; failures count 0 in all-question averages, outcomes apart from verdicts, frozen 0.253 / 0.195 reproduced; full-request cache key, errors never cached, hits labelled). LLM spans and usage ledger, opt-in response cache, node spans, `run_agent` returns its evidence, agent eval rewritten (no LLM without `--paid`), 10-question dev set; checked on real v2 retrieval with a fake LLM ($0). **Review round 1: 2 blockers + 1 nitpick confirmed and fixed** (write-only cache for measuring runs; blank answers are failures with no citation credit; errors labelled as surfaced, SDK retries 2); 806 tests pass. **Checkpoint 4 thresholds frozen** (precision ≥ 0.40, recall ≥ 0.60, 0 failures). **"Before" runs done** (2026-12-20, $0.138; 0 cache hits, 0 span problems, 0 surfaced errors): synthesis failures 4 / 1 of 10, recall (all) 0.567 / 0.867, precision (citing) 0.389 / 0.308, 7.3 / 9.4 papers cited per answer, all runs at 2 iterations, no verifier `failed`; 20 of 35 synthesizer calls hit `length` (4 with no reasoning). **Stage A ✅ signed off (2026-12-20), committed as `26171d0`**; sign-off notes fixed (cache use reported per node; unused retriever defaults labelled); 808 tests pass. **Stage B 🔄: steps 0–3 offline committed as `f2960cb`; steps 0–2 done ($0)**: cache tooling (read-nodes, strict replay that stops unpaid on a miss, `--compare`), **4.1** (one retry policy in the client, 5 tries with backoff, SDK retries off; nodes fall back at once and retry only malformed replies; every fallback recorded as `degraded`; fatal 401/402/403 stop the eval), **4.4** (`evidence_gaps` declared and returned, trace entry appended, debug prints removed); free replays of Run 1 after 4.1 and 4.4: 85/85 hits, 0 differences. Review: 1 blocker (fallback and error spans exported query text with content capture off) confirmed and fixed, plus the same leak on error events; 847 tests pass; replay still 85/85, 0 differences. **4.3 probe done ($0.0015): reasoning `effort: none` gives 0 reasoning tokens and `stop` on both prompts.** **4.1 ✅ signed off.** **4.3 built offline**: budget 4,000, reasoning from config (A default / B none), `finish_reason` checked before accepting, one retry (cut-off or blank at 8,000; malformed with stricter instructions), writer gate in the eval. Review of the build: 1 blocker (the gate could pass after a live error or a skipped synthesis) fixed, and `--expect-evidence` added (a run counts only with Run 1's exact writer evidence and all replayed calls hit); round 2: 1 blocker (a partial run could pass) fixed: the reference's questions are checked before any paid call, and a comparable run must complete all of them with all 60 replayed calls hit; 867 tests pass. **4.3 variant runs done** (2026-12-20, $0.086; all four comparable: Run 1's writer evidence 10/10, 60/60 replayed hits): **A (`default`) failed the writer gate in both runs** (3 replies cut off at 4,000 by 3,491–3,950 reasoning tokens, all rescued at 8,000; 0 failures); **B (`none`) passed both** (20/20 writer replies `stop` first try, 0 reasoning tokens, max completion tokens 792; 0 failures). **B chosen and made the config default** (`SYNTHESIZER_REASONING = "none"`); 867 tests pass. B vs Run 1: failures 4 → 0, recall (all) 0.567 → 0.933 / 0.900, precision (citing) 0.389 → 0.334 / 0.271 (8.8 / 10.0 papers cited per answer, 2.6 gold papers per question). **4.3 ✅ signed off** (reviewer, 2026-12-20; 3 wording nitpicks fixed); committed as `eaebd34`. **4.2 part 1 ($0): inline-only baseline** (`--rescore --citation-rule inline`: only IDs cited in the answer text count, single or grouped brackets; recall over all questions): B1 / B2 recall 0.933 / 0.900 (gate ≥ 0.80 holds), precision on citing answers 0.339 / 0.297 (gate ≥ 0.50 not yet); 4 / 11 listed citations were not in the text; 878 tests pass. **Baseline ✅ signed off** (reviewer, 2026-12-20); commit held for 1 blocker (the re-score dropped recorded fallbacks), fixed and tested; 878 tests pass; **4.2 part 1 ✅ signed off.** Decided for part 2: live runs keep `listed`, the gates apply to the free inline re-score; grouped-citation handling in the synthesizer fixed first as its own reviewed diff; part 1 committed as `1a4b148`. **4.2 part 2a built offline ($0):** one citation reader shared by the writer and the eval (`src/agents/citations.py`); the synthesizer extracts every ID of a group, removes only the unsupported IDs from a group, and its missing-bracket repair fires only on an unclosed bracket. Review of 2a: 2 blockers confirmed and fixed (removal dropped a supported ID joined by "and"; the repair split `[A and B]`); removal now takes IDs one at a time and never another; 909 tests pass; all 27 readable cached writer replies give identical answers and citations under the old and new cleanup; B1 / B2 re-scores unchanged. Tooling caveat: the cache holds the probe's Q054 / Q013 writer replies, not B1's, so a strict replay of B1 stops at Q054 whatever the code (B1's live report stays the baseline); the verifier's claim picking stays for 4.7. **4.2 part 2a ✅ signed off** (re-review nitpick fixed: "or" joins group items, no dangling "or"); 910 tests pass; committed as `ea05f1e`. **4.2 part 2b drafted offline ($0):** new writer prompt (cite only papers whose excerpt supports the claim, not every retrieved paper; gaps stated in one uncited sentence; no "positively and confidently", no forbidden phrases; one ID per bracket for the unchanged verifier; reply format unchanged; no numeric target), and the API's `done` event shows `evidence_gaps`; 912 tests pass; a free replay stopped unpaid at the expected first writer miss (Q059) after 5 upstream hits, so the 60 upstream calls replay (the verifier's requests will change too: they hold the new answer's claims). Phase 4 spend about $0.225. Review of the draft: 1 blocker fixed (every factual claim must carry a supporting citation again; the gap sentence stays uncited), gaps now also shown under the answer in the frontend (own commit within 4.2), replay wording corrected, `--synth-reasoning none` pinned in the run command; 912 tests pass. **Re-review: ✅ 2b signed off for evaluation**; gaps change committed as `7b66ac3`. **Run 1 of the prompt ($0.0116): comparable, writer gate passed, inline precision 0.733 (≥ 0.50 ✅) but recall 0.533 (≥ 0.80 ❌)**: of 25 gold papers shown, 14 cited (B1: 24); answers 70–185 words (B1 254–466); 9 of 10 answers declare a part uncovered, several where B1 cited the gold paper (the critic's INSUFFICIENT marks, and the "few papers / concise" rules). Run 2 not made; nothing kept; Phase 4 spend about $0.237. **Review: ❌ draft 1 rejected; draft 2 direction approved** with one refinement (partly supported parts are answered with citations and the specific gap named); the nitpick that uncited factual sentences were less frequent but not gone (Q085's opening definition) was recorded. **Draft 2 written offline ($0):** brevity and "few papers" cues dropped; answer every part of the question; the critic's marks are preliminary, so the writer reads every sub-question's excerpts; cite each supporting paper, including those under INSUFFICIENT sub-questions; definitions need citations too; a gap is stated only if no excerpt bears on it. Only the system prompt changes; prompt test 16/16 mutations caught; 912 tests pass. **Re-review: ✅ draft 2 signed off for evaluation** (nitpick: the prompt comment now calls the brevity cues and the deference to critic marks likely contributors, not isolated causes). **Run 1 of draft 2 ($0.0179): comparable, writer gate passed, inline precision 0.417 (≥ 0.50 ❌), recall 0.750 (≥ 0.80 ❌)**: 6.0 papers cited per answer, 20 of 25 gold matches shown cited. It kept all 23 of draft 1's citations and added 37 (6 gold, 31 non-gold); gold improved on 5 questions; Q085 still 0 of 2. Run 2 not made. **Review: ❌ draft 2 rejected; option (b) chosen, gates kept fixed. 4.2 part 2b closed as measured and rejected:** the committed writer prompt stays; the experimental prompt and its test restored to the committed versions (911 tests pass); the four reports archived with corrected records. Evidence selection moves to 4.5 and citation support to 4.7, with Q085 as the concrete case. Phase 4 spend about $0.255. **Step 5, fully fresh dev run ($0.0646): ✅ checks passed**: every node live, nothing read from a cache (replies saved to a separate `llm_cache_step5.sqlite`); 10/10 answered, 0 synthesis failures, 0 agent errors (fresh Run 1 / Run 2 before Stage B: 6 / 9 of 10); writer gate passed (all 10 live replies `stop`, max completion tokens 874); 0 degraded; inline precision 0.345, recall 0.917, 9.8 papers cited per answer, similar to B1 / B2 (0.339 / 0.297, 0.933 / 0.900), descriptively only: the fresh run's writer evidence differed on all 10 questions. **Stage B ✅ signed off (2026-12-20).** Phase 4 spend about $0.320. **Stage C plan drafted ($0); review: ⏸ on hold, 3 blockers fixed in the plan (the 20-chunk cap applied over all sub-questions before the critic's slices, a carried verdict re-judged when its slice changes; the early stop only after a complete repeat-round judgement; the decomposer replay enforced and checked, a fresh cache copy per run); **Re-review: ✅ plan approved for offline implementation.** **Step 1 built offline ($0), for review:** 4.6 (a repeat round searches only reformulated sub-questions), 4.5 (the critic sees the writer's slices, the cap over all sub-questions first; a sufficient verdict carries over only while its slice is unchanged; a complete repeat round with no upgrade goes to the writer, an incomplete one never counts as no progress), `--llm-cache-require-hits` and `--expect-decomposition`; 28 new tests, 20/20 mutations caught, 940 pass; a strict replay of step 5 stops unpaid at Q059's first critic call; Q085's formality finding is now in its critic block. **Review of step 1: ⏸ 2 blockers fixed:** only unambiguous critic verdicts for valid indexes count (`1.7`, `True`, conflicting duplicates no longer fill a slot, so they can't trigger the early stop); the report saves each round's actual verdicts with the request key, the chunk IDs judged and a `summary.critic` block (the cache keeps only the first reply to a repeated request). **Re-review: ✅ step 1 signed off** (nitpick: index strings must be ASCII digits). 45 new tests, 28/28 mutations, 957 pass. **Step 2 run 1 ($0.0432): ❌ precision gate missed**: the run counts (step 5's decomposition, rest live); 10/10 answered, writer gate passed, 0 degraded; **8 of 10 questions with ≤ 1 repeat round** (step 5: 0), round-1 sufficient 19 of 30 (11), 60 calls and $0.043 (80, $0.065); inline recall 0.883 ✅, **inline precision 0.251 < 0.30**. Same 24 gold matches shown; the writer (cites every paper) was shown 168 excerpts both times, but fewer repeats from one paper (4 vs 14), so more distinct papers (151 vs 140) and more cited (107 vs 98); pooled precision B1 0.286, B2 0.258, step 5 0.245, run 1 0.215. Run 2 not made; nothing kept; Phase 4 spend about $0.363. **Review: (c) chosen, gates kept, bundle uncommitted.** Free audit: first passes identical and without repeats; every repeat came from merges on reformulated (insufficient) sub-questions, so my 4.6 explanation was wrong. Q067: the critic accepted separate-topic evidence for relation sub-questions. **Step 2b offline ($0), for review:** critic rule 5 (a relation sub-question is sufficient only if an excerpt states the connection) and `eval/critic_probe.py` (the current critic prompt on a run's exact stored critic requests, with hash, judged-list and settings checks before anything is paid); 9 new tests, 8/8 + 29/29 mutations, 966 pass; dry run on run 1 passes, a paid probe about $0.013. **Review of 2b: ✅ relation rule approved; 2 probe blockers fixed** (flips count only explicit, valid verdicts, with unjudged, failed and not-sent sub-questions counted apart against all 30; a fatal 401/402/403 stops the probe, saves what ran and exits 7) and the nitpick (output path checked before any call, report published without overwriting); 7 new tests, 13/13 mutations, 973 pass; dry run still passes. **Re-review: ✅ step 2b signed off.** **Paid probe ($0.0130, approved): 30/30 judged, sufficient 19 → 17 (3 s→i, 1 i→s);** Q067 sub-question 3 now insufficient with the missing link named; sub-question 2 still sufficient (the critic is never shown the user's question; the IOI sub-question was in the same request, so missing context is plausible, not proven). **Review: rule 5 kept as a candidate; question-context change approved for offline work, then a separately approved probe on the same ten requests; full Stage C run held; 4.7 reviewed separately before any full run (existing gates, two runs).** **Question-context change built offline ($0), for review:** the critic's message gets the user's question for context only (verdicts rest on the excerpts; system prompt unchanged); probe `--question-context --baseline` adds only that context to the same requests; probe cost now rounded once; 14 new tests, 16/17 mutations (1 equivalent), 987 pass; dry run passes, about $0.013. **Review: ✅ approved for the second probe against the rule-5 baseline;** nitpick fixed (the baseline must have sent the stored message unchanged: its own request key is checked); 988 pass. **Paid context probe ($0.0124): Q067 sub-question 2 still sufficient** (the critic matches "limitations" in ToolFactory's own text: a premise case, not missing context); 2 i→s, both reversing rule 5's stricter calls; no measured gain. **Review: ✅ context change reverted** (baseline guard and cost fix kept; 981 pass), rule 5 a candidate, full run held; **step 2b closed, ✅ signed off.** Next: plan 4.7 separately (Q067's premise as a planted claim, Q085 per-sentence support, support judged from the excerpts, existing gates). Phase 4 spend about $0.389. **4.7 plan drafted ($0), for review:** step 1 offline (every cited sentence checked in batches of 6, a verdict per citation, the writer's own excerpts, the blanket downgrade removed, unsupported IDs removed in code, a missing verdict removes nothing, the planted-claim test); step 2 a paid verifier probe on run 1's saved answers plus the planted case (about $0.035); step 3 the two full Stage C runs with the existing gates (about $0.11). Free findings: today 50 of 121 cited sentences are checked; Q067's lost gold citation was a writer typo (`[2501.22719]`) removed by cleanup; ≥ 0.30 needs about a quarter of the non-gold citations removed with no gold lost. **Review: ⏸ on hold, 3 blockers, each confirmed and fixed in the plan ($0):** an emptied answer no longer falls back to the draft (it is withdrawn: its own eval outcome, no credit, draft scored apart); a sentence is kept as written only if its kept citations cover all of it, otherwise marked visibly or dropped (two-claim grouped fixture; Q085's Bahdanau and formality cases as tests and probe gates); the splitter is context-sensitive, with exact sentence-to-ID mappings tested (18 subject brackets in the saved answers would have been misassigned; first given as 20, corrected in the step 1 build). Nitpick: Checkpoint 4 called the frozen 100-question checkpoint (90 outside the dev ten). Policies as the review set them; estimated cost now about $0.155 (probe $0.035, two runs $0.12). **Re-review: ✅ plan signed off for the offline build** (both Q085 corrections confirmed). **Step 1 built offline ($0), for review:** the new verifier (every cited sentence in batches of 6, verdicts per citation on the writer's own excerpts, sentence coverage with visible marks, drops only after a complete check, incomplete checks unchanged and degraded, withdrawal instead of the draft, context-sensitive splitter), the `withdrawn` outcome and `summary.verifier` (draft vs final) in the eval, the writer's removed unretrieved IDs recorded, and `eval/verifier_probe.py`; 50 new tests, 37/37 mutations, 1031 pass; splitter correct on all 87 saved writer answers (18 subject brackets, not 20 as first counted); probe dry run on run 1: checks passed, 26 calls, about $0.034. **Review of the build: ⏸ 4 blockers + 1 nitpick, each confirmed and fixed ($0):** a fatal provider error stops the verifier's later batches (recorded unsent, unchecked); only the exact ten dev questions, unfiltered, make a qualifying probe (a subset is diagnostic, exit 6, and cannot pass); no sentence ends inside a citation bracket, and any citation outside a checked claim is reported and blocks passing and withdrawal; a reply's citation ID must be a string that is exactly one ID; the uncited count has no length cutoff. 23 new tests, 51/51 mutations, 1054 pass; no real split changes (87 answers, 0 orphans); dry run on run 1 qualifying, about $0.034. **Re-review: ✅ step 1 signed off (2026-12-21), uncommitted with the 4.5 + 4.6 bundle.** Next: the paid step 2 probe on run 1 (26 calls, about $0.034), on the user's approval. **Step 2 probe ($0.0289, approved): ❌ 2 gates missed.** Passed: qualifying, 131/131 claims judged, the planted claim dropped, the control kept unmarked, Bahdanau kept, none withdrawn, recall 0.8833 (0 gold papers removed). Missed: inline precision 0.2519 (draft 0.2506; 107 → 106 papers) and Q085's formality sentence (judged supported, not marked). Verdicts: 107 supported, 20 partial, 4 unsupported; 0 of 131 off-topic; removing partial too gives 0.2818 / 0.7667; Q085 against the review 7 of 12. Diagnosis: the non-gold citations are faithful but off-question, so a faithfulness check cannot lift precision. For review: (a) keep the verifier and find precision elsewhere, (b) a real relevance check (second probe, about $0.03), (c) a stricter `partial`. Full Stage C runs held. Phase 4 spend about $0.418. **Review: ❌ step 2 failed; (b) as a separately reviewed relevance probe, with (c) required** (Q085's formality framing must be marked); nitpick fixed (the Q067 flip is a within-probe disagreement). **Step 2c plan drafted ($0), for review:** a framing rule for `covered`; a per-citation relevance verdict naming the part of the question it answers (gold never in the input); the filter as a config policy, off until measured; one follow-up probe on run 1 scoring S (support) and S+R (support + relevance) from the same replies, with the step 2 gates (about $0.033), then the two full Stage C runs (about $0.12). **Review of the 2c plan: ⏸ 3 blockers + 1 nitpick, each confirmed and fixed in the plan ($0); same-call design adopted:** coverage judged again for the citations that survive the filter (`covered_relevant`); one production `render(record, policy)` used by the agent and the probe, with every gate checked on each rendered answer and the planted gate requiring `unsupported` and the drop; a valid negative relevance needs an explicit empty `question_part`, and a missing or contradictory one means support-only handling plus degraded when the filter is on; S kept unless S+R adds precision or S misses. Also found: the step 2 gate code checked only "dropped" (step 2's result stands: the verdict was `unsupported`). **Re-review: ✅ 2c plan signed off. Step A built offline ($0), for review:** framing rule, per-citation relevance (strict reading), `covered_relevant`, one `render(record, policy)` for the agent and the probe, the policy switch (off by default), the probe's per-policy gates and selection, the planted gate requiring `unsupported` and the drop; 31 new tests, 68/68 mutations, 1085 pass; dry run on run 1 qualifying, about $0.039. **Review of the 2c build: ⏸ 3 blockers + 1 nitpick, each confirmed and fixed ($0):** a relevance conflict keeps the agreed support verdict (relevance treated as missing); `covered_relevant: false` needs the unsupported part, or relevance is not applied (support result plus degraded); the policy is resolved before any call (verifier, probe and agent eval; dry run included); `render` keeps the agent's statuses for uncited and empty drafts. 16 new tests, 76/76 mutations, 1101 pass; dry run qualifying, about $0.039. **Re-review: one parser case (repeated claim entries rejected whole) fixed:** entries merged, agreed support kept, differing relevance or `covered_relevant` missing, differing support or an incomplete entry still unchecked; 6 new tests; 1107 pass. **✅ Code re-review passed** (no new findings); 79/79 mutations. **Follow-up probe ($0.0251, approved): ❌ no policy selected; incomplete.** Provider rate limits (59 of 80 tries HTTP 429) left 5 of 26 batches (30 of 131 claims) unchecked, so `all_judged` fails for both policies. On the judged part: planted ✅, control ✅, Bahdanau ✅, formality ❌ (still `supported`), recall 0.8833 ✅; precision S 0.2506 / S+R 0.2673 ❌; 8 citations judged irrelevant, 0 of them gold. Estimate: a clean rerun is unlikely to reach 0.30. For review: (1) rerun later (about $0.039), or (2) keep the verifier under S and meet precision through the writer's citation rule or evidence selection. Full Stage C runs held. Phase 4 spend about $0.443. **Review: option (2) chosen;** the verifier stays support-only as the baseline; my extrapolation withdrawn (optimistic bound 0.3269, reproduced). **Step 2d plan drafted ($0), for review:** a minimal writer-prompt edit (drop "cite every paper", "positively and confidently" and the forbidden phrases; cite a paper only where its excerpt supports the sentence and it helps answer the question; draft 2's recall guards; a connection rule for Q085's missing link), tested by a writer probe on run 1's 10 stored writer requests (two passes, about $0.01), then the two full Stage C runs (about $0.12). **Review of the 2d plan: ⏸ 3 blockers + 1 nitpick, each confirmed and fixed in the plan ($0):** cleanup validated against every retrieved paper (the report's `evidence.retrieved`), the prompt from the stored request; one citation test for every citation, rule 9's cite-on-mention included, with the recall guards limited to reading every group and addressing every part; every live attempt recorded and the existing writer gate applied per pass, stopping at the first miss; wording: only the prompt changes, the two passes show repeatability. Decided: keep the recall guards; two writer-only passes, each separately approved. **Re-review: ✅ 2d plan signed off. Step A built offline ($0), for review:** the writer prompt (cite-every, "positively and confidently", cite-on-mention and the forbidden phrases removed; one citation test for every citation; read every group incl. INSUFFICIENT; address every part; the connection rule), the writer's attempt loop shared with `eval/writer_probe.py` (only the system prompt replaced; cleanup against every retrieved paper; the writer gate per pass, stopping at the first miss); 21 new tests, 21/21 mutations, 1128 pass; dry run on run 1 qualifying, all 10 requests found, about $0.0044 a pass. **✅ Build signed off** (nitpick: use the verified run 1 report and cache pair; step 5 shares the IDs but not one writer request key; checked). Next: pass 1 (about $0.0044, needs approval), then the manual Q085 reading. **Writer pass 1 ($0.0043, approved): ✅ every automatic gate, and Q085 read ✅:** inline precision **0.540** (run 1's answers 0.251), recall **0.817** (0.883; a thin margin), writer gate 10/10 first-try `stop`; Q085 cites the formality result and names the missing link; request keys equal run 1's. Recorded: 51 papers cited, 21 gold; uncited sentences 30% (run 1: 16%), incl. Q085's uncited opening definition. Next: pass 2 (about $0.0044, needs approval). Phase 4 spend about $0.447. **✅ Pass 1 signed off;** non-gating findings recorded: Q085's opening definition uncited; Q067 has full citation credit but still asserts the unsupported IOI-to-tool-generation link (uncited opening, and a cited "To address these shortcomings … ToolFactory [2501.16945]" sentence). **Writer pass 2 ($0.0024, approved): ✅ every automatic gate, Q085 read ✅:** precision **0.513**, recall **0.850**, writer gate 10/10 first-try `stop`; request keys equal run 1's; papers cited 51 / 49, gold 21 / 22 across the passes. Q067's cited sentence now states the planted claim's content ("These limitations … motivated … ToolFactory … [2501.16945]"), a case for the verifier in the full runs. **Step B's gates met in both passes.** Next: the two full Stage C runs (about $0.06 each, each approved, after review). Phase 4 spend about $0.450. **✅ Step B signed off** (reading items for step C: Q067's two versions of the unsupported link, Q085's uncited definition). Next: full run 1 (about $0.06, needs approval). **Full run 1 ($0.0451, approved): ❌ does not count:** 1 degraded run (Q005 reformulator fallback after 5 × HTTP 429). Otherwise: decomposition check ✅, 10/10 answered, writer gate ✅, 7 of 10 with ≤ 1 repeat round ✅, 0 unchecked citations ✅, inline precision **0.592** ✅, recall **0.800** (exactly at the gate). The verifier dropped Q085's gold 2311.13475 sentence as `unsupported` for an unsupported framing (a `partial` case by its rules), costing recall 0.85 → 0.80. For review: repeat as is, fix the framing-strength verdict first, or address the provider. Phase 4 spend about $0.495. **Review: option (2) chosen. Verifier fix built offline ($0), for review:** new prompt rule 4, framing versus claim (a supported finding under an unsupported framing is `partial`: kept and marked; `unsupported` only when the unsupported connection is the claim itself, as in the planted case); 2 new tests incl. full run 1's live Q085 sentence (kept and marked); 5/5 mutations; 1130 pass. Proposed: an optional diagnostic on Q085's saved request plus the planted case (3 calls, about $0.004), then the two full runs (each approved). **✅ Fix signed off;** the diagnostic is recommended (expected: Q085 kept and marked; planted unsupported and dropped; control kept unmarked; exit 6). Next: the diagnostic (needs approval). **Diagnostic ($0.0034, approved): ❌** Q085 still `unsupported` and dropped; **the planted claim now `partial` and only marked (a regression;** caught under the previous prompts); the control kept unmarked ✅. Rule 4 is a measured loss. For review: revert rule 4; then a writer-side tightening for Q085's framing, or the full runs with that recall risk known. Phase 4 spend about $0.498. **Review: rule 4 reverted** (verifier prompt back to `be09721234e5c661`, planted-drop tests kept; the cause of the planted verdict not isolated: its surrounding draft differed). **Writer tightening built offline ($0), for review:** rule 5 now also bars stating an unstated (or presupposed) connection anywhere, opening included; new rule 6, a cited sentence states only what its excerpt shows (no unsupported framing); the writer probe lists Q067 and Q085 for reading; 25/25 mutations; 1131 pass; dry run on full run 1's pair qualifying, about $0.0045 a pass. Next: two writer passes on full run 1's pair (each approved), then the two full runs. **✅ Signed off for the two writer passes** (each needs the user's approval). **Tight pass 1 ($0.0038, approved): ✅ every automatic gate** (precision **0.635**, recall **0.833**, writer gate 10/10, keys equal full run 1's). Reading: Q085 ✅ (result stated on its own, link named; definition uncited, SegCompass not cited); Q067 IOI link not asserted ✅ (opening gives ToolFactory's documented motivation), but Q067 still asserts the unstated "n-gram heads explain the need for tool integration" link (cited and uncited). Next: tight pass 2 (needs approval). Phase 4 spend about $0.502. **✅ Tight pass 1 signed off;** pass 2 on the same prompt and frozen inputs awaits approval. **Tight pass 2 ($0.0027, approved): ✅ every automatic gate** (precision **0.662**, recall **0.817**; keys equal full run 1's); Q085 ✅ and Q067 IOI ✅ by reading. Q067's "n-gram heads explain the need for tool integration" link repeats, and in both passes it is the only sentence citing the gold 2401.12973: if the verifier drops it, recall falls to 0.800 / 0.783. For review: the full runs with that risk known, or one more writer refinement. Phase 4 spend about $0.505. **Review: ✅ both tightened passes signed off; option (1), the gaps tracked under option (3)** (uncited definitions, presupposed links, the uncited share, gold carried only by an unsupported sentence; listed in the changelog for 5.5). Recall risk corrected to 0.8000 / 0.7833 (unrounded). Next: full run 2 (about $0.05, needs approval). **Full run 2 ($0.0411, approved): ✅ every Stage C gate:** the run counts, 10/10 answered, writer gate, **0 degraded** (0 provider errors), **9 of 10** with ≤ 1 repeat round, inline recall **0.850**, precision **0.662**, 0 unchecked citations; the verifier removed no gold paper. Q067's risk did not occur (2401.12973 on a clean sentence); its cited IOI-link sentence was marked `partial` and kept. Next: full run 3 (about $0.05, needs approval). Phase 4 spend about $0.546. **✅ Full run 2 signed off.** **Full run 3 ($0.0393, approved): ✅ every Stage C gate:** the run counts, 10/10 answered, writer gate, **0 degraded** (0 provider errors), **8 of 10** with ≤ 1 repeat round, inline recall **0.800** (exactly 4/5; the writer's, no verifier removals), precision **0.585**, 0 unchecked citations. **Stage C's gates are met in two full runs (2 and 3).** For review: Stage C sign-off, then a local commit (user's approval), then Checkpoint 4 (separately approved). Phase 4 spend about $0.585. **✅ Stage C development signed off (2026-12-22):** full runs 2 and 3 passed every gate on the same bundle (precision 0.6616 / 0.5851, recall 0.8500 / 0.8000, 0 degraded); the uncited unsupported links in Q067 and Q085 stay in the answer-quality notes for Phase 5. **Committed as `07b15ec`** (approved by the user; 37 files; 1131 tests passed before the commit). **Checkpoint 4 attempt 1 (2026-12-22, approved): stopped by me at 7 of 100, does not count**: the run's output went to a file, so Windows Python printed in cp1252 and the retriever's progress line with → raised UnicodeEncodeError inside its try block, recorded as `retriever/retrieval_error` (41 entries, 7 of 7 questions degraded, evidence mostly lost); about $0.034. Fix with no code change: launch with `PYTHONUTF8=1`; checked free (strict replay of Q001, 0 retrieval errors). Phase 4 spend about $0.619. **Checkpoint 4 attempt 2 (2026-12-22, approved, $0.4578; report `agent_v2_expanded100_20261222T044009Z_8e71b7`): ✅ every numerical gate passed**: 0 synthesis failures (100/100 answered), 0 silent fallbacks (3 recorded `degraded`, all from provider 504 timeouts that the client does not retry), precision 0.5720 (all = citing; gate 0.40; v1 0.195 / 0.253), recall 0.7667 (gate 0.60; v1 0.627), verifier `failed` on 15; inline re-score identical. Aggregation is the weak type (0.241 / 0.511). Phase 4 spend about $1.077. **Checkpoint 4 ✅ signed off (2026-12-22)**: the saved planted-claim probe counts; 1 nitpick fixed (636 `stop` replies + 9 failed attempts, not 645 `stop`); the reply-body 504 retry gap tracked separately. Committed as `e8d14cd` (approved by the user). **Hardening after Checkpoint 4, built offline ($0), for review:** reply-body provider errors (the 504s) now go through the retry policy; a progress line the console can't encode is no longer a retrieval error (retriever prints after its `try`, escaped; the agent eval's output UTF-8 with backslash escapes); 12 new tests (7 fail on the old code), 1143 pass. Review round 1: retry fix passed; blocker (the repeat round's `[kept]` line printed a sub-question unprotected) fixed, every runtime print of the retriever node through `_progress()`, 1 new test (fails with the old line), 1144 pass; ✅ signed off (2026-12-29); committed as `2919c40` (approved by the user; not pushed). **4.9 (MCP pilot): plan draft 2 ✅ approved (2026-12-29, after review round 1: 2 blockers fixed)** (changelog, "4.9 MCP server pilot"), on branch `v2/4.9-mcp-pilot`. 3 stages (A deps + skeleton, B tools with fakes, C live pilot, about $0.02). **Stage A built ($0), for review:** throwaway Python 3.11 venv with `mcp==2.4.1`: `uvicorn` resolved to 0.58.0, other pins kept, `pip check` clean, the API starts, 7 new tests pass; a found-and-fixed bug (`sys.stdout` stayed cp1252 under the SDK's redirect); main venv: freeze diff = the 11 new packages + uvicorn + idna, `pip check` unchanged; `uvicorn==0.58.0` pinned, `requirements-mcp.txt` added; 1151 pass. Fallback `mcp==1.12.4` not needed. **Stage A ✅ signed off. Stage B built ($0), for review:** the 4 tools as planned (search with a copy of the first-pass budgets, `top_k` before supplements; `get_paper` normalized; `corpus_stats` with nulls; `ask_question` with cost, incomplete-cost flag, error handling, the limit of 5, one run at a time with a concurrent call refused and not counted); 30 new tests (the client-timeout case over real stdio: the 2.4.1 in-memory client ignores timeouts); 3 sabotages caught; 1181 pass; agent and retriever code unchanged. **Review of Stage B:** the 3 free tools approved for Stage C; paid calls held for one fix, now made: a failed synthesis (fallback text, `synthesis_status` "failed", no `error`) and a blank answer are tool errors with the cost kept (the eval's outcome rules); 6 new tests; 1187 pass; ✅ signed off, paid-call hold lifted. **Stage C:** registered in local Claude Code config (`✔ Connected`); the free tools and 3 approved `ask_question` calls run live through the SDK's stdio client (all 3 answered, verification passed; about $0.010; one client-script crash on Q1's "Δ", the tool was fine). Then Claude Code itself called all four tools (`ask_question` completed in 36 s per Claude Code's MCP log, $0.004786, `needs_revision` flag shown; Stage C spend about $0.015; Phase 4 about $1.092). **Stage C ✅ signed off; 4.9 ✅ complete (reviewer, 2026-12-30)**; committed locally (no push). Next: merge `v2/4.9-mcp-pilot` back, then plan Phase 5. Inference: the rule alone is unlikely to lift precision (stricter critic → more repeat rounds → more papers shown). For review: keep the rule; give the critic the user's question as context (offline, second probe if approved); hold the full run or go to 4.7 first. Phase 4 spend about $0.376. Draft: step 1 (free) builds 4.6 (re-search only reformulated sub-questions) and 4.5 (the critic sees the writer's own selection, 6 × 800 characters; sufficient verdicts carry over; stop after a repeat round with no upgrade); step 2, two paid dev runs (each approved; gates: 10/10 answered, writer gate, 0 degraded, ≥ 5 of 10 questions with ≤ 1 repeat round, inline recall ≥ 0.80, precision ≥ 0.30; about $0.13 estimated); step 3, 4.7 then Checkpoint 4. Free measurements on step 5: of 60 round-to-round critic steps, 6 upgrades, 3 downgrades (all on re-searched sub-questions that were not reformulated, the 4.6 bug), 51 unchanged | `v2/phase-0-foundation` | Three stages: A measure, B reliable honest writer (4.1, 4.4, 4.3, 4.2), C loop + verifier + Checkpoint 4 (4.5–4.7) |
| 5–9 | Not started | n/a | n/a |

---

## LLM models and budget (applies to Phases 4–5)

Only Phases 4 and 5 spend OpenRouter credits. **Phases 0–3 use no LLM at all**: they run on Pinecone and the local GPU.

### Which model for which agent

Agents come in two kinds. **Workers** produce content: they split questions, rewrite queries and write answers. **Checkers** judge content. A checker should not be the same model family as the worker it checks, because they share blind spots and the checker tends to approve its own style of answer.

| Agent | Kind | v1 model (today) | v1 `max_tokens` | v2 target (decided at the model-switch gate, 5.0) | Reason |
|---|---|---|---|---|---|
| Decomposer | Worker | `deepseek-chat` (V3) | 512 | → `deepseek-v4-flash` | Simple JSON task; Flash is much cheaper |
| Reformulator | Worker | V3 | 512 | → V4 Flash | Simple rewrite task |
| Synthesizer | Worker | V4 Flash | 800 | Stay on V4 Flash, with the 4.3 fix | Already Flash; only the token and reasoning handling was broken |
| Critic | Checker of *retrieved evidence* | V3 | 1024 | Keep V3 at first; try Flash last and on its own | It judges retrieved text, not its own writing, so self-bias matters less. It is the most expensive agent (3 calls per question), so it's the biggest saving. But its decisions control the loop, so test it in isolation |
| Verifier | Checker of the *synthesizer's writing* | V3 | 1500 | → a cheap model from a **different family** | It checks DeepSeek's writing, so it shouldn't be DeepSeek |
| Eval judge (RAGAS) | Checker (eval only) | V3 | 1024 | → a **different family**, ideally a stronger model | Grades the whole system, so it must be independent |
| Gold-question generator | Eval only | V4 Flash | 512 | Different family from the answering model, if questions are regenerated | Avoids testing a model on questions it wrote |

The specific "different family" models get chosen at the gate, after checking current OpenRouter prices. They aren't hardcoded now.

### Which agents to keep at all

All 5 agents stay through the v2 fixes. Whether each one is **worth its cost** is decided by measurement in the 5.4 ablations:

| Agent(s) | Ablation that decides it | Keep it if… |
|---|---|---|
| Decomposer | Decomposition on vs off | Recall or precision on multi-hop questions drops when it's off |
| Critic + reformulator (the loop) | Max iterations 0 vs 1 vs 2 | Extra iterations measurably improve answers. If 0 iterations is as good, drop the loop |
| Verifier | Planted-fake-claim test (4.7) and verifier on vs off | It catches real unsupported claims. Otherwise it's cost and latency with no benefit |

**Rule:** an agent stays only if removing it costs more quality than the run-to-run noise.

### Budget

- **Balance:** $4.86. There is a dedicated project key with a **$3 cap** and no auto top-up.
- **Measured cost (probe, 2026-11-28):** ≈ **$0.007 per question**. Of that, the critic costs $0.0028 (3 calls), the synthesizer $0.0005, and the decomposer, reformulator and verifier together about $0.003 (estimated).

| Stage | Questions × runs | Estimated cost |
|---|---|---|
| Phases 0–3 | n/a | **$0** |
| Phase 4 development | 10-question dev set, many runs, cached | ~$1.00 |
| Checkpoint 4 | 100 questions × 1 | ~$0.70 |
| MCP pilot (4.9) | a handful of `ask_question` calls | ~$0.05 |
| Model-switch gate (5.0) | 30 questions × 1–2 | ~$0.20–0.40 |
| Phase 5: RAGAS + ablations | 30-question subsets | ~$1.50–2.00 |
| **Total** | n/a | **≈ $3.50–4.00** |

The $3 cap will probably trip during Phase 5. That's intended: it is a tripwire, not the budget. When it trips, review what was spent, then raise the cap to about $4.50.

**Rules for keeping costs down:**
1. Iterate on a fixed **10-question dev set**. Run all 100 questions only at checkpoints.
2. Turn on LangChain's LLM response cache during development, so re-running unchanged steps costs $0.
3. Run RAGAS and ablations on a **30-question subset**.
4. Log the cost of every call (4.8) so spending is visible per run.
5. The Phase 4 fixes reduce cost by themselves: fewer critic loops (4.5) and no wasted synthesizer retries (4.3).

---

## Phase 0: Foundation

Goal: anyone can install the project, run any stage, and get the same result. No pipeline behaviour changes in this phase.

### 0.1 🟠 Remove the hardcoded personal email
- **Problem:** [openalex_enricher.py:16](src/ingestion/openalex_enricher.py#L16) has a personal email in the User-Agent, and it is committed to git.
- **Fix:** read it from `.env` (e.g. `OPENALEX_MAILTO`), or delete the file (see 1.9). It stays in the existing git history unless the history is rewritten, which is optional.
- **Done when:** `grep` finds no email in tracked files.

### 0.2 🟠 Make `requirements.txt` match the code
- **Problem:** the code imports packages that aren't listed (`langchain-openai`, `requests`, `numpy`, `transformers`, `ragas`, `datasets`, `langchain-community`). Some listed packages are never used (`chromadb`, `anthropic`).
- **Fix:** generate pinned versions from the working `venv` and drop the unused ones. Split into `requirements.txt` (runtime) and `requirements-eval.txt` (ragas, datasets).
- **Done when:** a fresh venv plus `pip install -r requirements.txt` can import every module.

### 0.3 🟡 One config module
- **Problem:** paths, model names, top-k values and chunk sizes are copy-pasted across about 20 files, and some already disagree. For example, the BGE prefix string is copied into 4 files.
- **Fix:** add `src/config.py` holding paths, `EMBED_MODEL`, `BGE_QUERY_INSTRUCTION`, chunk sizes, top-k values, the Pinecone index name and LLM model names. Every file imports from it.
- **Done when:** none of these constants is defined in more than one place.

### 0.4 🟡 Proper package imports
- **Problem:** `sys.path.insert(...)` hacks and bare imports like `from ids import ...` mean scripts only work when run from specific folders.
- **Fix:** use package imports (`from src.ingestion.ids import ...`) and run stages as modules (`python -m src.ingestion.pipeline`). This is a mechanical change with no behaviour change.
- **Done when:** every stage runs from the repo root with `python -m`.

### 0.5 🟡 Remove dead and legacy code
- **Problem:** several files are superseded or never used:
  - The old flat pipeline: [text_extractor.py](src/ingestion/text_extractor.py), [chunker.py](src/ingestion/chunker.py) and [fetcher.py](src/ingestion/fetcher.py), replaced by `diverse_fetcher`.
  - `debug_output.txt` (UTF-16 log), the empty `src/api/`, the unused `REFORMULATOR_MODEL` and the unused `GROQ_API_KEY`.
- **Fix:** delete them, or move them to `legacy/` if you want them for reference.
- **Done when:** every file in `src/` is used by the pipeline, agent, API or eval.

### 0.6 🟡 Freeze the v1 baseline
- **Fix:** tag the current commit `v1-baseline`. Copy the current eval outputs to `eval/baseline_v1/`. Record the v1 numbers in one file, with notes on which of those are invalid:
  - Retrieval recall@10, measured on the current index: **0.55 on the 20 questions, 0.738 on the 100**. This is not the stale 0.675; see Experiment 1.
  - Agent eval and RAGAS.
- **Also (added after the Phase 0 review):**
  - Freeze the v1 *data* too: `scripts/artifacts.py` packs the BM25 index, chunks and DB into a checksummed bundle (`data/snapshots/paperpilot-v1-artifacts.zip`, git-ignored). It was frozen first because, at the time, the plan had Phase 1 rebuilding `data/chunks` and `data/index` in place. (The revised plan publishes chunks into generation folders (1.5), and Phase 2 rebuilds the index.)
    - The bundle's identity is pinned **in git** (`data/manifests/paperpilot-v1-artifacts.json`: SHA-256 of every file and of the bundle). Versions are immutable, and a snapshot is only published after being written to a temporary file and re-checked.
    - `restore` rejects any bundle that doesn't match the pinned identity.
    - `verify` requires every file to be present and match its digest before loading the BM25 pickle, then checks the BM25 document count and order against the child chunks, SQLite and Pinecone.
    - Regression tests remove each required file and expect a failure exit (follow-up review).
    - Second follow-up review:
      - The order check compares each BM25 document's term frequencies with its child chunk, not just token counts.
      - A version is published only when its pin is written (the commit point), and each version is reserved with an OS-level lock (released automatically if the process dies).
      - A bundle left unpinned by an interrupted run is adopted on rerun if it exactly matches; otherwise `--discard-incomplete` moves it aside.
  - Label the precision denominators (0.253 over the 77 answers that cite anything; 0.195 over all 100).
  - Record that the RAGAS-merged file is a separate, earlier run (June 2) from the agent baseline (June 4).
- **Done when:** `eval/baseline_v1/README.md` lists every v1 number and how trustworthy it is, and a clean checkout can restore the v1 artifacts and run a retrieval query.

### 0.7 🟢 OpenTelemetry foundation (setup only; layers get instrumented in their own phases)
- **Why now:** Experiments 2 and 3 found problems nobody could see: silent rate-limit fallbacks, hidden reasoning tokens, `finish_reason = length`. Tracing makes this kind of problem visible. With the foundation in place, the later items (3.0, 4.0, 4.1, 4.8, 5.4, 6.2) become span attributes and events instead of hand-built logging that would have to be replaced later.
- **Fix:**
  - Add `src/tracing.py`: one function that sets up the OTel SDK (tracer provider + OTLP exporter) and a `get_tracer(name)` helper. Settings live in `src/config.py`.
  - Tracing is **off by default** and turned on by an env var, so nothing breaks without a backend running.
  - Run a free local trace viewer in Docker. **Chosen: Arize Phoenix** (LLM-aware: shows prompts, tokens and cost). Phoenix 22+ turns login on by default. Locally we bind it to `127.0.0.1` only and turn login and telemetry off; the exact command is in [scripts/smoke_tracing.py](scripts/smoke_tracing.py). Anything shared or deployed (7.3) should keep login on and send an API key through `OTEL_EXPORTER_OTLP_TRACES_HEADERS`.
  - Privacy: prompt and answer text in spans is **explicit opt-in** (`PAPERPILOT_TRACE_CONTENT=1`, default off). Turning tracing on does not turn content capture on.
  - Isolation: PaperPilot uses its own tracer provider. When PaperPilot tracing is off, `get_tracer()` is a guaranteed no-op, even if a host app has installed its own global provider.
  - The smoke test (`python -m scripts.smoke_tracing --check-phoenix`) exits non-zero if export fails, and confirms the trace ID in Phoenix. It isn't named like a test file, so pytest won't collect it.
- **Cost:** $0. It's self-hosted and uses no LLM credits.
- **Done when:** a test span from a script shows up in the trace viewer.

**Checkpoint 0:**
- a fresh install imports every module;
- a **clean checkout** restores the v1 artifacts (`scripts/artifacts.py restore` + `verify --version v1 --pinecone`) and completes a retrieval query, and `verify` exits non-zero if any required file is missing or modified;
- the v1 baseline is frozen with labelled denominators and run identities;
- `python -m scripts.smoke_tracing --check-phoenix` delivers a trace that Phoenix confirms;
- `pytest` passes: tracing defaults (content capture off, no-op when disabled) and artifact safety (immutable versions, interrupted writes, missing, modified or reordered files, mismatched bundles).

---

## Phase 1: Ingestion

Goal: **every paper we intend to keep survives ingestion with all of its retained text**, in correctly sized chunks. A partial or failed run can never replace the last validated corpus.

*Revised after the Phase 1 plan review (2026-11-28). Every finding was re-verified on temporary copies of the data.*

**Scope rule:** Phase 1 changes *how* papers are processed, not *which* papers are in the corpus. Adding or removing papers changes the corpus the v1 comparison uses, so any membership change is recorded separately (Phase 9), not mixed into chunking changes.

**Measured starting point (v1, 2026-11-28):**

| Item | Count | Detail |
|---|---|---|
| Metadata records | 805 | Dedup on a copy of all 805: **805 kept**, 0 exact, 0 near duplicates |
| PDFs on disk | 803 | Missing: `2505.15075`, `2508.06944` |
| Papers with body chunks | 803 | 801 GROBID + 2 PyMuPDF fallback (GROBID HTTP 500) |
| Papers with an abstract chunk | 800 | The 2 missing PDFs, plus `2311.17301`, `2404.05656`, `2509.05006`: GROBID returned an **empty** abstract, but each has a 1,000+ char metadata abstract |

**Implementation order:**
- **Stage A:** corpus membership and IDs (1.1–1.3).
- **Stage B:** target selection, retries and safe publishing (1.4–1.5).
- **Stage C:** the shared chunker **and** the validator, built together with their tests (1.6, 1.8).
- **Stage D:** enrichment cleanup (1.7, 1.9).

**The first full-corpus run happens only after the Stage C tests pass.**

### Stage A: corpus membership and IDs

### 1.1 🟢 Dedup: confirm and record (nothing to delete)
- **Problem:** dedup last ran on 250 papers; the 555 papers added later were never checked.
- **Measured:** on a temporary copy of all 805 records, the existing deduplicator keeps **805 of 805** (0 exact, 0 near duplicates) under the current thresholds. There's no deletion to perform.
- **Fix:** re-run it to refresh `dedup_report.json` (expected: 805 → 805). Make dedup report-only: it should never silently rewrite the metadata file. Any future removal goes through the target list (1.5) and is recorded as a corpus change.
- **Done when:** the dedup report covers 805 papers with 0 removals.

### 1.2 🟠 Year bands and seed provenance
- **Problem:**
  - Non-seed papers use two labels for the same band: `2019-2020-foundational` (100) and `2020-foundational` (30).
  - The **24 curated seed papers** (`is_seed: true`, published 2014–2021) carry a separate `foundational` label. That's not one of the four sampling bands in `YEAR_BANDS`, and it shouldn't be.
- **Fix:** relabel only **non-seed** papers to the `YEAR_BANDS` labels. Keep every seed's `foundational` label and `is_seed` flag.
- **Seed list: three IDs point to different papers.** In [fetch_seed_papers.py](src/ingestion/fetch_seed_papers.py):
  - "Dense Passage Retrieval" (`2005.00796`) is really *A Simple Language Model for Task-Oriented Dialogue*.
  - "InstructGPT" (`2112.09332`) is really *WebGPT*.
  - "Natural Questions" (`1906.00300`) is really *Latent Retrieval for Weakly Supervised Open Domain QA*.

  **Decision:** these three are legitimate papers already in the v1 corpus, so they stay. Phase 1 corrects their labels to the real titles. Adding the papers that were *intended* is deferred to Phase 9 and recorded as a corpus change. (DPR is believed to be arXiv `2004.04906` and InstructGPT `2203.02155`; Natural Questions appeared in TACL, with no arXiv version as far as I know. Confirm all three before adding.)
- **Done when:** non-seed labels ⊆ the configured `YEAR_BANDS`; all 24 seeds keep `foundational` + `is_seed`; the three seed labels match their actual papers.

### 1.3 🟠 IDs: robust cleaning *and* filesystem-safe names
- **Problems:**
  - `split("v")[0]` in [ids.py:12](src/ingestion/ids.py#L12) and three other places breaks any old-style ID containing a "v" (e.g. `solv-int/9901001`).
  - Old-style IDs contain `/`, which becomes a sub-folder in `pdfs/{id}.pdf`.
  - Both extractors rebuild the ID from `pdf_path.stem` ([grobid_extractor.py:156](src/ingestion/grobid_extractor.py#L156), [pymupdf_fallback.py:122](src/ingestion/pymupdf_fallback.py#L122)), which drops the archive prefix.
- **Fix:** one ID module with three functions:
  - `clean_id()` strips only a trailing `v\d+`;
  - `id_to_filename()` makes a reversible filesystem-safe name (`/` → `_`);
  - `filename_to_id()` reverses it.

  Extractors take the ID from the target list (1.5), never from a filename.
- **Done when:** a test carries an old-style ID through PDF storage → cached extraction → chunk creation and gets the same ID back; new-style and versioned IDs are covered too.

### Stage B: target selection, retries, safe publishing

### 1.4 🟠 GROBID retries, kept separate from reproducibility
- **Problem:** [grobid_extractor.py:231-236](src/ingestion/grobid_extractor.py#L231-L236) loads any cached JSON, including failures, counts it as "success" and never retries it.
- **Fix:** skip only cached files whose status is `success`. Retry `timeout` and `grobid_busy` with backoff. Re-try the 2 papers that got `http_error_500`.
- **Reproducibility rule:** *identical extraction inputs* must give identical output. A successful retry legitimately changes that one paper's output (from fallback to GROBID), so it's tested separately rather than counted as non-determinism.
- **Done when:** the stats match the real status counts, and a test shows that a successful retry changes only the affected paper's chunks.

### 1.5 🔴 One target list, an outcome for every paper, safe publishing
- **Problems:**
  - **Papers can silently drop out.** [pipeline.py:30-33](src/ingestion/pipeline.py#L30-L33) picks its targets from PDFs *already on disk*, before the download step (line 37) runs, so a newly downloaded paper is never part of the run.
  - When GROBID is down, every paper goes to the fallback, ignoring the 801 good cached extractions.
  - `max_papers` selects different papers in different steps.
  - The GROBID chunker processes every file in the folder, and it **writes the shared chunk files** ([grobid_chunker.py:222](src/ingestion/grobid_chunker.py#L222)) before the fallback and merge run. A crash in between leaves a half corpus in the published files.
- **Fix:**
  1. **One ordered target list of metadata IDs, chosen before downloading:** all deduplicated metadata, or the first N for a development run. Every step works from this list.
     - **Test:** a single pipeline run with no PDFs on disk downloads a paper *and* processes it in that same run. This replaces the download-first workaround in `test_pipeline_with_versioned_ids_in_metadata` (`tests/test_ids.py`), added in Stage A.
  2. **An outcome for every target ID**, written to `ingestion_report.json`:
     - PDF: downloaded or cached;
     - extraction: GROBID, GROBID after retry, or PyMuPDF fallback;
     - body chunk count;
     - abstract source: GROBID or metadata;
     - or an **explicit exclusion with its reason**.
  3. **Reconcile:** every target has exactly one outcome, and body and abstract coverage are counted against the target list.
  4. **The two missing PDFs** (`2505.15075`, `2508.06944`): retry the download, or record each as an explicit exclusion.
  5. **An exclusion explains a loss, but doesn't permit it** (added after the second review). An accurate error report alone must not let a working paper vanish from the corpus. The rules for publishing:
     - every paper that had body chunks in the last published corpus (803 in v1) still has them;
     - every paper that had an abstract chunk still has one;
     - the only allowed exceptions are listed in an **approved exclusion list** (`data/corpus_exclusions.json`, committed and reviewed like code). The two known missing PDFs are its only pre-approved entries, used only if their retries fail.
     - **Test:** on identical inputs, force one of the 803 previously covered papers to lose its body. The run must record the reason **and refuse to publish**.
  6. **Staging, then publish one complete generation.** Every run writes to `data/staging/<run_id>/`. Only a **full** run that passes the validator (1.8) is published. A `max_papers` run, a failed run, or an offline run with incomplete inputs never touches the published corpus. Publishing switches the child, parent and abstract chunk files **and** the reports together, so they can never come from different runs:
     - the validated run is moved in as a generation folder, e.g. `data/corpus/<generation_id>/`;
     - a small pointer file (`data/corpus/CURRENT`) is switched atomically to that folder;
     - readers (`config.py`) resolve chunk paths through the pointer.
       - **Decided in Stage B:** only ingestion-side readers (`manifest`, `sanity_check`, the Stage C validator) follow `CURRENT` now, via `corpus.resolve_corpus()`. It is resolved once per read, falls back to v1 only when `CURRENT` is absent, and raises if `CURRENT` names a missing or incomplete generation. The index builders keep their v1 paths until Phase 2 switches their inputs and outputs together.

     The v1 files stay where they are; they're frozen in the pinned bundle from 0.6.
     - **Test:** interrupt publication after validation. A reader must still open one complete, validated generation, with matching child, parent, abstract and report files.
  7. Always reuse cached successful extractions; only real failures go to the fallback.
- **Done when:** Checkpoint 1 items 1, 3 and 4 hold.

### Stage C: the chunker and the validator, built together

### 1.6 🔴 A shared chunker that splits long paragraphs *and* preserves the text ⭐
- **Problem:** [grobid_chunker.py:29-59](src/ingestion/grobid_chunker.py#L29-L59) packs whole paragraphs and never splits a long one. Measured on the v1 data:
  - 32% of child chunks are identical to their parent.
  - Child p90 is 1,077 chars, and 1,601 children are longer than 1,500 chars.
  - BGE only reads the first 512 tokens (about 2,000 chars), so the rest is invisible to dense search.
  - The largest chunk (**64,700 chars**) is the "Verbatim Extracted Text" section of `2311.17035`, which starts with news prose. **It becomes a regression case.** Whether sections like that should be filtered out is a separate, recorded decision; the splitter must not decide it silently.
- **Fix:**
  - One shared chunking function for GROBID and the [PyMuPDF fallback](src/ingestion/pymupdf_fallback.py), which today has a duplicate copy.
  - Pack whole paragraphs. Split a too-long paragraph by sentences, and hard-split a sentence that's still too long.
  - Real overlap between neighbouring chunks.
  - Merge short leftovers into a neighbour. **Never drop text** (v1 silently dropped anything under 80 chars).
  - Abstract chunk: use GROBID's abstract, and **fall back to the metadata abstract when GROBID's is empty** (fixes `2311.17301`, `2404.05656`, `2509.05006`).
  - **A source-section record, independent of the chunks** (added after the second review):
    - Extraction writes, for each paper, every section it found, with its length and a status: `retained`, or `skipped` with a reason from an **explicit skip policy** (e.g. acknowledgements, funding, references).
    - v1 silently drops whole sections that are merely short: under 100 chars for GROBID ([grobid_chunker.py:106](src/ingestion/grobid_chunker.py#L106)) and under 150 for the fallback ([pymupdf_fallback.py:185](src/ingestion/pymupdf_fallback.py#L185)). In v2, a short section is retained (merged with a neighbour) unless the policy names it.
    - The validator checks chunks against this record, not against whichever sections happened to produce parents. Otherwise a lost section would be invisible.
- **Explicit pass/fail thresholds** (stored in `config.py`, enforced by the validator):

  | Check | Rule |
  |---|---|
  | Child size | ≤ **600** chars, hard maximum (target 400 + overlap); child p90 ≤ **500** |
  | Parent size | ≤ **2,000** chars, hard maximum (target 1,500) |
  | Parent link | every child's text is contained in its stated parent's text (whitespace-normalized) |
  | Text preservation | every section marked `retained` in the source-section record has chunks; its parents, in order and minus overlap, reproduce its text exactly; the same holds for each parent's children (whitespace-normalized) |
  | Child equal to parent | allowed when the parent itself is ≤ 600 chars. That covers short sections **and** the short tail parent at the end of a long section (replaces the v1 "only for genuinely short sections" rule) |

- **Tests (written with the function):**
  - a long paragraph;
  - a single giant sentence;
  - a short tail;
  - a child equal to a short parent;
  - an empty section;
  - a normal section followed by a **short, meaningful conclusion** (under 100 chars): it must be kept;
  - Unicode and math symbols;
  - the `2311.17035` section as a regression case.

  Each test checks both size **and** text preservation. A splitter could meet every size target by silently dropping text.
- **Done when:** the tests pass. The full-corpus checks are in Checkpoint 1.
- **Decided in Stage C** (after the Stage C plan review):
  - **Skip policy:** only a reference list, only in the PyMuPDF fallback: a standalone "References" / "Bibliography" heading plus evidence (at least 5 recognised entries), and only up to the list's last complete entry. The text after the list is kept (review round 1: in both real fallback papers the skipped span ran into supplementary results). GROBID files reference lists separately, and skipping by heading lost real content (the Adam proof under "ACKNOWLEDGMENTS", example translations under "Reference").
  - **Junk sections:** kept, including the four "Verbatim Extracted Text" sections of `2311.17035`. They are candidates for the 3.8 filtering experiment.
  - **Overlap:** at a sentence boundary, repeat the previous sentence only if it is 50 chars or less; inside a long sentence, up to 50 chars from a word start; inside one token, none; between parents, none. The repeated text counts toward the child's size.
  - **Short sections** are a parent of their own, rather than merged into a neighbouring section, so each section reconstructs on its own.
  - **Fingerprint:** the SHA-256 of the text with whitespace collapsed to single spaces (word boundaries kept).

### 1.8 🔴 A validator that rejects lost papers and lost text
- **Problem:**
  - [validator.py:193](src/ingestion/validator.py#L193) writes its report to the global `CHUNKS_DIR` and ignores its `chunks_dir` argument. It would even overwrite the real report while checking a different folder.
  - It has no size checks, which is why the 1.6 problem was never caught.
  - It **passes an empty corpus**: on three empty chunk files it reports 0 chunks and 0 critical issues (verified).
- **Fix:** respect the folder argument; write the report into the run's staging folder; exit non-zero on any critical finding. **Critical checks:**
  - an empty corpus;
  - a target ID with no outcome;
  - a target with no body or abstract chunks and no recorded exclusion;
  - a partial run presented as a full run;
  - a previously covered paper that lost its body or abstract without an approved exclusion (1.5);
  - a `retained` section in the source-section record with no chunks (1.6);
  - an orphan child, or a child not contained in its parent;
  - a child or parent over its hard maximum;
  - child p90 over 500, **even when every child is under 600**;
  - a text-preservation failure;
  - duplicate chunk IDs.
- **Tests:** one failing fixture per critical check, plus one passing fixture. These must include (added after the second review):
  - every child under 600 chars but p90 over 500: **must fail**;
  - a paper with a normal section plus a short, meaningful conclusion, where the conclusion is missing from the chunks but the paper still has body chunks and every emitted child matches its parent: **must fail**;
  - one of the 803 previously covered papers losing its body on identical inputs: **must refuse publication**.
- **Done when:** the validator fails on the v1 chunks (oversized children) and on every failing fixture, and passes on the v2 corpus.

### Stage D: enrichment cleanup

### 1.7 🟡 Semantic Scholar topics: remove (recommended)
- **Problem:** [semantic_scholar.py:144](src/ingestion/semantic_scholar.py#L144) reads `topics`, a field that's never requested, so `s2_topics` is empty for all 805 papers. Changing the field alone wouldn't help either: **804 of 805 records are marked `found`, and the enricher skips found records**.
- **Measured:** nothing in the code reads `s2_topics`.
- **Fix (recommended):** remove the field from the code and docs.
- **If a consumer appears later:** request `s2FieldsOfStudy` (a list of `{category, source}`) and store it under an accurate name such as `s2_fields_of_study`. Backfill it for already-found records **without** touching their citation counts, TLDRs or references when an error is transient, and treat an empty list as a valid answer.
- **Done when:** the field is removed (or backfilled as above).
- **Done in Stage D:** the enricher no longer writes it (tested). The empty `"s2_topics": []` in 804 records of `papers_enriched.json` was removed after approval, with a backup first; exactly those 804 lines changed.

### 1.9 🟡 Neutralize the OpenAlex enricher
- **Problem:** [openalex_enricher.py](src/ingestion/openalex_enricher.py) writes to the *same* files as the Semantic Scholar enricher, so running it would wipe the S2 data.
- **Fix:** delete it (S2 was chosen), or point it at separate output files.
- **Done in Stage D:** deleted, together with its two settings (`OPENALEX_BASE_URL`, `OPENALEX_MAILTO`) in `config.py`. It stays in git history. The `"openalex"` label in `manifest.py` is rewritten in Phase 8.

**Checkpoint 1:**
1. **Every selected metadata ID has an extraction outcome.** The report names every exclusion and reconciles body and abstract coverage against the target list. No previously covered paper is lost without an approved exclusion.
2. **A full run passes** the explicit chunk-size (max and p90), parent-link and text-preservation checks, against the independent source-section record. The validator rejects each of these, every one proven by a test:
   - an empty corpus;
   - an omitted paper;
   - an omitted retained section;
   - an orphan child;
   - an oversized child;
   - a p90 overshoot.
3. **Replaying identical cached inputs produces identical ordered chunk IDs and text.** A successful GROBID retry changes only the affected paper's output.
4. **A partial or failed run leaves the last validated full corpus usable.** Only a validated full run publishes, and it publishes the chunk files and reports together as one generation. An interrupted publication still leaves one complete, validated generation readable.

---

## Phase 2: Indexing

Goal: build a **separate v2 index** from the published v2 corpus, so v1 stays available for comparison and rollback. **No Phase 2 step writes to a v1 file or to the v1 Pinecone index.**

*Revised before any code (2026-11-28), then again after plan review round 1: decisions D1–D5 approved, four revisions made (each finding re-checked first). The figures below were measured read-only on the real data unless marked as estimates.*

**Measured starting point:**

| Item | v1 (frozen) | v2 (to build) |
|---|---|---|
| Corpus | `data/chunks` | generation `20261128T231808Z-def548` (`data/corpus/CURRENT`) |
| Vectors (children + abstracts) | 45,799 (44,999 + 800) | **90,497** (89,694 + 803) |
| Parents (SQLite) | 25,977 | 27,877 |
| Pinecone index | `paperpilot`: 1024 dims, cosine, serverless (AWS us-east-1) | `paperpilot-v2`, same settings |
| Embeddings on disk | 1 GB of JSON | about 370 MB of float32 |

- **Same IDs, different text.** v1 and v2 use the same chunk-ID format, and **28,416 IDs exist in both versions**. Of those, 23,048 hold different text:

  | Chunk type | IDs in both versions | Different text under the same ID |
  |---|---|---|
  | Parents | 25,954 | 21,445 |
  | Children | 1,662 | 1,584 |
  | Abstracts | 800 | 19 |

  Anything that resumes by chunk ID alone (v1's embedding cache, its upsert log, `INSERT OR IGNORE`) would silently keep v1 content under a v2 ID. So every Phase 2 output is new, and every resume check also compares the text's fingerprint.
- **v1 truncates large citation counts.** `safe_int()` keeps only the first 4 characters ([pinecone_store.py:55](src/retrieval/pinecone_store.py#L55)), a rule meant for years.
  - In v1's SQLite, 12 papers with 10,000 or more citations are wrong, e.g. ResNet 228,510 → 2,285 and "Attention is all you need" 177,284 → 1,772. 4 influential-citation counts are wrong too.
  - The same function builds v1's Pinecone metadata.
  - A 13th paper (`2605.22675`, 1 → 0) is a stale value left by `INSERT OR IGNORE`.
- **Abstract text.** For an abstract hit, the retriever returns `papers.abstract`, the metadata abstract. The vector, though, was made from the abstract chunk, which is GROBID's text for 798 papers. The two differ for **571 of 803** papers.
- **Embedding speed** (local GPU, measured on 2,048 v2 children): 115 chunks/s on the RTX 5070 Laptop, so **about 13 minutes** for all 90,497.
  - Vectors are **bit-identical on a re-run**, even with the batches in a different order.
  - v2's code reproduces v1's vectors exactly where the text is unchanged: 78 children, cosine 1.000000.
  - So embeddings can be rebuilt and checked.
- **BGE reads at most 512 tokens.** Children are at most 600 chars; 14 abstracts are over 2,000 chars. The build records every text over 512 tokens.
- **Identical texts** (review round 1): **146 groups of identical text cover 342 children** (e.g. "..." 10 times, one boilerplate sentence 4 times). Identical text gives an identical vector, so their search scores tie.
- **The model revision can be pinned:** `BAAI/bge-large-en-v1.5` is cached at revision `d4aa6901d3a41ba39fb536a557fa166f842b0e09`. The libraries are sentence-transformers 3.0.0, transformers 4.57.6 and tokenizers 0.22.2.
- **Pinecone budget** (Starter plan limits, from Pinecone's documentation): 2 GB of storage per organization, 5 serverless indexes per project, 2M write units a month.
  - **Already in use:** `paperpilot` (about 0.21 GB) and `medguide`, another project (11,718 vectors of 384 dims, about 0.03 GB). v2 adds about 0.42 GB, for **about 0.66 GB** in total.
  - **Upload cost:** about 1 write unit per KB, so **about 420,000 write units** (about 4.6 KB per vector).
  - **Resume:** replacing a vector that's already there costs extra write units, so resuming must be reliable.
  - **Reads:** listing IDs costs 1 read unit per 100 IDs, so the full ID-set check costs about 906 read units. Fetching costs 1 read unit per 10 records. The Starter plan includes 1M read units a month.
  - *These are estimates; the build reports the actual sizes. Check the month's remaining allowance in the Pinecone console before asking for Stage C approval.*
- **Deletion protection:** Pinecone supports it for serverless indexes, but the installed client (`pinecone-client` 3.2.2) can't set it. `create_index` and `configure_index` have no such option. It's a console setting.

**Implementation order:**
- **Stage A:** build plumbing and guards (2.0). No new data.
- **Stage B:** the local builds (2.1, 2.3, 2.4): GPU and disk only, no network.
- **Stage C:** Pinecone (2.2). It's the only step that writes outside this machine, so it runs only after approval.
- **Stage D:** the v2 snapshot (2.5) and Checkpoint 2.

**Cost:** no LLM calls. Pinecone use is as estimated above.

### Stage A: plumbing and guards

### 2.0 🔴 Read the published corpus, write only v2 outputs (carried over from Phase 1)
- **Problem:**
  - Every builder reads `data/chunks` (v1) and writes v1's outputs: `data/embeddings`, `data/index`, `data/paperpilot.db` and Pinecone `paperpilot`. Running `python -m src.retrieval.pinecone_store` today would add rows to the frozen v1 database.
  - Switching only the inputs would rebuild the v1 index from v2 chunks.
  - The retriever has one fixed set of paths, so it can't query v2 unless everything switches to v2.
  - `pinecone_store.load_enriched_map()` and `sanity_check.py` join the enriched file by stored ID.
- **Fix:**
  - **One `IndexLayout` per version** in `config.py`: Pinecone index, database, BM25 folder and embeddings folder.
    - v1's layout is read-only.
    - v2's layout is the git-ignored folder `data/index_v2/` plus Pinecone `paperpilot-v2` (decision D1).
  - **The builders** (`embedder`, `bm25_index`, `pinecone_store`, `check_embeddings`) take the v2 layout and read the corpus through `corpus.resolve_corpus()`. Inputs and outputs switch in the same change. They **refuse** every v1 output path and the index name `paperpilot`.
  - **A published v2 generation is required before anything is written** (review round 1). Without `CURRENT`, `resolve_corpus()` returns v1 on purpose, so a fresh checkout could build a "v2" index from v1 chunks while every output-path guard passes. Before writing anything, every builder therefore requires:
    - `CURRENT` exists and resolves to a generation, never `v1`;
    - the generation's files match its `generation.json` (`resolve_corpus(verify_hashes=True)`).

    Otherwise it stops with zero writes; not even the output folder is created.
  - **A build manifest** (`data/index_v2/build.json`) records the build's inputs:
    - the corpus generation and the SHA-256 of each chunk file read;
    - the SHA-256 of `papers_enriched.json`;
    - the encoder's identity (2.1).

    Each stage adds the SHA-256 of its outputs. A stage refuses inputs that don't match, for example embeddings from another generation, or a `CURRENT` that changed during the build.
  - **The retriever** takes a layout. Its default stays **v1** until Phase 3 shows v2 is better; `PAPERPILOT_INDEX=v2` or a constructor argument selects v2.
  - **The enriched file** is joined to chunks by clean ID.
- **Tests:**
  - every builder refuses each v1 output and the v1 index name;
  - with `CURRENT` missing, or naming a broken or modified generation, every builder stops before writing anything: no output folder, no file, no Pinecone call;
  - a faked build leaves the v1 files byte-identical;
  - a stage refuses inputs from another generation;
  - the retriever defaults to v1;
  - a versioned ID in the enriched file joins.
- **Done when:** no builder can write a v1 output, and the retriever can be pointed at either version.

### Stage B: local builds

- **Decided in review round 1** (all three stages): each run writes into a new version folder (`<stage folder>/v-<id>/`), and recording it in `build.json` is the switch, so a run that stops halfway leaves the previous version in use. Readers, including the v2 retriever, open only recorded, hash-checked versions. v2's database gets its own folder, `data/index_v2/database/`.

### 2.1 🟠 Store embeddings efficiently
- **Problem:**
  - v1 stores 1 GB of JSON and rewrites the whole file every 10 batches ([embedder.py:71-75](src/retrieval/embedder.py#L71-L75)): quadratic I/O, and two scripts load the whole 1 GB into RAM.
  - Its cache is keyed by chunk ID alone, so a chunk whose ID exists in v1 with different text would get the v1 vector.
- **Fix:**
  - **Shards:** write the vectors in shards of 4,096 rows, as float32 `.npy` plus each row's ID and text fingerprint. Each shard is written atomically.
  - **A pinned encoder** (review round 1): the model is loaded at a fixed revision (`revision="d4aa6901…"`), not "latest". The encoder's identity is recorded in the build manifest and in each shard:
    - model name and revision, tokenizer revision;
    - maximum sequence length and normalization;
    - the sentence-transformers, transformers, tokenizers and torch versions.
  - **Resume:** a shard is reused only if its IDs, its text fingerprints **and** the encoder identity all match. The same text from a different encoder revision is embedded again. A finished shard is never rewritten.
  - **Final files:** at the end, `embeddings_child.npy` and `embeddings_abstract.npy`, each with a row-ordered ID list (row i is chunk i of the chunk file). The model name, normalization and maximum sequence length go in the build manifest.
  - **Long texts:** record each text's token count, and which texts are over 512 tokens (BGE truncates them). The report lists them.
  - **`check_embeddings`** reads the new format.
- **Tests** (with a fake, deterministic encoder, so no GPU is needed):
  - the row order equals the chunk file;
  - a resumed run embeds only the missing shards and leaves finished shards byte-identical;
  - a changed text under an existing ID is re-embedded;
  - a different encoder revision (or library version) re-embeds identical text;
  - an interrupted shard isn't reused;
  - vectors are float32 and normalized.
- **Done when:** a full run never rewrites earlier data, loading takes seconds, and re-embedding a sample of rows with the same settings gives the same vectors. On this machine that's bit-identical (measured); checks on another machine use cosine ≥ 0.9999 (D3).

### 2.3 🟠 Rebuild SQLite properly
- **Problem:**
  - `INSERT OR IGNORE` ([pinecone_store.py:221](src/retrieval/pinecone_store.py#L221)) never updates a row: `2605.22675` still shows 0 citations, not 1.
  - `safe_int()` truncates large counts (see the starting point).
  - Child chunks aren't stored, which breaks the BM25-only fallback (3.3), and the abstract chunks' text isn't stored either.
- **Fix:** build `data/index_v2/paperpilot_v2.db` fresh, into a temporary file that is renamed into place only when complete, so an interrupted build leaves no half-built database.
  - **Tables:**
    - `papers` (decision D2), `parent_chunks`;
    - `child_chunks` (new);
    - `abstract_chunks` (new): the exact text given to the encoder, its source, its token count and whether it was truncated (D4);
    - `build_info`: the generation and the input hashes, including the SHA-256 of `papers_enriched.json` (review round 1). The `papers` table comes from that file, so a corrected citation count shows up as a different input.

    The Pinecone upload log is **not** in this database (review round 1). Rebuilding the database must never erase upload progress; see 2.2.
  - **Upserts:** `INSERT ... ON CONFLICT DO UPDATE`.
  - **Integers:** parsing that never truncates. Years keep their own parser.
- **Tests:**
  - row counts equal the chunk files;
  - a re-run updates a changed citation count, and `build_info` records the new enriched-file hash;
  - 228,510 stays 228,510, and years still parse;
  - an interrupted build leaves no database;
  - every child's parent exists.
- **Done when:** the row counts match the chunk files, and re-running updates rows instead of skipping them.
- **Decided in Stage B** (agreed in review round 1): the database is built fresh each time, so plain inserts replace the upserts (a duplicate key is an error, not an overwrite). The abstract token counts come from the embeddings stage, which the database requires.

### 2.4 🟡 Rebuild BM25 over the v2 chunks
- **Fix:** rebuild over the v2 children, with v1's tokenizer, into `data/index_v2/`, written atomically.
  - Children only for now, as in v1, so Phase 3 compares like with like.
  - Whether to add the abstracts is decided with the eval in Phase 3.
- **Tests and done when:** document i has exactly the terms of child i (the check `artifacts verify` already makes for v1), and the ID list equals the child chunk IDs, in order.

### Stage C: Pinecone (after approval)

### 2.2 🟠 Create a new Pinecone index `paperpilot-v2`
- **Problem (corrected):** v2 reuses some of v1's IDs with different text (see the starting point). Uploading v2 into `paperpilot` would overwrite 2,462 v1 vectors (1,662 children, 800 abstracts) and leave 43,337 v1-only children mixed in, so neither version would exist intact.
- **Fix:**
  - **Create** `paperpilot-v2` with v1's settings (1024 dims, cosine, serverless on AWS us-east-1). Refuse if it already exists with other settings.
  - **Metadata:** the same fields as v1, so Phase 3 compares like with like, but with untruncated citation counts and the enriched file joined by clean ID.
  - **Upload** in batches of 100, about 460 KB each, under Pinecone's 2 MB request limit.
  - **The upload log** (review round 1) is a file of its own, `data/index_v2/upload_log.sqlite`, which the database rebuild in 2.3 never touches.
    - **Each entry** records the destination (index name, its host and the namespace), the record ID, the build ID and a **record fingerprint**: the SHA-256 of the ID, the vector's bytes and the metadata (serialized canonically). A corrected citation count therefore changes the fingerprint, even though the text and the vector don't.
    - **Resume:** first list the remote IDs in the target namespace. A record is skipped only if all three hold:
      1. it's logged for this destination;
      2. its fingerprint matches;
      3. its ID is present in the remote index.

      Everything else is sent.
      - An empty or recreated index is uploaded in full, even with an old log present.
      - A rebuild of the local database loses no progress.
    - A failed batch is recorded as failed, never as uploaded.
    - Every resend costs write units, so the run reports how many records it will send, and the estimated cost, before sending.
  - **Verification:**
    1. **Settle:** wait until the remote state settles (Pinecone updates its counts and listings with a delay).
    2. **ID set** (review round 1): the complete remote ID set in the target namespace must equal the expected IDs (children + abstracts), with none missing and none extra. A count alone could hide one missing ID replaced by a stale one. Costs about 906 read units.
    3. **Sample:** fetch a random sample of about 200 records and compare their vectors (cosine ≥ 0.9999) and metadata with the local embeddings and the expected metadata. On a clean checkout without the embeddings, compare with a fresh embedding of those chunks. Costs about 20 read units.
    4. **Self-queries:** query a few chunks with their own vectors, choosing only chunks whose text is unique, i.e. not in the 146 identical-text groups. Each must come back first, or tied at the top score with a chunk of identical text.
- **Tests** (with a fake Pinecone client):
  - metadata values are right (228,510 stays 228,510);
  - a resume skips only records that have a matching fingerprint and are present remotely;
  - a changed vector under a logged ID is re-sent;
  - **a citation-only change re-sends the affected record without re-embedding it** (the embedding shards are reused, byte-identical);
  - **a database rebuild halfway through an upload** keeps the progress: the resume sends only the rest;
  - **an empty remote index with an existing local log** gets every record;
  - a log written for another destination isn't used;
  - failed batches stay failed;
  - the index name `paperpilot` is refused;
  - verification fails on a missing ID, a stale extra ID (with the count unchanged), a wrong vector and wrong metadata;
  - a self-query tie between identical texts passes.
- **Done when:** the remote ID set equals the expected set, the sample matches, the self-queries pass and nothing is left failed. `paperpilot` still holds 45,799 vectors.
- **Approval needed before running:** about 420,000 write units (of 2M a month) and about 0.42 GB of storage. Check the month's remaining allowance in the Pinecone console first. Plan review round 1 authorizes no Pinecone changes.
- **Decided in Stage C** (built, not yet run): the command plans by default and writes nothing; `--upload` needs `--max-write-units` and refuses an estimate over it before any write; a verified upload is recorded in `build.json` as stage `pinecone` (report in `data/index_v2/pinecone/`); self-queries use chunks that share their text only when unique ones run out; extra remote IDs are reported, never deleted. Verification without the local embeddings moves to 2.5.

### Stage D: snapshot and checkpoint

### 2.5 🟠 Snapshot the v2 artifacts (deferred from the Phase 0 review)
- **Fix:**
  - **A `V2_LAYOUT`** in `scripts/artifacts.py` covers:
    - the published generation's folder: its chunk files, source record, reports, `validation_report.json` and `generation.json`;
    - the v2 BM25 files, the v2 database and the build manifest;
    - the index name `paperpilot-v2`.
  - **Snapshot:** run `snapshot --version v2`, and **commit the pinned manifest** `data/manifests/paperpilot-v2-artifacts.json`.
  - **Restore recreates `CURRENT`** (review round 1). It unpacks the generation folder, writes `CURRENT` (atomically), then checks that `CURRENT` resolves to the bundled generation with every hash matching. It refuses if `CURRENT` already names a different generation, unless `--force` is given. Without this, a restored checkout would have no `CURRENT`, and readers would quietly fall back to v1.
  - **Checks:** extend `check_structure` to the v2 tables (`child_chunks`, `abstract_chunks`). Extend `--pinecone` to the ID-set, sample and self-query checks from 2.2.
  - **Embeddings:** left out of the bundle, with their SHA-256 pinned (D3).
- **Why here:** the v1 bundle covers v1 only. The v2 artifacts must be just as restorable before Phase 3 measures against them.
- **Tests:**
  - the v1 artifact tests, repeated on the v2 layout: missing, modified or reordered files fail, and a mismatched bundle is refused;
  - a restore into an empty checkout recreates `CURRENT`, which resolves to the bundled generation;
  - a restore refuses when `CURRENT` names a different generation.

**Checkpoint 2:**
- `scripts/artifacts.py verify --version v2 --pinecone` passes:
  - SQLite and BM25 match the v2 chunk files, by count and by order;
  - Pinecone's complete ID set equals the expected IDs;
  - the sample vectors and the self-queries pass;
- a clean checkout restores the **v2** bundle, including `CURRENT`, and completes a retrieval query against `paperpilot-v2`;
- v1 is untouched: `verify --version v1 --pinecone` still passes, with 45,799 vectors;
- `pytest` passes, including the guards against writing v1 outputs.

**Decisions (all approved in plan review round 1):**

| # | Question | Decision |
|---|---|---|
| D1 | Where the v2 build outputs live | One git-ignored folder, `data/index_v2/`: embeddings, BM25, `paperpilot_v2.db`, `upload_log.sqlite`, `build.json` |
| D2 | Which papers go in the `papers` table | The 803 papers that have chunks. The two withdrawn papers keep their exclusions in the ingestion report |
| D3 | Embeddings in the v2 bundle | Left out (about 370 MB), with their SHA-256 pinned. Bit-identical rebuilding counts as shown **on the measured machine**; checks across machines use the cosine tolerance (≥ 0.9999) |
| D4 | Abstract text | Store the exact abstract text given to the encoder, and record whether it was truncated (`abstract_chunks`). Making the retriever return it is a Phase 3 change, measured there |
| D5 | Protecting v1's index | Turn on deletion protection for `paperpilot`, where available. The installed client can't set it, so it's a console setting for you. The code's v1 write guards (2.0) stay either way |

**Carried into Phase 3:**
- Return the embedded abstract text for an abstract hit (D4);
- the 14 abstracts over 2,000 chars;
- the 42 tiny chunks (3.8).

---

## Phase 3: Retrieval

Goal: the best possible evidence for each query, **measured with [retrieval_eval.py](eval/retrieval_eval.py)** on both gold sets (20 and 100 questions) against the v1 baseline.

**Implementation order (agreed 2026-12-17: three stages, kept few on purpose):**
- **Stage A: measure** (3.0 + eval prep): retriever spans; the eval picks the index and gold set and records what it queried; the v2-as-is baseline.
- **Stage B: fixes + Checkpoint 3** (3.1–3.4, D4, then 3.9; 3.10 added after the Stage C diagnosis, 2026-12-19): starts with a diagnosis of the v2 drop found in Stage A; item 1 (3.1–3.4, D4) is reviewed as one diff before 3.9 starts. v1 stays the default until one live v2 configuration reaches v1's score on both checkpoint sets, **0.708 / 0.738** (reviewed 20 / 100); then v2 becomes the default.
- **Stage C: improvements** (3.5; 3.6 / 3.7 / 3.8 optional). Re-chunking (3.8, incl. the 14 long abstracts and 42 tiny chunks) means re-embedding and a Pinecone re-upload, so it needs approval. **Outcome (2026-12-19):** 3.5 measured, not kept (latency); 3.7 moved to 4.10 / 6.4; 3.8 skipped for now; 3.6 checked offline, not pursued. **Stage C and Phase 3 closed (2026-12-19).**

**Stage A result (2026-12-18): v2 as built retrieves worse than v1** (same eval, same day; v1 reproduces its frozen numbers exactly):

| Gold set | v1 | v2 as-is | v2 vs v1, per question |
|---|---|---|---|
| 20 questions | 0.550 | **0.492** | 0 better / 3 worse |
| 100 questions | 0.738 | **0.683** | 7 better / 20 worse |

Not caused by fewer distinct papers in the top 10 (v2: 8.75 / 9.42, v1: 8.95 / 9.27), nor by gold questions written from v1 chunks (the 100 were generated from metadata abstracts). Per-step latency (median, 100 questions): BM25 875 ms on v2 vs 398 ms on v1 (twice the documents), Pinecone about 60 ms, query embedding 18–73 ms, SQLite 2 ms, fusion under 0.1 ms.

**Stage B diagnosis (2026-12-18, signed off after review round 1).** Offline replays of the retriever's fusion from cached deep rankings (Pinecone top 1,000 without metadata, full BM25 scores); the replay returns the same papers as the real `retrieve()` on all 240 questions. Paper recall, same prefix, at the cutoffs the shortlist uses (20 / 100 questions):

| | v1 | v2 as built | v2, official prefix |
|---|---|---|---|
| Dense, 15 chunks | 0.600 / 0.665 | 0.517 / 0.655 | 0.558 / 0.693 |
| BM25, 10 chunks | 0.350 / 0.588 | 0.308 / 0.530 | (prefix-independent) |
| BM25, first 10 papers | 0.467 / 0.668 | 0.383 / 0.582 | |

- On the 100 the drop is mostly BM25; on the 20 both dense@15 and BM25@10 drop. v2's children are much smaller (median 301 vs 460 chars), a plausible contributor for BM25 (supported, not proven, by parent BM25 below).
- Missed papers (v2, 100 questions, 84 misses): **18 were shortlisted (dense@15 ∪ BM25@10) and absent from the final results**; 29 were outside the shortlist although one method ranked the paper in its top 20 (15 dense chunks cover only about 8 distinct papers); 37 rank 21–100 (25) or 101+ (12). Paper rank = the better of the dense paper rank (top 1,000 chunks collapsed to papers) and the BM25 paper rank (each paper's best chunk, whole corpus).
- Replayed fixes (v2, hybrid@10): official prefix 0.533 / 0.730; cap 2 lower in every setting tried; parent BM25 with parent-level fusion (15 dense / 10 BM25 chunks) **0.533 / 0.760**; child BM25 under the same parent-level rule 0.533 / 0.730, so the gain is parent BM25's. No replayed setting reaches 0.550 / 0.738 on both sets.

### 3.0 🟢 Measurement prep: trace the retriever
- **Fix:** add spans inside `HybridRetriever.retrieve()` for query embedding, Pinecone search, BM25 search, RRF fusion and the SQLite parent lookup. Record counts and scores as attributes.
- **Why here:** 3.5 keeps the reranker "only if the recall gain justifies the extra latency". That decision needs real per-step latency numbers.
- **Added in review (Stage A):** the two gold files name fields differently (`type`/`required_hops` vs `question_type`/`hops`); the eval normalizes both before any query. The eval entry point initializes tracing and fails if any step span is missing. Each report records the resolved Pinecone index, its vector count, the gold file's SHA-256 and `top_k`.

### 3A. Fixes

#### 3.1 🟠 BGE query instruction (re-rated by the Stage B diagnosis)
- **Problem:** the retriever uses `"BGE query: "`, which isn't BGE's documented instruction. Experiment 1 (v1 only) found the recall impact within noise; **on v2 the official instruction is the largest single gain** (replayed 0.492 / 0.683 → 0.533 / 0.730), while on v1 it would lower the 20 questions (0.550 → 0.500).
- **Fix:** the prefix is a property of the index version (`IndexLayout.query_prefix`): v2 uses the official instruction `"Represent this sentence for searching relevant passages: "`; v1 keeps `"BGE query: "`, so its frozen baseline stays reproducible. No program-wide prefix remains.
- **Done when:** the retriever and every script take the prefix from the layout, and eval reports record the prefix the retriever used.

#### 3.2 🟠 Per-paper cap: make it match the docs, then measure
- **Problem:** the retriever had the comment "max 2 chunks per paper", but the code allows 1.
- **Fix:** make it a config value (`MAX_CHUNKS_PER_PAPER`, eval flag `--max-per-paper`). Evaluate 1 vs 2 and keep the winner (replay: 1 wins in every setting tried; confirmed with paired real runs).

#### 3.3 🟠 Fix the BM25-only fallback
- **Problem:** when BM25 finds a chunk that dense search didn't, the retriever tries to look up child chunks in SQLite, but they aren't stored there.
- **Fix:** use the new `child_chunks` table from 2.3.

#### 3.4 🟡 Small cleanups
- One tokenizer everywhere ([retrieval_sanity_check.py](scripts/retrieval_sanity_check.py) uses `split()`).
- Fetch paper metadata once per chunk instead of twice.

#### D4 🟠 Return the embedded abstract text (carried over from Phase 2)
- **Fix:** a ranked abstract hit is recognised by its ID (`<paper>::abstract`) and returns the exact text the encoder saw (`abstract_chunks`, v2); v1 keeps the metadata abstract.
- **Added in review (Stage B):** a body hit without parent expansion returns its own text, never the abstract (v1, which stores no child text, refuses `use_parent=False`); no metadata supplement is added for a paper whose abstract is already ranked (they share an ID); the agent's retry merge never lets a supplement replace a ranked hit.

#### 3.9 🟠 Parent BM25 with parent-level fusion (added by the Stage B diagnosis)
- **Problem:** v2's keyword search is weaker than v1's (BM25 first 10 papers 0.383 / 0.582 vs 0.467 / 0.668) and is the slowest step (875 ms).
- **Fix:** a BM25 index over the 27,877 v2 **parent** chunks, fused at parent level: every candidate maps to a shared key (a child → its parent ID; an abstract keeps its ID), each list is cut to its chunk budget and collapsed to keys, then RRF (2:1, k=60), cap 1. Start with **15 dense / 10 BM25 chunks** (replay: 0.533 / 0.760; BM25 offline median about 790–800 → 210–220 ms).
- **Rollout requirements (review):** the parent BM25 is its own versioned build stage, recorded in `build.json` beside the pinned child BM25, and the v2 snapshot and verifier check it against the parent chunks (document *i* = parent *i*'s terms), while the child BM25 check stays as it is. Pinecone coverage stays children + abstracts. v1 is unchanged.
- **Done when:** the real eval on both gold sets and the BM25 step latency are reported against the current retriever, and the snapshot verifies.
- **Status (2026-12-19): ✅ signed off** (review: 1 blocker + 1 nitpick fixed). Stage `bm25_parent` (27,877 documents) beside the untouched child stage; `--bm25 parent` in the eval. Real runs: 0.533 / 0.658 / 0.760 (original 20 / reviewed 20 / 100) vs the current retriever's 0.533 / 0.658 / 0.730; BM25 median 252 vs 910 ms on the 100. The parent stage changes build.json, so it is pinned as a new snapshot, `v2.1`, which restores into a clean folder and verifies. More questions return fewer than 10 papers on the 100 (30 vs 21). Checkpoint 3 not met: the reviewed 20 is unchanged.

#### 3.10 🟠 Equal-weight RRF and a 30-chunk dense budget (added by the Stage C diagnosis; opt-in)
- **Problem:** under RRF 2:1 with a dense budget under 62 chunks, a BM25-only key (at most 1/61) can never outrank a dense key (at least 2/75 at 15 chunks), so keyword-only finds only fill slots dense leaves empty. Q013: the right papers are found by BM25 (parent ranks 4 and 10) but by different parents than dense's, and end 12th and 13th.
- **Fix:** the weights and chunk budgets are retriever settings (`rrf_weights`, `top_k_dense`, `top_k_bm25`; eval flags `--rrf-weights`, `--top-k-dense`, `--top-k-bm25`), reported as used. Weights other than 2:1 only with parent-level fusion. Candidate, chosen by rule: **1:1** (textbook RRF) over **30 dense chunks** (v1's 15 scaled to v2's twice-as-large index) and 10 BM25 parents. Defaults unchanged (2:1, 15 / 10, child BM25, v1).
- **Review requirements (2026-12-19):** verify the exact configuration live on the pinned v2.1 artifacts; reports record the effective weights and budgets; equal-score ties follow the replay's order (dense first); unrounded scores vs v1 on both sets; a final explicit `--index v1 --gold all` run for frozen per-question parity; the split-half result is a sensitivity check only. **Rollout (before v2 becomes the default):** wire the passing parent configuration into the agent and test that path; set the retry budget explicitly so a 20-dense retry doesn't shrink the 30-dense first pass.
- **Status (2026-12-19): ✅ signed off; Checkpoint 3 passed.** 0.575 / 0.725 / 0.785 (original / reviewed / 100) vs v1 0.550 / 0.708 / 0.738 (unrounded +0.0167 / +0.0467 on the checkpoint sets); live = replay on 140/140; v1 = frozen per question; fewer than 10 papers on 5 of the 100 (3.9: 30). Reviewed 20 vs v1: 2 better / 1 worse (Q011). **Rollout (✅ signed off):** `AGENT_RETRIEVAL` per index; v2 first pass 30 dense / 10 BM25 / 10 results, retry 30 / 10 / 15 (a retry below the first pass is refused); the agent's v2 first pass returns the 3.10 report's papers on 120/120 with the v2.1 artifacts. **Before switching the default (review):** the API's paper details, citation cards and stats read the active index's database, tested with only v2.1 restored. **Status: ✅ signed off** (`database_path()` shared by the retriever and the API; `/stats`, `/health`, `/papers` and the citation cards checked in a folder with only v2.1 restored). **Default switch (✅ signed off; committed as `138c227`):** v2 is the app's default (`PAPERPILOT_INDEX=v1` overrides). Prerequisite: restore the v2.1 bundle and run `verify --version v2.1` on a fresh clone (`RESTORE_COMMANDS`). Smoke-tested with the variable unset and set to `v1` (real server and agent first pass). Checkpoint re-run unchanged.

### 3B. Improvements (only after 3A passes the checkpoint)

#### 3.5 🟢 Turn on the cross-encoder reranker
- **Status:** it's built ([reranker.py](src/retrieval/reranker.py)) but commented out in [retriever_node.py:163-212](src/agents/retriever_node.py#L163-L212). As written it re-sorts only the final 10 chunks, so it can't change recall@10.
- **Fix:** run an ablation (on vs off) and keep it only if recall@10 improves enough to justify the extra latency. **Review (2026-12-19):** rerank the fused pool before the top-10 cut, against the live v2 configuration as the baseline. Stage C replay with the current MiniLM model (over 3.9's pool): 0.733 / 0.763, but 10 better / 13 worse on the 100 and worse with wider pools.
- **Status (2026-12-19): measured offline, not kept** (user decision; see the changelog). The live default's fused pool (25–40 candidates per question) was scored before cap 1 and the top-10 cut, and the reranker-off replay equalled `a69df0` on 140/140. Gates fixed before the run: +0.020 on the 100, no drop on the reviewed 20, more questions better than worse on the 100, and at most +150 ms added median latency. Of 4 variants (MiniLM-L6 or bge-reranker-v2-m3; reranker order alone or as a third RRF vote), bge-m3 as a third vote passed all three recall gates: 0.608 / 0.758 / 0.832 (+0.047 on the 100, 14 better / 1 worse). But its scoring alone took 1,389 ms median on the GPU (10.7 s on the CPU), and even an estimated 350–500 ms after optimization would exceed the limit. The agreed gate stays, the v2 ranking stays as it is, and no retrieval code changed.

#### 3.6 🟢 Citation-graph expansion (optional)
- **Status:** [paper_references.json](data/raw/paper_references.json) already holds 1,277 links where both papers are in the corpus, and nothing uses them yet.
- **Idea:** when retrieval finds paper A, also consider papers that A cites or that cite A. This could help bridge questions ("how did X influence Y").
- **Checked offline (2026-12-19; $0, no Pinecone):** in v2's 803 papers there are 1,274 linked pairs (1,276 one-way citations; the 1,277 above counts v1's 805 papers). 252 papers have no link, and the median paper has 1. Against the live default (`a69df0`), the papers the search misses are almost never 1 citation step away from a paper it finds: 0 of 20 on the original 20, **1 of 13 on the reviewed 20**, **9 of 60 on the 100**, and 5 of those 9 were already in the candidate pool. Expanding from the top 10 would add a median of 13–15 papers per question (up to 348), of which about 0.2% are correct. Even if every correct neighbour were then ranked perfectly, recall could reach at most 0.750 / 0.820 (reviewed 20 / 100) vs 0.725 / 0.785. **Decision (user, 2026-12-19): not pursued.** On the 100, 5 of the 9 reachable misses were already in the candidate pool, so only 4 are newly reachable, against a median of 15 added papers per question. The 0.820 assumes perfect ranking of every reachable miss.

#### 3.7 🟢 Metadata filters (optional)
- **Status:** year and citation count are already stored in Pinecone but never used.
- **Idea:** support "papers since 2023" or "highly cited" filters for aggregation questions.
- **Decision (user, 2026-12-19; approved): moved out of Phase 3, to 4.10 (the agent) and 6.4 (the interface).** It's a feature, not a retrieval-quality fix, and the current benchmark has too few explicit filter questions to judge it reliably. Only 4 questions name years (Q004, Q006, Q008, Q017). They appear in both versions of the 20-question set (the same text) and not in the 100, and their gold papers differ between the two keys: in the original key, Q008's two gold papers are both from 2025, outside the range it asks for. On the reviewed key, a filter that simply obeys those years would likely help Q008 (6 of its 10 results are 2025 papers; the question asks for 2023–2024) and maybe Q006. It would hurt Q004 ("proposed in 2023" still needs a 2020 paper) and Q017 ("early work in 2021-2022 … later research" needs a 2024 paper). Reading the question correctly is the hard part, and that's the agent's job.

#### 3.8 🟢 Chunking experiments (could try, optional)
Ideas only, none committed to. Try them only after the Phase 1 chunker fix is done and measured.

**Decision (user, 2026-12-19; approved): skipped for now.** No measurement shows that chunking causes the remaining misses. The 3.5 pool ceiling (0.867 on the 100) shows about 13% of the correct papers never reach the candidate pool, but those may simply be questions worded unlike their papers. Each idea means re-embedding about 90,000 chunks, and any idea that is kept means a Pinecone upload. Revisit only if Phases 4–5 show that missing papers hurt the answers. Then start with context headers (idea 1), screened locally (an on-GPU search, no Pinecone write) before anything is uploaded.

**Rules:**
- one change at a time;
- each measured with the retrieval eval (recall@10 on both gold sets) against the v2 baseline;
- keep only what clearly helps.

Each one means re-embedding the chunks on the local GPU. That costs time, not LLM credits.

**Free (GPU only), roughly in suggested order:**
1. **Context headers:** start every chunk with `Title: … | Section: …` before indexing, so small chunks keep their context for both dense search and BM25.
2. **Tables, equations and captions:** treat them as their own chunk types (GROBID already finds them), or filter junk sections like the 64,700-char "Verbatim Extracted Text".
   - **Candidates (Stage C, decision 2A):** the four "Verbatim Extracted Text" sections of `2311.17035` (sections 33–36, about 107k chars, kept in Phase 1). They are the evidence of what that paper's experiment recovered. Any filtering test must include a question about what the experiment recovered, so it can show the cost of removing them, not only the gain.
3. **Auto-merging:** when several retrieved children share a parent, use the parent once instead.
4. **Sentence-window:** index single sentences and return the surrounding sentences on a match.
5. **Semantic chunking:** cut where neighbouring sentences stop being similar in meaning.
6. **Size sweeps:** e.g. parents of 1,000 / 1,500 / 2,000 chars, children of 300 / 400 / 500.

**Needs a different embedding model:**
- **Late chunking:** embed long stretches with a long-context model, then split into chunk vectors. BGE-large reads only 512 tokens, so this means a new model, a full re-embed and a new Pinecone index.

**Needs an LLM over the whole corpus** (estimated $7–20 for about 45k chunks, from the measured per-call costs, so over the current budget unless tried on a small slice):
- **Contextual retrieval:** an LLM writes 1–2 sentences of context per chunk (option 1 gets much of this for free).
- **Propositions:** an LLM rewrites text into small, self-contained facts.
- **RAPTOR-style summary tree:** cluster chunks and summarize them level by level; aimed at cross-paper aggregation questions.

**Checkpoint 3:** v2 retrieval recall@10 is at least the v1 value on both checkpoint sets, the reviewed 20 and the 100 (**0.708 / 0.738**, run with `--gold checkpoint`), measured by one live v2 configuration with the real eval. The 0.550 stays the frozen value of the original 20-question key, not the gate. Every kept change is backed by a measured gain. The final explicit `--index v1` run matches the frozen baseline per question. The reranker (3.5) stays in Stage C.

**Status (2026-12-19):** the reviewed key is approved and in use: [gold_questions_reviewed20.json](eval/gold_questions_reviewed20.json), run with `--gold checkpoint` (reviewed 20 + 100). Real runs: v1 0.708 / 0.738, v2 (item 1) 0.658 / 0.730, so Checkpoint 3 is not yet met. **Update (2026-12-19):** 3.10 live 0.725 / 0.785, with the explicit v1 run matching the frozen baseline per question: **Checkpoint 3 passed** (signed off 2026-12-19); v2 becomes the default only after the agent rollout (3.10) is reviewed. **Update:** rollout and API fix signed off; the default switch to v2 is built, with the re-run unchanged at 0.725 / 0.785. **Update:** the default switch is signed off and committed as `138c227`; Stage B is done. **Update:** Stage C closed (3.5 not kept, 3.6 not pursued, 3.7 moved to 4.10 / 6.4, 3.8 skipped for now); Checkpoint 3 stays passed; Phase 3 is done and Phase 4 is next.

**Gold review before Checkpoint 3 (user decision 2026-12-19, approved by the reviewer; brings forward part of 5.3).** A title-level spot-check found that about half of v2's misses on the 20 questions are gold papers that don't fit their question (see the changelog). Before Checkpoint 3 is judged:
- each of the 20 questions' gold papers is checked against its abstract: keep, remove, or add a paper that clearly answers the question; every change carries a one-line reason, and the changes are approved by you and the reviewer;
- the original `gold_questions.json` stays unchanged (the frozen 0.550 belongs to it); the reviewed key is a new file;
- **v1 and v2 are both re-scored on the reviewed key**, so the comparison stays like for like; the checkpoint is then v2 ≥ v1 on the reviewed 20 and on the 100 (0.738);
- the 100 generated questions stay for the full review in Phase 5.

---

## Phase 4: Agent

Goal: grounded answers that cite only the papers that support them, and a verifier that can actually catch problems.

### 4.0 🟠 Measurement prep (do this first so 4.1–4.8 can be measured)
- **Problem:** the agent doesn't return the evidence it used, so nothing can check faithfulness. Synthesis failures are counted as `needs_revision`, not as errors. Citation precision isn't measured.
- **Fix:**
  - `run_agent` returns the retrieved chunk IDs and texts per sub-question.
  - [agent_eval.py](eval/agent_eval.py) saves them, adds **citation precision** (cited ∩ gold ÷ cited), and counts "Unable to synthesize" answers as errors.
  - Fix its key mismatch: it reads `question_type`/`hops`, but the original gold file uses `type`/`required_hops`.
  - Fix a **10-question dev set** (mixed question types) for cheap iteration, and turn on LLM response caching for development runs (see [budget](#budget)).
  - **Trace the agent (OTel):** add one span per LangGraph node and one span per LLM call. Each LLM span records the model, token usage (including reasoning tokens), cost, `finish_reason` and retries. Use an auto-instrumentation library for LangChain if it fits (e.g. OpenInference or OpenLLMetry); otherwise add manual spans in the [llm_client.py](src/agents/llm_client.py) wrapper. Tag every eval run with a run ID so one eval's traces can be filtered together. Attach prompt and answer text only when `capture_content()` is on (it's off by default).

### 4.1 🔴 Handle rate limits, and make every fallback visible (new, found by the experiments)
- **Problem (measured):** during the 5-question probe, OpenRouter's shared pool for `deepseek-chat` often returned HTTP 429 ("temporarily rate-limited upstream"). The decomposer and critic retry once after 1 second, then **silently fall back**:
  - **Decomposer:** failed in 2 of 5 runs, so the whole question was used as a single sub-question and no decomposition happened.
  - **Critic:** failed in 2 of 15 steps and defaulted to "all insufficient", which forced an extra reformulate-and-retrieve loop.
  - Nothing in the result says this happened. The v1 eval numbers therefore include an unknown number of these degraded runs.
- **Fix:**
  - Use one retry policy for every node, in [llm_client.py](src/agents/llm_client.py): exponential backoff with jitter on 429 and 5xx errors (e.g. up to 5 tries, waiting 2 → 30 s).
  - Optionally use OpenRouter provider routing or fallback models.
  - Every fallback adds a `degraded: {node, reason}` entry to the reasoning trace and the result, and records an error event on its OTel span. The eval reports degraded runs separately.
- **Done when:** a simulated 429 in a test triggers backoff, and any fallback is visible in the result.

### 4.2 🔴 Rewrite the synthesizer prompt
- **Problem:** the prompt in [synthesizer.py:40-56](src/agents/synthesizer.py#L40-L56) says to "cite EVERY paper", "describe findings positively and confidently", and *forbids* admitting gaps. Measured result: 7.8 papers cited per answer against 2.5 gold papers, so **precision ≈ 0.25**.
- **Fix:** cite a paper only where it supports the claim. Explicitly allow saying "the corpus doesn't cover X". Remove the forbidden-phrases list. Show the evidence gaps to the user (see 4.4).
- **Done when:** citation precision rises clearly and recall doesn't drop much.

### 4.3 🔴 Stop synthesis from failing (cause confirmed by Experiment 2)
- **Problem (confirmed):** 23 of 100 eval answers were "Unable to synthesize…". The synthesizer uses `deepseek-v4-flash`, which can **reason privately before answering**, and those hidden reasoning tokens count against `max_tokens=800`.
  - In the failed calls, the model used 603–991 reasoning tokens and stopped with `finish_reason = length`.
  - That left an empty answer (3 of 4 failed calls) or JSON cut off mid-sentence (1 of 4).
  - Successful calls used 0 reasoning tokens and 398–607 answer tokens.
  - The model decides whether to reason on each call, so failures look random. The retry sends the identical request, so it usually fails the same way.
- **Fix:**
  1. Raise `max_tokens` well above answer plus reasoning (e.g. 4,000).
  2. Control reasoning explicitly with OpenRouter's reasoning setting: turn it off, or cap its budget. Check what this model supports.
  3. Check `finish_reason`. If it's `length` or the content is empty, retry with a bigger budget instead of the same request.
  4. Consider dropping the JSON wrapper (plain-text answer, citations extracted by regex) so a cut-off answer is still usable.
- **Done when:** 0 synthesis failures on the 100 questions, and every synthesizer call ends with `finish_reason = stop`.

### 4.4 🟠 Synthesizer state bugs
- **Problems** ([synthesizer.py:334-338](src/agents/synthesizer.py#L334-L338)):
  - The trace entry is built but never appended to `reasoning_trace`.
  - `evidence_gaps` isn't declared in `AgentState`, so LangGraph silently drops it.
  - It uses `'gap_text' in dir()` as a hack.
  - It prints debug output (`RAW answer sample`, etc.).
- **Fix:** declare `evidence_gaps` in [state.py](src/agents/state.py), append the trace entry, initialize `gap_text` properly, and remove the debug prints.

### 4.5 🔴 Critic: stop forcing every query through the loop (diagnosed by Experiment 3)
- **Problem (measured):** all 100 eval runs used the maximum 2 iterations. There are two separate causes:
  1. **Starved of evidence.** It sees only 2 chunks × 500 chars per sub-question ([critic.py:25-26](src/agents/critic.py#L25-L26)). On the *same* retrieved evidence shown as 5 chunks × 1,500 chars, it judged 17 of 36 sub-questions sufficient instead of 8 of 36. 9 judgments flipped to sufficient and none flipped the other way.
  2. **All-or-nothing rule.** The query counts as sufficient only if *every* sub-question is. With 3–4 sub-questions that almost never happens: even with more evidence, only 1 of the 5 questions (the one with a single sub-question) would have stopped early.
- **Fix:**
  - Show the critic more evidence, e.g. the top 5 chunks × 1,500 chars. Its prompts stay at 10–40k chars, which is fine for the model. Update its system prompt, which says "Top 2 chunks".
  - Change the stop rule: stop when every insufficient sub-question has been reformulated and no longer improves, instead of requiring all sufficient.
  - Re-retrieve only the insufficient sub-questions (4.6).
- **Done when:** many queries finish in 0–1 iterations, and answer quality in Phase 5 doesn't drop.
- **Carried from 4.2 part 2b (evidence selection), Q085 as a concrete case:** the formality paper 2311.13475 (gold) is shown to the writer only under the sub-question the critic marked INSUFFICIENT ("How can interpretable alignment be applied to control formality features …"). One of its excerpts reports a formality-control finding: multilingual models beat bilingual ones (English→Hindi). Both rejected writer prompts said the papers do not cover this part and missed both gold papers. Check what the critic saw for that sub-question, and whether the evidence the writer is given makes the supporting excerpt clear.

### 4.6 🟠 Reformulator: re-retrieve only what failed
- **Problem:** after reformulation, [retriever_node.py](src/agents/retriever_node.py) re-runs retrieval for *every* sub-question, including ones the critic already judged sufficient. That wastes time and can replace good evidence.
- **Fix:** only re-retrieve the reformulated sub-questions and keep the rest. Fix the stale docstrings ("8B model").

### 4.7 🔴 Give the verifier real teeth
- **Problems** ([verifier.py:232-238](src/agents/verifier.py#L232-L238)):
  - It downgrades "unsupported" to "weak" whenever the cited paper was retrieved, which is always true because the synthesizer already removed other citations. Result: **0 of 100 ever failed**.
  - It only checks the first 5 claims.
  - It sees ≤3×300 chars per paper, less text than the synthesizer was shown.
  - Weak claims are never flagged in the answer.
- **Fix:**
  - Remove the blanket downgrade.
  - Check every claim, in batches if needed.
  - Show the verifier the same evidence the synthesizer saw.
  - Actually remove or mark unsupported claims in the final answer.
  - Pick claims from grouped citations too: it only checks sentences with one ID per bracket ([verifier.py:99](src/agents/verifier.py#L99)), while the writer may write `[A, B]` (4.2 part 2a).
- **Carried from 4.2 part 2b (citation support):** check that each citation supports its sentence. In Q085, draft 2 cited AttentionViz (2305.03210) and a human-values paper (2404.10636) beside 1409.0473, and none of the three is gold. Draft 2 also added 31 non-gold citations over draft 1.
- **Carried from Stage C step 2b (review, 2026-12-21):** two different things. **Observed:** the critic judged Q067's sub-question "How did these limitations motivate the development of automated tool generation from REST API documentation?" sufficient in both probes (with and without the user's question), on 2501.16945's excerpt, which says only that ToolFactory addresses "the limitations in tool agent development". **New, planted for 4.7:** an explicit answer claim, "IOI limitations motivated ToolFactory", cited to 2501.16945, as a verifier test case; no run has produced this sentence, and the verifier must flag it as unsupported by that excerpt. Use Q085 to check that each citation supports its specific sentence. Judge support from the excerpts themselves. Keep the existing Stage C gates (and two runs for any full Stage C evaluation).
- **Done when:** a planted fake claim in a unit or integration test gets caught.

### 4.8 🟡 Graph and LLM client cleanups
- Compile the graph once at module level instead of on every query ([graph.py:154-155](src/agents/graph.py#L154-L155)).
- Fix the [llm_client.py](src/agents/llm_client.py) docstring: it says "DeepSeek V4 Flash" but most nodes use `deepseek-chat`.
- Make sure `finish_reason`, token usage and cost appear on every LLM span (set up in 4.0). They make problems like 4.3 visible immediately.

**Checkpoint 4:** on the 100 questions:
- synthesis failures are 0 and there are 0 *silent* fallbacks;
- citation precision is clearly above 0.25, and citation recall is close to or above v1;
- the verifier's statuses include `failed` where it is deserved.

**Numerical thresholds (frozen 2026-12-19, before Stage B; reviewer-approved)**, scored by `eval/agent_eval.py`, where an unanswered question earns no citation credit and counts as 0:
- synthesis failures **0 / 100** (blank answers included); silent fallbacks **0**;
- citation precision **≥ 0.40** over all 100 questions *and* over answers that cite anything (v1: 0.195 / 0.253);
- citation recall over all 100 **≥ 0.60** (v1: 0.627);
- the verifier catches the planted fake claim (4.7) and returns `failed` on at least one of the 100.

This run uses the **v1 models**, so it is also the baseline for the model switch in 5.0.

### 4.9 🟢 MCP server pilot (FastMCP), after Checkpoint 4: ✅ done (2026-12-30)
*Added 2026-12-17. A pilot only: Phase 5 runs exactly as planned. Built as `src/mcp_server/` with `mcp` 2.4.1 (FastMCP is now `MCPServer`); `python -m src.mcp_server`. The changelog's 4.9 section has the stages and results.*
- **Why here:** after Checkpoint 4 the agent's known failures are fixed, so the pilot exposes a working system rather than v1's. Using PaperPilot from an assistant with real questions can also surface weak answers before the gold-set review (5.3).
- **Scope:** a local MCP server built with FastMCP, using the stdio transport (Claude Desktop, Claude Code). No hosting and no login (hosting waits for 7.3; live progress waits for real streaming, 6.1).
- **Tools:**
  - `search_papers(query)`: the `HybridRetriever` results (chunks with paper IDs and scores). Free.
  - `get_paper(arxiv_id)`: paper metadata from the database. Free.
  - `corpus_stats()`: paper, parent and child counts. Free.
  - `ask_question(question)`: the full agent (`run_agent`). Paid (about $0.007 per call), so it has a per-session call limit.
- **Rules:**
  1. **A thin wrapper only.** The pilot changes no agent or retriever code, so Phase 5 measures the same code. The eval scripts keep calling `run_agent` and the retriever directly, never through MCP.
  2. **No dependence on a particular agent.** 5.0 may switch models and 5.4 may remove the decomposer, the critic loop or the verifier; the tools must keep working if they do.
  3. **Separate requirements:** FastMCP and its dependencies go in `requirements-mcp.txt`, checked in a throwaway venv first, so they add no conflict to the ones 5.1 resolves. The pinned `fastapi 0.111` / `uvicorn 0.30` may need a check against the `mcp` SDK's requirements.
  4. **Load once:** the retriever (BGE model, BM25) and the agent graph are loaded at server start, not per call.
  5. **Budget:** pilot testing uses the free tools; `ask_question` only for a handful of calls (see [budget](#budget)).
- **Tests:** each tool through FastMCP's in-memory client, with fake retriever and agent stand-ins (no GPU, no Pinecone, no LLM); the `ask_question` call limit.
- **Done when:** Claude Code calls each tool successfully, the tests pass, and `git diff` shows no change to the agent or retriever code.

### 4.10 🟢 Metadata filters from the question (moved from 3.7, optional)
- **Idea:** the decomposer also returns a year or citation filter, but only when the question clearly limits the papers (for example "papers from 2023-2024"), never for "proposed in 2023, and how do they relate to …" or "early work … influenced later research" (3.7's Q004 and Q017). The retriever applies it to both the dense and the BM25 lists before fusion. Year and citation count are already stored in Pinecone metadata and in the database.
- **Cost:** it uses the decomposer's LLM calls, so ask first. It needs test questions with clear limits (only 4 of the current ones name years), written and reviewed before it is measured.

---

## Phase 5: Evaluation

Goal: numbers you can trust and defend.

### 5.0 🟢 Model-switch gate: when to move to cheaper models
**When:** right after Checkpoint 4 passes, and not earlier. All four preconditions must be true:

| Precondition | Why |
|---|---|
| 4.3 done: reasoning tokens controlled, `max_tokens` raised | Flash's hidden reasoning broke the synthesizer. The decomposer and reformulator have even smaller limits (512) and would break the same way |
| 4.1 done: retries and visible fallbacks | Otherwise you can't tell a worse model from a silent fallback |
| 4.0 done: precision, saved contexts, failure counts | You need metrics that can show a difference |
| Checkpoint 4 passed on the v1 models | That's the baseline to compare against |

**Procedure**, one group at a time, each on the same 30 questions:
1. **Workers** (decomposer, reformulator) → V4 Flash. Compare with the Checkpoint 4 results.
2. **Verifier and eval judge** → a cheap model from a different family.
3. **Critic** → V4 Flash, tested last and on its own, because it controls the loop.

**Keep a switch if:** citation precision and recall drop by no more than the noise of a 30-question run (about 2 questions' worth), there are 0 synthesis failures and 0 silent fallbacks, and cost per question goes down. If one agent gets worse, move only that agent back.

### 5.1 🔴 Fix RAGAS contexts
- **Problem:** [ragas_eval.py:41-70](eval/ragas_eval.py#L41-L70) scores answers against the first ≤3 parent chunks of each cited paper (mostly introductions), not the evidence the agent used. `LIMIT 20` also runs before the per-paper cap. The v1 faithfulness of 0.011 can't be interpreted.
- **Fix:** use the real retrieved contexts saved in 4.0.
- **Also: make the runtime and eval requirements installable together.** There are two independent conflicts (both recorded in `requirements-eval.txt` during the Phase 0 review), and fixing only one leaves the environment broken:
  1. `ragas 0.1.21` requires `langchain-core<0.3`, but the agent needs 0.3.x. Move to a ragas release that supports 0.3; its API changes, so update `ragas_eval.py` at the same time.
  2. `arxiv 2.1.0` (runtime) requires exactly `requests==2.31.0`, but `datasets 4.8.5` (eval) requires `requests>=2.32.2`. Fix candidate: `arxiv 2.1.3`, which accepts `requests~=2.32.0`. Re-test the fetcher afterwards.
- **5.1 checkpoint:** one fresh venv installs `requirements.txt` + `requirements-eval.txt` together, `pip check` is clean, and `ragas_eval.py` runs on 5 questions.

### 5.2 🟠 Compare like with like
- **Problem:** agent recall on 100 LLM-generated questions was compared with retrieval recall on 20 different hand-written questions.
- **Fix:** always report retrieval and agent metrics on the same question set, and report both sets.

### 5.3 🟠 Review the generated gold set
- **Problem:** the 100 expanded questions were generated from abstracts by DeepSeek, the same model family that answers them, and nobody has reviewed them.
- **Fix:** hand-review a sample of about 30. Is each one answerable, and are its `required_papers` really required? Fix or drop the bad ones. Where possible, use a different model family as the judge than the one that generates answers.

### 5.4 🟢 Ablation table
- **Fix:** measure each component's real contribution, reporting quality, **latency and cost** for each. Take latency and cost from the OTel traces, filtered by run ID:
  - reranker on/off;
  - decomposition on/off;
  - abstract supplement on/off;
  - per-paper cap 1 vs 2;
  - max iterations 0/1/2 (decides whether the critic + reformulator loop stays);
  - verifier on/off (decides whether the verifier stays);
  - model choice is handled separately, in 5.0;
  - **provider pinning**: OpenRouter routed `deepseek-chat` to providers running at about 12–17 tok/s and about 40–60 tok/s, and pinning one may cut both latency and 429 errors.

### 5.5 🟡 Re-run failure analysis
- **Fix:** run [failure_analysis.py](eval/failure_analysis.py) on the v2 retrieval results.

**Checkpoint 5:** one results table (v1 vs v2, same questions, valid metrics) plus the ablation table.

---

## Phase 6: Serving (API + frontend)

Goal: the UI shows what the agent is really doing and how trustworthy the answer is.

### 6.1 🟠 Real streaming
- **Problem:** [app.py:104-151](app.py#L104-L151) runs the whole agent, then replays the answer word by word with sleeps. Status events are sent before the work they describe happens, and "retrieve" is never sent.
- **Fix:** use LangGraph `graph.stream()` and send one event per node as it really finishes (decompose → retrieve → critic → …).

### 6.2 🟠 API correctness
- Agent failures must be sent as an `error` event, not as normal answer text.
- Fix the docstring (`uvicorn app:app`, not `api:app`).
- Use `asyncio.get_running_loop()`.
- `/stats` should report papers, parent chunks and child chunks with correct labels (it currently calls parents "chunks").
- Configure CORS origins explicitly.
- Optionally move `app.py` into `src/api/`.
- **Trace the API (OTel):** add FastAPI instrumentation so every request is one trace, from the HTTP request through the graph nodes to the LLM calls. Return the trace ID in a response header, so a bad answer in the UI can be looked up directly.
- **Watch for this:** `loop.run_in_executor()` doesn't carry the OTel context into the worker thread, so the agent's spans would become disconnected traces. Use `asyncio.to_thread()`, which copies the context, or run the call inside `contextvars.copy_context()`.

### 6.3 🟠 Concurrency safety
- **Problem:** the retriever and reranker singletons are shared across thread-pool requests with no limit.
- **Fix:** add a simple concurrency limit (a semaphore) or a lock around model calls.

### 6.4 🟠 Frontend fixes
- **SSE parser bug** ([App.jsx:180-204](frontend/src/App.jsx#L180-L204)): `eventType`/`dataStr` reset on every network read, so an event split across two reads is dropped. Move them outside the read loop.
- `API_BASE` comes from `import.meta.env.VITE_API_BASE` instead of being hardcoded to localhost.
- **Show trust signals:** verification status, flagged claims, evidence gaps and the reasoning trace (sub-questions are already shown).
- 🟢 Keep conversation history instead of replacing the last answer.
- 🟢 Optional filters the user sets (a year range, "highly cited"), moved from 3.7: nothing has to guess what the question meant.
- Remove the unused template CSS (`App.css`, the template parts of `index.css`).

**Checkpoint 6:** the UI's step indicator follows the real agent, and a deliberately failing query shows an error state.

---

## Phase 7: Engineering

Goal: lock in the gains so they don't rot.

- **7.1 🟢 One-command runner:** `python -m src.run_all --from ingestion --to indexing`, with each stage resumable.
- **7.2 🟢 Test suite and CI:** the unit tests written during Phases 1–6, plus GitHub Actions running lint and tests on every push. The basics already exist from Phase 0: `pytest.ini` restricts collection to `tests/` (several eval scripts make paid LLM calls on import), `requirements-dev.txt` and `tests/test_tracing.py`.
- **7.3 🟢 Docker Compose:** GROBID + API + frontend + the trace viewer (from 0.7), started with one command.
- **7.4 🟡 Git hygiene:** stop tracking the 47 MB `data/paperpilot.db` and debug logs, and update `.gitignore`. The DB is already inside the artifact bundles, so this loses nothing.
- **7.5 🟡 Host the artifact bundles (deferred from the Phase 0 review):** the bundles currently live only on this machine. Choose where other machines get them, e.g. a GitHub Release asset, Git LFS, or a Hugging Face dataset. Then add a download step to `scripts/artifacts.py restore`.

**Checkpoint 7:** CI passes, and on a fresh machine (given API keys), downloading the artifact bundle plus `docker compose up` gives a working app.

---

## Phase 8: Stale and inconsistent artifacts (update last)

These describe the system, so they get updated once, after the system is final. Each row says what is stale today.

| Artifact | What's stale or inconsistent today | Refresh by |
|---|---|---|
| `data/raw/dedup_report.json` | Covers 250 papers; the corpus is 805 | Re-run in 1.1 (verify here) |
| `data/chunks/validation_report.json` | Says 26,322 chunks; actual v1 is 71,776 | Re-run the validator on v2 chunks |
| `data/manifest.json` | Says 274 papers, embedding "pending", enrichment "openalex pending", 25 warnings | Re-generate |
| [manifest.py](src/ingestion/manifest.py) | Hardcodes `fallback_papers: 1`, `warnings: 25`, `"openalex"`, `date_range "2020-2026"`, and a wrong `grobid_papers` formula | Compute everything from data |
| [INGESTION.md](INGESTION.md) | Numbers from the 274-paper run (band counts, 26,322 chunks, S2 224/274, "one" GROBID failure); claims `s2_topics` is captured; duplicate venv commands; broken bullets in Known Limitations | Rewrite with v2 numbers |
| [RETRIEVAL.md](RETRIEVAL.md) | Names `src/retrieval/utils.py` (actually `retriever_utils.py`); says max 2 per paper (code: 1); failure-hint counts don't match `failure_analysis_summary.json`; v1 baseline numbers | Rewrite with v2 design and numbers |
| [CLAUDE.md](CLAUDE.md) | Describes a 50-paper snapshot with no retrieval or agents | Rewrite |
| [README.md](README.md) | Empty | Write it: overview, architecture, setup, results |
| [frontend/README.md](frontend/README.md) | Vite template text | Write it: how to run, env vars |
| `eval/retrieval_eval_results.json` | Measured on the old **274-paper** corpus (0.675). The same eval on today's 805-paper index scores 0.55 | Re-run on the v2 index |
| "Phase 2 baseline: 0.675" in [agent_eval.py](eval/agent_eval.py) and [check_recall.py](eval/check_recall.py) | Hardcoded stale baseline from the 274-paper corpus | Read the baseline from `eval/baseline_v1/` |
| `eval/failure_analysis_summary.json` / `.csv` | Don't match the RETRIEVAL.md numbers, and built from the stale retrieval results | Re-run in 5.5 (verify here) |
| `eval/agent_eval_results*.json`, `eval/ragas_eval_results.json` | v1 metrics, partly invalid: wrong RAGAS contexts, synthesis failures counted as revisions, and an unknown number of runs silently degraded by rate-limit fallbacks (see 4.1) | Archive as v1 (done in 0.6); replace with v2 |
| Code docstrings | [app.py](app.py) (`api:app`), [reformulator.py](src/agents/reformulator.py) ("8B model"), [llm_client.py](src/agents/llm_client.py) ("DeepSeek V4 Flash"), [retriever.py](src/retrieval/retriever.py) ("max 2 per paper") | Fix wording |

**Checkpoint 8:** every number in every doc can be traced to a current artifact.

---

## Phase 9: Growing the corpus (after v2 is done)

**Why this comes after v2, not now:**
1. Every paper added today would go through the broken chunker (1.6) and the never-re-run dedup (1.1).
2. **Adding papers changes recall.** When the corpus grew from 274 to 805 papers, recall@10 quietly dropped from 0.675 to 0.55 (Experiment 1), and nobody noticed because the eval wasn't re-run. Growth needs the trustworthy eval from Phase 5 to show its effect.
3. Phase 7's one-command runner makes repeated growth rounds cheap.

**Good news on cost:** the agent always retrieves a fixed top-k, so **OpenRouter cost per question barely changes with corpus size**. Growth costs time, disk and Pinecone storage, not LLM credits.

### 9.1 🟢 Choose which papers to add: quality over quantity
- **First, a citation snowball:** add the papers your corpus already cites. Measured from `paper_references.json`:

  | Cited by at least… | Candidate papers |
  |---|---|
  | 1 corpus paper | 10,602 |
  | 2 corpus papers | 2,420 |
  | 3 corpus papers | 1,129 |
  | 5 corpus papers | **465** |
  | 10 corpus papers | 150 |

  These are the papers your existing papers build on. Adding them directly helps bridge questions ("how did X influence Y") and makes the citation graph (3.6) far more connected.
- **Then:** topic gaps found in failure analysis (5.5), and newer papers per year band using [diverse_fetcher.py](src/ingestion/diverse_fetcher.py).
- **"Newest papers" mode:** the deleted v1 `fetcher.py` could fetch the most recent papers sorted by submission date. If needed, add it as an option to `diverse_fetcher.py` (`sort_by=arxiv.SortCriterion.SubmittedDate`) rather than restoring the old file. The old version is viewable with `git show v1-baseline:src/ingestion/fetcher.py`.
- **Decide:** many cited papers sit outside cs.LG/cs.CL (ResNet is cs.CV, for example). Decide whether to allow them.

### 9.2 🟠 Remove the blockers before going beyond about 2–3k papers
If you already know you'll scale, do the dedup and BM25 fixes in this table during v2 (in 1.1 and 2.4), so they aren't built twice.

| Component | Today | Problem at 10× the size | Fix |
|---|---|---|---|
| arXiv fetch | Search API with a 5 s delay | Slow; relevance search is limited | Fetch by ID list (fits the snowball) in batches; use a bulk arXiv metadata snapshot for large pulls |
| Dedup ([deduplicator.py](src/ingestion/deduplicator.py)) | Every paper compared with every kept paper | About 50M title comparisons at 10k papers | MinHash/LSH or embedding similarity |
| GROBID | One PDF at a time, plus a 1 s delay | Many hours | Parallel requests (GROBID handles concurrent calls) |
| Chunk files | Whole-corpus JSON (the child file alone is 62 MB), loaded fully by many scripts | 600 MB+ held in memory | Store chunks in SQLite or Parquet and process per paper |
| BM25 ([bm25_index.py](src/retrieval/bm25_index.py)) | `rank_bm25` held in memory, rebuilt in full, scores every doc on every query | Slow rebuilds, slower queries, a huge pickle | SQLite FTS5 (built-in BM25, incremental), or `bm25s` |
| S2 enrichment | One request per paper, 1 s apart | Hours | S2's batch endpoint, many IDs per request (check its limits in the docs) |
| Pinecone | 45,799 vectors of 1024 dims (about 4 KB each) | Storage limits on your plan | Check your plan's limits before each big upsert |
| Gold questions | Tied to the current 805 papers | Eval only measures the old papers | Add questions that need the new papers |

### 9.3 🟢 Grow in measured steps
For example: 805 → about 1,270 (+465 cited ≥5 times) → about 1,930 (+ the rest cited ≥3 times) → beyond.

After each step:
1. Run the validator.
2. Run the retrieval eval on both gold sets.
3. Run the agent eval on the 30-question subset (about $0.20).
4. Update the Phase 8 docs.

If recall drops, tune the reranker, per-paper cap and filters (3.5–3.7) before the next step.

**Checkpoint 9:** each growth step keeps recall within noise of the previous step, and bridge questions improve.

---

## Experiment results

_Run on 2026-11-28 to turn three judgment calls into measurements. Filled in below._

### Experiment 1: does the BGE query prefix matter? → decides 3.1
**Setup:** the real `HybridRetriever` on the current v1 index, run with 3 query prefixes on both gold sets. It measures hybrid recall@10 (the same call as `retrieval_eval.py`) and dense-only recall in the top 15 and top 30 chunks.

| Prefix | 20 Qs hybrid@10 | 100 Qs hybrid@10 | 100 Qs dense@30 | 100 Qs vs current (hybrid) |
|---|---|---|---|---|
| current `"BGE query: "` | **0.550** | **0.738** | 0.718 | n/a |
| official BGE instruction | 0.500 | 0.738 | 0.742 | 9 better / 10 worse |
| no prefix | 0.525 | 0.727 | 0.730 | 5 better / 8 worse |

**Findings:**
1. **The prefix barely matters.** Every difference is within one or two questions, which is noise at this sample size. The official instruction is slightly better for dense-only search (0.742 vs 0.718 at top 30) but no better after hybrid fusion. My earlier "critical" rating was wrong. **3.1 is downgraded to 🟡**: use the official instruction for correctness and consistency, and don't expect a recall gain from it.
2. **The v1 baseline of 0.675 is stale.** `eval/retrieval_eval_results.json` is dated May 24, before the corpus grew from 274 to 805 papers (June 2 rebuild). On today's 805-paper index, the same eval scores **0.55** on the 20 questions: Q007, Q008, Q016 and Q020 all got worse. Every "vs baseline 0.675" comparison in the repo uses a number from a smaller corpus. **The true v1 baselines are 0.55 (20 Qs) and 0.738 (100 Qs).** These numbers go into 0.6.

### Experiment 2: why does synthesis fail? → decides 4.3
**Setup:** the real agent was re-run on 5 of the 23 questions that failed in the v1 eval, one per question type. Every synthesizer and critic call was logged with its raw output, `finish_reason` and token usage. Total cost was a few cents.

| Question | Synthesis | Reasoning tokens | Output tokens | `finish_reason` |
|---|---|---|---|---|
| Q001 bridge | ✅ ok | 0 | 398 | stop |
| Q032 comparison | ✅ ok | 0 | 607 | stop |
| Q059 aggregation | ❌ failed, both attempts | 991 / 603 | 800 / 800 | length |
| Q067 causal | ❌ failed, both attempts | 762 / 800 | 800 / 800 | length |
| Q081 definition | ✅ ok | 0 | 544 | stop |

**Findings:**
1. **Confirmed: synthesis fails because the output hits `max_tokens=800`, but not because the answers are long.** `deepseek-v4-flash` sometimes reasons before answering, and those hidden tokens use up the same 800-token budget. In 3 of the 4 failed calls the visible answer was completely empty; in the 4th it stopped mid-sentence.
2. **It looks random because reasoning is decided per call.** Only 2 of the 5 failures reproduced. The retry sends the same request, so it fails the same way.
3. **Bonus finding → new item 4.1:** `deepseek-chat` hit HTTP 429 rate limits throughout the run. The decomposer silently fell back to "no decomposition" in 2 of 5 runs, and the critic silently fell back to "all insufficient" in 2 of 15 steps.

### Experiment 3: is the critic starved of evidence or just strict? → decides 4.5
**Setup:** in the same 5 runs (15 critic steps, 36 sub-question judgments), a second "shadow" critic judged the *same* retrieved evidence at every critic step, but was shown 5 chunks × 1,500 chars instead of 2 × 500. Its results were only logged; the agent followed the original critic.

| | Current critic (2 × 500) | Shadow critic (5 × 1,500) |
|---|---|---|
| Sub-questions judged sufficient | 8 / 36 (22%) | **17 / 36 (47%)** |
| Judgment flips | n/a | 9 insufficient → sufficient, 0 the other way |
| Steps where the whole query was sufficient | 0 / 15 | 3 / 15 (all Q059, which had a single sub-question) |

Two of the 15 current-critic steps were really rate-limit fallbacks. Excluding them gives 8/30 vs 16/30, the same conclusion.

**Findings:**
1. **Both causes are real.** More evidence roughly doubles the sufficient judgments and never reduces them, so the critic is starved. But the query-level rule "every sub-question must be sufficient" still blocks early stopping whenever there are several sub-questions.
2. **Caveats:** 5 questions is a small sample, so the direction is clear but the exact numbers are rough. "Judged sufficient more often" isn't the same as "judged correctly". Answer quality has to be checked in Phase 5 before trusting the looser critic.
