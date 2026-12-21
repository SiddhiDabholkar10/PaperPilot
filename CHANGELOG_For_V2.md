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

## Phase 4: Agent

**Status:** 🔄 In progress (started 2026-12-19). Three stages agreed (user, 2026-12-19): **A measure** (4.0, plus 4.8's compile-once and docstring), **B a reliable, honest writer** (4.1 → 4.4 → 4.3 → 4.2, measured one at a time), **C the loop, the verifier and Checkpoint 4** (4.5 + 4.6, then 4.7). Models stay as today throughout (choice per agent at 5.0). **Stage A: offline work done; review round 1 fixed (2 blockers, 1 nitpick); Checkpoint 4 thresholds frozen; the two paid "before" runs done ($0.138: failures 4 and 1 of 10, precision on citing answers 0.389 / 0.308); ✅ signed off (2026-12-20)**, committed as `26171d0`. **Stage B: steps 0–2 (cache tooling, 4.1, 4.4) done, $0; free replays of Run 1: 85/85 hits, 0 differences; review blocker (content on spans) fixed; 4.1 signed off; 4.3 probe passed ($0.0015); 4.3 built offline (committed as `f2960cb`); 4.3 variant runs done ($0.086): A failed the writer gate in both runs (3 replies cut off by reasoning, all rescued at 8,000), B passed both (20/20 `stop` first try, 0 reasoning tokens, 0 failures); B made the config default; 4.3 ✅ signed off; committed as `eaebd34`. 4.2 part 1: inline-only re-score of B1 / B2 ($0): recall 0.933 / 0.900, precision on citing answers 0.339 / 0.297 (gate 0.50); baseline signed off; re-score fallback blocker fixed; 4.2 part 1 ✅ signed off, committed as `1a4b148`. 4.2 part 2a (grouped citations in the synthesizer): review blockers (2) fixed, ✅ signed off, committed as `ea05f1e`. 4.2 part 2b: evidence gaps shown in the API and the frontend, committed as `7b66ac3`; the new writer prompt (two drafts, $0.0295 in paid runs) closed as measured and rejected (draft 1: precision 0.733, recall 0.533; draft 2: 0.417 / 0.750; gates 0.50 / 0.80), the committed prompt stays, and evidence selection and citation support move to 4.5 and 4.7. Step 5, a fully fresh dev run ($0.0646): 10/10 answered, writer gate passed, 0 degraded; inline precision 0.345, recall 0.917 (similar to B1 / B2, descriptively). **Stage B ✅ signed off (2026-12-20).** Next: Stage C, starting with 4.5 + 4.6.**

### Stage B: a reliable, honest writer (tooling, 4.1, 4.4, 4.3, 4.2), ✅ signed off (2026-12-20); steps 0–3 (offline) committed as `f2960cb`

**Plan (approved 2026-12-20):** step 0 cache tooling, 1 = 4.1, 2 = 4.4 (all free), then 3 = 4.3 and 4 = 4.2 (paid dev runs, each approved separately), 5 a fully fresh dev run. Estimated $0.22–0.35 in paid runs, the reasoning probe included. Gates fixed before any run: 4.1 and 4.4, a free replay of Run 1 with 85/85 hits and the same evidence, answers, citations and outcomes; 4.3, 0 synthesis failures and `finish_reason = stop` on every live synthesizer attempt in both runs of the chosen variant (B, reasoning off, preferred if both pass); 4.2, precision on citing answers ≥ 0.50 and recall over all questions ≥ 0.80 in both runs, 0 failures.

#### Review of the Stage B plan (reviewer, 2026-12-20): approved, with these requirements, each checked first
| Finding (reviewer) | Checked | Resolution |
|---|---|---|
| The free replay must stop on a cache miss before any paid call; the cache doesn't replay Pinecone, so check the synthesizer gets the same ordered evidence; require 85/85 hits and matching answers, citations, outcomes | ✅ Retrieval runs live; a read-write cache would pay for a miss | `--llm-cache-replay` (free, no `--paid`): a miss raises `CacheMissInReplay`, a `BaseException` the nodes' `except Exception` fallbacks can't swallow, before any request (exit 6, no report). `--compare NEW OLD` checks the synthesizer's evidence in order with its text, answers, both citation lists, outcome, verdict, sub-questions, iterations and LLM calls per node (exit 8 on a difference); later fields (`degraded`, trace) are not compared |
| 4.1: once the client's five tries are used up, the node must fall back, not start a second request (doubling the budget); keep the separate retry for malformed replies and test both | ✅ Every node's loop caught all exceptions and tried again; three also slept 30 s on a 429 | The client raises `LLMUnavailable`; each node catches it first and falls back at once; any other exception (a malformed reply) still gets the one stricter retry. The 30 s sleeps (`handle_rate_limit`) are removed. Tests per node for both paths |
| 4.3: keep the `stop` gate on every live attempt; test larger-budget recovery with a fake; probe with a prompt that triggered reasoning and check the reported tokens. $0.09 / $0.18 per million is DeepInfra's rate | ✅ OpenRouter's endpoint list: 9 listings, $0.07–0.21 in, $0.14–0.56 out per million; DeepInfra is one of them | Applied in step 3; costs are read from the ledger, not the listed price |
| 4.2: re-score the chosen 4.3 outputs with the inline-only citation rule and the all-question denominator first | Noted | Applied in step 4 |

#### What changed (steps 0–2, free)
| Item | Change |
|---|---|
| Cache tooling | [llm_client.py](src/agents/llm_client.py): `LLMCache(read_nodes=..., replay=...)` with modes read-write, write-only, replay; `can_read(node)`; calls from nodes that may not read are paid and stored (`write`). [agent_eval.py](eval/agent_eval.py): `--llm-cache-read NODES` (with `--llm-cache`), `--llm-cache-replay PATH`, `--compare NEW OLD`; the report records the cache mode and read nodes |
| 4.1 retries | One policy in the client: HTTP 429, 408, 409, 5xx, connection errors and timeouts retried up to 5 tries, waiting 2 → 4 → 8 → 16 s (× 0.5–1.0 jitter, cap 30 s; a longer Retry-After honoured up to 60 s). The OpenAI SDK's own retries are off (`max_retries=0`, kept out of the cache key, so Run 1's keys still match). One span and one ledger record per try (`attempt` = the node's, `try` = the client's; status, retryable, wait). Errors that retrying can't fix raise at once; 401/402/403 are marked fatal and the eval stops after that question (exit 7, `stopped` in the report) |
| 4.1 visible fallbacks | `mark_degraded()` ([agent_utils.py](src/agents/agent_utils.py)): a `degraded` entry {node, kind, reason} in the state (declared in [state.py](src/agents/state.py)) and the result, a `degraded` step in the reasoning trace, and an event with ERROR status on the node's span. Recorded for the decomposer (one sub-question), the critic (all insufficient; or `partial` when its reply skipped a sub-question, which was silent before), the reformulator (keyword expansion), the synthesizer (fallback answer, or `blank_answer`), the verifier (draft passed through) and the retriever node (`retrieval_error`, `empty_retrieval`, both silent before). The eval reports `degraded_runs` and `degraded_by_node`, plus `retry_wait_s` and `fatal_errors` |
| 4.4 | [synthesizer.py](src/agents/synthesizer.py): `evidence_gaps` declared and returned by `run_agent` (and in eval records), computed even when synthesis fails (`_evidence_gaps`, no `'gap_text' in dir()`); the trace entry appended (with `synthesis_status` and the gaps; also on the no-evidence path); the debug prints (`RAW answer sample`, `POST-1b`, `FINAL`, `POST-GAP`, `Step 1b fixed citations`) removed. No prompt changed |

#### Evidence (steps 0–2)
- **Tests: 841 pass** (808 + 33 in [test_agent_reliability.py](tests/test_agent_reliability.py); two Stage A tests updated for 4.1: a provider error is now `LLMUnavailable`, the SDK's retries 0). They cover backoff (waits 2, 4; five tries then `LLMUnavailable`; connection errors and timeouts retried; 400/404 not retried; 401/402/403 fatal; the cap and Retry-After), every node's two paths (an unavailable provider: one node attempt, five client tries, a fallback recorded; a malformed reply: one stricter retry, no fallback), the critic's partial fallback with its span event, retrieval errors, the eval's degraded counts and fatal stop, read-nodes, a replay miss stopping unpaid (also through the graph), a replay of a run reproducing it, a replay with changed retrieval stopping unpaid, `--compare`, and 4.4 (gaps returned, kept on failure, trace entry, no-evidence trace, no debug prints).
- **The tests catch each weakness put back** (throwaway plugin or a temporary edit, source restored): nodes retrying after the client gave up, 6 fail; a catchable replay miss, 2; one client try, 4; silent fallbacks, 7; `--compare` ignoring evidence, 1; read-nodes ignored, 1; 429 not retried, 1; `evidence_gaps` undeclared, 2; the trace entry not appended, 1.
- **Free replays of Run 1** (strict replay, real v2 retrieval with Pinecone reads only, an invalid OpenRouter key as a second safeguard), each compared with Run 1 (`b809f8`):
  - after 4.1: `agent_v2_dev10_20261220T031219Z_35ec56.json`, **85/85 hits, 0 to OpenRouter, 0 differences**; the 4 failed syntheses now show as `synthesizer/fallback`;
  - after 4.4: `agent_v2_dev10_20261220T031639Z_bccb4e.json`, **85/85 hits, 0 differences**; no debug lines; `evidence_gaps` on 10 of 10 questions (dropped before).
- **Cost of steps 0–2: $0.**

#### Review of steps 0–2 (reviewer, 2026-12-20): replays confirmed; 1 blocker for the 4.1 sign-off, checked first
| Finding (reviewer) | Checked | Resolution |
|---|---|---|
| 🔴 Fallback spans bypass content capture: retrieval fallback reasons quote the query or sub-question, and `mark_degraded()` exported them with capture off | ✅ The retriever node's reasons quote `query[:80]` / `sq[:80]`, and the span event carried the reason unconditionally. **Also found, same leak:** `span.record_exception()` on `llm.call`, `agent.<node>` and `agent.run` spans exported the exception message (a `KeyError` names its sub-question), and `start_as_current_span` records any escaping exception with its message by default, which also applied to the Phase 3 retriever step spans | `tracing.record_error()`: an `exception` event with the type always, the message and stack trace only with `capture_content()`. Used on `llm.call`, `agent.<node>`, `agent.run` and the retriever's step spans, each opened with `record_exception=False, set_status_on_exception=False`. The `degraded` span event carries only node and kind; the reason only with capture on. The state and the result keep the full reason. Tests for both settings: a retrieval error and a provider error whose texts contain a sub-question leave no trace of it on any span by default and appear with capture on; an exception escaping a node; a retriever step error |

- **Tests: 847 pass** (841 + 6). The tests catch each leak put back: the degraded reason always on the span, 4 fail; the message on LLM error events, 2; on node error events, 1; on retriever step errors, 1.
- **Also added:** each ledger record keeps OpenRouter's generation ID (`generation_id`, also for a cache hit, from the original call), so a run's providers can be looked up later (OpenRouter's `/generation` record); the ID is not put on spans.
- **Free replay after the fix:** `agent_v2_dev10_20261220T042704Z_75c7b5.json`, 85/85 hits, 0 differences from Run 1.

#### Step 3 (4.3): the reasoning probe (approved; $0.0015)
OpenRouter's model list for `deepseek/deepseek-v4-flash`: reasoning not mandatory; supported efforts `xhigh`, `high`, `none`; default `high`; no reasoning budget (`max_tokens` inside `reasoning`) listed. The probe re-sent synthesizer prompts that reasoned in Run 1 (attempt 1, `length` after 800 reasoning tokens), read from the cache byte for byte, with `max_tokens` 4,000; provider, tokens and cost from the ledger and from OpenRouter's `/generation` record (they agree). Script and results: `s43_reasoning_probe.py`, `s43_probe_results.json` (session scratchpad).

| Call | Prompt (SHA-256) | Provider | Reasoning tokens | `finish_reason` | Answer tokens | Cost |
|---|---|---|---|---|---|---|
| Q054, `reasoning: {effort: "none"}` | `6b1256f8…` | Cohere | **0** | stop | 793 | $0.00039 |
| Q013, `reasoning: {effort: "none"}` | `0fbf55a9…` | Cohere | **0** | stop | 506 | $0.00034 |
| Q054, no reasoning setting (default `high`) | `6b1256f8…` (same) | DeepInfra | 0 | stop | 754 | $0.00074 |

- **Variant B passes the probe:** explicit 0 reasoning tokens and a normal stop on both prompts; no usage field missing.
- **The default call didn't reason this time** (a different provider than Run 1's unknown one): reasoning varies per call and maybe per provider, so one call can't size variant A. Both variants get two runs.
- **Q054's answer alone was 793 tokens** with reasoning off, 7 under the old 800 limit: the budget must rise as well.

- **4.1 ✅ signed off** (reviewer, 2026-12-20), after the blocker fix.

#### Step 3 (4.3): the build (approved; offline, $0)
**Review requirement (checked first):** check `finish_reason` before accepting a reply (a `length` reply can still hold parseable JSON); give cut-off or blank answers, including those blank after citation cleanup, one retry at 8,000 tokens; a complete but malformed reply keeps the stricter-instructions retry; one retry in total. ✅ Confirmed: the old loop accepted any reply that parsed, and `parse_json_robust` trims a cut-off reply to its last brace (strategy 4); a blank-after-cleanup answer got no retry.

| Item | Change |
|---|---|
| Budget and reasoning | [config.py](src/config.py): `SYNTHESIZER_MAX_TOKENS = 4000` (was 800), `SYNTHESIZER_RETRY_MAX_TOKENS = 8000`, `synthesizer_reasoning()`: `default` (no reasoning setting sent, variant A; the configured default until the runs decide), `none` (variant B), `high`, `xhigh`; `PAPERPILOT_SYNTH_REASONING` overrides it |
| One retry, by cause | [synthesizer.py](src/agents/synthesizer.py): `_check_reply()` reads `finish_reason` first: `length` is `truncated` (never accepted, even when it parses); no text or an empty answer field is `blank` (`EmptyAnswer`); an answer emptied by citation cleanup is `blank_after_cleanup`; anything else unparseable or invalid is `malformed`. Truncated and blank replies are re-sent unchanged with 8,000 tokens (`TracedLLM.with_max_tokens`, which continues the node's attempt count); a malformed reply gets the stricter instructions at 4,000; an unavailable provider falls back at once (4.1). Then the fallback answer, with `degraded` kind `truncated`, `blank_answer`, `malformed` or `fallback`. The trace entry lists each attempt's budget, `finish_reason` and problem. Stage A's measurement-only label for blank-after-cleanup answers is replaced by the retry |
| Eval | [agent_eval.py](eval/agent_eval.py): `--synth-reasoning` picks the variant for a run; the report records the synthesizer's budget, retry budget and reasoning; `writer_gate` counts synthesis failures, live (non-cached) synthesizer attempts not ending with `stop`, bigger-budget attempts, live reasoning tokens and the largest live answer. The ledger records each call's `extra_body` |

- **Tests: 857 pass** (847 + 10; two Stage A tests updated to the new behaviour: an answer emptied by cleanup is now retried at 8,000 and then falls back with no citations). Covered: a cut-off reply that parses is retried, not accepted; cut off twice fails visibly; three kinds of blank get the bigger budget; a complete malformed reply gets the stricter instructions; one retry in total; the bigger-budget attempt is numbered 2; the reasoning setting from config reaches the request and the ledger, and a bad value is refused; the eval records the variant and the gate.
- **The tests catch each weakness put back:** `finish_reason` not checked, 4 fail; blank-after-cleanup not given the bigger budget, 2; the retry at the same budget, 7; the reasoning setting ignored, 1; the old 800 budget, 7.

#### Review of the 4.3 build (reviewer, 2026-12-20): retry paths approved; 1 blocker + 1 requirement before the paid runs, each checked first
| Finding (reviewer) | Checked | Resolution |
|---|---|---|
| 🔴 The writer gate can pass after a live error or a skipped synthesis: transport errors were dropped before counting non-`stop` tries, and only `synthesis_failed` outcomes counted | ✅ `writer_gate` filtered out calls with an error, so a 429 the client recovered from left no trace; a question that never reached the writer (agent error, no evidence) or whose reply came from the cache counted as nothing | `writer_gate` now has `passed`: true only if every question has a successful live synthesis (answered, the accepted reply live with `stop`) and no live synthesizer try ended otherwise, errors included (`live_tries_not_stop`, `live_errors`). Also reported: `questions_with_live_synthesis`, `outcomes_not_answered`, `cached_writer_replies`. Tests: a recovered 429, an agent error, no evidence and a cached writer reply each fail the gate; a recovered 429 in a full run too |
| Before the paid runs: compare the writer's exact evidence with Run 1; 60 upstream cache hits don't prove it, since the critic sees 2 chunks × 500 chars and the writer up to 6 × 800 | ✅ [critic.py](src/agents/critic.py) sends the top 2 hybrid chunks cut to 500 chars (others by title only); the writer gets up to 6 per sub-question cut to 800 | `--expect-evidence REPORT`: the run counts only if every question gives the synthesizer the same ordered excerpts (chunk IDs and text) as REPORT and every call of a replayed node hit the cache; the report's `comparability` says which questions differ and which replayed calls missed; exit 9 otherwise. Tests: same evidence is comparable; text the critic never sees changes the writer's evidence and is caught although the critic hits; a critic miss makes the run not comparable |

- **Tests: 862 pass** (857 + 5; one 4.3 test updated to the new gate fields). The tests catch each weakness put back: errors dropped from the gate, 2 fail; skipped syntheses passing, 1; evidence not compared, 1; replayed-node misses ignored, 1.

**Round 2 (reviewer, 2026-12-20), checked first:**
| Finding (reviewer) | Checked | Resolution |
|---|---|---|
| 🔴 A one-question run can still pass both checks against the 10-question baseline; load the reference before any paid call, check the selected and completed question IDs, require all 60 upstream hits; test an incomplete run | ✅ `evidence_check` compared only the questions completed, and the reference was read after the run; a `--limit 1` run would have compared 1 question and passed | The reference is loaded before anything runs, and a run whose selected questions are not the reference's, in order, is refused with nothing paid (exit 9). `evidence_check` also requires the completed questions to equal the reference's in order (`missing_questions`, `extra_questions`), and as many replayed-node hits as the reference made calls on those nodes (`replayed_calls_expected` / `replayed_calls_hit`: 60 for Run 1). `--expect-evidence` now requires `--llm-cache-read`. Tests: a shorter run is refused unpaid; a run stopped early (a fatal error after the first question) is not comparable; a full run counts every replayed call; fewer replayed calls than the reference is not comparable |

- **Tests: 867 pass** (862 + 5). The tests catch each weakness put back: no up-front question check, the shorter-run test fails (with 5 others the crude mutant also breaks); partial runs counted, 1; the hit count ignored, 1.

#### Step 3 (4.3): the variant runs (approved 2026-12-20; $0.086)
Four paid dev10 runs, alternating A, B, A, B, each `python -m eval.agent_eval --index v2 --gold dev10 --paid --trace none --llm-cache data/cache/llm_cache.sqlite --llm-cache-read decomposer,critic,reformulator --expect-evidence eval/results/agent_v2_dev10_20261220T010455Z_b809f8.json --synth-reasoning default|none`. The decomposer, critic and reformulator replayed Run 1's replies; the synthesizer and verifier were live (and stored, `write`). Before the runs: 867 tests pass; the cache held 88 replies.

| Run | Variant | Report | Comparable | Writer gate | Writer tries (live) | Not `stop` | Bigger budget | Reasoning tokens | Max completion tokens | Failures | Recall (all) | Precision (citing) | Cited per answer | Cost |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A1 | `default` | `agent_v2_dev10_20261220T181509Z_739732.json` | ✅ | ❌ | 12 | 2 (`length`) | 2 | 22,551 | 4,000 | 0 | 0.967 | 0.232 | 13.3 | $0.0255 |
| B1 | `none` | `agent_v2_dev10_20261220T182310Z_95c0de.json` | ✅ | ✅ | 10 | 0 | 0 | 0 | 734 | 0 | 0.933 | 0.334 | 8.8 | $0.0197 |
| A2 | `default` | `agent_v2_dev10_20261220T182751Z_c406e9.json` | ✅ | ❌ | 11 | 1 (`length`) | 1 | 16,563 | 4,000 | 0 | 0.933 | 0.253 | 11.9 | $0.0219 |
| B2 | `none` | `agent_v2_dev10_20261220T183506Z_c9d1da.json` | ✅ | ✅ | 10 | 0 | 0 | 0 | 792 | 0 | 0.900 | 0.271 | 10.0 | $0.0186 |

- **All four runs count:** 10/10 questions in Run 1's order, Run 1's exact writer evidence on 10/10, 60/60 replayed calls hit, 0 errors, 0 degraded runs, exit 0.
- **Variant A fails the gate in both runs.** The cut-off tries: A1 Q039 (3,491 reasoning tokens of 4,000; the 8,000 retry used 3,958) and Q030 (3,950 of 4,000); A2 Q075 (3,556 of 4,000). The 8,000-token retry rescued all three, so 0 failures, but the gate requires every live try to end with `stop`.
- **Variant B passes the gate in both runs:** 20 of 20 writer replies `stop` on the first try, 0 reasoning tokens, max completion tokens 792 (a fifth of the 4,000 budget), and cheaper ($0.019 vs $0.024 per run).
- **Decision (rule fixed in advance): B.** [config.py](src/config.py): `SYNTHESIZER_REASONING = "none"` (was `"default"`); `--synth-reasoning` and `PAPERPILOT_SYNTH_REASONING` still override it. One test updated (the config default now sends `reasoning: {effort: "none"}`; `default` still sends nothing). **Tests: 867 pass.** The updated test catches the old default when it's put back (1 fails).
- **Against Run 1 (for 4.2, not a 4.3 gate):** synthesis failures 4 → 0; recall over all questions 0.567 → 0.933 / 0.900; precision on citing answers 0.389 (6 citing answers) → 0.334 / 0.271 (10), with 8.8 / 10.0 papers cited per answer, against 2.6 gold papers per question (the average size of the reference set); B1 and B2 cited 2.4 and 2.3 gold papers per question on average. All answers now count, and they cite too widely: that's what 4.2 targets.
- **Cost of the four runs: $0.085680** (ledger: $0.025471 + $0.019704 + $0.021932 + $0.018573). Phase 4 so far: about $0.225.

#### Review of the 4.3 runs (reviewer, 2026-12-20): ✅ 4.3 signed off; variant B approved as the default; 3 nitpicks, each checked first
| Finding (reviewer) | Checked | Resolution |
|---|---|---|
| The config comment gives A's per-run reasoning totals (16,563–22,551) as if they caused single cut-offs | ✅ The three cut-off tries used 3,491, 3,950 and 3,556 reasoning tokens; the totals are per run | Comment now says 3,491–3,950 reasoning tokens per truncated attempt |
| "Largest answer" is completion tokens, which include A's hidden reasoning | ✅ It's `max_completion_tokens_live`; A's 4,000 includes up to 3,950 reasoning tokens | Column and text renamed **Max completion tokens** (also in the config comment and the plan row) |
| Say 2.6 gold papers per question; B1 and B2 cited 2.4 and 2.3 gold papers on average | ✅ Mean gold set 2.6; mean gold hits 2.4 (B1) and 2.3 (B2) from the reports | Wording fixed above |

- The cost, $0.085680, matches the four ledgers. Read-only review; tests not re-run by the reviewer.
- **Step 3 committed as `eaebd34`** (the four reports, the config default, the test, these records).

#### Step 4 (4.2), part 1: the inline-only baseline (free; for review before any prompt change)
**The rule:** a paper counts as cited only if the answer text cites it: every arXiv ID inside square brackets, one or several per bracket (`[2404.10636]`, `[2404.10636, 2305.03210]`), version suffix dropped. IDs only in the reply's separate citation list no longer count. Recall's denominator is every question (an unanswered one scores 0, as before). **Checked on the outputs first:** B2 cites in groups 4 times (`[ID, ID]` 3, `[ID, ID, ID, ID]` 1); a one-ID-per-bracket reading would drop a real gold hit in B2's Q059 (recall 0.867 instead of 0.900), so grouped brackets count. Neither run has a bare ID outside brackets, nor an ID in the text but not in the list.

| Item | Change |
|---|---|
| Eval | [agent_eval.py](eval/agent_eval.py): `inline_citations()`; `credited_citations(..., rule)` with `listed` (v1's rule, unchanged default) and `inline`; `--rescore` also reads this script's agent reports, and `--citation-rule listed\|inline` applies to it (`--citation-rule inline` requires `--rescore`, so live runs score the listed citations as before). Each re-scored record keeps the returned and inline lists and their gaps (`listed_not_inline`, `inline_not_listed`, answered questions only); the summary records the rule and the gap totals |

- **Tests: 878 pass** (867 + 11 in [test_agent_measurement.py](tests/test_agent_measurement.py)): single, grouped, versioned and numeric brackets and bare IDs; the inline rule credits only IDs in the text and nothing for a failure; a re-score with the rule drops a listed-only ID and keeps a failure in the denominator; a `listed` re-score of B1 reproduces its report's citation figures exactly; the frozen v1 re-score unchanged. **The tests catch each weakness put back:** grouped brackets ignored, 5 fail; the rule ignored, 2; failures credited, 4.

| Run | Re-score | Recall (all), listed → inline | Precision (citing), listed → inline | Cited per answer, listed → inline | Listed, not in the text | Failures |
|---|---|---|---|---|---|---|
| B1 | `agent_v2_dev10_20261220T182310Z_95c0de_rescore_inline.json` | 0.933 → **0.933** | 0.334 → **0.339** | 8.8 → 8.4 | 4 (all Q059) | 0 |
| B2 | `agent_v2_dev10_20261220T183506Z_c9d1da_rescore_inline.json` | 0.900 → **0.900** | 0.271 → **0.297** | 10.0 → 8.9 | 11 (all Q005) | 0 |

Per question (inline; listed → inline cited, gold hits, precision):

| Question | Gold | B1 | B2 |
|---|---|---|---|
| Q059 | 3 | 18 → 14, 3, 0.214 | 14 → 14, 2, 0.143 |
| Q054 | 3 | 15 → 15, 2, 0.133 | 15 → 15, 2, 0.133 |
| Q013 | 3 | 5 → 5, 3, 0.600 | 6 → 6, 3, 0.500 |
| Q005 | 3 | 6 → 6, 3, 0.500 | 18 → 7, 3, 0.429 |
| Q067 | 3 | 5 → 5, 3, 0.600 | 6 → 6, 3, 0.500 |
| Q075 | 3 | 6 → 6, 2, 0.333 | 7 → 7, 2, 0.286 |
| Q039 | 2 | 8 → 8, 2, 0.250 | 9 → 9, 2, 0.222 |
| Q030 | 2 | 10 → 10, 2, 0.200 | 10 → 10, 2, 0.200 |
| Q081 | 2 | 6 → 6, 2, 0.333 | 6 → 6, 2, 0.333 |
| Q085 | 2 | 9 → 9, 2, 0.222 | 9 → 9, 2, 0.222 |

- **Against the 4.2 gates:** recall over all questions ≥ 0.80 already holds (0.933 / 0.900); precision on citing answers ≥ 0.50 does not (0.339 / 0.297; 3 and 2 questions of 10 reach 0.50). The new prompt has to cite far fewer non-gold papers (B1 cites 84 papers in total, 24 of them gold) while keeping recall above 0.80. Every answer cites at least 5 papers, and the wide citers (Q059, Q054: 14–15) are the 3-gold questions.
- **Found, not changed (writer side, for 4.2):** the synthesizer's own text extraction ([synthesizer.py:229](src/agents/synthesizer.py#L229)) and its removal of citations not in the evidence (line 253) read one ID per bracket only, so a grouped citation of a paper outside the evidence would stay in the text. Neither happened in B1 or B2 (0 IDs in the text but not in the list).
- **Cost: $0.**

#### Review of 4.2 part 1 (reviewer, 2026-12-20): ✅ B1 and B2 signed off as the 4.2 baseline; commit held for 1 blocker, checked first
| Finding (reviewer) | Checked | Resolution |
|---|---|---|
| 🔴 `rescore()` drops each question's `degraded` entries, so a report with a verifier fallback would re-score as `degraded_runs: 0` with an empty node breakdown | ✅ The re-score records had no `degraded` field and `summarize()` reads `r.get("degraded")`; a verifier fallback leaves the question `answered`. Also checked: the re-score drops the LLM calls too, but then the summary has no `llm` or `writer_gate` at all (not a false 0) | `rescore()` carries `degraded` through from the source (v1 files: none). The re-score test now includes an answered question with a verifier fallback: `degraded_runs` 1 and `{"verifier/fallback": 1}` under both rules, the entry kept on the record. With the fix taken out, 1 test fails. **Tests: 878 pass** |
| Nitpick: the changelog says `--citation-rule` is refused without `--rescore`, but an explicit `listed` is accepted | ✅ The check is `!= "listed"` | Wording: `--citation-rule inline` requires `--rescore` |

- **Baseline figures confirmed by the reviewer:** B1 0.9333 / 0.3387, B2 0.9000 / 0.2968 (recall all / precision citing); 4 listed-only IDs dropped from B1's Q059 and 11 from B2's Q005; no gold hit lost; B2's grouped citations counted.
- **The two re-score files regenerated with the fix:** summaries identical to the first files; each record differs only by an empty `degraded` field (B1 and B2 had 0 fallbacks).
- **Re-review (reviewer, 2026-12-20): ✅ 4.2 part 1 signed off**, no blockers or nitpicks left; the 20 saved fallback lists match their source reports and the baseline figures are unchanged.
- **Decisions for part 2 (reviewer):** live runs keep scoring the `listed` citations; the 4.2 citation gates apply to the free `--rescore --citation-rule inline` of each run, the same rule as B1 and B2. The synthesizer's grouped-citation handling is fixed within 4.2, as its own offline diff reviewed before the prompt change: extraction and removal must both handle every ID in a group, so an unsupported ID is removed and the supported ones in the same bracket stay.

- **4.2 part 1 committed as `1a4b148`.**

#### Step 4 (4.2), part 2a: grouped citations in the synthesizer (offline, $0; for review before the prompt change)
**Checked first:** three synthesizer paths read one ID per bracket. Extraction (line 229) missed the IDs of a group. Removal of IDs not in the evidence (line 253) left an unsupported ID in a group in the text. **Also found:** the missing-bracket repair (line 224, "Case B") fired on a space before a comma, turning `[A , B]` into `[A] , B]` and orphaning B.

| Item | Change |
|---|---|
| One reader | New [citations.py](src/agents/citations.py): `cited_ids(text)` (every ID in square brackets, one or several per bracket, version dropped) and `remove_ids(text, ids)`, which removes each given ID on its own and never another (`cited_ids(result)` = `cited_ids(text)` minus `ids`): items are split on `,` `;` `&` and the word "and", an item holding a removed ID loses only that ID (`[A/X]` → `[A]`), the items left are joined by ", " (`[A, B and X]` → `[A, B]`); a bracket left with no ID is removed whole; a bracket citing none of them is left byte for byte. The eval's `inline_citations()` now calls `cited_ids()`, so the writer and the scorer read citations the same way |
| Synthesizer | [synthesizer.py](src/agents/synthesizer.py): extraction uses `cited_ids()`, removal uses `remove_ids()`; the missing-bracket repair fires only on an unclosed bracket, one with no `]` before the next `[` or the end (`(?=[^\[\]]*(?:\[|$))`), so closed groups such as `[A , B]` and `[A and B]` stay whole. Nothing else in the cleanup changed |

- **Tests: 889 pass** (878 + 11 in [test_agent_reliability.py](tests/test_agent_reliability.py)): `remove_ids` on groups (`,` and `;`), a bracket left empty, ID plus text, a versioned ID, untouched brackets byte for byte, bare IDs; the eval and the synthesizer give the same IDs; the synthesizer derives grouped IDs with no list and adds group-only IDs to a list; removes an unsupported ID from a group and keeps the rest; leaves a spaced group whole while still repairing a missing bracket. **The tests catch each weakness put back:** extraction one ID per bracket, 2 fail; removal one ID per bracket, 1; removal dropping the whole group, 4; the old repair, 1.
- **Real outputs unchanged:** every readable synthesizer reply in the cache (27: Run 1, A1, A2, B1 and the probe; 2 with grouped citations) through the old (HEAD) and the new cleanup with its question's retrieved papers: **27 of 27 identical** (answer and citations). B2's replies are not in the cache, but its report shows no ID in the text missing from its list, so no grouped unsupported ID; the new code leaves it as it was. B1 and B2's inline re-scores, run again with the shared reader: identical to the committed files.
- **Tooling caveat (cache, not code; reviewer-confirmed, no change):** a free strict replay of B1 stopped unpaid at Q054 (exit 6, verifier miss; Q059 replayed in full). The 4.3 probe stored Q054's and Q013's writer replies at 04:20 with the request B1 later sent (budget 4,000, reasoning `none`), and the cache keeps the first reply per request (`INSERT OR IGNORE`), so it holds 8 of B1's 10 writer replies; both the old and the new cleanup give the probe's Q054 reply 16 citations (B1's own: 15). So a strict replay of B1 can't pass whatever the code; B1 itself stands (its writer ran live).
- **Found, not changed (Stage C, 4.7):** the verifier picks the sentences to check with the same one-ID-per-bracket pattern ([verifier.py:99](src/agents/verifier.py#L99)), so a sentence cited only by a group is never checked.
- **Cost: $0** (the replay used an invalid OpenRouter key as well as replay mode).

#### Review of 4.2 part 2a (reviewer, 2026-12-20): not signed off; 2 blockers, each checked first
| Finding (reviewer) | Checked | Resolution |
|---|---|---|
| 🔴 Removal can delete a supported citation: in `[A, B and X]` with only X unsupported, the whole "B and X" item went, so the answer lost B while the returned list still credited B | ✅ Reproduced: answer `Shown [A].`, returned `[A, B]`. Items were split on `,` and `;` only, and an item holding a removed ID was dropped whole | `remove_ids()` removes IDs one at a time: items also split on `&` and "and"; an item holding a removed ID loses only that ID (and the joiner it leaves). Tests: `[A, B and X]`, `[X and A]`, `[A & X]`, `[A/X]`; a rule test over 12 group shapes that removal never takes an ID it wasn't given; through the writer, `[A, B and X]` gives `Shown [A, B].`, returned `[A, B]`, text and list equal |
| 🔴 The repair still split a closed group: `[A and B]` became `[A] and B]`, orphaning B | ✅ Reproduced: answer `[A] and B].`, returned `[A]`. The round-1 lookahead only excluded `,` and `;` | The repair fires only on an unclosed bracket (no `]` before the next `[` or the end). Tests: a spaced group and an "and" group each left whole while a missing bracket in the same answer is repaired, a missing bracket before a closed group, and one at the end of the answer |

- **Tests: 909 pass** (889 + 20). **The tests catch each weakness put back:** an item with a removed ID dropped whole (round 1), 4 fail; "and" not a separator, 3; the round-1 repair, 2; the original repair, 3.
- **Real outputs still unchanged:** all 27 readable cached writer replies, old (HEAD) and new cleanup: 27 of 27 identical; B1 and B2's inline re-scores identical to the committed files.
- **Decided (reviewer):** the verifier's one-ID-per-bracket claim picking stays for 4.7, so the prompt comparison runs with the same verifier; the cache collision is a tooling caveat only, and B1's saved live report stays the baseline. Commit scope agreed once the fixes are reviewed.

**Re-review (reviewer, 2026-12-20): ✅ 4.2 part 2a signed off**, both blockers resolved; the saved eval reports are unchanged in git. One non-blocking nitpick, checked first:
| Finding (reviewer) | Checked | Resolution |
|---|---|---|
| Removing X from `[A or X]` leaves `[A or]`: the IDs are right, but a reader sees a dangling "or" | ✅ Reproduced: `[2401.00001 or]` | "or" joins items too (`_SEPARATORS`), so `[A or X]` → `[A]`. Test added; with "or" taken out again, 1 fails. **Tests: 910 pass** |

- **4.2 part 2a committed as `ea05f1e`.**

#### Step 4 (4.2), part 2b: the new synthesizer prompt (drafted offline, $0; for review, then the paid runs need approval)
**Checked first:** the old prompt's rules 2–4 ("Cite EVERY paper that appears in the retrieved chunks — you MUST cite every arxiv_id shown", "write at least one sentence about" every retrieved paper, "describe its findings positively and confidently") and its FORBIDDEN list (7 phrases admitting gaps) are what the plan's 4.2 names. The writer sees up to 6 excerpts per sub-question, 20 in all, so "cite every paper" means citing 8–9 papers for 2.6 gold. **Also found:** `evidence_gaps` reaches `run_agent`'s result (4.4) but not the user: the API's `done` event left it out.

| Item | Change |
|---|---|
| Prompt | [synthesizer.py](src/agents/synthesizer.py) `SYSTEM_PROMPT` rewritten: every factual claim must carry an inline citation to a paper whose excerpt supports it, and a claim no excerpt supports is left out (only sentences stating no finding, such as the gap sentence, go uncited; added after review); cite a paper only where its excerpt directly supports the claim; don't cite a paper just because it was retrieved ("a few papers that clearly answer the question are better than many that touch on it"); build the answer around the papers that most directly answer the question; cite only IDs shown, never from memory; state only what the excerpts say, no stronger than they do; where the excerpts don't cover part of the question, say so in one short uncited sentence; concise prose, don't summarize every excerpt. **Each ID in its own brackets**, because the verifier still checks only sentences cited that way (kept for 4.7). The reply format (JSON with `answer` and `citations`) and the stricter retry message are unchanged, so the 4.3 checks work as before. **No numeric citation target**, so the prompt isn't tuned to dev10's 2.6 gold papers |
| Gaps shown (own commit within 4.2) | [app.py](app.py): the `done` event carries `evidence_gaps`; [App.jsx](frontend/src/App.jsx): a non-empty `evidence_gaps` is shown under the answer once streaming ends (added after review) |

- **Tests: 912 pass** (910 + 2): the prompt no longer holds the cite-everything, "positively and confidently" and forbidden-phrase rules, does hold the cite-only-supporting, gap and one-ID-per-bracket rules, and keeps the reply format; the API's `done` event carries the gaps. With the old prompt put back, 1 fails; with the gaps left out of `done`, 1.
- **The replay stopped at the expected miss:** the writer prompt changed, and a free strict replay (invalid key too) stopped unpaid at Q059's first synthesizer call, after its five upstream calls (decomposer, 3 critic, reformulator) hit the cache. The upstream nodes' requests don't contain the writer prompt, so the paid runs can be compared with Run 1 as in 4.3 (`--expect-evidence`, 60 replayed upstream calls). The verifier's requests will change too: they hold the claims of the new answer.

**Proposed paid runs (2; about $0.04–0.05; approval needed):** each `python -m eval.agent_eval --index v2 --gold dev10 --paid --trace none --llm-cache data/cache/llm_cache.sqlite --llm-cache-read decomposer,critic,reformulator --expect-evidence eval/results/agent_v2_dev10_20261220T010455Z_b809f8.json --synth-reasoning none` (pinned: `PAPERPILOT_SYNTH_REASONING` could override the config default), then the free `--rescore REPORT --citation-rule inline`. **Gates, fixed before the runs:** a run counts only if `comparability.comparable`; the prompt passes only if, in both runs, `writer_gate.passed` (0 failures, every live writer reply `stop`, as in 4.3) and, on the inline re-score, precision on citing answers ≥ 0.50 and recall over all questions ≥ 0.80. Compared with B1 / B2 (0.339 / 0.297 and 0.933 / 0.900). If the prompt raises precision but misses a gate, nothing is kept by default; the next draft comes back for review.

#### Review of the 4.2 part 2b draft (reviewer, 2026-12-20): not signed off; 1 blocker, 1 requirement, 1 nitpick, each checked first
| Finding (reviewer) | Checked | Resolution |
|---|---|---|
| 🔴 Factual claims can go uncited: the draft says when a paper may be cited but dropped the rule to cite each factual claim, and the verifier skips uncited sentences | ✅ The old rule 1 ("Every factual claim MUST be cited inline") was gone; the verifier's `_extract_claims` keeps only sentences with a citation | New rule 1: every factual claim must have an inline citation to a supporting paper; a claim no excerpt supports is left out; only sentences stating no finding (the gap sentence) go uncited. Test extended; with the rule removed, it fails. One ID per bracket and no numeric target kept (approved) |
| Evidence gaps: a separate commit within 4.2, and render them; the frontend stores the `done` payload but never shows the field | ✅ [App.jsx](frontend/src/App.jsx) keeps `doneData` and shows only citation count, question type and sub-questions | Under the answer, once streaming ends, a non-empty `evidence_gaps` is shown (⚠ and the text). The frontend has no test runner: checked with its own lint (unchanged: 1 error before and after, the existing empty `catch` at line 201, not touched) and a build to the scratchpad (succeeds; the bundle reads `evidence_gaps`); not seen in a browser. Committed apart from the prompt |
| Nitpick: say the writer prompt changed and the replay stopped at the expected miss; verifier requests can change too | ✅ The verifier's request carries the answer's claims | Wording above corrected |
| Run plan approved with `--synth-reasoning none` pinned (the environment can override the config) | ✅ `synthesizer_reasoning()` reads `PAPERPILOT_SYNTH_REASONING` first | Pinned in the command above |

- **Tests: 912 pass.**

**Re-review (reviewer, 2026-12-20): ✅ 4.2 part 2b signed off for evaluation; the gaps change approved for its own commit.** One nitpick, checked first: the plan row still said only the writer's requests change (✅ it did); aligned with the changelog.
- **Gaps change committed as `7b66ac3`** (app.py, App.jsx and the API test only; the staged files, still with the old prompt, pass the 155 agent tests on their own). The prompt and its test stay uncommitted until the runs are measured.

#### Step 4 (4.2), part 2b: run 1 of the reviewed prompt (approved; $0.0116): ❌ recall gate missed, run 2 not made
Command as agreed (`--synth-reasoning none` pinned). Report `agent_v2_dev10_20261220T210502Z_921fb9.json`; inline re-score `agent_v2_dev10_20261220T210502Z_921fb9_rescore_inline.json`.

| Check | Result | Gate |
|---|---|---|
| Comparable with Run 1 | ✅ 10/10 questions in order, Run 1's writer evidence 10/10, 60/60 replayed calls hit | required |
| Writer gate | ✅ passed: 10/10 writer replies `stop` first try, 0 reasoning tokens, max completion tokens 328, 0 failures, 0 errors, 0 degraded | required |
| Inline precision (citing answers) | **0.733** (B1 0.339, B2 0.297) | ≥ 0.50 ✅ |
| Inline recall (all questions) | **0.533** (B1 0.933, B2 0.900) | ≥ 0.80 ❌ |
| Papers cited per answer | 2.3 (B1 8.4; gold 2.6); 0 listed IDs missing from the text | |

- **The prompt fails** (the gates must hold in both runs), so **run 2 was not made**, saving its cost; nothing is kept, as agreed. The prompt and its test stay uncommitted.
- **Diagnosis (same evidence as B1, so only the writer differs):** the writer was shown 25 of the 26 gold papers in both runs; B1 cited 24 of them, this run 14. Answers shrank from 254–466 words to 70–185, and 9 of 10 answers now say a part of the question is not covered (10 such sentences; B1: 0), several where B1 cited the gold paper for that part (Q085: "The retrieved papers do not address how interpretable alignment can be applied to control formality features", while B1 cited both gold papers; Q013 and Q030 alike). Every question has at least one sub-question the critic marked INSUFFICIENT (the critic sees 2 × 500 characters per sub-question, plan 4.5), and the writer appears to take those marks as gaps. Rules 3, 4 and 9 ("a few papers … are better than many", "mention another paper only if …", "concise … do not summarize every excerpt") push the same way.
- **Not the cause:** uncited claims. Sentences with no citation that aren't gap sentences: 4 of 41 here (1 of them a gap sentence the rough count missed), against 19 of 117 (B1) and 20 of 129 (B2). Uncited factual sentences were less frequent, but not gone: the other 3 are uncited factual openers (Q059, Q054, and Q085's definition of interpretable alignment), so draft 2 keeps the per-claim rule.
- **Cost:** $0.0116 (ledger). Phase 4 so far: about $0.237.

**Review of run 1 (reviewer, 2026-12-20): ❌ draft 1 rejected, run 2 skipped rightly; draft 2 direction approved with one refinement.** Each claim checked first:

| Finding (reviewer) | Checked | Resolution |
|---|---|---|
| Recall blocker: comparable, writer gate passed, precision 0.733 but recall 0.533 < 0.80; 25 of 26 gold matches shown, B1 cited 24, draft 1 cited 14 | ✅ Same figures in the report and the inline re-score | Draft 1 not kept; draft 2 written offline |
| Refinement: for partial support, answer the supported part with citations and name the specific gap. Q085: the excerpts support a formality-control finding; the link to interpretable alignment needs evidence | ✅ Q085's INSUFFICIENT sub-question shows 2311.13475 twice; one excerpt reports multilingual models outperforming bilingual ones in formality control (English→Hindi). Nothing shown links that to interpretable alignment. Draft 1 said only "do not address" | Rule 8 of draft 2 (below) |
| Nitpick: "the restored claim rule holds" overstates; Q085 opens with an uncited definition | ✅ Recount: 3 uncited factual openers (Q059, Q054, Q085) | Wording above corrected; draft 2 keeps the per-claim rule and adds "This includes definitions and background statements" |

#### Step 4 (4.2), part 2b: draft 2 of the writer prompt (offline; for review before any paid run)
Only `SYSTEM_PROMPT` changes, so the evidence, its SUFFICIENT / INSUFFICIENT labels and the user message stay exactly as in Run 1 and the comparability check still applies.

| Draft 1 | Draft 2 |
|---|---|
| Job: answer "citing only the papers that support what you say" | Answer **every part** of the question, "citing each paper whose excerpt supports what you say" |
| Marks described as "by an earlier evidence check" | The marks "come from a quick earlier check of a small sample of the excerpts, so treat them as preliminary: read the excerpts yourself for every sub-question, including those marked INSUFFICIENT" |
| Rule 1: every factual claim cited | Kept, plus "This includes definitions and background statements" |
| Rule 3: "… A few papers that clearly answer the question are better than many that touch on it." | "Do not cite a paper just because it was retrieved. If a paper's excerpts do not bear on the question, leave that paper out." (the "few papers" cue dropped) |
| Rule 4: "Build the answer around the papers that most directly answer … Mention another paper only if …" | "Cite every paper whose excerpt supports something you say, including papers listed under a sub-question marked INSUFFICIENT." |
| Rules 6–7: excerpts only; no stronger than the papers | Rule 6 new: "Answer every part of the question. For each part, check all the excerpts, under every sub-question, for findings that bear on it." Rule 7: old 6 and 7 merged, same content |
| Rule 8: "If the excerpts do not cover part of the question, say so plainly … 'The retrieved papers do not address X.'" | "If the excerpts support only part of a sub-question, answer the supported part with citations, then name the specific missing link in one short sentence, e.g. 'The retrieved papers do not show how X is used for Y.' Say that a part is not covered only if no excerpt bears on it." Still uncited, no outside knowledge |
| Rule 9: "clear, concise academic prose … do not summarize every excerpt" | "Write academic prose, not bullet points." |

Unchanged: one ID per bracket, only IDs shown, nothing from memory, no numeric target, the JSON format.

- **Test:** `test_the_writer_prompt_cites_only_supporting_papers_and_allows_gaps` also checks that draft 1's four cues are absent and each new rule is present. **Mutation check (in memory): 16 of 16 caught**: 11 rules removed one at a time, the four draft 1 cues re-added, "Cite EVERY paper" re-added.
- **Suite:** 912 passed. Both files are CRLF with no BOM.
- **Run plan (unchanged):** two paid runs (about $0.012–0.02 each), each separately approved, with the same command as run 1 (`--synth-reasoning none` pinned). Each must be comparable, pass `writer_gate.passed`, and reach inline precision ≥ 0.50 (citing answers) and recall ≥ 0.80 (all questions). If a gate is missed, nothing is kept and the next draft comes back for review.

**Re-review (reviewer, 2026-12-20): ✅ draft 2 signed off for evaluation, no blockers.** One nitpick, checked first: the prompt comment said the cues and the critic marks "cut recall"; draft 1 changed both together, so the run shows the omissions but cannot isolate their causes (✅ true: one run, both changes). The comment now calls them "likely contributors … not isolated" (comment only; the prompt text sent to the model is unchanged). The diagnosis above already says "appears" and "push the same way"; read it the same way.

#### Step 4 (4.2), part 2b: run 1 of draft 2 (approved; $0.0179): ❌ both gates missed, run 2 not made
Same command as draft 1's run (`--synth-reasoning none` pinned). Report `agent_v2_dev10_20261220T231326Z_626087.json`; inline re-score `agent_v2_dev10_20261220T231326Z_626087_rescore_inline.json` (free, with an invalid API key as a safeguard).

| Check | B1 (old prompt) | Draft 1 | **Draft 2** | Gate |
|---|---|---|---|---|
| Comparable with Run 1 | ✅ | ✅ | ✅ 10/10 in order, same writer evidence 10/10, 60/60 replayed calls hit | required |
| Writer gate | ✅ | ✅ | ✅ 10/10 live `stop`, 0 reasoning tokens, max completion tokens 606, 0 failures / errors / degraded | required |
| Inline precision (citing answers) | 0.339 | 0.733 | **0.417** | ≥ 0.50 ❌ |
| Inline recall (all questions) | 0.933 | 0.533 | **0.750** | ≥ 0.80 ❌ |
| Papers cited per answer (gold 2.6) | 8.4 | 2.3 | 6.0 | |
| Gold matches cited (of 25 shown) | 24 | 14 | 20 | |
| Answer length (words) | 254–466 | 70–185 | 122–341 | |

Listed and inline citations agree (0 differences).

- **Draft 2 fails** (both gates), so **run 2 was not made**; nothing is kept, as agreed.
- **Diagnosis (free, same evidence in all three runs; corrected after review):** draft 2 kept all 23 of draft 1's citations and added 37: 6 gold and 31 non-gold. Gold hits improved on 5 questions (Q054, Q013, Q005, Q075, Q081); Q059 stayed at 2 of 3. **Q085**, the reviewer's example, is still 0 of 2: the writer cited three papers, 1409.0473, AttentionViz (2305.03210) and a human-values paper (2404.10636), and again said the papers "do not show how interpretable alignment is applied to control formality features", although the formality paper 2311.13475 is in its evidence. As the drafts cited more papers, recall rose and precision fell (2.3 papers per answer: 0.533 / 0.733; 6.0: 0.750 / 0.417; old prompt 8.4: 0.933 / 0.339); three runs show what happened, not a fixed precision–recall curve. Gap sentences: 8 answers (draft 1: 10, with the same wider pattern that now counts "do not show"). Uncited non-gap sentences: 16 of 91, a rough over-count (it includes gap sentences worded "do not identify" or "do not explicitly compare"); factual openers are still uncited in Q059, Q054, Q067, Q081 and Q085, despite "This includes definitions and background statements".
- **Options put to the reviewer:** (a) one more draft aimed at relevance, not quantity (risk of fitting the 10 dev questions); (b) stop 2b, keep the committed prompt and move the relevance problem to Stage C; (c) revisit the gates.
- **Cost:** $0.0179 (ledger, $0.017887). Phase 4 so far: about $0.255.

**Review of draft 2's run (reviewer, 2026-12-20): ❌ draft 2 rejected; option (b) chosen; gates kept fixed.** Each claim checked first:

| Finding (reviewer) | Checked | Resolution |
|---|---|---|
| Comparable, writer gate passed, $0.017887; inline precision 0.4167 and recall 0.7500, below both gates; skipping run 2 right | ✅ Report and inline re-score | Draft 2 rejected |
| Diagnosis wrong: draft 2 kept all 23 draft 1 matches and added 37 in all (6 gold, 31 non-gold), not "37 more non-gold"; gold improved on 5 questions, Q059 stayed 2 of 3; Q085 cited three papers incl. 1409.0473 | ✅ Recount per question (scratchpad `d1_vs_d2.py`): 23 kept, 0 dropped, 37 added (6 gold, 31 non-gold); 5 questions improved; Q085 cites 1409.0473, 2305.03210, 2404.10636 | Diagnosis above corrected |
| The runs show what happened as the drafts cited more, not a fixed precision–recall curve | ✅ Three runs on 10 questions | Wording above corrected (also in the plan row) |
| Restore the experimental prompt and its test to the committed versions; archive the four reports with the corrected records | ✅ The two files differed from `7b66ac3` only by the experiment (patch copy kept in the scratchpad) | Restored with `git checkout HEAD --`; 911 tests pass (the experimental prompt test is gone). The four reports (draft 1 and 2, each with its inline re-score) are kept in `eval/results/` |
| Use Q085 as an evidence-selection case for 4.5 and review citation support in 4.7 | ✅ | Added to the plan's 4.5 and 4.7 sections, with the verifier's one-ID-per-bracket claim picking ([verifier.py:99](src/agents/verifier.py#L99)) |

- **4.2 part 2b closed as measured and rejected** (closure approved; committed as `84d02c1`). The committed writer prompt stays (the pre-4.2 prompt: it cites every retrieved paper; B1 / B2 inline 0.339 / 0.297 precision, 0.933 / 0.900 recall). Kept from 4.2: the inline scoring rule (part 1), grouped-citation reading and removal (part 2a) and the gaps shown to the user (`7b66ac3`).

#### Step 5: one fully fresh Stage B dev run (approved; $0.0646): ✅ all checks passed
Every node live, nothing read from any cache; replies saved to a new, separate cache, `data/cache/llm_cache_step5.sqlite` (git-ignored), so Stage C can replay this run for free. Run 1's cache untouched. Command: `python -m eval.agent_eval --index v2 --gold dev10 --paid --trace none --synth-reasoning none --llm-cache-write data/cache/llm_cache_step5.sqlite`. Report `agent_v2_dev10_20261220T233901Z_10e1e1.json`; inline re-score `agent_v2_dev10_20261220T233901Z_10e1e1_rescore_inline.json` (free). Checks proposed before the run (the plan had fixed none for step 5) and approved with it.

| Check | Step 5 | Before Stage B (fresh Run 1 / Run 2) | Must be |
|---|---|---|---|
| Answered | **10/10**, 0 synthesis failures, 0 agent errors | 6/10 / 9/10 | 10/10, 0 / 0 ✅ |
| Writer gate | **passed**: 10/10 live writer replies `stop` first try, 0 `length`, 0 errors, 0 cached, 0 reasoning tokens, max completion tokens 874 | failed both | passed ✅ |
| Degraded runs | **0** | not tracked | 0 ✅ |
| Inline precision (citing answers) | 0.345 | | recorded (B1 / B2 0.339 / 0.297) |
| Inline recall (all questions) | 0.917 | | recorded (B1 / B2 0.933 / 0.900) |
| Papers cited per answer (inline; gold 2.6) | 9.8 | | recorded |

- **Calls:** 80, all to OpenRouter, every `finish_reason` `stop` (decomposer 10, critic 30, reformulator 20, synthesizer 10, verifier 10); 0 surfaced errors. Every question used 2 iterations (4.5). Verifier: 9 `needs_revision`, 1 `passed`.
- **Listed but not in the text:** 8, all in one answer (Q039), the same pattern as B1 (4, Q059) and B2 (11, Q005); the inline rule does not credit them.
- **What it shows:** with every node live, the Stage B writer (4.1, 4.4, 4.3; 4.2 parts 1 and 2a; the gaps) answers all 10 questions without a failure or a cut-off reply. Citation precision and recall were similar to B1 / B2 (the prompt is unchanged). The comparison is descriptive only: the writer's ordered evidence differed from Run 1's on all 10 questions (the set of papers shown, too), since every node ran live; over-citing (9.8 papers per answer for 2.6 gold) is left to Stage C (4.5, 4.7).
- **Cost:** $0.0646 (ledger, $0.064559). Phase 4 so far: about $0.320.

**Review of step 5 (reviewer, 2026-12-20): ✅ step 5 and Stage B signed off, no blockers; the local commit approved.** The reviewer verified 10/10 answers, the writer gate, 0 degraded runs, 80 live calls with 0 cache hits, all 80 request keys in the step 5 cache, $0.064559, and the inline 0.3452 / 0.9167 without Q039's 8 listed-only citations. One nitpick, checked first: call the citation metrics similar to B1 / B2, since the fresh run's ordered writer evidence differed on all 10 questions (✅ 0 of 10 the same, and 0 of 10 with the same set of papers). Wording above corrected.

#### Open
- Stage C: 4.5 + 4.6 (critic evidence and stop rule; re-retrieve only what failed; Q085 as a case), 4.7 (verifier), Checkpoint 4.

### Stage A: measure (4.0; 4.8 compile-once and docstring), ✅ signed off (2026-12-20); committed as `26171d0`

#### What changed
| Item | Change |
|---|---|
| LLM client | [llm_client.py](src/agents/llm_client.py): `get_llm()` returns a `TracedLLM` with the same `.invoke(messages)`. Per call: one `llm.call` span (node, model, attempt on the node's client, temperature, `max_tokens`, `extra_body`, request key, cache status; from the response `finish_reason`, prompt / completion / reasoning tokens, cost; an error event and ERROR status when the call raises), and one record in the usage ledger (`track_usage()`). Prompt and answer text only with `capture_content()`. New optional `extra_body` argument (for 4.3's reasoning setting). Docstring corrected (4.8): V3 for four nodes, V4 Flash for the synthesizer |
| Response cache | Off unless `set_llm_cache(path)` (the eval's `--llm-cache`); nothing turns it on from the environment, so the API and checkpoint runs never use it. One SQLite file; key = SHA-256 of the canonical request: endpoint, model, every generation setting and every message's role and text. The same settings dict builds the real request. Only completed responses are stored, as received (`finish_reason` included); a call that raises stores nothing. Hits are labelled `hit`, cost 0, with the original cost as `cost_saved`. `data/cache/` is git-ignored (it holds prompts) |
| Synthesizer evidence | [synthesizer.py](src/agents/synthesizer.py): the selection (`_select_synthesis_evidence`) is split from the text (`_render_synthesis_evidence`), so the record and the prompt come from the same data: per sub-question, its status and the chunks sent (chunk ID, paper, title, year, section, the excerpt exactly as sent, whether it was cut). Recorded even when synthesis fails. New `synthesis_status` (`ok` / `failed` / `no_evidence`) and `synthesis_error`, declared in [state.py](src/agents/state.py) (undeclared keys are dropped by LangGraph). The prompt text is unchanged |
| Graph | [graph.py](src/agents/graph.py): one `agent.<node>` span per node under one `agent.run` span per question (run ID, iterations, synthesis and verification status, citation count; the query only with content capture). Compiled once per process (4.8). `run_agent(..., run_id=None)` also returns `evidence.retrieved` (every chunk per sub-question, with text), `evidence.synthesizer`, `synthesis_status` / `synthesis_error`; a graph exception gives `synthesis_status: "not_run"` and `error` |
| Agent eval | [agent_eval.py](eval/agent_eval.py) rewritten as a CLI (importing it no longer runs anything). `--index` sets the index; the corpus comes from that index's database (not `config.DB_PATH`). Gold sets through the retrieval eval's normalizer (fixes the `type`/`required_hops` mismatch). **No LLM call without `--paid`**: without it, a dry run prints the question count and an estimate (exit 5). Per question: outcome (answered / synthesis_failed / no_evidence / agent_error), verifier verdict kept apart, citation precision and recall, the synthesizer's evidence exactly, retrieved chunk IDs (texts resolve in the database; about 19 KB per question), LLM usage (calls, provider calls, cache hits, errors, cost, tokens, `finish_reason` per node). Averages over **all** questions count a question citing nothing as 0. With tracing on, each question's spans are checked (one `agent.run`, nodes under it, every `llm.call` under a node, as many `llm.call` spans as ledger calls; exit 3 otherwise). Reports never overwrite and are refused in `eval/baseline_v1/`; progress goes to a `.partial.jsonl` beside the report until it is published. `--rescore FILE` scores an old results file with the new metrics, free |
| Dev set | [dev_set_phase4.json](eval/dev_set_phase4.json): 10 questions from the 100, 2 per type, one that failed synthesis in the frozen v1 run and one that didn't, per type. Q059 and Q067 (failed twice in Experiment 2) are fixed; the other slots are seeded random choices (seed 4, `build_dev_set`). Q059, Q054 (aggregation), Q013, Q005 (bridge), Q067, Q075 (causal), Q039, Q030 (comparison), Q081, Q085 (definition); 5 medium / 5 hard. The file records the 100's SHA-256 and is refused if the 100 change |

#### Review of the Stage A plan (reviewer, 2026-12-19), each requirement checked first
| Finding (reviewer) | Checked | Resolution |
|---|---|---|
| Capture the evidence the writer actually saw; the synthesizer filters and cuts chunks | ✅ Only hybrid chunks, ≤6 per sub-question, ≤20 in all, each cut to 800 chars (+ "...") | Selection split from rendering; the record is saved even on failure. Tests: the prompt equals the pre-4.0 code's on a world that hits every limit; every recorded block appears in the prompt verbatim |
| Errors dropped from averages would inflate recall; reproduce 0.253 and 0.195; keep synthesis errors apart from verdicts | ✅ The old eval averaged over non-errors only. On the frozen run, recall over answered questions only would read **0.814** instead of 0.627 | `_all` averages count failures as 0; outcome and verdict reported separately. `--rescore` of the frozen run: precision **0.253** (77 citing answers) / **0.195** (all 100), recall **0.627**, 23 synthesis failures; the verifier had called all 23 failures `needs_revision` |
| Key the cache on the full request; a changed budget or reasoning setting must miss; label hits; never cache errors or fallbacks | ✅ LangChain's own key includes `max_tokens` and `extra_body`, but only settings changed from their defaults, and has no hit label | Own key (above). Tests: model, `max_tokens`, temperature, reasoning setting, message text, role and system prompt each miss; a 429 stores nothing and the next identical call goes to the provider; hits labelled with cost 0. Node fallbacks never pass through the client |
| Agree numerical Checkpoint 4 thresholds before Stage B tuning | Noted | Proposed with the "before" numbers, to be agreed before Stage B |

#### Evidence
- **Tests: 798 pass** (756 + 42 in [test_agent_measurement.py](tests/test_agent_measurement.py)); no network, GPU or LLM: fake chat model, fake retriever, the real graph. They cover the cache (off by default, hits, every change misses, errors not cached, truncated responses replayed as received), spans (usage, content opt-in, one per node, LLM calls under their node, the reformulation loop), the evidence record, compile-once, a graph exception, outcome classification, the frozen re-score, the dev-set rule and the CLI (dry run calls nothing; a paid run with fakes writes evidence, cache labels and checked spans).
- **The tests catch each weakness put back** (throwaway plugin, no source edited): a cache key without the settings, 4 tests fail; failures dropped from averages, 2; the new state field undeclared, 2; the record keeping the uncut text, 3.
- **Real retrieval, fake LLM ($0; Pinecone reads only; an invalid OpenRouter key as a second safeguard):** `agent_eval --index v2 --gold dev10 --limit 2 --paid --trace none`: exit 0, no span problems. The report records `paperpilot-v2` (90,497 vectors), the v2 database, build `20261129T182956Z-5c1c91` and generation `20261128T231808Z-def548`; the synthesizer saw 6 excerpts (6.1–6.2k prompt chars). Dry run: 803 papers, 10 questions, about $0.07 at the probe rate. Script: `s40_fake_llm_real_retrieval.py` (session scratchpad).
- **Frozen-baseline note:** "7.8 papers cited per answer" (`eval/baseline_v1/README.md`) is the mean over all 100 questions; over the 77 citing answers it is 10.1.

#### Review round 1 (2026-12-19): paid runs held; 2 blockers + 1 nitpick, each checked first
| Finding (reviewer) | Checked | Resolution |
|---|---|---|
| 🔴 Run 1 can reuse replies even with an empty cache (the test shows question 2 reusing two of question 1's) | ✅ A read-write cache answers any later identical request in the same run: across questions, and within one question (a critic prompt repeated after a re-retrieval that finds the same chunks) | Write-only mode: `--llm-cache-write PATH` stores every reply and never reads (calls labelled `write`). Plan: Run 1 write-only, Run 2 cache off; both must show 0 hits. Tests: two identical calls in write-only mode are both paid, 1 entry stored, a later read-write run hits it; a CLI Run 1 / Run 2 pair shows 0 hits each, a later development run 8; the two cache options are exclusive |
| 🔴 A blank answer can count as answered and earn citation credit | ✅ Reproduced: `"[7] [12, 13]"` cleans to `""` while the JSON's `2401.00001` survives as a verified citation, status `ok` | The synthesizer labels an answer emptied by cleanup `failed` ("answer empty after citation cleanup"); its flow is unchanged (no extra retry), so the baseline still measures today's agent. The eval classifies any blank answer as `synthesis_failed` whatever its status, and only answered questions earn citation credit (the list that came back is kept as `returned_citations`). Tests: the cleanup case end to end (recall 0, precision none, no citing answer); blank answers with and without a status. The frozen re-score is unchanged (0.627 / 0.195 / 0.253): v1's failures cited nothing |
| 🟡 The SDK retries 429s internally, unseen | ✅ `ChatOpenAI.max_retries` is unset, so the OpenAI client's default of **2** applies | Kept for the baseline. The ledger reports `surfaced_errors` and `surfaced_429`; the report records `llm_sdk_max_retries` (2); the client's docstring says so. 4.1 takes retries over |

- **Thresholds frozen** in the plan (Checkpoint 4; reviewer-approved, before Stage B): synthesis failures 0 / 100, silent fallbacks 0, citation precision ≥ 0.40 (all 100 and citing answers), citation recall ≥ 0.60 (all 100), the planted fake claim caught and at least one `failed` verdict.
- **Tests: 806 pass** (798 + 8). The tests catch each weakness put back: write-only that still reads, 2 fail; blank answers trusted as answered, 1; failed answers keeping credit, 3; the synthesizer not labelling an emptied answer, 1.
- **Noted for Stage B (4.2), not changed:** a citation listed in the JSON but absent from the answer text still counts, as in v1.

#### The "before" runs (2026-12-20, approved; $0.138 in all)
Today's agent, unchanged, on v2 retrieval and the 10-question dev set, `--trace none`. Run 1 with `--llm-cache-write data/cache/llm_cache.sqlite` (a fresh file), Run 2 with the cache off. Reports: `eval/results/agent_v2_dev10_20261220T010455Z_b809f8.json` (Run 1), `agent_v2_dev10_20261220T011433Z_b4c077.json` (Run 2).
- **Checks:** both cover 10 / 10 questions with **0 cache hits** (Run 1: every call `write`, 85 stored, all before Run 2 began; Run 2: every call `off`); 0 span problems; 0 surfaced errors or 429s; no node other than the synthesizer made a second attempt, and no run fell back to a single sub-question, so no silent fallback happened.

| | Run 1 | Run 2 | v1 frozen (100 questions) |
|---|---|---|---|
| Synthesis failures | **4 / 10** | **1 / 10** | 23 / 100 |
| Citation recall, all questions | 0.567 | 0.867 | 0.627 |
| Citation recall, answered questions | 0.944 | 0.963 | 0.814 |
| Citation precision, all / citing answers | 0.233 / 0.389 | 0.277 / 0.308 | 0.195 / 0.253 |
| Papers cited per citing answer (gold 2.6) | 7.3 | 9.4 | 10.1 |
| Verifier, answered (passed / needs_revision / failed) | 3 / 3 / 0 | 7 / 2 / 0 | 28 / 49 / 0 |
| Runs using the maximum 2 iterations | 10 / 10 | 10 / 10 | 100 / 100 |
| Cost (per question) | $0.065 ($0.0065) | $0.073 ($0.0073) | about $0.007 (probe) |

- **Run-to-run variation is large on 10 questions.** The failures hit different questions (Run 1: Q059, Q054, Q013, Q039; Run 2: Q067), and they alone move recall over all questions by 0.30. The decomposer wrote identical sub-questions for only 1 of 10 questions. Recall on answered questions (0.94–0.96) and precision on citing answers (0.31–0.39) vary much less. Stage B dev runs can reuse Run 1's replies through the cache, but only for calls whose whole prompt is unchanged: a change upstream alters the prompts after it, so a node whose code is unchanged can still miss (e.g. a new synthesizer answer gives the verifier a new prompt). Reports now count cache use per node (`cache_by_node`), so a comparison shows which calls were replayed.
- **Synthesizer (confirms 4.3, plus one new detail):** 35 calls over both runs. All 15 that ended `stop` used 0 reasoning tokens. Of the 20 that hit `length` (800 tokens), 16 had spent 616–804 tokens reasoning, and **4 had used no reasoning but their answer alone exceeded 800 tokens**. So raising `max_tokens` is needed even with reasoning off.
- **Other baselines for Stage B/C:** every run used 2 iterations (4.5); the verifier never returned `failed` (4.7); the critic is the largest cost (30 calls, $0.038 of Run 1's $0.065, 58%).

#### Sign-off (reviewer, 2026-12-20): ✅ Stage A signed off; 1 non-blocking note + 1 nitpick, each checked first
| Finding (reviewer) | Checked | Resolution |
|---|---|---|
| The Stage B cache claim needs a qualifier: a change upstream can make an unchanged node miss; report hits and misses by node | ✅ The key holds the whole prompt, and later prompts carry earlier outputs (the verifier's holds the answer) | Wording above corrected. `cache_by_node` in every ledger summary and printed per run. Test: a changed synthesizer answer leaves the decomposer, critic and synthesizer as hits and makes the verifier miss |
| 🟡 The report's top-level `top_k_dense: 15` is the retriever default; the agent uses 30 (`agent_retrieval`) | ✅ `describe_run` reports the retriever's call defaults; the agent passes its own budgets (30 / 10 / 10 first, 30 / 10 / 15 retry) | Future agent reports move `top_k` / `top_k_dense` / `top_k_bm25` to `retriever_call_defaults_not_used_by_agent`; `agent_retrieval` stays the record of what was used. Test added. The two baseline reports are unchanged |
| Note: the 5 questions answered in both runs had identical recall; keep all-question recall as the checkpoint metric | ✅ Q005, Q075, Q030, Q081, Q085: equal recall in both runs | Kept: Checkpoint 4 uses recall over all 100 questions |

- **Tests: 808 pass** (806 + 2).
- **Phase 4 spend so far:** $0.138.

#### Open (Stage A)
- Still on `config.DB_PATH`: [ragas_eval.py](eval/ragas_eval.py), [generate_gold_questions.py](eval/generate_gold_questions.py) (plan 5.1).

### Plan addition (2026-12-17): MCP server pilot (4.9)
- **What changed (plan only):** new item 4.9, an MCP server built with FastMCP as a local pilot after Checkpoint 4: `search_papers`, `get_paper`, `corpus_stats` (free) and `ask_question` (paid, with a call limit). A budget row was added (~$0.05).
- **Why:** to let AI assistants use PaperPilot as a tool. It comes after Phase 4 so it exposes the fixed agent, not v1's.
- **Decisions:** Phase 5 runs exactly as planned. The pilot is a thin wrapper that changes no agent or retriever code; its dependencies go in a separate requirements file; local stdio only.

---

## Phase 3: Retrieval

**Status:** ✅ Done (2026-12-19). Checkpoint 3 passed; Stage C closed; Phase 4 is next. Three stages agreed (A measure, B fixes + Checkpoint 3, C improvements). **Stage A (3.0): ✅ done and signed off** (2026-12-18; review round 1: 4 of 4 findings confirmed and fixed); committed as `df7bcdc`. **Stage B:** diagnosis ✅ signed off; item 1 (3.1–3.4, D4) ✅ signed off (2026-12-19, after the review blocker was fixed), committed as `93e19cc`; reviewed 20-question key approved (gate 0.708 / 0.738); 3.9 built and measured (0.533 / 0.658 / 0.760, BM25 about 3.5x faster; snapshot `v2.1` restores and verifies); ✅ signed off (2026-12-19, after 1 blocker + 1 nitpick were fixed). **3.10** (equal-weight RRF, 30 dense / 10 BM25 parents; opt-in, approved after the Stage C diagnosis) measured live: 0.725 / 0.785; ✅ signed off (2026-12-19). **Checkpoint 3 passed** (retrieval). Agent rollout ✅ signed off (a separate diff, checked against the v2.1 artifacts). API fix ✅ signed off (the API reads the active index's database; checked with only v2.1 restored), committed as `363ca81`. **Default switch to v2** built as a separate change: restore prerequisite documented; smoke-tested with `PAPERPILOT_INDEX` unset (v2) and `v1`; checkpoint re-run unchanged (0.725 / 0.785); ✅ signed off after 1 blocker + 1 nitpick were fixed; committed as `138c227`. **Stage B ✅ done.** **Stage C (improvements), 🔄 in progress:** 3.5 (cross-encoder reranker on the fused pool) **measured offline, not kept**. bge-reranker-v2-m3 raised recall on the 100 to 0.832 (+0.047), but its scoring alone took 1,389 ms median on the GPU against the +150 ms limit. The v2 ranking is unchanged, and no code changed. 3.7 (metadata filters) moved to plan 4.10 / 6.4; 3.8 (re-chunking) skipped for now. 3.6 (citation-graph expansion) checked offline: it reaches very few of the missed papers; not pursued. **Stage C closed.**

### Stage C: improvements (3.5; 3.6–3.8 optional), ✅ closed (2026-12-19)

#### Decisions (Stage C)
- **3.5 not kept** (latency; below).
- **3.6 not pursued** (user, 2026-12-19): on the 100, citation links reach 9 of 60 missed papers, and 5 of those 9 were already in the shortlist, so 4 are newly reachable, against a median of 15 extra papers per question. The 0.820 upper bound assumes perfect ranking of every reachable miss.
- **3.7 moved** to plan 4.10 / 6.4 and **3.8 skipped for now**: both approved (2026-12-19).
- **Checkpoint 3 stays passed; Phase 3 is done; Phase 4 is next.**

#### Review of the Stage C close (2026-12-19), each point checked first
| Finding (reviewer) | Checked | Resolution |
|---|---|---|
| On the 100, 9 of 60 misses reachable, 5 of them already in the shortlist: 4 newly reachable for a median of 15 extra papers | ✅ `s36_results.json`: reachable 9, in pool 5, added median 15 | Stated in the 3.6 decision (plan and changelog) |
| The 0.820 assumes perfect ranking of every reachable miss | ✅ It counts every reachable gold paper as found | Stated beside the figure |
| 🟡 Say the benchmark has too few explicit filter questions to judge 3.7; the four year questions appear in both versions of the 20-question set | ✅ The same 4 IDs in the original and reviewed 20, none in the 100. Also found: their gold papers differ between the keys (original key: Q008's two gold papers are from 2025, outside the asked range) | Plan 3.7 and the 3.7 entry below reworded |

#### 3.6: citation-graph expansion, offline check (2026-12-19; not pursued)
**Question:** could adding the papers that a retrieved paper cites, or is cited by, recover the gold papers today's v2 default misses? Offline, $0: no Pinecone, no LLM, no project file changed. Uses the `a69df0` results, the 3.5 pool, [paper_references.json](data/raw/paper_references.json) and the v2 database.
- **The links:** 1,274 linked pairs among v2's 803 papers (1,276 one-way citations). The plan's 1,277 counts v1's 805 papers; the 2 withdrawn papers are not in v2. 551 papers have at least one link; the median paper has 1, and the most-linked has 272.

| | Original 20 | Reviewed 20 | 100 |
|---|---|---|---|
| Gold papers missed by the default | 20 | 13 | 60 |
| …1 citation step from any top-10 paper | 0 | 1 (a bridge question) | 9 (3 bridge, 3 comparison, 2 aggregation, 1 causal) |
| …1 step from the top 3 / top 1 | 0 / 0 | 1 / 1 | 2 / 1 |
| …of those, already in the 3.5 candidate pool | 0 | 0 | 5 |
| Papers the expansion adds per question (median / max) | 13 / 104 | 13 / 104 | 15 / 348 |
| Share of the added papers that are gold | 0% | 0.23% | 0.18% |
| Recall today → upper bound with every neighbour ranked perfectly | 0.575 → 0.575 | 0.725 → 0.750 | 0.785 → 0.820 |

- **Reading:** the citation links mostly don't connect the papers the search misses to the papers it finds. The few reachable misses would have to be picked out of about 14 extra papers per question, more than 99% of them wrong, and 5 of the 9 on the 100 were already in the pool (a ranking problem, as in 3.5, not a reach problem). The upper bound assumes perfect ranking, so the real gain would be smaller.
- **Decision (user, 2026-12-19): not pursued.** Of the 9 reachable misses on the 100, 5 were already in the pool, so only 4 are newly reachable. Script and results: `s36_check.py`, `s36_results.json` (session scratchpad).

#### 3.7: metadata filters, moved to plan 4.10 (agent) and 6.4 (interface) (user, 2026-12-19; approved)
- **Why:** it's a feature, not a retrieval-quality fix, and the current benchmark has too few explicit filter questions to judge it reliably. Only 4 questions name years (Q004, Q006, Q008, Q017). They appear in both versions of the 20-question set (the same text) and not in the 100, and their gold papers differ between the keys (original key: Q008's two gold papers are from 2025, outside the asked range). On the reviewed key, against the default's results and the gold papers' years, a filter that simply obeyed those years would likely help Q008 ("papers from 2023-2024": gold 2023 and 2024, but 6 of its 10 results are 2025 papers) and maybe Q006 ("from 2020 to 2024": 3 results outside the range). It would hurt Q004 ("proposed in 2023", gold 2020 and 2023) and Q017 ("early work in 2021-2022 … later research", gold 2021 and 2024).
- **Where it goes:** reading the question correctly is the agent's job (plan 4.10: the decomposer returns a filter only when the question clearly limits the papers; it uses LLM calls, so ask first, and it needs test questions with clear limits). A filter the user sets in the interface (plan 6.4) needs no guessing.
- **Corpus facts checked:** years 2014–2026, mostly 2020–2025; citation counts median 7, 90% at or below 104, max 228,510.

#### 3.8: re-chunking, skipped for now (user, 2026-12-19; approved)
- **Why:** no measurement shows that chunking causes the remaining misses. The 3.5 pool ceiling (0.867 on the 100) shows about 13% of gold papers never reach the candidate pool, but that may just be questions worded unlike their papers. Each idea means re-embedding about 90,000 chunks, and any idea that is kept means a Pinecone upload. The agent's critical bugs (Phase 4) likely matter more to answer quality.
- **When to revisit:** if Phases 4–5 show that missing papers hurt the answers. Start with context headers (plan 3.8, idea 1), screened locally with an on-GPU search and no Pinecone write, before anything is uploaded.

#### 3.5: cross-encoder reranker on the fused pool (Step 1, offline; not kept, 2026-12-19)
**What was tested.** The user and the reviewer approved the plan before any run, with the gates fixed in advance. Offline, $0: no project file changed, no LLM. 120 read-only Pinecone queries (the original and reviewed 20 share their question text, so 120 unique queries cover 140 rows); one connection retry, which returned.
- **Pool:** the live v2 default's fused candidates (parent BM25, RRF 1:1, 30 dense / 10 BM25), captured where they enter `_assemble_keys`, before cap 1 and the top-10 cut. 25–40 keys per query (median 36), 4,175 pairs, 0 unresolved. The replay runs the real `_assemble_keys` (cap 1, then the supplemental abstracts).
- **Checked first:** today's live run and the reranker-off replay both equal `a69df0` on ordered ranked IDs and supplements, 140/140.
- **What the model reads:** the raw question, paired with the title + a newline + the text the assembly returns (the parent text, or the embedded abstract text). fp32, one batch per query, `max_length=512`, `truncation=True` (as in the bge model card's transformers example).
- **Variants (2 × 2, no further tuning):**
  - models: `cross-encoder/ms-marco-MiniLM-L-6-v2` (revision `233902d`) and `BAAI/bge-reranker-v2-m3` (revision `953dc6f`, Apache-2.0);
  - modes: "replace" (order by reranker score) or "third vote" (fused score + 1/(60 + reranker rank));
  - ties keep the fused order.
- **Gates (vs the default):** G1, at least +0.020 on the 100; G2, no drop on the reviewed 20; G3, more questions better than worse on the 100. Selection: the highest on the 100 among the variants passing all three (user). To keep it after the live run: live = replay, the same gains, at or above v1 on both checkpoint sets, and at most +150 ms added median latency (warmed on/off difference, same GPU and questions; reviewer).

#### Evidence (3.5)
| Variant | Original 20 | Reviewed 20 | 100 | 100: better / worse | Gates |
|---|---|---|---|---|---|
| v2 default (`a69df0`) | 0.575 | 0.725 | 0.785 | | |
| MiniLM, replace | 0.633 | 0.758 | 0.725 | 6 / 25 | G2 only |
| MiniLM, third vote | 0.608 | 0.758 | 0.797 (+0.012) | 7 / 6 | G2, G3 |
| bge-m3, replace | 0.650 | 0.783 | 0.828 (+0.043) | 14 / 3 | all 3 |
| **bge-m3, third vote (selected)** | 0.608 | 0.758 | **0.832 (+0.047)** | **14 / 1** (Q099) | **all 3** |
| v1 (`2282db`) | 0.550 | 0.708 | 0.738 | | |

- **Ceiling** (every gold paper in the pool found): 0.700 / 0.800 / 0.867.
- **Selected variant:**
  - Q011 fixed (the one reviewed-20 question where 3.10 is below v1); no loss on either 20-question set;
  - vs v1 on the 100: 28 better / 8 worse;
  - both halves at or above the default in 200 of 200 random splits of the 100 (sensitivity only).
- **Truncation at 512** (each model's own tokenizer; full query + title + passage + special tokens):
  - MiniLM: 57 of 4,175 pairs, on 41 queries (median 301 tokens, max 806);
  - bge-m3: 80 pairs, on 55 queries (median 346, max 905).
- **Reranker time per query** (scoring only, warmed, RTX 5070 Laptop GPU; CPU on the 20 reviewed questions; the GPU and the CPU order the passages identically on 20/20):

| Model | GPU median / p90 | CPU median |
|---|---|---|
| MiniLM | 73 / 93 ms | 0.49 s |
| bge-m3 | **1,389 / 1,628 ms** | **10.7 s** |

- Scripts and results in the session scratchpad: `s35_capture.py`, `s35_score.py`, `s35_results.json`, `s35_score.log`.

#### Review of the Step 1 plan (reviewer, 2026-12-19): approved, with these requirements, each checked first
| Finding (reviewer) | Checked | Resolution |
|---|---|---|
| The original and reviewed 20 share their text: 120 unique queries for 140 rows | ✅ Same IDs and text; no overlap with the 100 | Pool captured once per unique query |
| The reranker-off replay must match `a69df0` on ordered ranked IDs before variants are compared | ✅ | 140/140, supplements included; asserted before scoring |
| Freeze the pool before cap 1 and the top-10 cut; score fused parents and ranked abstracts; third vote = fused score + reciprocal rank; ties keep fused order | ✅ | Captured at the `_assemble_keys` call; the replay runs that code unchanged |
| Measure truncation with each model's tokenizer; record revision, limit and count | ✅ A character-based estimate had suggested almost nothing is cut; 1.4–1.9% of pairs are | Recorded above |
| Live gate: the warmed on/off difference end to end | Not run: Step 2 was not started | The scoring step alone is about 9 times the limit |

#### Decisions
- **3.5 not kept** (user, 2026-12-19). bge-m3 as a third vote cleared all three offline recall gates (+0.047 on the 100), but its GPU scoring alone took 1,389 ms against the 150 ms added-latency limit. Even an estimated 350–500 ms after optimization (fp16, batches sorted by length) would exceed it. The agreed gate stays, and so does the current v2 ranking. Step 2 (the opt-in implementation) was not started, and no retrieval code changed. MiniLM fits the time limit (73 ms) but its gain (+0.012) is below the +0.020 gate.
- Not tried, by decision: the fp16 timing, a shorter rerank list, a higher latency limit.
- [reranker.py](src/retrieval/reranker.py) and the commented-out block in [retriever_node.py](src/agents/retriever_node.py) are unchanged.

#### Deferred
- 3.6–3.8: see the entries above.
- If the latency limit is revisited (for example, a GPU-only deployment), these numbers are the starting point. The scratchpad may be cleared, so a re-run would capture the pool again.

### Stage B: fixes + Checkpoint 3 (3.1–3.4, D4, 3.9, 3.10), ✅ done (last commit `138c227`)

#### Diagnosis (✅ signed off after review round 1)
Offline, from cached deep rankings per question (Pinecone top 1,000 without metadata for two query prefixes, about 720 reads; full BM25 scores; scripts kept in the session scratchpad). A replay of the retriever's fusion and assembly returns **the same papers as the real `retrieve()` on all 240 questions** (both versions, both gold sets), so replayed variants behave like the retriever. Paper recall, same prefix, stated cutoffs (20 / 100 questions):

| | v1 · current | v2 · current (as built) | v1 · official | v2 · official |
|---|---|---|---|---|
| Dense, first 10 papers | 0.575 / 0.685 | 0.558 / 0.673 | 0.550 / 0.710 | 0.625 / 0.715 |
| Dense, 15 chunks (the shortlist's) | 0.600 / 0.665 | 0.517 / 0.655 | 0.500 / 0.690 | 0.558 / 0.693 |
| Dense, 30 chunks | 0.625 / 0.718 | 0.600 / 0.753 | 0.642 / 0.742 | 0.675 / 0.765 |

| | v1 | v2 |
|---|---|---|
| BM25, first 10 papers | 0.467 / 0.668 | 0.383 / 0.582 |
| BM25, 10 chunks (the shortlist's) | 0.350 / 0.588 | 0.308 / 0.530 |

- **Reading:** on the 100 the drop is mostly BM25 (−0.058 at its cutoff vs −0.010 for dense); on the 20 both drop (dense@15 −0.083, BM25@10 −0.042). v2's children are much smaller (median 301 vs 460 chars), a plausible contributor for BM25, supported but not proven by parent BM25 below. The Stage A caveat stands: the drop is not explained by fewer distinct papers in the top 10, nor by gold questions written from v1 chunks.
- **Misses (v2, 100 questions, 84 papers):** 18 were shortlisted (dense@15 ∪ BM25@10) and absent from the final results; 29 were outside the shortlist although one method ranked the paper in its top 20 (17 dense only, 9 BM25 only, 3 both: 15 dense chunks cover only about 8 distinct papers); 25 rank 21–100 and 12 rank 101+. Paper rank = the better of the dense paper rank (top 1,000 chunks collapsed to papers) and the BM25 paper rank (each paper's best chunk, whole corpus). 63 of the 84 are missed by v1 too (the Stage A report also counts 84 missed papers; 63 questions have at least one miss).
- **Replayed variants (v2 hybrid@10, 20 / 100):** official prefix 0.533 / 0.730; cap 2 lower in all 8 combinations tried; 96 combinations of shortlist size, cap, fusion weights and prefix, none reaching 0.550 / 0.738 on both; a 30-chunk dense shortlist (the same share of the index as v1's 15) 0.608–0.625 / 0.715–0.725, a trade, not a fix.
- **Parent BM25 (review round 1: one parent-level fusion rule for both, current retriever as baseline).** Shared key: child → parent ID, abstract → its own ID; each list cut to its chunk budget, collapsed to keys, RRF 2:1, k=60, cap 1. Official prefix: current retriever 0.533 / 0.730; parent-level fusion + child BM25 0.533 / 0.730 (0 better / 0 worse); **+ parent BM25 0.533 / 0.760** (8 better / 0 worse on the 100); the key-budget variant 0.533 / 0.762. Parent BM25 alone, first 10 papers: 0.450 / 0.725. **BM25 query time, offline** (120 queries back to back, `get_scores` + sort, same machine): median 804 → 222 ms in the first run, 788 → 213 ms in a later one (the JSON holds the later run; a middle run's timings were overwritten); index build 1.2 s.

#### Review of the diagnosis (round 1)
| Finding (reviewer) | Confirmed | Resolution |
|---|---|---|
| 🔴 The dense comparison mixed index and prefix | Partly: the table had same-prefix rows, but the summary didn't say which prefix, and called small chunks "the main reason" | Same-prefix tables at stated cutoffs (above), official v2 on its own row; the claim narrowed to "a plausible contributor" |
| 🔴 Parent BM25 needs a shared candidate ID | ✅ RRF adds scores by `chunk_id`; parent and child IDs never match | Child and parent BM25 compared under one parent-level rule, with the current retriever as baseline (above) |
| 🟠 Reports record the program-wide prefix | ✅ `describe_run` wrote `config.BGE_QUERY_PREFIX` and `TOP_K_*`, and no cap | Built in item 1 |
| 🟠 D4: abstract hits must be found by ID | ✅ with `use_parent=False` every hit, even a body hit, got the metadata abstract | Built in item 1 |

#### Item 1: 3.1–3.4 and D4 (✅ signed off 2026-12-19, commit `93e19cc`)
| Item | Change |
|---|---|
| 3.1 prefix per index | [config.py](src/config.py): `IndexLayout.query_prefix`; v2 `BGE_QUERY_INSTRUCTION` (the official instruction), v1 `V1_QUERY_PREFIX` (`"BGE query: "`, so its frozen baseline stays reproducible). `BGE_QUERY_PREFIX` removed; the retriever, [retrieval_sanity_check.py](scripts/retrieval_sanity_check.py) and [verify_pinecone.py](src/retrieval/verify_pinecone.py) take the prefix from a layout (the two scripts check v1 files, so v1's) |
| 3.2 cap | `MAX_CHUNKS_PER_PAPER = 1`; `HybridRetriever(max_chunks_per_paper=...)` (whole number ≥ 1, else refused); eval flag `--max-per-paper` |
| 3.3 BM25-only lookup | On v2 a BM25-only child is read from `child_chunks` (title, section, parent); a child missing there is unresolved. v1 (no such table) keeps its old lookup |
| 3.4 cleanups | The sanity check uses the retriever's tokenizer, not `split()`; paper metadata is fetched once per result, not twice |
| D4 abstract text | A ranked hit with ID `<paper>::abstract` returns `abstract_chunks.text` on v2 (the exact encoder input; differs from the metadata abstract for 571 of 803 papers); v1 returns the metadata abstract as before. A body hit with `use_parent=False` returns its own child text, never the abstract; v1 stores no child text, so it refuses `use_parent=False`. No supplement for a paper whose abstract is already ranked (they shared an ID); supplements in rank order (they followed set order) |
| Missing embedded abstract (review of item 1) | On v2, a ranked abstract hit whose `abstract_chunks` row is missing used to fall back silently to the metadata abstract. It now returns empty text, counts `missing_embedded_abstract` and `missing_text` on the `sqlite_lookup` span, and logs a warning; the metadata fallback is v1 only. The live v2 database has a row for all 803 papers, so no result changes |
| Retry merge (review) | [retriever_node.py](src/agents/retriever_node.py): `merge_retrievals()`: on an ID collision the newer chunk wins, except that a metadata supplement never replaces a ranked hit |
| Reports (review) | `describe_run` records the prefix, cap and `retriever_settings` as the retriever reports them (`HybridRetriever.settings()`), not the config's |

#### Evidence (item 1)
- **Tests: 653 pass** (630 + 23 in the new [test_retrieval_fixes.py](tests/test_retrieval_fixes.py); the v2 world uses the real v2 schema). One Stage A assertion updated: a world whose abstract is ranked now gets 2 supplements, not 3 (the third was the duplicate). **The tests catch each old behaviour put back** (11 of 11, one at a time, files restored byte for byte): program-wide prefix, cap fixed at 1, old BM25-only lookup, metadata fetched twice, metadata abstract for hits, duplicate supplement, abstract text for a body hit, v1 allowing `use_parent=False`, a supplement replacing a ranked hit in the merge, the config's prefix in the report, the cap not passed to the retriever.
- **Review of item 1 (2026-12-19), 1 blocker + 1 nitpick, both confirmed and fixed:** 🔴 a v2 ranked abstract could carry substituted metadata text (fixed as above; 3 tests: the ranked hit keeps its ID and rank but has empty text, never the metadata abstract, with and without supplements, and the counts and warning report it; a present row reports nothing missing). Putting the old fallback back fails both variants of the new test; **659 tests pass**. 🟡 the plan and changelog named 0.550 as the live 20-question gate: the gate is now the reviewed v1 score, 0.708, and 0.550 stays with the frozen original key.
- **Real runs (2026-12-19, Pinecone reads only, tracing on, no span problems):**

| Run | 20 questions | 100 questions | BM25 step, median (20 / 100) |
|---|---|---|---|
| v2, official prefix, cap 1 | **0.533** (perfect 6, zero 4) | **0.730** (44, 2) | 512 / 922 ms |
| v2, official prefix, cap 2 | 0.492 | 0.680 | 518 / 903 ms |
| v1, `"BGE query: "`, cap 1 | **0.550** (5, 3) | **0.738** (48, 4) | 183 / 368 ms |
| v1, `"BGE query: "`, cap 2 | 0.550 | 0.680 | 175 / 374 ms |
| v2 as built (Stage A) | 0.492 | 0.683 | n/a / 875 ms |

  - v2 cap 1 equals the replayed 0.533 / 0.730. Checkpoint 3 not yet met: one paper short on the 20 and 0.008 short on the 100.
  - **v1 matches the frozen baseline per question** (20/20 and 100/100 recall values equal to `bge_prefix_results.json`, the only frozen per-question file) and returns the same papers as the Stage A v1 run on all 120 questions.
  - Cap 2 is lower on both versions with real runs, so cap 1 stays.
  - Reports: `eval/results/retrieval_v2_both_20261219T014104Z_442f26.json` (cap 1), `…014323Z_2ebe06.json` (cap 2), `retrieval_v1_both_20261219T014540Z_18524a.json` (cap 1), `…014646Z_699d14.json` (cap 2).

#### Spot-check of the 20-question answer key (2026-12-19)
Each paper v2 (item 1, cap 1) misses on the 20 questions was compared with its question **by title only** (a first pass, not a reading of the papers):

| Read | Missed papers | Examples |
|---|---|---|
| Fits the question (a real retrieval miss) | 7 | Q013 literary creativity evaluation; Q015 "Memorization vs. Reasoning: Updating LLMs with New Knowledge"; Q019 DeepSeek-Coder; Q020 multi-objective alignment; Q006 paraphrase generation; Q014 "Breaking the Language Barrier"; Q017 importance-measure faithfulness |
| Partly fits | 3 | Q003 rank-stabilized LoRA (LoRA, but not spurious tokens or forgetting); Q008 (topic right, years outside the question's 2023–2024); Q010 |
| Doesn't fit | 11 | Q012 (continual learning in NLP): image-concept generation (SeqLoRA) and "Social Learning"; Q014 (multilingual): cognitive diagnosis and preference elicitation; Q015: "Are Retrials All You Need?"; Q004 (2023 methods): a 2025 search-agent paper; Q003 log anomaly detection; Q007, Q018 and others |

- **The three questions where v2 is below v1:** Q003 (v1 found the log-anomaly paper, which doesn't fit) and Q012 (v1 found SeqLoRA, which doesn't fit) rest on doubtful gold papers; **Q013 is a real v2 loss** (the literary creativity paper ranks 13th dense / 12th BM25, just outside the shortlist).
- v2 often returns strong papers outside the key that score zero: for Q015 the original RAG paper (2005.11401); for Q012 four continual-learning-in-NLP papers.
- **Empty result slots** (both versions): the 25-chunk shortlist can run out of distinct papers. Questions with fewer than 10 papers: v2 7/20 and 21/100, v1 4/20 and 23/100; the fewest is 2–3 (v2 Q018, Q019; Q019's DeepSeek-Coder ranks 11th BM25 / 22nd dense). Not in the plan; recorded as a measured weakness.

#### Gold review of the 20 questions (approved by the reviewer, 2026-12-19)
Drafted from abstracts, with candidates from v1's results, v2's results and a keyword search over all 803 abstracts that ignores both retrievers; the picks were written down before any scoring. The reviewer approved the draft with three changes, each checked first:

| Change (reviewer) | Checked |
|---|---|
| Q008: apply the 2023–2024 window strictly: Compositional CoT (2311.17076, 2023) and R³ (2402.05808, 2024), a comparison of prompting and RL training focused on methods | ✅ years 2023 and 2024; the only corpus papers matching both topic and window |
| Q003: two papers, spurious tokens (2506.11402) and SeqLoRA (2605.22743, forgetting in image generation); drop rsLoRA (rank scaling); required_hops 2; hints updated | ✅ SeqLoRA's abstract bounds catastrophic forgetting; rsLoRA studies the rank scaling factor |
| Q014: mmBERT (2509.06888) instead of the debiasing study | ✅ mmBERT evaluates zero-shot transfer from English SQuAD to Tigrinya (TiQuaD) and Faroese (FoQA), stated in the paper's body, not its abstract; the debiasing study covers English, French, German and Dutch |

- **The new key** [gold_questions_reviewed20.json](eval/gold_questions_reviewed20.json): 11 questions changed (Q003, Q004, Q006, Q007, Q008, Q010, Q012, Q013, Q014, Q015, Q018); each records its original papers (and hints, where changed) and the reason under `review`. The questions, types and difficulty are unchanged, and `gold_questions.json` is untouched (the frozen 0.550 belongs to it). Every required paper is in both the v1 and v2 indexes. **Q015** (Retrials → the original RAG paper 2005.11401, keeping the knowledge-update paper): **confirmed by the reviewer** (it was the item cut off at the end of the first approval note).
- **Eval:** gold set `reviewed20` and groups (`--gold both` = original20 + expanded100 as before, `checkpoint` = reviewed20 + expanded100, `all`); reviewed20 has no frozen v1 value, so v1 is run on it. 3 tests (the key changes only the approved papers, the original is untouched, the checkpoint group runs the right sets); **656 pass**.
- **Real runs on the checkpoint sets** (2026-12-19, Pinecone reads only):

| | Reviewed 20 | 100 questions |
|---|---|---|
| v1 (`"BGE query: "`) | **0.708** (perfect 9, zero 1) | 0.738 (= frozen) |
| v2, item 1 | **0.658** (perfect 9, zero 3) | 0.730 |
| v2 + 3.9 (offline replay) | 0.658 | 0.760 |

  - Equal to what re-scoring the earlier runs predicted for the approved calls (the searches are the same).
  - **Three questions separate v1 and v2:** Q013 (v1 1.00, v2 0.00: both papers are on v2's shortlist, dense chunks 13 and 14, but rank 12th and 13th among papers, just below the 10-paper cut), Q008 (v1 0.50 with R³; v2 ranks both papers about 30th), Q016 (v2 1.00, v1 0.50).
  - **Checkpoint 3 is not met:** v2 is 0.050 below v1 on the reviewed 20 and 0.008 on the 100. 3.9 would pass the 100 (replay) but leaves the reviewed 20 unchanged.
  - Reports: `eval/results/retrieval_v1_checkpoint_20261219T022349Z_7de096.json`, `retrieval_v2_checkpoint_20261219T022504Z_7af950.json`.

#### 3.9: parent BM25 with parent-level fusion (✅ signed off 2026-12-19)
| Item | Change |
|---|---|
| Build stage | [bm25_index.py](src/retrieval/bm25_index.py): `python -m src.retrieval.bm25_index --parents` builds stage `bm25_parent` in its own version folder (`data/index_v2/bm25_parent/v-<id>/`, same file names as the child stage), with the same tokenizer, parameters and term check (document *i* = parent *i*'s terms). The child stage `bm25` is a separate record and is never touched. `IndexLayout.bm25_parent_dir`; the layout guard checks it against the other outputs |
| Retriever | [retriever.py](src/retrieval/retriever.py): `HybridRetriever(bm25_level="parent")` loads only the parent BM25 (the sole keyword input) and fuses at parent level, as the Stage B replay: the dense list (15 chunks) and the BM25 list (10 parents) are collapsed to keys by first occurrence (a child → its parent ID, an abstract keeps its ID), then RRF 2:1, k=60, cap 1. A parent key returns the parent's text, an abstract key its embedded text (D4); a key missing from the database is counted (`unresolved_keys`) and skipped. `use_parent=False` and v1 are refused. Default stays `"child"`; `settings()` records `bm25_level` and `fusion` |
| Eval | `--bm25 child|parent`; a parent run is named `retrieval_<index>_<gold>_bm25parent_…` and records `bm25_level` |
| Snapshot and verify | [artifacts.py](scripts/artifacts.py): the parent BM25 files are bundled and checked whenever build.json records the stage (`OPTIONAL_STAGE_ROLES`): ids unique, equal to the parent chunk ids in order, document *i* = parent *i*'s terms, the recorded version; a layout that leaves out a recorded parent BM25 fails. The child BM25 check is unchanged; Pinecone coverage stays children + abstracts |

#### Evidence (3.9)
- **Tests: 699 pass** (+40): the builder (terms, own folder, the child stage byte-identical after a parent build, rebuilt only on changed inputs, an interrupted write keeps the previous version, v1 refused); the retriever (the papers equal the replay's rule on 5 cases, a parent ranks where its best child ranked, shared dense/BM25 keys fuse, budgets cut before collapsing, cap, abstract keys, a missing key skipped, refusals, the eval report and name); snapshot and verify (parent roles only when recorded, a clean restore verifies, missing or disagreeing parent files fail, the child check still passes). **The tests catch each wrong behaviour put back** (12 of 12, files restored byte for byte): chunk-level instead of parent-level keys, BM25 weighted 2x, no cap, the child BM25 opened in parent mode, empty text for a missing parent, the parent stage written into the child folder or built from the children, the snapshot leaving it out, verify skipping its term check or accepting a layout without it, the eval ignoring `--bm25`, the layout guard not checking the folder (the 12th was missed at first; an overlap test was added).
- **Real build** (local, 4 s): 27,877 documents (14 with no terms), recorded as `bm25_parent/v-20261219T032412Z-e198e9`; every other stage record in build.json byte-identical. Adding the stage changes build.json, so the v2 pin no longer verifies against the checkout (only `build.json` fails, as expected; published pins are immutable).
- **New snapshot `v2.1`** (pinned [paperpilot-v2.1-artifacts.json](data/manifests/paperpilot-v2.1-artifacts.json), bundle 75 MB): all checks pass, including parent document *i* = parent *i*'s terms (0 mismatches). **Restore verified:** into a clean folder holding only the pin, the bundle restored, CURRENT resolved to generation `20261128T231808Z-def548` with every hash matching, and `verify --version v2.1` passed there and on the live checkout. Pinecone unchanged (not re-checked).
- **Real runs** (2026-12-19, back to back, Pinecone reads only; same gold-file hashes):

| v2 | Original 20 | Reviewed 20 | 100 questions | BM25 step median (20 / reviewed / 100) |
|---|---|---|---|---|
| current retriever (child BM25, chunk-level fusion) | 0.533 | 0.658 | 0.730 | 471 / 465 / 910 ms |
| **3.9** (parent BM25, parent-level fusion, 15 / 10, cap 1) | 0.533 | 0.658 | **0.760** | **135 / 136 / 252 ms** |

  - **Equal to the replay** (0.533 / 0.760). Per question: 8 better and 0 worse on the 100 (Q002, Q004, Q008, Q014, Q023, Q028, Q071, Q082); identical on both 20-question sets.
  - BM25 about 3.5x faster; whole retrieval median 334 vs 1,012 ms on the 100.
  - **Empty result slots rise on the 100:** 30 questions return fewer than 10 papers (current: 21); 7/20 on each 20-question set, as before. Collapsing to parents leaves fewer distinct candidates; no recall was lost here.
  - **Checkpoint 3 is still not met:** 0.760 ≥ 0.738 on the 100, but 0.658 < 0.708 on the reviewed 20. v1 stays the default.
  - Reports: `eval/results/retrieval_v2_all_bm25parent_20261219T032520Z_8ad7c5.json`, `retrieval_v2_all_20261219T032623Z_1c9ea5.json`. **Known field error in the parent report:** its `run.retriever_settings.bm25_only_lookup` says `child_chunks`; that run read every fused key from `parent_chunks` (fixed in review, below). Its scores and timings stand; the file is kept as written.
- **Review of 3.9 (2026-12-19), 1 blocker + 1 nitpick, both confirmed and fixed:** the reviewer confirmed 0.658 / 0.760, the latency drop (1,012 → 334 ms median on the 100) and all 17 files matching the v2.1 pin in the working tree and the restore folder. 🔴 A parent-mode report named the child mode's lookup table: `settings()` now reports `parent_chunks` in parent mode (`child_chunks` stays for the child mode), asserted in the eval test. 🟡 A layout listing one parent BM25 file without the other raised `KeyError` (index without its ID list) or skipped the term check (ID list alone): the pair is checked first and a missing file is reported as a FAIL. 2 tests; putting either old behaviour back fails them (2 of 2); `verify --version v2.1` still passes on the checkout and the restore folder; **701 tests pass**.

#### Stage C opening: diagnosis, and 3.10 brought into Stage B (2026-12-19)
**Diagnosis (offline, $0, no project file changed):** the Stage B cache (Pinecone top 1,000, official prefix), the live parent BM25 and the live v2 database; the replay returns the same papers as the real 3.9 report on 120/120 questions. **Cause:** under RRF 2:1 with a dense budget under 62 chunks, a BM25-only key (at most 1/61 ≈ 0.016) can never outrank a dense key (at least 2/75 ≈ 0.027 at 15 chunks), so BM25-only keys only fill the slots dense leaves empty. Replayed (reviewed 20 / 100; gate 0.708 / 0.738):

| Option | Reviewed 20 | 100 | Note |
|---|---|---|---|
| 3.9 (2:1, 15 dense / 10 BM25) | 0.658 | 0.760 | baseline |
| (a) MiniLM cross-encoder over the fused pool (15/10, title + text) | 0.733 | 0.763 | 100: 10 better / 13 worse; +50 ms median (GPU); wider pools hurt the 100 (30/20: 0.707, 100/50: 0.615) |
| (b) dense 30 or 50, still 2:1 | 0.717–0.742 | 0.720–0.723 | a trade, as in Stage B |
| Fill empty slots only | 0.683 | 0.767 | |
| **(c) 1:1, 30 dense / 10 BM25** | **0.725** | **0.785** | plateau: dense 25–50 at 1:1 change the same questions |

- The reranker as commented out in `retriever_node.py` re-sorts only the final 10 chunks, so it cannot change recall@10; Stage C has to rerank the fused pool before the 10-paper cut.
- The agent's first pass asks for 10 dense / 10 BM25 (the eval measures 15 / 10); retries ask for 20 / 20.
- 30 dense chunks = v1's 15 scaled to v2's twice-as-large index; 1:1 = textbook (unweighted) RRF. Both chosen by rule, not by the best score.
- Scripts and results in the session scratchpad (`stage_c_diag.py`, `stage_c_detail.py`, `stage_c_diag.json`, `q013_keys.py`, `compare310.py`, `mutate310.py`).

**Review of the proposal (2026-12-19):** 3.10 approved as an opt-in Stage B change, tested live on the pinned v2.1 artifacts; v1 stays the default pending the live check; the reranker stays in Stage C, tested there on the fused pool before the top-10 cut. Each finding checked first:

| Finding (reviewer) | Confirmed | Resolution |
|---|---|---|
| 🔴 Checkpoint: verify the exact configuration live; record the effective weights and budgets; equal-score ties follow the replay's order; unrounded scores vs v1 on both sets; a final explicit `--index v1 --gold all` run for frozen per-question parity; the split-half result only as a sensitivity check | ✅ `settings()` reported 2:1 and the module's budgets whatever a call used, and the eval could set neither | Built (below) and measured (Evidence) |
| 🔴 Rollout: switching the app to v2 alone would still use child BM25 and a 10-dense first pass; wire the passing parent configuration into the agent and test that path; set the retry budget so the 20-dense retry doesn't shrink the 30-dense first pass | ✅ `get_retriever()` builds `HybridRetriever()` (layout from `PAPERPILOT_INDEX`, child BM25); `AGENT_TOP_K_DENSE_RETRY = 20` | **Open:** part of switching the default to v2 (next step); v1 stays the default |
| 🟡 Q013: narrow the explanation; show whether its dense and keyword hits share parent IDs | ✅ paper ranks alone can't show it | Below |

**Q013 by parent key:** under 3.9 no required key is in both lists: dense hits parent 0002 of each paper (dense chunks 13 and 14), BM25 hits other parents (`2312.03746::parent::0038`, BM25 rank 4; `2504.02858::parent::0029`, rank 10); the papers end 12th and 13th (0.0278 / 0.0274 vs 0.0286 for the 10th). Under 3.10, 2504.02858 enters through a shared key (parent 0029: dense chunk 19, now inside the 30-chunk budget, plus BM25 rank 10) and ranks 3rd; 2312.03746 enters through the BM25-only key parent 0038 (1/64 = 0.0156) and ranks 8th. Both the wider dense budget and the equal weights contribute.

#### 3.10: equal-weight RRF and a 30-chunk dense budget (opt-in, parent-level fusion)
| Item | Change |
|---|---|
| Config | [config.py](src/config.py): `RRF_WEIGHTS = (2.0, 1.0)` (dense, BM25), the default in every mode |
| Retriever | [retriever.py](src/retrieval/retriever.py): `HybridRetriever(rrf_weights=..., top_k_dense=..., top_k_bm25=...)`. Both fusions use the instance's weights; `retrieve()` uses the instance's budgets unless a call passes its own (the agent does). Weights other than 2:1 are refused unless `bm25_level="parent"`; weights must be two finite positive numbers, budgets whole numbers ≥ 1. `settings()` reports the instance's weights and budgets; the root span records `retrieval.rrf_weight.dense` / `.bm25` beside the budgets. Ties: keys enter dense first and the sort is stable, as in the replay (stated and tested) |
| Eval | [retrieval_eval.py](eval/retrieval_eval.py): `--rrf-weights DENSE:BM25` (other than 2:1 only with `--bm25 parent`, refused before connecting), `--top-k-dense`, `--top-k-bm25`; the report records `rrf_weights` and the effective budgets; a run that sets them says so in its name (`…_bm25parent_rrf1-1_d30_b10_…`) |
| Defaults | Unchanged: 2:1, 15 / 10, child BM25, index v1 |

#### Evidence (3.10)
- **Tests: 732 pass** (+31 in [test_retrieval_fixes.py](tests/test_retrieval_fixes.py)): 1:1 gives the Stage C replay's papers (5 cases × 3 budgets); equal scores keep the dense key first (a dense-only and a BM25-only key at exactly 1/61, dense first, as the replay); the defaults unchanged for v1, v2 child and v2 parent; refusals (other weights in child mode or on v1; bad weights and budgets); the instance's budgets used, a caller's own still win; the root span's weights and budgets; an eval report records 1:1 / 30 / 10 and the name tag, a run without the flags 2:1 / 15 / 10 and no tag; 9 eval refusals; 2:1 accepted in child mode. **The tests catch each wrong behaviour put back** (12 of 12, files restored byte for byte): weights ignored, BM25 keys entering first, ties broken by key, instance budgets ignored, the module's budgets or 2:1 reported, other weights in child mode, unvalidated weights, the span without weights, the eval dropping the flags, allowing weights without `--bm25 parent`, or naming the report without the tag.
- **Artifacts:** `verify --version v2.1` passed on the checkout before the live runs.
- **Live runs** (2026-12-19, back to back, Pinecone reads only, tracing on, no span problems; each report records the weights and budgets it used; the runs used the uncommitted 3.10 code, recorded as `git.dirty`):

| Run | Original 20 | Reviewed 20 | 100 | Fewer than 10 papers (20 / 100) | Median ms, whole call (reviewed 20 / 100) |
|---|---|---|---|---|---|
| **v2, 3.10** (1:1, 30 dense / 10 BM25 parents) | 0.575 | **0.725** | **0.785** | 3 / 5 | 228 / 364 |
| v2, 3.9 (2:1, 15 / 10) | 0.533 | 0.658 | 0.760 | 7 / 30 | 218 / 355 |
| v1 (`"BGE query: "`) | 0.550 | 0.708 | 0.738 | 4 / 23 | 308 / 571 |

  - **Unrounded:** reviewed 20 0.72500 vs v1 0.70833 (+0.01667); 100 0.78500 vs 0.73833 (+0.04667); original 20 0.575 vs 0.550.
  - **Live = replay:** the same papers on 140/140 questions (both 20-question keys and the 100).
  - **Per question:** reviewed 20 vs 3.9: 3 better (Q008, Q013, Q015) / 1 worse (Q011, 1.0 → 0.33); vs v1: 2 better (Q015, Q016) / 1 worse (Q011). The 100 vs 3.9: 13 better / 7 worse (Q033 1.0 → 0); vs v1: 22 better / 13 worse.
  - **v1 matches the frozen baseline per question** (20/20 and 100/100 equal to `bge_prefix_results.json`) and returns the same papers as the earlier v1 checkpoint run on all 120 questions.
  - **Latency:** dense search with 30 chunks 61 ms median (3.9: 59; the original-20 block of the 3.10 run, 101 ms, coincided with Pinecone connection retries); BM25 unchanged.
  - **Sensitivity only** (the same questions chose the settings): in 200 random halves of the 100, both halves are ≥ v1 in 177 and ≥ 3.9 in 163.
  - Pinecone "Failed to connect" retries: 1 in the 3.10 run, 3 in the 3.9 run, 0 in v1; each retried query returned (a second failure would have stopped the run).
  - Reports: `eval/results/retrieval_v2_all_bm25parent_rrf1-1_d30_b10_20261219T210534Z_a69df0.json`, `retrieval_v2_all_bm25parent_20261219T210639Z_ae485a.json`, `retrieval_v1_all_20261219T210742Z_2282db.json`.
- **Checkpoint 3 is met by this live run:** one live v2 configuration reaches v1 on both checkpoint sets (0.725 ≥ 0.708, 0.785 ≥ 0.738), and the explicit v1 run matches the frozen baseline per question. **Signed off by the reviewer (2026-12-19): Checkpoint 3 passed.** v1 stays the default until the rollout (the agent wired to the passing configuration, the retry budget set, that path tested) is done.

#### Review of 3.10 (2026-12-19): ✅ signed off, Checkpoint 3 passed; committed as `74c47a6`
| Finding (reviewer) | Confirmed | Resolution |
|---|---|---|
| 🔴 Before switching the default: wire the passing settings into the agent; test the first pass and the retry with the v2.1 artifacts; the retry keeps at least the first pass's candidate budgets; v1 stays the default until that diff is reviewed | ✅ (as found in the proposal review) | The rollout diff below, uncommitted, pending review |
| 🟡 The changelog decision still said Checkpoint 3 is open | ✅ | Decisions updated: the retrieval pass recorded, the rollout pending (in `74c47a6`) |

#### 3.10 rollout: the agent uses the passing configuration (separate diff, ✅ signed off 2026-12-19; committed as `54749a4`)
| Item | Change |
|---|---|
| Config | [config.py](src/config.py): `AGENT_RETRIEVAL`, one entry per index version: the retriever settings, the first pass's and the retry's budgets (`top_k` results, `top_k_dense` / `top_k_bm25` candidates). v1 keeps its agent settings exactly (child BM25, 2:1; 10 / 10 / 10, retry 20 / 20 / 15). **v2: parent BM25, RRF 1:1; first pass 30 dense / 10 BM25 / 10 results (the Checkpoint 3 configuration); retry 30 / 10 / 15**. `agent_retrieval(name)` refuses an unknown index and a retry below the first pass on any budget. The six `AGENT_TOP_K_*` constants are gone (their v1 values live in the table). `DEFAULT_INDEX` stays `"v1"` |
| Agent | [retriever_node.py](src/agents/retriever_node.py): `get_retriever()` builds the active index's retriever (`PAPERPILOT_INDEX`, else the default) with that index's settings; each pass takes its budgets from the table for the retriever's index (`pass_budgets`); each retrieval trace entry records the index and budgets |
| Retry budget (decision for review) | v2's retry keeps the first pass's candidate budgets (30 / 10) rather than widening, because only 30 / 10 was measured; it returns 15 results, as v1's retry does |

#### Evidence (rollout)
- **Tests: 744 pass** (+12): the table covers every index, v1's values unchanged, v1 the default; v2's first pass equals the Checkpoint 3 configuration and no retry shrinks; a shrinking retry (the old 20-dense) and an unknown index refused; the agent builds v2 with parent BM25 and 1:1, v1 with child BM25 and 2:1; the node's v2 first pass calls `retrieve(top_k=10, top_k_dense=30, top_k_bm25=10, use_parent=True, include_abstracts=True)` and returns the eval's 3.10 result (5 cases); the v2 retry calls 30 / 10 / 15 with the reformulated query and keeps every first-pass chunk; v1's passes stay 10 / 10 / 10 and 20 / 20 / 15. **The tests catch each wrong behaviour put back** (10 of 10, files restored byte for byte): the agent ignoring the per-index settings, the retry using the first pass's budgets, every index given v1's budgets, a 20-dense v2 retry, the guard removed, the default switched to v2, a 15-dense v2 first pass, v2 at 2:1, no abstracts, the trace without budgets.
- **Real check with the v2.1 artifacts** (`verify --version v2.1` PASS first; Pinecone reads only, no LLM): the agent's retriever node with `PAPERPILOT_INDEX=v2` builds parent BM25 (`bm25_parent/v-20261219T032412Z-e198e9`) with 1:1. **First pass = the signed-off 3.10 report's papers on 20/20 (reviewed) and 100/100**, recall 0.725 / 0.785. Retry (the same text as the reformulated query, since reformulation needs an LLM): budgets 30 / 10 / 15 on every question, no first-pass paper dropped (0 / 0), papers added on 16 / 91 questions; recall over the merged 15-result set 0.783 / 0.830 (not recall@10, so not comparable to the checkpoint).
- **Review of the rollout (2026-12-19): ✅ signed off for a local commit, v1 still the default.** The reviewer approved the retry at 30 dense / 10 BM25 candidates with up to 15 results. Checkpoint 3 remains passed.

| Finding (reviewer) | Confirmed | Resolution |
|---|---|---|
| 🔴 Before switching the default: the API still reads the v1 SQLite file for citation cards, paper details and stats; a clean v2.1 restore has no v1 database, so those lookups fail there. Point them at the active retriever's database and test those paths with only v2.1 restored | ✅ [app.py](app.py) `get_paper_meta()` and `get_corpus_stats()` open `config.DB_PATH` (`data/paperpilot.db`, v1's file) whatever the index; also found: `sqlite3.connect` on a missing file creates an empty database, so the failure would surface as "no such table" and leave a stray file | Fixed in the next diff (below), ✅ signed off |

#### API: paper details, citation cards and stats read the active index's database (review of the rollout; ✅ signed off 2026-12-19; committed as `363ca81`, with the nitpick fix)
| Item | Change |
|---|---|
| Shared resolver | [retriever.py](src/retrieval/retriever.py): `database_path(layout)`: a frozen layout's (v1) fixed file, a built layout's (v2) database version that build.json records, hash-checked. The retriever's `_local_files()` now calls it, so the retriever and the API can't name different files |
| Active database | [retriever_node.py](src/agents/retriever_node.py): `active_database()`: the agent's built retriever's own `db_path`, else the file `get_retriever()` would open for the active index (`PAPERPILOT_INDEX`, else the default), resolved once per index (resolving v2 hashes the 105 MB file) |
| API | [app.py](app.py): `get_paper_meta()` (paper details and citation cards) and `get_corpus_stats()` (`/stats`, `/health`) open `connect_database()`: the active database, **read-only** (`mode=ro`), never `config.DB_PATH`. A missing or unresolvable database raises `DatabaseUnavailable`, answered as HTTP 503 with the reason; no empty file is created (before: `sqlite3.connect` on a missing path created one, and the error surfaced as "no such table") |
| Default | Unchanged: v1 |

#### Evidence (API)
- **Tests: 752 pass** (+9): the API reads the active index's database (v2 and v1 worlds told apart by title and parent count; `/papers`, `/stats`, `/health`, 404 for an unknown paper); the citation-card stream takes its cards from it (agent replaced, an unknown ID skipped); a built agent retriever decides the database, also after the environment changes; `database_path` opens the recorded, hash-checked version; a missing database is a 503 on all three paths and no file appears; an unresolvable one (no build.json) is a 503; the connection refuses writes; `app.py` names no fixed database. **The tests catch each wrong behaviour put back** (8 of 8, files restored byte for byte; two tests were added after a first pass missed 2: the read-only connection, and following the built retriever over a later environment): the fixed v1 file, a read-write connection, no existence check, resolution errors not mapped to 503, the built retriever ignored, the v1 layout always, no hash check, the unversioned path.
- **Real check with only v2.1 restored:** a clean folder with the code's tracked files **except `data/paperpilot.db`** (git tracks v1's database, so a plain clone has it; left out to match a v2.1-only machine), then `restore` of the v2.1 bundle and `verify --version v2.1` (PASS); no v1 database before or after. With the folder's own code and `PAPERPILOT_INDEX=v2`: the active database is the recorded version (`database/v-20261129T220522Z-b3a30e/paperpilot_v2.db`); `/stats` and `/health` 803 papers / 27,877 parent chunks (equal to direct counts); `/papers/2312.03746` its title and authors; an unknown paper 404; the citation stream (agent replaced, no LLM) returned cards for Q013's two gold papers and skipped an unknown ID, with no error event. With the default (v1) in that folder: all three paths answer 503 "database … is missing", and no file is created.
- **Review of the API fix (2026-12-19): ✅ signed off for a local commit**; the default switches to v2 in a separate change, with the v2.1 restore prerequisite documented and smoke tests with `PAPERPILOT_INDEX` unset and set to `v1`.

| Finding (reviewer) | Confirmed | Resolution |
|---|---|---|
| 🟡 If SQLite fails to open the file after the existence check, the API can still return 500; map it to the same 503 | ✅ `sqlite3.connect` errors were not caught; also, SQLite reports a file that isn't a database only at the first statement, so a garbage file passed `connect` and failed later as a 500 | `connect_database()` opens read-only and runs `PRAGMA schema_version`; any `sqlite3.Error` closes the connection and raises `DatabaseUnavailable` (503, "can't be opened"). Test: a garbage file and a refused open are 503 on `/stats`, `/papers`, `/health`; removing the probe or the mapping fails it (2 of 2). 753 tests pass; the v2.1-only check re-run with this code: unchanged (PASS for v2 and for the default v1) |

- **The default on this checkout:** v1's database (805 papers, 25,977 parent chunks, `/papers/1706.03762` "Attention Is All You Need"), as before.
- **Not changed here:** `eval/agent_eval.py`, `eval/ragas_eval.py` and `eval/generate_gold_questions.py` still read `config.DB_PATH` (v1). They are offline evaluation scripts, not the app; they are taken up with the agent and RAGAS evaluation (plan 4.0, 5.1), before they are run on v2.

#### Default switch: v2 is the app's default index (separate diff after the API fix, as the reviewer asked; ✅ signed off 2026-12-19; committed as `138c227`)
| Item | Change |
|---|---|
| Default | [config.py](src/config.py): `DEFAULT_INDEX = "v2"`. With `PAPERPILOT_INDEX` unset (or blank), the agent and the API use v2 with its agent settings (parent BM25, RRF 1:1, 30 / 10 / 10, retry 30 / 10 / 15). `PAPERPILOT_INDEX=v1` selects v1 with its unchanged settings (child BM25, 2:1, 10 / 10 / 10, retry 20 / 20 / 15). The eval is not affected: `--index` is required there |
| Restore prerequisite (documented) | v2's local files are not in git. The comment above `DEFAULT_INDEX` says to restore the pinned snapshot on a fresh clone first, then run `python -m scripts.artifacts verify --version v2.1`. `RESTORE_COMMANDS` holds each index's restore command (v2: `restore --bundle data/snapshots/paperpilot-v2.1-artifacts.zip`). The bundle itself is kept locally, not in git (plan 7.5) |
| API message | [app.py](app.py): the 503 for a missing, unresolvable or unopenable database now names the active index and its restore command (before: "restore its artifacts"). `active_layout()` in [retriever_node.py](src/agents/retriever_node.py) supplies the index: the built retriever's, else the one `get_retriever()` would build |
| Demo and docstring | [retriever.py](src/retrieval/retriever.py): the `__main__` demo builds the active index with the agent's settings and first-pass budgets (not the bare constructor defaults, which stay 2:1 and 15 / 10). The docstring now says v2 is the default |
| Not changed | README (docs are updated together in Phase 8); `.env` doesn't set `PAPERPILOT_INDEX` (checked), so "unset" on this machine means the default |

#### Evidence (default switch)
- **Tests: 755 pass** (+2, 3 changed): v2 is the default and v1 stays selectable; a blank variable counts as unset; the retriever follows the variable. The agent table covers every index, and v2 is the default. With the variable unset, the agent builds v2 (parent, 1:1) and the API reads v2's database; with `v1`, both use v1. A missing database's 503 names the active index's restore command. **The tests catch each wrong behaviour put back** (4 of 4, files restored and checked against saved checksums): the default back to v1; the 503 without the restore command; `active_layout` ignoring the built retriever (a first pass missed this one, so an assertion was added); the v2 command naming the old snapshot.
- **Smoke test with a real server** (`uvicorn app:app` on this checkout, HTTP only, no LLM). With `PAPERPILOT_INDEX` unset: `/stats` and `/health` 803 papers / 27,877 chunks (v2); `/papers/2312.03746` 200; an unknown paper 404. With `PAPERPILOT_INDEX=v1`: 805 / 25,977 (v1), the same paper 200, unknown 404.
- **Smoke test of the agent** (the retriever node's first pass on the 20 reviewed questions, each as one sub-question; Pinecone reads only, no LLM):
  - **Unset:** index v2, parent BM25, 1:1, first 30 / 10 / 10, retry 30 / 10 / 15, database `index_v2/database/v-20261129T220522Z-b3a30e/paperpilot_v2.db`. Same papers and ranked chunks as the 3.10 report on **20/20**.
  - **`v1`:** index v1, child BM25, 2:1, 10 / 10 / 10, retry 20 / 20 / 15, `data/paperpilot.db`. Same as a v1 eval run at the agent's 10 / 10 budgets on **20/20**.
  - Note: the committed v1 report used the eval's default 15 dense chunks, so the agent's v1 (10) is compared with a separate run at 10 / 10, kept outside the repo. The report's `question` field holds only 80 characters, so the smoke test reads the full questions from the gold file.
- **Checkpoint eval re-run once** (`--index v2 --gold checkpoint --bm25 parent --rrf-weights 1:1 --top-k-dense 30 --top-k-bm25 10`, variable unset, report outside the repo): **0.725 / 0.785**, unchanged. The papers and ranked chunks are identical to the 3.10 report on 120/120.
- **Review of the switch (2026-12-19): commit held for 1 blocker + 1 nitpick, both confirmed and fixed.** The reviewer accepted the smoke tests (v2 default, v1 override); Checkpoint 3 remains passed at 0.725 / 0.785.

| Finding (reviewer) | Confirmed | Resolution |
|---|---|---|
| 🔴 The new `active_layout()` call sits outside the error handler: an invalid `PAPERPILOT_INDEX` turns `/stats`, `/health` and paper details into a generic 500, where `363ca81` gave a 503 with the reason | ✅ `index_layout()` raises `ValueError` for an unknown name, and the call came before the `try`. Reproduced: `PAPERPILOT_INDEX=v3` gave 500 on all three paths | [app.py](app.py) `connect_database()`: the index is resolved inside the same handler as its database. An unknown name is a 503 "can't be resolved: unknown index version 'v3'; choose one of ['v1', 'v2']" (no restore command, since there is no index to name). New test on all three paths; moving the call back out fails it. Real server with `v3`: 503 with that reason on all three |
| 🟡 The 503 for a database SQLite can't open omits the restore command, unlike the changelog's description | ✅ Only the "missing" and "can't be resolved" messages had it | The "can't be opened" message names the command too. The existing test asserts it for a garbage file and a refused open; removing it fails the test |

- **After the fixes:** 756 tests pass; both wrong behaviours put back are caught (2 of 2; app.py restored byte for byte). The real-server smoke tests re-run with the fix are unchanged: unset → v2 803 / 27,877; `v1` → 805 / 25,977.

#### Decisions
- **API fix signed off** (reviewer, 2026-12-19): committed locally; the default switches to v2 in a separate change, with the v2.1 restore prerequisite documented and smoke tests with the variable unset and set to `v1` (above).
- **Default switch signed off** (reviewer, 2026-12-19, after the blocker and the nitpick were fixed): v2 is the app's default; committed as `138c227`.
- **3.10 approved as an opt-in Stage B change** (reviewer, 2026-12-19); the reranker stays in Stage C, tested on the fused pool before the top-10 cut.
- **Agent rollout signed off** (reviewer, 2026-12-19): v2's retry keeps 30 dense / 10 BM25 candidates with up to 15 results. The default switches to v2 only after the API reads the active index's database (review blocker).
- **3.10 signed off; Checkpoint 3 passed** (reviewer, 2026-12-19): the saved live run (parent BM25, 1:1, 30 dense / 10 BM25) scored 0.725 / 0.785 vs v1's 0.70833 / 0.73833, and the final v1 run matched the frozen baseline on all 120 original questions. **Pending: the agent rollout**, reviewed as its own diff: the agent uses the passing settings on its first pass and retry (the retry keeps at least the first pass's budgets), tested with the v2.1 artifacts. v1 stays the default until that diff is reviewed.
- **Gold review approved** with the reviewer's three changes; Checkpoint 3 is judged on `--gold checkpoint` (reviewed 20 + 100), v1 and v2 both run on it (Checkpoint 3 passed with 3.10, above).
- Diagnosis signed off; 3.9 (parent BM25, parent-level fusion) added to Stage B, starting with the 15 dense / 10 BM25 chunk budget (replay 0.533 / 0.760), with the review's rollout requirements (its own versioned, verified build stage; Pinecone coverage stays children + abstracts).
- v1 stays the default until one live v2 configuration reaches v1's score on both checkpoint sets: **0.708 / 0.738** (reviewed 20 / 100; was 0.550 / 0.738 on the original key, whose frozen 0.550 is unchanged). The reranker stays in Stage C.
- **Gold review brought forward (user, 2026-12-19; confirmed by the reviewer's approval of the key):** the 20-question answer key is reviewed (part of plan 5.3) before Checkpoint 3 is judged, because about half of v2's misses there were gold papers that don't fit their question.

### Stage A: measure (3.0 + eval prep), ✅ signed off

#### What changed
| Item | Change |
|---|---|
| Retriever spans | [retriever.py](src/retrieval/retriever.py): `retrieve()` opens `retriever.retrieve` with five child spans (`STEP_SPANS`): `embed_query`, `dense_search`, `bm25_search`, `rrf_fusion`, `sqlite_lookup`. Attributes: the index, Pinecone index and settings; returned counts and score range per search; fusion candidates and overlap; lookup counts (BM25-only, paper-cap skips, same-parent skips, parent and paper lookups, abstracts added). Score aggregation runs only while a span is recording; the query text only with content capture on. The retrieval logic is unchanged, moved into `_retrieve_steps()` / `_assemble()` |
| Precise durations | Each span also carries `retrieval.elapsed_ms` from `perf_counter`. Found on the first real run: Python 3.11 on Windows timestamps spans with `GetSystemTimeAsFileTime` (resolution 15.6 ms), too coarse for steps of a few ms |
| Tracing | [tracing.py](src/tracing.py): exporter `none` (spans reach in-process processors only, nothing sent) and `add_span_processor()` |
| Eval | [retrieval_eval.py](eval/retrieval_eval.py) rewritten as a CLI: `--index` required (the environment is ignored), `--gold original20/expanded100/both`, `--top-k`, `--out`, `--trace none/console/otlp`. Both gold schemas normalized and validated before the retriever connects. Each run writes a new report in `eval/results/` (never overwrites; refuses `eval/baseline_v1/`) recording the resolved Pinecone index and vector count, local files, build and generation (v2), git commit, the gold file's SHA-256 and the settings. An untimed warm-up query precedes the questions. With tracing on, per-step latency goes in the report, and a missing step span fails the run (exit 3). Recall is the same calculation as before |

#### Review (before the build)
Three findings, each checked against the code first; all held and are built in.

| Finding (reviewer) | Confirmed | Fix |
|---|---|---|
| 🔴 The gold sets use different field names | ✅ 20 questions: `type`, `required_hops`; 100: `question_type`, `hops` | `normalize_question()`: one schema; missing, empty or conflicting fields and duplicate IDs refused before any query |
| 🔴 Spans alone would record nothing | ✅ `get_tracer()` is a no-op until `init_tracing()` | The eval initializes tracing (`--trace`, else `PAPERPILOT_TRACING`) and fails if any of the five step spans is missing |
| 🟡 Record what each run queried | ✅ `PAPERPILOT_INDEX` and `PINECONE_INDEX_NAME` can change it silently | `--index` explicit; the report records the resolved index, vector count, gold set and `top_k`; v1 pointed away from `paperpilot` is flagged (`v1_index_is_frozen_paperpilot`) with a warning |

#### Evidence
- **Tests: 615 pass** (595 + 20 in the new [test_retrieval_eval.py](tests/test_retrieval_eval.py)). The real `retrieve()` runs on a tiny world (real SQLite and BM25, fake Pinecone and encoder): both real gold files normalize (20 + 100, values preserved); bad questions refused; a bad gold set stops the run before the retriever connects; recall equals v1's formula; five step spans under one parent, with their attributes; query text only with content capture; tracing changes no result; score aggregation never runs untraced; an enabled run reports every step (warm-up excluded) and what it queried, with the CLI index winning over `PAPERPILOT_INDEX`; a missing span exits 3; a redirected v1 is flagged; reports never overwritten.
- **Real runs (2026-12-18, Pinecone reads only, about 240 queries):**

| Gold set | v1 (`paperpilot`, 45,799) | v2 as-is (`paperpilot-v2`, 90,497) | v2 vs v1 per question |
|---|---|---|---|
| 20 questions | **0.550** (perfect 5, zero 3) = frozen | **0.492** (4, 4) | 0 better / 3 worse |
| 100 questions | **0.738** (48, 4) = frozen | **0.683** (37, 5) | 7 better / 20 worse |

  - **v1 reproduces the frozen baseline exactly**, so the new eval measures what the old one did.
  - **v2 as built is worse on both gold sets.** Not explained by fewer distinct papers in the top 10 (v2 8.75 / 9.42, v1 8.95 / 9.27), nor by gold questions written from v1 chunks (the 100 were generated from metadata abstracts). Abstract hits rose from 42 to 108 on the 100 questions. Every question type drops on the 100 (largest: definition 0.775 → 0.675).
  - **Latency** (median, 100 questions; v2 / v1): whole call 1,023 / 484 ms; BM25 875 / 398 ms (twice the documents, scored by a full scan); Pinecone 61 / 56 ms; query embedding 73 / 18 ms; SQLite 1.9 ms; fusion under 0.1 ms. BM25, not Pinecone, is the slow step.
  - Reports: `eval/results/retrieval_v1_both_20261218T053738Z.json`, `eval/results/retrieval_v2_both_20261218T053531Z.json`. A first v1 run with coarse span timings was deleted after the precise-duration fix (its recall was identical).

#### Review (round 1)
Four findings, each confirmed in the code first; all fixed.

| Finding (reviewer) | Confirmed | Fix | After the fix |
|---|---|---|---|
| 🔴 Concurrent evals can overwrite a report | ✅ `check_output()` ran before retrieval; `write_text_atomic()` publishes with `os.replace()`, which replaces silently | New `fileutils.write_text_new()`: temporary file, then a hard link to the destination, which fails if it exists, whenever it appeared. `publish()` keeps a report whose path was taken under a new sibling name and the run exits 4. Default names add a random suffix, so runs in the same second differ. The early check stays as a friendly refusal only | Tests: a path created after the check keeps the other run's content, the report lands beside it, exit 4, no temporary file left; `write_text_new` refuses an existing file; two default names in one second differ |
| 🔴 The frozen recall@10 is shown at any cutoff | ✅ | Shown only at `--top-k 10` (`FROZEN_TOP_K`); other cutoffs say there is no frozen value | Test: a `--top-k 5` run prints neither 0.550 nor 0.738; `--top-k 10` prints both |
| 🟠 The span check counts totals per gold set | ✅ a missing span on one question and a duplicate on another summed to the right total | `check_spans()`: per question, exactly one root span and exactly one of each step, a child of that root in the same trace (spans are filed by question ID through `evaluate_retrieval(before_each=...)`). Bad questions are named in the report (`span_problems`) and on stderr, and left out of the latency summary | Tests: Q001 without its BM25 span and Q002 with two fail the run naming both; a wrong parent or trace, and stray spans, are problems |
| 🟠 Gold validation accepts empty values | ✅ an empty ID or `hops: null` passed | Values checked before the retriever connects: ID, question, type and difficulty non-empty text; hops a whole number ≥ 1 (not a bool or a string); required papers non-blank | Tests: 10 new refusal cases; both real gold files still load |

- **Tests: 630 pass** (615 + 15). **The tests catch each weakness put back** (throwaway plugin, no source edited): the old publish 1 test fails; totals per gold set 3; keys-only validation 14; the frozen value at any cutoff 1.
- **Real check:** v2 on the 20 questions, 21 Pinecone reads, report in the scratchpad: no span problems (all 20 questions pass the per-question check), recall 0.492 as before.

#### Decisions
- Stage B starts with a diagnosis of the v2 drop (dense-only and BM25-only recall per version, as in Experiment 1) before any fix.

---

## Phase 2: Indexing

**Status:** ✅ Done and signed off, 2026-12-17; the reviewer closed the phase. Commits (local, branch `v2/phase-0-foundation`, not pushed): plan `1c6ba8e`, Stage A `832eb63`, Stage B `17d639e`, Stage C `670b7cf`, Stage D `4c23ebb`. Checkpoint 2 passed (see Stage D). The v2 index: 90,497 vectors in `paperpilot-v2`, pinned as `data/manifests/paperpilot-v2-artifacts.json`. History: The plan was revised before any code; in plan review round 1, decisions D1–D5 were approved and 4 of 4 findings confirmed and written into the plan (committed as `1c6ba8e`). **Stage A (2.0): ✅ done and signed off** (review round 1: 2 of 2 findings confirmed and fixed; committed as `832eb63`). **Stage B (2.1, 2.3, 2.4): ✅ done and signed off** (review round 1: 4 of 4 findings confirmed and fixed; review round 2: 1 of 1 confirmed and fixed; committed as `17d639e`); the real local build, redone in the new layout, is in `data/index_v2/`. **Stage C (2.2): ✅ code signed off and committed as `670b7cf`** (review rounds 1–4: 5 of 5, 4 of 4, 2 of 2, 1 of 1 findings confirmed and fixed); **uploaded and verified: 90,497 vectors in `paperpilot-v2`**, v1 untouched (45,799). **Stage D (2.5): ✅ code signed off** (review round 1: 4 of 4 findings confirmed and fixed); snapshot pinned; **Checkpoint 2 passed** (v2 verifies against Pinecone, a clean checkout restores v2 and answers a query against `paperpilot-v2`, v1 untouched, 595 tests pass). The empty index `paperpilot-v2` is created (v1's settings); no records uploaded yet** (the write-unit basis needs a trial, then approval for the full upload); 545 tests pass.

### Stage D: the v2 snapshot (2.5), ✅ code signed off; snapshot taken; Checkpoint 2 passed

#### What changed
| Item | Change |
|---|---|
| v2 layout | [artifacts.py](scripts/artifacts.py): `v2_layout()` reads the file list from the checkout, because v2's files have no fixed paths: the generation `CURRENT` names (chunk files, source record, ingestion and validation reports, `generation.json`), the versions `build.json` records (BM25, database, the verified upload's report), `build.json`, the enriched file, the upload log and `CURRENT` itself. Refused unless `build.json` was built from the generation `CURRENT` names and every stage, the verified upload included, is recorded |
| Snapshot | `snapshot --version v2` (the CLI picks the v2 layout for a version named `v2…`; `--layout` overrides). It holds the v2 build lock and the corpus publication lock while reading, so no build, upload or publication can change a file mid-pack. The pinned manifest adds `kind`, `generation` and `excluded`: the embeddings' SHA-256 (left out of the bundle, D3) |
| Checks | `check_structure_v2()`: BM25 ↔ child chunks (v1's check); SQLite `parent_chunks` = the parent file, `child_chunks` and `abstract_chunks` = the chunk files in order; `build.json` ↔ the generation `CURRENT` names (complete, hashes matching) and the file versions it recorded; the upload report and stage inputs ↔ all chunks and the enriched file; the upload log holds every record as uploaded |
| Restore | Writes `build.json` and `CURRENT` last, whatever the manifest's order, then checks that `CURRENT` resolves to the bundled generation with every hash matching. A `CURRENT` naming another generation is refused (nothing written) unless `--force` |
| verify --pinecone | For v2, the upload's own checks (2.2): settings, the complete ID set, a 200-record sample, self-queries. With the recorded embeddings present and unmodified, they are used; without them (a clean checkout), the records checked are embedded afresh with the pinned encoder (cosine ≥ 0.9999, D3). New `pinecone_store.corpus_records()` (records without vectors) and `verify_remote(embed=...)` |

#### Evidence
- **Tests: 582 pass** (545 + 37 in the new [test_artifacts_v2.py](tests/test_artifacts_v2.py); the 22 v1 artifact tests unchanged). On the tiny published corpus, a fake-encoder build and the fake Pinecone, laid out as a checkout:
  - the layout comes from `CURRENT` and `build.json`; a snapshot pins every file, leaves the embeddings out with their hashes pinned, and verifies;
  - refused: before the verified upload is recorded; while the build or publication lock is held; with a build made from another generation;
  - verify fails for each of the 15 files missing, and for a modified one; the structure check catches reordered child rows, a missing abstract row, a missing or extra parent row, a failed log entry and a wrong report count (each damage recorded in `build.json`, so only the check meant for it can catch it);
  - a restore into a clean checkout recreates `CURRENT`, which resolves to the bundled generation, and verifies; `build.json` and `CURRENT` are written last even when the manifest lists them first; another generation in `CURRENT` is refused with nothing written, then replaced with `--force`;
  - `verify --pinecone` passes with the recorded embeddings and, in a clean checkout, with fresh embeddings; a flipped remote vector fails it both ways.
- **The tests catch a weakened check:** with each removed, its test fails: pointers not last 1, no locks 2, child order 1, abstracts 1, parents 1, upload log 1, report count 1, remote result ignored 2, build from another generation 1.

#### Review (round 1)
Four findings, each confirmed in the code first; all fixed.

| Finding (reviewer) | Confirmed | Fix | After the fix |
|---|---|---|---|
| 🔴 A forced restore can overwrite frozen v1 files | ✅ the guard only checked that the resolved path is inside the checkout; a junction from a v2 BM25 folder to `data/index` passes, and the file names are the same as v1's | `_destination()`: the target must be exactly `root/rel`, every existing level resolving to itself (no link anywhere on the way), checked when staging and again just before each write; a v2 restore accepts only the v2 areas and never a v1 path | Tests: a forced restore through that junction is refused and v1's file is untouched; v1 paths, other folders and `..` are refused |
| 🟠 A snapshot can pin a stale database | ✅ the enriched file was compared with the upload's inputs only | The enriched file's SHA-256 must equal the upload's inputs, the database stage's inputs and the database's own `build_info`; the upload's embeddings inputs and the database's embeddings report must be the embeddings being pinned | Test: a citation change re-uploaded without rebuilding the database is refused; rebuilt, accepted. A changed embeddings input fails the check |
| 🟠 The upload log is checked by count only | ✅ | The exact uploaded ID set must equal the records, and the log's fingerprints in record order must hash to the upload's recorded digest (`records_sha256`) | Tests: one ID swapped for an unrelated one, and one fingerprint changed, each fail the check meant for it |
| 🟠 Restore runs without the locks | ✅ | A v2 restore takes the build lock, then the publication lock (`V2_LOCKS`, the snapshot's order), before checking or replacing anything | Tests: with either lock held, the restore is refused and writes nothing |

- **Tests: 595 pass** (582 + 13). With each fix undone, its tests fail: no link check 1, no v2-area check 5, database enriched 1, embeddings 1, log by count 1, no digest 1, no restore locks 2.
- **On the real build** (read-only): every check passes, the new ones included (90,497 records logged exactly, the digest matching, the database and the upload built from the same enriched file and embeddings).

#### The snapshot and Checkpoint 2 (2026-12-17)
- **Snapshot:** `snapshot --version v2` passed every check, wrote `data/snapshots/paperpilot-v2-artifacts.zip` (67 MB; git-ignored) and pinned `data/manifests/paperpilot-v2-artifacts.json` (tracked).
- **Checkpoint 2:**

| Item | Result |
|---|---|
| `verify --version v2 --pinecone` passes | ✅ BM25 ↔ chunks (89,694, terms identical) ↔ SQLite (27,877 parents; children and abstracts in order) ↔ `build.json` ↔ the upload log (90,497, exact IDs and digest); Pinecone: 90,497 vectors, the complete ID set, 200 sampled records (lowest cosine 1.0000000), 5 self-queries |
| A clean checkout restores the v2 bundle, `CURRENT` included, and completes a retrieval query against `paperpilot-v2` | ✅ A temporary git worktree with no data: the restore wrote `build.json` and `CURRENT` last, and `CURRENT` resolved to `20261128T231808Z-def548`, every hash matching. `verify --version v2 --pinecone` passed there with the sample **embedded afresh** (no embeddings in the checkout; lowest cosine 1.0000000). `HybridRetriever` (`PAPERPILOT_INDEX=v2`) loaded the restored BM25 and database and returned 5 results for a LoRA question, from `paperpilot-v2` |
| v1 is untouched | ✅ `verify --version v1 --pinecone` passes: 45,799 vectors |
| `pytest` passes, including the v1 write guards | ✅ 595 tests |

### Stage C: the Pinecone upload (2.2), ✅ code signed off (`670b7cf`), uploaded and verified

#### The real upload (2026-12-17, each run approved)
- **The write-unit basis, settled by a trial** (`--limit 800 --max-write-units 20000`): the console showed **3.7K WU**, against estimates of 3,645 (stored size) and 18,583 (JSON). Pinecone bills by stored size, so the full upload was about 413,000 WU, not 2.1M.
- **Run 1** (`--write-unit-basis record --max-write-units 450000`): 83,680 records sent, then it stopped at the cap as designed. Two batches (128 records) failed three times on "Failed to connect" and never landed; every retry after a connection error counts against the cap as a possible replacement, so the cap's conservative running count (449,866) ran out with 6,689 unsent. The log matched the remote listing exactly.
- **Run 2** (`--max-write-units 80000`): the remaining 6,817 sent (the 128 priced as possible replacements, round 3). **Verification passed:** 90,497 vectors, the complete ID set (0 missing, 0 extra), 200 sampled records (lowest cosine 1.0000000, metadata equal), 5 self-queries on unique texts. Recorded in `build.json` (`pinecone/v-20261218T035534Z-495669`).
- **v1 untouched:** `verify --version v1 --pinecone` passes, `paperpilot` holds 45,799 vectors. Deletion protection on `paperpilot` is on.


#### What changed
| Item | Change |
|---|---|
| Commands | [pinecone_store.py](src/retrieval/pinecone_store.py) rewritten. **Plan** (the default): reads the build and the remote index and reports what an upload would send, with estimated write units and storage; writes nothing, locally or remotely. **`--verify`**: the verification alone; writes nothing. **`--upload --max-write-units N`**: creates the index if needed, uploads, verifies, records. An estimate over `N`, or no `N`, is refused before anything is created or sent |
| Records | One per child and abstract (90,497), from the recorded embeddings (bytes hash-checked) and v1's metadata fields. Counts use `parse_count()` (never truncated), years `parse_year()`, the enriched file joined by clean ID. A chunked paper missing from the enriched file, or a malformed count, is refused (v1 gave 0, the v2 database refuses). Each record's fingerprint is the SHA-256 of the ID, the float32 vector bytes and the canonical metadata |
| Index | `paperpilot-v2` (the layout's; `paperpilot` refused by the Stage A guard), created with v1's settings (new `PINECONE_METRIC` / `PINECONE_CLOUD` / `PINECONE_REGION` in `config.py`) and the embeddings' dimension. An existing index with another dimension, metric or region is refused |
| Upload log | `upload_log.sqlite`, apart from the database. Key: index name, host, namespace, record ID; with the build, fingerprint, `uploaded`/`failed` and error. A resume lists the remote IDs and skips a record only if it is logged as uploaded for this destination, with the same fingerprint, and present remotely. Batches of 100; 3 tries per batch with backoff; a failed batch is logged as failed; 3 failed batches in a row stop the run. The log is opened for writing only once the upload goes ahead; a log that is a link (or hard link) is refused |
| Verification | Settle (wait for the namespace count, up to 300 s), the complete ID set (none missing, none extra), a 200-record sample (cosine ≥ 0.9999 and metadata; Pinecone's float numbers compared as numbers), 5 self-queries. Stale extra IDs are reported, never deleted |
| Recording | A verified upload is recorded in `build.json` as stage `pinecone`, with `pinecone/v-<id>/upload_report.json` (new `IndexLayout.pinecone_dir`, added to the layout guard). Its inputs include the embeddings' output hashes, the enriched file's SHA-256, a digest of every record fingerprint and the destination host |

#### Why
- **Resuming by ID or by log alone is wrong:** 28,416 IDs are shared with v1 (23,048 with other text), a corrected citation count changes a record without changing its vector, and a recreated or emptied index makes the log stale. Hence fingerprint + destination + remote presence.
- **A hard cap on write units** turns "approval needed" into something the command enforces.

#### Evidence
- **Tests: 517 pass** (481 + 36). The new [test_pinecone_store.py](tests/test_pinecone_store.py) (35 tests) uses a fake Pinecone client (hosts, paged ID lists, float metadata, late counts, failures and Ctrl+C on demand), covering every test the plan lists for 2.2, and more:
  - metadata: v1's fields; 228,510 / 12,345 kept; a versioned enriched ID joins; a missing paper or `"12k"` is refused before any call;
  - the plan writes nothing anywhere and, after an upload, lists nothing to send; no cap or an estimate over the cap: no create, no upsert, no log file;
  - the v1 index name, or no published corpus: no Pinecone call; an existing index with another dimension, metric or region: refused; a hard-linked log: refused;
  - an upload creates the index with v1's settings, sends each record once in batches, verifies and records the stage and its report; writes nothing outside the build folder;
  - a resume skips only records logged, unchanged and present (a deleted, a re-fingerprinted and a failed record are sent); a changed vector is re-sent; **a citation-only change re-sends only that paper's records, with the shards and the embeddings stage unchanged**; failed batches stay failed (backoff 2 s, 4 s), the stage isn't recorded, and a re-run sends only them; 3 failed batches in a row stop the run; a Ctrl+C mid-upload resumes with only the rest; **a database rebuild halfway through leaves the log byte-identical and the resume sends only the rest**; an emptied index gets every record; a recreated index (new host) gets every record;
  - verification: passes and writes nothing; fails on a missing ID and on a stale extra ID with the count unchanged (**the ID-set check itself, with no sample**), a wrong vector and wrong metadata (the sample); waits for counts to settle; ties between identical texts pass, ties with other text don't.
- **The tests catch a weakened protection** (throwaway plugin, no source edited): resume by ID alone, 3 tests fail; trusting the log without the remote list, 2; log entries from any host, 1; failed batches logged as uploaded, 1; v1's truncation, 4; a count-only ID check, 1 (the stale-extra case); no cap, 2; no settings check, 3.
- **The plan on the real build, offline** (a client with no indexes; no network, nothing written): 90,497 records, **about 413,000 write units, about 413 MB** (plan: about 420,000 and 0.42 GB); 4,559 bytes per record on average; ResNet 228,510 in all 115 of its chunks; 90,155 records with unique text, the largest identical group 10 (plan: 342 children in groups).

#### Decisions
- **Self-queries prefer unique texts;** only when there are too few (never on the real corpus) do they use chunks that share their text, asking for enough matches to hold all the twins, under the plan's tie rule. The test corpus gives its three papers identical texts, so the end-to-end tests exercise the tie rule.
- **The write-unit estimate** is about 1 unit per 1,000 bytes of record (ID + 4 bytes per dimension + metadata), at least 5 per request. Pinecone's console shows the real usage.
- **Extra remote IDs are never deleted** by the upload; verification fails and names them.

#### Review (round 1)
Five findings, each reproduced first (a throwaway test against the code as it was, plus the installed client and Pinecone's docs for the two P1 limits). All five held; all are fixed.

| Finding (reviewer) | Reproduced | Fix | After the fix |
|---|---|---|---|
| 🔴 Batches over Pinecone's 2 MB request limit | ✅ The installed client encodes 100 real records as **2.32 MB** of JSON (about 23 KB a record, five times the stored size); the docs: "1,000 records, up to 2 MB total" | Batches packed by each record's encoded size, up to 1.5 MB (`size_batches`, `MAX_REQUEST_BYTES`); a request rejected for its size (HTTP 413, or 400 naming the size) is split in half and both halves sent; a single record rejected is logged as failed | Real build: 1,415 requests of up to 64 records, the largest 1.49 MB. Tests: batches stay under the limit and keep every record in order; **real-size batches, encoded by the installed client itself, are under 2,000,000 bytes**; a fake that rejects anything over two records still gets every record once |
| 🔴 The cap undercounts replacements and retries | ✅ a landed batch whose response timed out was sent again: 31 units against a cap of 25. Docs: "When an upsert modifies an existing record, the request also uses 1 WU for each 1 KB of the existing record" | The estimate counts a record present remotely as replaced. During sending, every attempt's cost is added to a running upper bound **before** it's made, and an attempt (a retry included) that would pass the cap isn't made; after a failed attempt the batch counts as present, so its retry is costed as a replacement | Tests, with a fake that charges as the docs describe: the plan's estimate covers a fresh upload and a citation change (replacements) exactly; with the cap at the estimate, a timed-out last batch isn't retried, the charge stays under the cap, the batch is logged failed and a re-run sends only it; a retry's replacement shows in the upper bound |
| 🔴 A partial re-upload leaves the old verification recorded | ✅ remote citations mixed 228,510 / 228,511 while `build.require("pinecone")` still passed | New `Build.unrecord()`: before an upload's first write to Pinecone, the stage's record is removed from `build.json`; it comes back only when the new verification passes. A plan, or an upload with nothing to send, leaves it alone | Tests: after the partial re-upload `require()` refuses; after a full one it passes again; nothing-to-send keeps the record |
| 🟠 A rerun can't repair what the verifier finds | ✅ a wrong remote citation failed verification twice; both runs skipped the record | When the upload's verification fails, the sampled records found missing or different are logged as failed, so the next run sends them | Test: the first run fails and marks the record; the second sends only it and the remote value is right |
| 🟠 Verification can run before an update is visible | ✅ one stale fetch after a citation update failed the upload (the count doesn't change, so the settle loop didn't wait) | Within the settle time limit, whatever failed is checked again every 30 s, and only that: the ID set is listed again only if it differed, only the failing sample records are fetched, only the failing self-queries repeated | Tests: two stale reads pass after two re-checks; a real mismatch still fails, stops at the time limit, and doesn't list the IDs again |

- **Tests: 529 pass** (517 + 12). With each fix undone in memory, its tests fail: count-only batches 2, no split 1, no replacement cost 2, no per-attempt cap 1, no unrecord 1, no mismatch marking 2, no re-check 2.
- **The plan on the real build, offline:** 90,497 records, 2,102 MB of requests; **about 2,103,000 write units if Pinecone counts the JSON request, about 413,000 if it counts stored sizes.** The docs say "1 WU for each 1 KB of the request" without saying which bytes. The cap is checked against the JSON figure by default (`--write-unit-basis request`, the upper bound); that is **more than the Starter plan's 2M write units a month**. Which basis applies needs settling before the real upload (see Deferred).

#### Review (round 2)
Four findings, each checked against the code first. All four held; all are fixed.

| Finding (reviewer) | Confirmed | Fix | After the fix |
|---|---|---|---|
| 🔴 Replacing a larger remote record can pass the cap | ✅ `attempt_units` priced the replaced record at the new record's size | Each remote record to be replaced is fetched first (reads only) and its own size counted (`existing_sizes`); one the fetch doesn't return counts as the largest record Pinecone accepts (`record_bound`). A retry after a write that may have landed counts the larger of the remote record and the one sent | Tests: a remote record padded by 30 KB, replaced with the cap at the estimate (fetched, not fetched, and retried after a landed timeout) stays under the cap; the bound covers a 512-byte ID with 40 KB of escaped metadata |
| 🔴 A failed verification can leave an old upload recorded | ✅ with nothing to send, `unrecord()` didn't run, so `build.require("pinecone")` still passed after a failed `--upload` | A failed verification removes the stage's record too | Test: a remote mismatch with nothing to send fails, `require()` refuses, and the repair run records it again |
| 🟠 A self-query finds a bad vector that reruns never repair | ✅ only sampled records were marked | After a failed self-query, the queried record and every record ranked above it are fetched and compared; those that differ are marked for resending | Tests: a flipped vector outside the sample is marked and resent by the next run; a record outranking a healthy one is the one marked |
| 🟠 The proposed low-cap trial would send nothing | ✅ the cap was compared with the whole upload's estimate (2.1M against 20,000) | `--limit K`: only the first K records to send; the plan and the cap use those alone. If that leaves records unsent, the run stops after sending: no verification, no record | Tests: a 3-record trial under a cap below the full estimate sends exactly those 3 and logs them; the next full run sends only the rest and records the stage; a limit covering everything is an ordinary upload; a limit under 1 is refused |

- **Tests: 538 pass** (529 + 9). With each fix undone, its tests fail: old size 3, no bound 1, retry not costed 1, no unrecord 1, self-query not marked 2, ranked-above not fetched 1, limit ignored 1, trial verified 1.
- **The trial plan on the real build** (`--limit 800`, reads only): about 18,583 write units on the JSON basis, about 3,645 on the stored basis.
- **`paperpilot-v2` created** (asked for; no write units): 1024 dimensions, cosine, serverless AWS us-east-1, empty. Deletion protection on `paperpilot` is now on (D5).

#### Review (round 3)
Two findings, both confirmed in the code; both fixed. One related gap found while checking, fixed too.

| Finding (reviewer) | Confirmed | Fix | After the fix |
|---|---|---|---|
| 🔴 A lagging listing makes replacements look new | ✅ only IDs in the listing were priced as replacements | A record logged for this destination but missing from the listing is priced as a replacement: its fetched size, or the bound if the fetch misses it too. The plan reports how many (`logged_but_unlisted`) | Tests: 4 uploaded records hidden from the listing (fetched, and hidden from the fetch too) stay within a cap at the estimate |
| 🟠 A log error can leave a failed verification current | ✅ the repair entries were written before `unrecord()` | `unrecord()` first, then the repair entries | Test: SQLite refusing the repair entries still leaves `require()` refusing |
| Related (found while checking): a Ctrl+C mid-request left the batch unlogged though it may have landed | ✅ | Each batch is logged as failed ("sent, not confirmed") before its first attempt, as uploaded once confirmed | Tests: an interrupted batch is logged as failed; one that landed, then hidden from the listing, is priced as a replacement on resume |

- **Tests: 542 pass** (538 + 4). With each fix undone, its tests fail: unlisted priced as new 3, no write-ahead 2, unrecord after the log write 1.

#### Review (round 4)
| Finding (reviewer) | Confirmed | Fix | After the fix |
|---|---|---|---|
| 🟠 A genuinely emptied index is too expensive to rebuild on paper | ✅ emptied on the same host, all 90,497 logged records fall back to the bound: about 22.7M WU (stored basis), 25.0M (JSON basis) | `confirm_empty()`: when the listing is empty and records are logged, the namespace counts as empty only if its count is 0, a fetch of up to 1,000 logged IDs returns none, and the count and listing still show nothing after 60 s. Then every record is a fresh insert. Otherwise the conservative pricing stays, and a refusal says to run again once the count shows 0. Reads only; the plan reports `confirmed_empty` | Tests: an emptied index plans exactly the fresh estimate and rebuilds within it; an empty listing and count with a logged record still fetchable, and an empty look that doesn't hold after the wait, are not confirmed |

- **Tests: 545 pass** (542 + 3). With each part undone, its test fails: no recovery path 1, no fetch probe 1, no second look 1.

#### Deferred
- **Which bytes Pinecone counts** (new, found while checking the review): about 413,000 or about 2,103,000 write units for the full upload. The console's usage panel shows the current month only, so the v1 upload can't settle it. The way: a trial, `--upload --limit 800 --max-write-units 20000` (estimate: 18,583 JSON / 3,645 stored), then the console's write units about an hour later. If it is the JSON size, the upload doesn't fit one month's allowance as it stands.
- **The real upload** (Stage C run): needs approval, then `--upload --max-write-units <cap>`. Afterwards `verify --version v1 --pinecone` must still show 45,799 vectors in `paperpilot`.
- **Verification on a clean checkout without the embeddings** (a fresh embedding of the sample): with `artifacts verify --version v2 --pinecone` in Stage D (2.5); `--verify` here needs the recorded embeddings.

### Stage B: local builds (2.1, 2.3, 2.4)

#### What changed
| Item | Change |
|---|---|
| 2.1 embeddings | [embedder.py](src/retrieval/embedder.py) rebuilt on `open_build()`:<br>• the model is loaded at the pinned revision with `local_files_only=True`, so the step makes no network request; `max_seq_length` is set to 512;<br>• **shards** of 4,096 rows (`embeddings/shards/<kind>-<n>.npy` + a `.json` sidecar holding the row IDs, the SHA-256 of each row's exact text, the encoder identity and the vectors' SHA-256). The vectors are written first and the sidecar last, each atomically, so an interrupted shard is never reused;<br>• a shard is **reused only if its IDs, text fingerprints and encoder identity all match** and its vectors match the sidecar's hash; anything else is embedded again. A finished shard is never rewritten;<br>• every block is checked before it's stored: one row per text, the right dimension, finite, unit length; float64 is stored as float32;<br>• **final files**, in the run's version folder `embeddings/v-<id>/` (review round 1): `embeddings_child.npy`, `embeddings_abstract.npy` (float32, row i = chunk i), their row-ordered ID lists, and `embeddings_report.json` (token counts per row, every text over 512 tokens, and one fingerprint of each kind's rows);<br>• the stage's inputs are the encoder identity (now including the dimension) and the files it reads; a completed stage loads no model |
| 2.1 check | [check_embeddings.py](src/retrieval/check_embeddings.py) rewritten, read-only (`open_build(read_only=True)`: no folder, no lock, no write, and refused when nothing is built; review round 1): the stage's files match their recorded SHA-256; the ID lists equal the chunk files, in order; float32, shape, finite, unit length; a random sample (64 per kind by default) is embedded again and compared (cosine ≥ 0.9999, D3; it reports how many are bit-identical); the texts over 512 tokens are listed |
| 2.3 database | New [database.py](src/retrieval/database.py) (`python -m src.retrieval.database`), split out of `pinecone_store`, which now stops only for 2.2. It builds `paperpilot_v2.db` **fresh, into a new version folder, `database/v-<id>/`, which counts once it is recorded** (review round 1):<br>• `papers`: the papers that have chunks (D2), joined by clean ID; a chunked paper missing from the enriched file stops the build;<br>• `parent_chunks`: v1's columns (the retriever reads them) plus the section positions;<br>• `child_chunks` (new): every child with `row_index`, its row in the chunk file, BM25 document and embedding row (for 3.3);<br>• `abstract_chunks` (new, D4): the exact text embedded, its source, its token count and `truncated`. The counts come from the embeddings report, and the rows must have the fingerprint the embedder recorded;<br>• `build_info`: the build, the generation, the SHA-256 of the chunk files, the enriched file and the embeddings report;<br>• foreign keys on (every child has its parent, every chunk its paper), then `foreign_key_check` and row counts against the inputs.<br>`parse_count()` never truncates and refuses anything that isn't a non-negative whole number (missing stays 0, as in v1); `parse_year()` is separate |
| 2.4 BM25 | [bm25_index.py](src/retrieval/bm25_index.py) rebuilt on `open_build()`: v1's tokenizer and `BM25Okapi` parameters, children only, into `bm25/`. Before recording, every document is compared with its child (same terms, same counts) and the ID list with the child IDs in order; both files are written into one version folder and switch together (review round 1). The stage's inputs include the tokenizer's source SHA-256, the `rank_bm25` version and the parameters |
| Plumbing | `fileutils.atomic_output()`: any file (binary, SQLite) is written beside its target and renamed in, or removed on error. `open_build(read_only=True)` for checkers. Version folders and `make_dir()` (review round 1). `encoder_identity()` adds the dimension |

#### Why
- **Resuming by ID alone is wrong for v2:** 28,416 chunk IDs are shared with v1, 23,048 of them with different text. The shard key is the exact text's fingerprint plus the encoder.
- **v1's database never updated a row** (`INSERT OR IGNORE`) and truncated counts. Measured on the real build: v1's `papers` disagrees with the enriched file for 13 papers; v2's for 0.
- **Token counts come with the embeddings:** "the exact text given to the encoder, and whether it was truncated" (D4) is something only the embedder knows, so the database reads it from the embeddings stage instead of tokenizing a second time.

#### Evidence
- **Tests: 455 pass** before review round 1 (473 after it, see below) (401 + 6 in [test_index_build.py](tests/test_index_build.py): the database builder joins every refusal case, and only the Pinecone upload still stops after the checks; + 48 in the new [test_index_v2_builds.py](tests/test_index_v2_builds.py)). They run on a tiny corpus published offline, with a fake, deterministic encoder (no GPU, no model):
  - **embeddings:** row i is the vector of chunk i's text, float32, unit length; a full build of all three stages writes only inside the build folder (the corpus, the v1 stand-ins and the enriched file byte-identical, no partial files left); a completed stage loads no model and writes nothing; an interrupted run resumes with only the missing shards, the finished ones byte-identical and untouched; a shard with no sidecar, with vectors changed after it, or with an unreadable sidecar is embedded again; a changed text under an existing ID re-embeds only its shard; a new model revision or library version re-embeds identical text; bad vectors (not normalized, wrong dimension, not finite) are refused with no shard written; the token-limit report; the layout's embeddings folder is the one used;
  - **the check:** passes and writes nothing; fails when a fresh embedding differs; refuses with nothing built (and creates nothing) or with a changed file;
  - **database:** needs the embeddings stage; row counts and order equal the chunk files; only papers with chunks; every child has its parent; an orphan child is refused with no database; 228,510 stays 228,510 and years parse; `parse_count` refuses `"12k"`, `-1`, `3.5`, `True`, `"1,234"`; a re-run with the same inputs does nothing, and after a citation change updates the row and `build_info`'s enriched hash; an interrupted build leaves no database, and leaves an existing one byte-identical; a paper missing from the enriched file is refused; abstract token counts and `truncated` come from the embeddings; abstract rows that weren't the ones embedded are refused;
  - **BM25:** document i has exactly child i's terms, the IDs are in order, v1's parameters; the check catches a reordered ID list and swapped documents; rebuilt only when its inputs change; an interrupted write leaves the previous files;
  - **the retriever** opens the v2 build: it loads the BM25 files, and reads parents, paper metadata (228,510) and the BM25-only fallback from the v2 database.
- **The tests catch a weakened protection** (a throwaway pytest plugin changed the code in memory; no source file was edited): reusing shards by ID alone (v1's rule) fails 3 tests; dropping the encoder from the key, 2; skipping the vectors' hash, 4; v1's truncating `safe_int()`, 6.
- **Real local build** (GPU and disk only, no network; generation `20261128T231808Z-def548`; everything in `data/index_v2/`):

  | Item | Result |
  |---|---|
  | Embeddings | 89,694 children in 22 shards + 803 abstracts in 1, on the RTX 5070 Laptop: **14 min 40 s**. Shapes (89,694, 1024) and (803, 1024), float32, all unit length |
  | Over 512 tokens | **Children: 0** (longest 374 tokens). **Abstracts: 4**: `2503.20201` (1,054 tokens, 4,424 chars), `2506.13923` (920), `2503.10664` (767), `2501.17510` (747); recorded as `truncated` in the database |
  | Re-run | "already built", nothing written (0.9 s); the same for the database and BM25 |
  | Check | **PASS**: 64 child and 64 abstract rows embedded again, **all 128 bit-identical** (lowest cosine 0.9999999, float rounding in the dot product) |
  | Loading | `embeddings_child.npy` in 0.08 s |
  | Database | 3.6 s. 803 papers, 27,877 parents, 89,694 children, 803 abstracts (4 truncated); `foreign_key_check` empty, `integrity_check` ok. ResNet 228,510 / 32,153 (v1: 2,285 / 3,215); "Attention is all you need" 177,284 / 19,856 (v1: 1,772 / 1,985); `2605.22675` 1 (v1: 0). **Every v2 count equals the enriched file; v1 differs for 13 papers** |
  | BM25 | 4.9 s. 89,694 documents, 0 term mismatches; 26 children have no terms under v1's tokenizer (e.g. "...") |
  | Sizes | embeddings 721 MB (360 MB of final files + the same again in shards), database 100 MB, BM25 37 MB |
  | v1 | `verify --version v1` passes; the corpus still resolves, hash-verified, to the same generation; `python -m src.retrieval.pinecone_store` still stops (exit 1) |

#### Review (round 1)
The reviewer re-ran all 455 tests and `verify --version v1` (both passed), and re-checked the real build: all 128 re-embedded rows bit-identical, all 89,694 BM25 rows matching in order and term counts, SQLite passing its integrity and foreign-key checks, every citation count equal to the enriched file. The reviewer agreed with the fresh database, the token counts from the embeddings and keeping the shards, and reported four gaps found with temporary fixtures. All four were reproduced here first, with a throwaway test file run against the code as it was: each happened as described. All four are fixed.

| Finding (reviewer) | Reproduced | Fix | After the fix |
|---|---|---|---|
| 🔴 Embedding shards can overwrite protected files: a Windows junction under `embeddings/shards` redirected the writes into a guarded v1 stand-in; the builder replaced a file there and recorded success | ✅ `child-00000.npy` in the protected stand-in was replaced, and the stage was recorded | `Build.make_dir()` creates a folder one level at a time. Each level is resolved and refused if it leads out of the build folder or into a protected path, before anything is created in it, and the stage writes to the resolved folder. The shard folder, the stage folders and the version folders all go through it. A file-level link is replaced by the rename, never written through | Refused, with nothing written through the link. Tests: a link at `embeddings/shards`, `embeddings`, `bm25` and `database`, each to a protected folder and to one outside the build (8 cases); the target is byte-identical afterwards and no stage is recorded |
| 🔴 An interrupted BM25 rebuild invalidates the previous build: with the ID list's write failing after the pickle was replaced, the old manifest rejected the files, while the retriever loaded the unrecorded pickle | ✅ the recorded stage no longer matched its files, and a reader of the fixed path loaded the new pickle. The database and the embeddings had the same gap: each replaced its files before recording them | **Version folders:**<br>• each run of a stage writes into a new `v-<id>` folder inside its stage folder, and `record()` names it in `build.json`. That one manifest write switches all of the stage's files at once;<br>• a run that stops before recording removes its folder and leaves the previous version recorded and valid. Once a new version is recorded, the older ones are deleted;<br>• readers open only recorded versions: `Build.stage_file()` and `read_output()` for the next stage and the check, and `committed_file()`, hash-checked, for the v2 retriever.<br>v2's database moves to `data/index_v2/database/` so that it has a stage folder; v1 keeps its fixed paths | Tests:<br>• for each of the three stages, a rebuild that writes everything but stops before recording leaves `build.json` byte-identical, the previous version untouched and still required, and the retriever on the previous files;<br>• the reviewer's exact case (the ID list's write fails);<br>• a recorded rebuild switches to the new version and removes the old one;<br>• the retriever refuses a recorded file that changed |
| 🟠 Resumed token counts can silently corrupt SQLite: a changed shard token count survived resume, passed `check_embeddings`, and falsely marked an abstract as truncated | ✅ the altered count reached the report and the database (`truncated` = 1), and the check passed | The shards hold vectors only. Every run counts every row's tokens again with the pinned tokenizer, whether its shard is reused or not. The check also counts them all again and compares them with the report (`--sample 0` skips this, as it skips the re-embedding) | Tests: an altered count in a sidecar is ignored on resume, and the report and the database get the tokenizer's counts; the check fails on one altered count in the report, even with its hashes rewritten to match |
| 🟡 The read-only checker creates a file: with `.build.lock` absent, `check_embeddings` recreated it and passed | ✅ the lock file was created | `open_build(read_only=True)` (was `create=False`) creates no folder, takes no lock and writes nothing. It reads `build.json` once and checks everything against that snapshot. Recorded versions never change (they are only deleted once replaced), so no lock is needed. A read-only build refuses `make_dir()`, `new_version()` and `record()` | Tests: with the lock absent, the whole temp tree is byte-identical after the check; the check runs while a build holds the lock; a read-only build refuses to write |

- **Tests: 473 pass** (455 + 18 new).
- **The tests catch each fix being undone** (the same throwaway-plugin method; no source file was edited):

  | Fix undone | Tests that fail |
  |---|---|
  | Folders made without the level-by-level check | 3 (the links at `shards`; at the other positions, the layout guard refuses them) |
  | Unrecorded versions kept and read | 12 |
  | The check trusting the report's token counts | the recount test |
  | The check taking the lock | 12 |

- **The real build, redone in the new layout** (GPU and disk only, no network):

  | Item | Result |
  |---|---|
  | Embeddings | All 23 shards reused (0 embedded); every token counted again, in **17 s** in total. Same results: 0 children and 4 abstracts over 512 tokens |
  | Database | 3.5 s, with the same row counts and 4 truncated abstracts |
  | BM25 | 5.1 s |
  | Check | Run with `.build.lock` deleted first: **PASS**. Every token count equals the tokenizer's, 128 of 128 re-embedded rows are bit-identical, and no lock file was created |
  | Retriever | Its v2 lookup opens `bm25/v-…/` and `database/v-…/`, hash check included, in 0.12 s. `integrity_check` ok, 0 foreign-key problems, ResNet 228,510 |
  | Old files | The unversioned build's 8 files were deleted once `build.json` no longer named them. The folder is 858 MB, as before |
  | v1 | `verify --version v1` passes; `pinecone_store` still exits 1 |

- **Accepted limits:**
  - **A running retriever should be restarted after a rebuild.** Its version is deleted once a newer one is recorded. On Windows, a file still open stays until a later run deletes it.
  - **A link swapped in while a build runs isn't caught.** The gap between checking a folder and writing into it remains open; the threat here is a link that is already in place.

#### Review (round 2)
One finding, reproduced first with a throwaway test (a real SIGINT raised right after `os.replace` puts in the new `build.json`): 6 of 6 cases failed (3 stages × first build / rebuild). Fixed.

| Finding (reviewer) | Reproduced | Fix | After the fix |
|---|---|---|---|
| 🔴 Ctrl+C can delete the newly published version: `record()` replaces `build.json`, then updates the in-memory manifest; a SIGINT in between made `new_version()`'s cleanup see the folder as unrecorded and delete it, while `build.json` named it. A fresh reader refused the stage | ✅ for embeddings, database and BM25, on a first build and on a rebuild | `new_version()`'s cleanup asks `build.json` **on disk** (`Build._recorded_on_disk()`) before deleting anything. It holds the build lock, as every writable build does. If the file on disk names the folder, the folder is kept and the in-memory manifest updated. If the file is unreadable or belongs to another build, the folder is kept too (uncertain). It's deleted only when the file names another version | Tests (8 new): a real SIGINT after the switch, for each stage, first build and rebuild, keeps the recorded folder, and `require()` passes; an unreadable `build.json` during cleanup keeps the folder, the recorded version stays in use, and the next recorded run removes the leftover; a switch that fails before `build.json` is replaced still removes the new folder |

- **Tests: 481 pass** (473 + 8). With the fix undone in memory, 7 of the 8 fail. The eighth (a failed switch still cleans up) guards against keeping too much and passes either way.
- **Real build:** untouched by the fix; `check_embeddings --sample 0` passes.
- **Accepted limit:** a folder kept by this rule but not in use stays on disk until the stage's next recorded run removes it. That covers an uncertain leftover, and the previous version after a Ctrl+C-after-switch rebuild. It uses disk only (up to about 360 MB for the embeddings) and is never read.

#### Decisions
- **A fresh database instead of upserts** (agreed in review round 1). The plan says `INSERT ... ON CONFLICT DO UPDATE`. Every build starts from an empty temporary file, so each run writes current values anyway (tested), and a key that occurs twice is an error rather than a silent overwrite. The plan's goal, updating rows instead of skipping them, holds.
- **The database depends on the embeddings stage** (its token counts; agreed in review round 1). A database rebuild needs a completed embeddings stage; a new encoder rebuilds the database too.
- **The device isn't part of the shard key;** it is recorded in each sidecar. The plan's identity (model, tokenizer, length, normalization, libraries) is the key; GPU and CPU vectors differ only within the D3 tolerance.
- **A missing citation count is 0**, as in v1 (the one S2 `not_found` paper); a malformed one stops the build.
- **The shards are kept** as the resume cache (agreed in review round 1), doubling the embeddings' disk use (git-ignored, and left out of the bundle, D3).

#### Deferred
- **Stage C** (2.2): the Pinecone upload, from these embeddings, with `parse_count()` for the metadata; needs the allowance check and approval.
- **Stage D** (2.5): the v2 snapshot, with `check_structure` extended to `child_chunks` and `abstract_chunks`; it reads the recorded versions (`committed_file()`), not fixed paths.
- **Phase 3:** the 4 truncated abstracts (with the 14 over 2,000 chars); the 26 children with no BM25 terms (with the 42 tiny chunks, 3.8); the retriever's BM25-only fallback switching to `child_chunks` (3.3).

### Stage A: plumbing and guards (2.0)

#### What changed
| Item | Change |
|---|---|
| Index versions | [config.py](src/config.py): one `IndexLayout` per version.<br>• **v1** is frozen: it has no build folder, and the same Pinecone index, BM25 folder and database as before.<br>• **v2** is `data/index_v2/` plus Pinecone `paperpilot-v2`.<br>`index_layout()` takes `PAPERPILOT_INDEX`, else `DEFAULT_INDEX = "v1"`. Also new: `EMBED_MODEL_REVISION` (`d4aa6901…`), `EMBED_MAX_SEQ_LENGTH` 512, and `V1_PINECONE_INDEX = "paperpilot"`, the pinned v1 name |
| Build guards | New [index_build.py](src/retrieval/index_build.py):<br>• `check_layout()`: every output lies inside the build folder; the folder overlaps no protected path (the v1 outputs, the corpus, staging, the raw and processed data, the snapshots and pins); the Pinecone index isn't v1's, whatever `PINECONE_INDEX_NAME` says;<br>• `require_published_corpus()`: `CURRENT` must exist and name a generation whose files match its `generation.json`;<br>• `preflight()` runs both and writes nothing |
| Build manifest | `open_build()` runs `preflight()`, and only then creates the build folder, takes a lock and opens `build.json`. `build.json` records the corpus generation and the chunk files' SHA-256; one build folder belongs to one generation. Per stage, it records the inputs and the outputs' SHA-256:<br>• `completed()` counts a stage only for identical inputs and unchanged outputs;<br>• `record()` re-checks `CURRENT` first;<br>• `read_corpus()` parses only bytes whose hash was recorded;<br>• `output()` keeps paths inside the folder (no `..`).<br>`encoder_identity()` gives the model and its revision, the tokenizer revision, the maximum length, the normalization and the library versions |
| Builders | `embedder`, `bm25_index`, `check_embeddings` and `pinecone_store`: their v1 write code is removed. It read `data/chunks` and wrote `data/embeddings`, `data/index`, `data/paperpilot.db` and Pinecone `paperpilot`; it stays in git history. Each command now runs `preflight()`, then stops with exit 1 and "not rebuilt for v2 yet", naming its plan item. `pinecone_store` keeps its pure helpers (v1's metadata fields); `safe_int()`'s truncation is documented there and fixed in 2.2/2.3 |
| Retriever | `HybridRetriever(layout=None)` reads the given layout's index, BM25 files and database. The default is v1, exactly what it read before |
| Clean-ID join | `metadata.by_clean_id()`, used by `pinecone_store.load_enriched_map()` and `sanity_check.py` |
| `.gitignore` | Adds `data/index_v2/` (D1). It wasn't covered: `git check-ignore` found no rule for it until this line was added |

#### Why
- **The review's finding:** without `CURRENT`, the readers fall back to v1, so output guards alone could build a "v2" index from v1 chunks.
- **v1 defaults:** the old builders wrote v1's outputs by default; `python -m src.retrieval.pinecone_store` would have added rows to the frozen v1 database.
- **Code not yet rebuilt stops.** Keeping it running would let v1-era code (ID-only caches, truncated counts) produce v2 outputs. Phase 1 Stage B did the same: a stand-in validator kept every real run staged until Stage C.

#### Evidence
- **Tests: 401 pass** (318 + 83 in [test_index_build.py](tests/test_index_build.py), with each parametrized case counted; 13 of them added in review round 1, see below). They run on a tiny corpus published offline, with temp stand-ins for the v1 outputs:
  - **the guard**, on the real configuration:
    - the v2 layout passes and v1's is frozen;
    - each v1 output (database, BM25 folder, embeddings folder, chunks), a build folder containing or inside v1's or the corpus, the v1 index (both names) and an empty name are each refused;
    - the protected name equals the v1 manifest pinned in git;
  - **zero writes:**
    - every builder and `open_build()` is tried with `CURRENT` missing, naming a missing generation, naming `v1`, and with a chunk file changed at the same size;
    - each is refused, and the whole temp tree is byte-identical afterwards, with no build folder;
    - each builder also refuses each v1 output before writing anything;
    - with a valid corpus, each builder stops after the checks with nothing written;
  - **the manifest:**
    - opening records the generation and the hashes from `generation.json`, and writes only `build.json` and the lock;
    - reopening continues the same build;
    - a folder of another generation is refused, unchanged;
    - a corpus published during a build stops `record()`;
    - a stage counts only for the same inputs and unchanged outputs, also after reopening;
    - outputs outside the folder, or missing, are refused;
    - a chunk file changed after opening is refused by `read_corpus()`;
    - a second build is locked out;
    - a new model revision changes the encoder identity;
  - **the retriever:**
    - `index_layout()` defaults to v1 and follows `PAPERPILOT_INDEX`;
    - v1's layout equals the constants it read before;
    - with fake model and Pinecone objects, `HybridRetriever` reads the layout it's given, and defaults to v1;
  - **the join:** versioned IDs join by clean ID, and duplicates raise.
- **The tests catch a weak guard.** A throwaway pytest plugin weakened the guard; no source file was edited.
  - With v1's fallback restored, all 20 zero-write cases fail.
  - With the hash check removed, the changed-file case fails for all 5 entry points.
- **On the real checkout:**
  - each command passed the checks on generation `20261128T231808Z-def548`, stopped with exit 1 and created no `data/index_v2/`;
  - a search through the default retriever used v1 (`paperpilot`, 44,999 BM25 documents) and returned results (one read-only query);
  - `verify --version v1` passes.

#### Review (round 1)
The reviewer re-ran all 388 tests and `verify --version v1` (both passed), then held the commit for two gaps found with temporary fixtures. After the fixes, the reviewer signed Stage A off. Both were reproduced here first: the new tests below failed on the code as it was (9, plus 4 builder cases), and pass after the fix.

| Finding (reviewer) | Reproduced | Fix | After the fix |
|---|---|---|---|
| 🔴 A build can record a stage after its corpus was superseded: `CURRENT` switched while `record()` hashed the outputs, the stage was still recorded, and `require()` accepted it | ✅ "DID NOT RAISE": `record()` checked `CURRENT` *before* hashing, so a switch during hashing went unseen | `record()` hashes first, then does the final `CURRENT` check and the manifest write while holding the **corpus publication lock**, so nothing can be published in between. While a publication holds the lock, the stage isn't recorded. `require()` checks `CURRENT` too | Refused, and the manifest is unchanged. Tests: `CURRENT` switched during output hashing; a stage recorded before `CURRENT` moved on is no longer required; a stage isn't recorded while a publisher holds the lock, and is once the lock is free |
| 🟠 The layout guard accepts overlapping outputs: a database path equal to `upload_log.sqlite` passed, so a database rebuild (2.3) could erase the upload log (2.2) | ✅ `check_layout()` accepted it on the real v2 layout | No two outputs may be equal or nested: database, BM25 folder, embeddings folder, `build.json`, upload log and the build lock | Refused. Tests: that exact configuration (directly, and through every builder, with zero writes); the database as `build.json` or as the lock; the BM25 folder equal to, or inside, the embeddings folder; the database inside the BM25 folder |

#### Decisions
- **No data in Stage A:** a builder not yet rebuilt stops after `preflight()`, without opening a build, so Stage A writes nothing even with a valid corpus.
- **A publication in progress blocks recording** (review round 1): `record()` refuses rather than waits. A publication changes `CURRENT`, which would refuse the record anyway.
- **v1's index is protected by name:** both the pinned `paperpilot` and whatever `PINECONE_INDEX` resolves to.
- **One build folder per generation:** a new generation needs a new folder; move the old one aside.
- **Stage inputs are per stage,** so a corrected citation count redoes only the stages that read the enriched file.

#### Deferred
- **Stage B** (2.1, 2.3, 2.4) rebuilds the builders on `open_build()`.
- **Still on v1, read-only:** `verify_pinecone.py` and `scripts/retrieval_sanity_check.py`. Their v2 checks come with 2.2 and 2.5. `app.py` and the eval scripts read v1's `DB_PATH` until Phase 3 switches retrieval.

### Plan revision (2026-11-28, before any code)

#### What changed (plan only)
- **Goal made explicit:** no Phase 2 step writes to a v1 file or to the v1 Pinecone index.
- **A measured starting point** (read-only, on the real data):
  - 90,497 vectors to build (89,694 children + 803 abstracts);
  - the Pinecone limits and budget;
  - the embedding speed;
  - the findings below.
- **Four stages:** A, plumbing and guards (2.0, new); B, local builds (2.1, 2.3, 2.4); C, Pinecone (2.2, after approval); D, snapshot (2.5) and Checkpoint 2.
- **2.2's problem corrected:** the old text said the v2 chunk IDs differ from v1's. They share the format, and many values.

#### Why (measured)
| Finding | Detail | Effect on the plan |
|---|---|---|
| v1 and v2 share chunk IDs | 28,416 IDs are in both versions; 23,048 of them hold different text (21,445 parents, 1,584 children, 19 abstracts) | Every output is new, and every resume check compares a fingerprint, not only the ID |
| v1 truncates large citation counts | `safe_int()` keeps the first 4 characters. 12 papers are wrong in v1's SQLite (ResNet 228,510 → 2,285; "Attention is all you need" 177,284 → 1,772), plus 4 influential-citation counts. The same function builds the Pinecone metadata. A 13th paper (`2605.22675`, 1 → 0) is a stale value left by `INSERT OR IGNORE` | 2.2 and 2.3 parse integers without truncating, and the database is built with upserts |
| The abstract returned isn't the one embedded | For an abstract hit the retriever returns the metadata abstract; it differs from the embedded text for 571 of 803 papers | 2.3 stores the embedded text (D4); the retriever change is in Phase 3 |
| Embedding is fast and repeatable | 115 chunks/s on the RTX 5070 Laptop (about 13 minutes for all). Re-runs are bit-identical, even with a different batch order. v1's vectors are reproduced exactly where the text is unchanged (78 children, cosine 1.000000) | The embeddings stay out of the bundle (D3) |
| Pinecone has room | Starter plan: 2 GB of storage, 5 indexes, 2M write units and 1M read units a month. In use: `paperpilot` (about 0.21 GB) and `medguide`, another project (about 0.03 GB). v2 adds about 0.42 GB; the upload is about 420,000 write units (estimates) | Stage C states its cost and waits for approval |

#### Plan review (round 1)
The reviewer approved D1–D5 and the stage order, with four revisions before coding. Each finding was re-checked here first:

| Finding (reviewer) | Re-checked | Revision |
|---|---|---|
| 🔴 Without `CURRENT`, `resolve_corpus()` returns v1 on purpose, so a fresh checkout could build a "v2" index from v1 chunks while every output-path guard passes | ✅ On an empty corpus folder it returns `v1` and `data/chunks/chunks_child.json` | Every builder requires a published, hash-verified v2 generation before writing anything; a missing `CURRENT` stops it with zero writes (the test is planned for Stage A; only v1's fallback was reproduced here). Restore recreates `CURRENT` and checks that it resolves to the bundled generation |
| 🟠 Resume identity: a citation fix changes the metadata, not the vector; a new encoder revision changes the vector, not the text | ✅ The draft fingerprinted only the text or vector, and loaded the model's latest revision (cached: `d4aa6901…`) | The encoder is pinned (model and tokenizer revision, library versions) and is part of the shard-reuse key. The enriched file's SHA-256 is recorded for the database build. Uploads fingerprint the whole record (ID, vector, metadata). Planned test: a citation-only change re-sends that record without re-embedding |
| 🟠 The upload log sits in the database that Stage B rebuilds; a recreated empty index would be skipped by an old log | ✅ The draft put `upserted_chunks` in `paperpilot_v2.db` and trusted the log alone | A separate `upload_log.sqlite`, bound to the destination (index, host, namespace) and the build. A record is skipped only if it's logged, its fingerprint matches **and** its ID is present remotely. Planned tests: a database rebuild mid-upload; an empty remote index with an old log |
| 🟠 Verification: a self-query can tie; a count can hide a swap | ✅ 146 identical-text groups cover 342 children (e.g. "..." 10 times); identical text gives identical vectors | Compare the complete remote ID set (about 906 read units); keep the sample checks; self-query only unique texts, or accept a tie with identical text |

Found while checking: Pinecone supports deletion protection for serverless indexes, but the installed client (3.2.2) can't set it, so D5 is a console setting.

#### Decisions
- **D1:** all v2 build outputs go in `data/index_v2/`.
- **D2:** the `papers` table holds the 803 papers with chunks; the two exclusions stay in the ingestion report.
- **D3:** embeddings are left out of the bundle. Bit-identical rebuilding counts as shown on the measured machine; checks on another machine use cosine ≥ 0.9999.
- **D4:** store the exact abstract text given to the encoder, and record whether it was truncated.
- **D5:** deletion protection for `paperpilot` where available (in the console); the code's v1 write guards stay either way.
- **Budget:** about 420,000 write units is the planning estimate for the first upload. Check the month's remaining allowance before asking for Stage C approval. The review authorizes no Pinecone changes.

---

## Phase 1: Ingestion

**Status:** ✅ Done and signed off, 2026-11-28; the reviewer closed the phase. Commits (local, branch `v2/phase-0-foundation`, not pushed): Stage A `a6c32e3`, Stage B `2c63b3f`, Stage C `79bd509`, Stage D `4a832d7`, Stage C sign-off `d637547`. The published corpus is generation `20261128T231808Z-def548`. Per stage: **Stage A (1.1–1.3): ✅ done and signed off** after two review rounds (5 of 5, then 3 of 3 findings confirmed and fixed). **Stage B (1.4–1.5): ✅ done and signed off** after two review rounds (5 of 5, then 1 of 1 findings confirmed and fixed). The reviewer approved the two revised exclusions. **Stage C (1.6, 1.8): ✅ done and signed off (commit `79bd509`). Review round 1: 2 of 2 findings confirmed and fixed; the offline dry run (7a) re-run and passed. The first real full run (7b) passed and, after approval, was published as generation `20261128T231808Z-def548`:** validation passed with 0 critical findings, the publication rules showed 0 problems, the output is byte-identical to the dry run, and v2 holds every word of v1's text. `data/corpus/CURRENT` now names it. **Stage D (1.7, 1.9): ✅ done and signed off**; 318 tests pass. After approval, the 804 empty `s2_topics` fields were removed from `papers_enriched.json`, with a backup first.

### Checkpoint 1

| Checkpoint item (plan) | Evidence |
|---|---|
| 1. Every target has an outcome; exclusions are named; coverage reconciles; no covered paper lost without an approved exclusion | Real run: 805 of 805 outcomes. The only papers without chunks are the 2 withdrawn ones, each under an approved `missing` exclusion. Body and abstract: 803 / 803, against v1's 803 / 800. Publication rules: 0 problems. Tests: a covered paper losing its body on identical inputs is refused by both the validator and the publisher (Stages B, C) |
| 2. A full run passes the size, parent-link and text-preservation checks against the source-section record; each rejection is proven by a test | Real run: validation passed, 0 of 21 critical checks triggered. Children max 499, p90 380; parents max 1,690. Every check has a failing fixture, and a test enforces that: empty corpus, omitted paper, omitted retained section, orphan, oversized child, p90 overshoot, and more (Stage C). Beyond the checkpoint: v2 keeps every word of v1's text |
| 3. Identical cached inputs replay to identical chunks; a successful GROBID retry changes only that paper | Tests: byte-identical chunk files on replay; a successful retry changes only the affected paper (Stage B). Real run: the chunk files and source record are byte-identical to the offline dry run's |
| 4. A partial or failed run leaves the last validated corpus usable; only a validated full run publishes, as one generation; an interrupted publication leaves one complete generation | Tests: partial runs, incomplete inputs, failed validation and files changed after validation don't publish; a crash before the move, after the move, or on the first publication leaves one complete generation (or v1) current (Stage B). Real publication: `CURRENT` resolves to the generation, and all 6 files match `generation.json` and the validator's stamp |

**Carried into Phase 2** (also listed in the plan): switch the index builders to `corpus.resolve_corpus()` together with their new v2 output paths, and join the enriched file by clean ID in `pinecone_store` and `sanity_check`.

### Stage D: enrichment cleanup (1.7, 1.9)

#### What changed
| Item | Change |
|---|---|
| 1.7 `s2_topics` | [semantic_scholar.py](src/ingestion/semantic_scholar.py) no longer writes `s2_topics`. It read `topics`, a field the enricher never requests, so the list was empty for every paper. Every other field it writes is unchanged |
| 1.7 data (approved) | `papers_enriched.json` held `"s2_topics": []` in 804 records (the 805th, S2 `not_found`, never had it). The enricher reuses `found` rows as they are, so the code change alone would never have removed it. A one-off script removed the key, after a dry run, with a backup first (`data/raw/backups/papers_enriched.before-1.7.json`, git-ignored). The file is git-ignored local data, so the commit doesn't contain it |
| 1.9 OpenAlex | `openalex_enricher.py` deleted (S2 was chosen; the file stays in git history). `OPENALEX_BASE_URL` and `OPENALEX_MAILTO`, used only by it, are gone from `config.py`. `.env` had no `OPENALEX_MAILTO` line |

#### Why
- **`s2_topics`:** empty for all 805 papers, and nothing reads it. Pinecone metadata and SQLite take named fields only (`citation_count`, `influential_citation_count`, `s2_tldr`); no retrieval, agent, eval or API code reads it.
- **OpenAlex:** it wrote the same `papers_enriched.json` and `paper_references.json` as the S2 enricher, so running it would have replaced the S2 citation counts, TLDRs and references.

#### Evidence
- **Tests: 318 pass** (313 + 5 in [test_enrichment_cleanup.py](tests/test_enrichment_cleanup.py)):
  - a found paper, whose faked S2 answer even includes `topics`, gets exactly the expected fields; its citation counts, TLDR and references are unchanged, and the non-arXiv reference is still dropped;
  - a paper S2 doesn't know gets exactly the expected fields;
  - the enricher doesn't request topics;
  - the OpenAlex module can't be found or imported;
  - `config` has no OpenAlex setting.

  Run on the Stage C code (a temporary worktree at `79bd509`), the 3 tests aimed at the change fail; the other 2 guard behaviour that already held.
- **Leftovers:** no code mentions `openalex` or `s2_topics`, except the hardcoded `"source": "openalex"` label in [manifest.py](src/ingestion/manifest.py), which the Phase 8 table already lists.
- **Data dry run** (nothing written; SHA-256 `65a8ccc1…` before and after): all 804 values are `[]`; removing the key deletes exactly 804 identical lines (`"s2_topics": [],`) and changes no other byte. The file's own formatting (CRLF, indent 2, no trailing newline) is reproduced exactly; the new SHA-256 would be `7adff8ea…`.
- **Data cleanup applied** (approved). The backup matches the original (`65a8ccc1…`), and the new file is `7adff8ea…`, as the dry run predicted. Checked against the backup afterwards:
  - all 805 records are present, with the same IDs in the same order;
  - every other field is identical, in value and in key order;
  - only the 804 records that had the key changed, and every removed value was `[]`;
  - the new bytes are the backup's bytes minus exactly those 804 lines.

  The seed check (`fetch_seed_papers --check`) still passes for both files.

#### Review
Signed off.

#### Deferred
- **Docs:** `INGESTION.md` still says `s2_topics` is captured. That's Phase 8 (already listed).
- **If topics are ever wanted:** follow plan 1.7 (`s2FieldsOfStudy`, stored as `s2_fields_of_study`, backfilled without touching the found records).

### Stage C: the shared chunker and the validator (1.6, 1.8)

#### What changed
| Item | Change |
|---|---|
| 1.6 chunker | New [chunker.py](src/ingestion/chunker.py), one chunker for GROBID and the fallback (v1's `grobid_chunker.py` and the fallback's copy are gone):<br>• the only change to the text is whitespace (every run becomes one space);<br>• parents: about 1,500 chars, at most 2,000; never across a section boundary; no overlap;<br>• whole paragraphs are packed; a paragraph that's too long is split by sentences, a sentence by words, and one oversized token by characters;<br>• pieces are balanced, and a parent leftover under 200 chars joins the previous parent;<br>• a short section is a parent of its own, never dropped;<br>• children: about 400 new chars, cut the same way inside their parent;<br>• overlap follows the agreed rule (capped at 50 chars, counted in the child's size): at a sentence boundary, the previous sentence if it is 50 chars or less, otherwise none; inside a long sentence, up to 50 chars starting at a word; inside one token, none;<br>• every chunk records `section_index`, `char_start`, `char_end` (and children `overlap_chars`), positions in the section's normalized text;<br>• the abstract is GROBID's, or the metadata abstract when GROBID's is empty (`abstract_source`);<br>• identical inputs give identical chunks |
| 1.6 source record | `source_sections.json`, one entry per target in target order: every section the extraction found, in extraction order (`index`, which identifies it, since headings repeat), with heading, `section_num`, status (`retained`, `skipped` + reason, or `empty`), length and the SHA-256 of its whitespace-normalized text, plus the abstract's source and fingerprint. It is computed from the extracted text, not from the chunks. It is validated and published with the chunk files |
| 1.6 skip policy | Only the fallback skips anything: a reference list (reason `reference_list`). It needs a standalone "References" or "Bibliography" heading **and** evidence: at least 5 recognised entries, recorded as `reference_entries` (review round 1). GROBID skips nothing. `chunker.policy_status()` is the whole policy, as one function of the method, heading, length and evidence that the record holds |
| 1.6 fallback | [pymupdf_fallback.py](src/ingestion/pymupdf_fallback.py) now only extracts:<br>• the "40% letters or fewer" and "line holding only a number" filters are removed;<br>• a hyphen at a line end keeps its hyphen; only the line break goes;<br>• a heading must be the whole line;<br>• a reference-list section is cut where the list ends (review round 1, `split_reference_lists`). An entry ends on a line holding a year and ending with ".". The list stops at the first line that starts other material ("Figure N", "Table N", "Algorithm N", "Suppl…", "Appendix", an all-caps heading, or an appendix letter followed by a caps title), or after 40 lines without a year. It ends after its last complete entry; the text after it becomes a separate, retained section with no heading. With fewer than 5 entries the section stays whole and is retained |
| 1.8 validator | [validator.py](src/ingestion/validator.py) replaced. `validate_candidate(staging_dir)` reads through `corpus.read_candidate()`, returns those hashes as `validated_files` and writes nothing. It has 21 critical checks:<br>• **the run:** partial presented as full; empty corpus; outcomes, or the source record, not matching the targets; a section status the skip policy doesn't give for its method, heading, length and evidence (`status_not_by_policy`, review round 1); a target without chunks and without a recorded reason; outcome counts disagreeing with the chunks;<br>• **the chunks:** duplicate IDs; malformed chunks; orphans; a child not contained in its parent at its stated position; child > 600; parent > 2,000; child p90 > 500 (nearest rank, whole corpus); a child equal to a parent over 600; bad overlap;<br>• **the text:** a retained section without chunks; a section its parents don't reproduce exactly; a parent its children don't cover; chunks outside a retained section; an abstract that doesn't match its source.<br>Coverage loss and approved exclusions stay with the publisher, under the lock. The command line is read-only: `python -m src.ingestion.validator <staging dir>`, and `--chunks-only <folder>` for any chunk folder |
| Pipeline, corpus, config | The real validator is the default (the stand-in is gone). `corpus.SOURCE_FILE` is in `VALIDATED_FILES` and `PUBLISHED_FILES`. The report adds `abstract_sources`, `sections` and `skipped_sections`, and each outcome adds `sections`. `config.py` adds `PARENT_MAX_CHARS` 2,000, `CHILD_MAX_CHARS` 600 and `CHILD_P90_MAX_CHARS` 500; `CHUNK_OVERLAP` stays 50, now a cap |

#### Why (measured on the v1 data, read-only)
- **Sizes:** 31.6% of children equal their parent (14,205, of which 9,085 have a parent over 600). 35% of children are over 600, the child p90 is 1,077 and the max is 64,700. 537 parents are over 2,000. v1 never split a paragraph (15,626 paragraphs are over 600). The fallback's children reached 6,748 chars, because PyMuPDF text has almost no blank lines.
- **Lost text:**
  - 448 sections under 100 chars (25,980 chars, 237 papers);
  - v1's `<[^>]+>` rule: 90,414 chars of real text in 181 papers (e.g. `<EOS>`, `x < 50 … >`; GROBID text holds no tags);
  - the "> 80 chars" chunk filter: 828 chars at parent level and about 12k at child level;
  - fallback: low-letter lines (536 and 319 lines in the two papers: table values, equation numbers) and lone-number lines (301 and 158). 7 sentence lines were swallowed as headings.
- **Skipping by heading is unsafe:**
  - in Adam (1412.6980, a seed paper), the "ACKNOWLEDGMENTS" section is the entire convergence proof;
  - in 2502.03692 it's a dataset description;
  - the only GROBID body sections headed "Reference" are content (1409.0473's example translations, 2310.17054's example outputs);
  - v1's list dropped 33 real appendix sections (55,588 chars) and a content section called "Sustainable funding".
- **The old validator** wrote into `data/chunks`, had no size checks and passed an empty corpus.

#### Evidence
- **Tests: 313 pass** (220 + 93: chunker 37, fallback 17, validator 38, pipeline +1 net). The chunker tests rebuild every section from the source text independently of the validator, then check that the validator agrees. They cover:
  - the plan's cases: long paragraph, giant sentence, short tail, child = short parent, empty section, short conclusion kept, Unicode and maths, the 64,700-char regression case (synthetic, plus the real cached file when present);
  - the reviewer's cases: two identically headed sections, `<EOS>`/maths/equation/numeric row on both paths (including the whole pipeline on the fallback), the overlap rule at every child boundary, "Fig. 2", a 2,500-char token.

  The validator has a failing fixture for every check, and a test enforces that. The fixtures include every child under 600 with the p90 over 500, a missing short conclusion while the paper keeps its other chunks, "no effect" → "noeffect", a v1-style `<…>` strip, and unauthorised skips (a GROBID section, and a fallback list relabelled "Results", given too little evidence or an unknown reason). A previously covered paper losing its body is refused by both the validator and the publisher.
- **The validator fails the v1 chunks** (`--chunks-only data/chunks`, exit 1, files byte-identical afterwards): 15,867 children > 600, 537 parents > 2,000, p90 1,077, 9,085 children equal to a parent over 600.
- **Offline dry run (7a, approved), re-run after review round 1** (the first run's figures differed only where the review's fixes apply):
  - **Setup:** the full pipeline over all 805 targets, reading a scratch copy of the GROBID cache and the local PDFs, writing only to a scratch folder, nothing published, 16.6 s.
  - **No network:** fakes replayed the known Stage B answers (HTTP 500 for the two GROBID failures, HTTP 404 for the two withdrawn papers); any other call would have raised.
  - **Nothing changed:** the metadata, exclusions, v1 chunks, GROBID cache and PDF folder were unchanged afterwards, and no `data/staging` or `data/corpus` folder exists.

  | Item | v1 | Dry run |
  |---|---|---|
  | Targets / outcomes | n/a | 805 / 805, full run, inputs complete |
  | Extraction | 801 GROBID + 2 fallback | 801 GROBID cache + 2 fallback (`grobid_failed`) + 2 without a PDF (404) |
  | Papers with body / abstract | 803 / 800 | **803 / 803**: none lost; abstracts gained for 2311.17301, 2404.05656, 2509.05006 (metadata, 1,098 / 1,147 / 1,009 chars) |
  | Abstract sources | n/a | 798 GROBID, 5 metadata (the 3 above + the 2 fallback papers) |
  | Sections | n/a | 15,718 retained, 2 skipped: only the reference lists of 2605.22748 (9,642 chars, 45 entries) and 2502.01456 (16,930 chars, 62 entries). The text after each list is retained (9,446 and 2,730 chars). Before the fix the two skipped sections were 19,089 and 19,661 chars |
  | Supplementary results | lost (skipped with the references) | **in the child chunks**: Figure S3 and "15 flights" (2605.22748); Figure 11, Table 4 and LIMITATIONS (2502.01456) |
  | 2311.17035 "Verbatim Extracted Text" | 1 child of 64,700 chars | all 4 retained (sections 33–36; 64,700 / 25,636 / 10,390 / 6,911 normalized chars), split within the limits |
  | Children | 44,999; median 460, p90 1,077, max 64,700 | **89,694; median 301, p90 380, max 499** (none over 500) |
  | Parents | 25,977; max 64,700 | 27,877; median 986, p90 1,379, max 1,690 |
  | Children with overlap | n/a | 5,048 (5.6%) |
  | Children equal to their parent | 14,205 | 3,186, all with a parent of 400 chars or less |
  | Validation | n/a | **passed, 0 critical findings** |
  | Publication rules (checked, not published) | n/a | **0 problems**: the two withdrawn papers match their approved exclusions |
  | Unauthorised skip (in memory only) | n/a | both skipped headings relabelled "Results": **rejected** (`status_not_by_policy`: 2); the candidate files unchanged |
- **Real full run (7b, approved)**, run `20261128T231808Z-def548`, first with `--no-publish`, so it stayed in `data/staging/` until it was approved:
  - **Setup:** GROBID 0.8.0 in Docker, bound to `127.0.0.1` and stopped afterwards; all 805 targets; 91 s.
  - **Network:** 2 GROBID requests (the HTTP 500 papers) and 2 arXiv requests (the withdrawn papers). The other 803 PDFs were cached and 801 GROBID extractions were reused.

  | Item | Result |
  |---|---|
  | Targets / outcomes | 805 / 805; full run, inputs complete, built on v1 |
  | `2502.01456` | GROBID HTTP 500 again (log: `fromIndex(48) > toIndex(47)`), then the fallback: 206 children, 53 parents, metadata abstract; 18 sections retained, 1 skipped |
  | `2605.22748` | GROBID HTTP 500 again (log: `pdfalto` exit 139), then the fallback: 243 children, 53 parents, metadata abstract; 7 sections retained, 1 skipped |
  | `2505.15075` / `2508.06944` | HTTP 404 (`…v5` / `…v3`, both withdrawn), so no chunks, reason `pdf_not_found`; both match their approved exclusions |
  | Papers with body / abstract | **803 / 803** (abstracts: 798 GROBID, 5 metadata) |
  | Sections | 15,718 retained, 2 skipped, 0 empty. The skipped ones are the reference lists only: 2605.22748 section 6 (9,642 chars, 45 entries) and 2502.01456 section 12 (16,930 chars, 62 entries) |
  | Children | 89,694; median 301, p90 380, p99 430, max 499; 5,048 with overlap (max 50) |
  | Parents | 27,877; median 986, p90 1,379, max 1,690 |
  | Abstracts | 803; median 1,178, max 4,424 (14 over 2,000) |
  | Validation | **passed**, 0 of 21 critical checks triggered; re-validating with the read-only command line also passes |
  | Publication rules (checked, not published) | **0 problems** against v1: no paper loses its body or abstract; 3 abstracts gained (2311.17301, 2404.05656, 2509.05006) |
  | Same as the dry run? | **Yes:** the three chunk files and `source_sections.json` are byte-identical to the dry-run re-run, and all 805 outcomes match (apart from the GROBID attempt record) |

  - **Nothing else changed:** the metadata, enriched and exclusions files, the v1 chunks, all 803 GROBID cache files and all 803 PDFs have the same SHA-256 before and after. The two failure records were rewritten (their file times match the two GROBID errors) with the same bytes. Until publication there was no `data/corpus` folder.
  - **No v1 text lost** (a check beyond the validator's: it compares v2 with v1, not with v2's own source record). At first, 494 papers seemed to have fewer words in v2 (14,060 words, 0.34%). Both causes are v1's own changes to the text:
    - **v1 repeated text:** in 1,115 places, a v1 parent began by repeating the end of the parent before it (16,109 words). v2 parents don't overlap;
    - **v1 deleted `<…>` spans:** 530 v1 sentences in 181 papers aren't in v2 as written. Every one of them is found once v1's own rule (`<[^>]+>` removed) is applied to the v2 text.

    With v1's repeats removed and its rule applied to v2, v2 holds **every v1 word in all 801 GROBID papers and in 2502.01456**. In 2605.22748 only the word `ACKNOWLEDGMENTS` is left over, and v2 keeps it as that section's heading.
  - **Published (approved)** through `corpus.publish()`: published against v1 with 0 problems, generation `20261128T231808Z-def548`. Checked afterwards:
    - `CURRENT` holds that name, and `resolve_corpus(verify_hashes=True)` resolves to it;
    - all 6 published files match `generation.json` (SHA-256 and size), and the 5 validated files match the validator's stamp;
    - `generation.json` records `previous: v1` and coverage 803 body / 803 abstract;
    - the staging folder was moved in whole (it's gone from `data/staging/`);
    - re-validating the published folder passes, and `verify --version v1` still passes.
- `verify --version v1` passes.

#### Decisions
- **Skip policy (1A):** skip only reference lists, only in the fallback, and only as far as the list demonstrably goes; when the end is uncertain, the text is kept. Appendices, acknowledgements, limitations and everything else are kept.
- **Junk sections (2A):** the four "Verbatim Extracted Text" sections of 2311.17035 stay. They are the evidence of what the paper's experiment recovered, and they become candidates for the 3.8 filtering experiment (plan updated). An automatic filter was rejected: three simple rules flagged 52 sections, many of them real introductions that are one long paragraph.
- **Overlap:** the reviewer's sentence-aware rule, capped at 50 chars, with zero parent overlap. 50 is a starting cap; 3.8 can compare 0 / 50 / 100.
- **Fingerprint:** whitespace collapsed to single spaces, so word boundaries are kept. The first proposal (whitespace removed) would not have seen "no effect" → "noeffect" (shown: same hash).
- **Short sections** are their own parent (the reviewer allowed it), not merged into a neighbouring section. Each section then reconstructs on its own and keeps its own label.
- **Fallback hyphens:** keep the hyphen, drop the line break. v1's join fused real compounds (`real-world` → `realworld`, `7B-Base` → `7BBase`); now a broken word shows a hyphen (`inher-ent`), but nothing is deleted.
- **Division of work:** the validator checks the candidate's internal consistency; the publisher checks coverage loss and exclusions against the current generation, under the lock.

#### Plan review (before code)
The reviewer approved the Stage C plan with 1A, 2A and a 50-char overlap cap. Each claim was checked on the data and the code before coding:

| Reviewer claim | Holds? | Detail |
|---|---|---|
| The four "Verbatim" sections share a heading and have blank section numbers; the longest is 64,723 chars | ✅ | Sections 33–36 |
| A fingerprint must keep word boundaries | ✅ | With whitespace removed, "no effect" and "noeffect" hash the same; collapsing to one space separates them and still ignores line wraps |
| The fallback's letter filter drops equations and numeric rows | ✅, and more | 536 and 319 lines; the lone-number filter also drops 301 and 158 lines, so both were removed |
| "References to prior work" and "Models…" lines must survive the fallback | Partly | "References to prior work" was swallowed and skipped. "Models…" wasn't affected, but "Model performance…" and "model with the same tokenizer…" were. The whole-line rule fixes both |
| Skip only reference lists | ✅, narrowed | On the GROBID path even that is unsafe: its only "Reference" sections are content, so the policy applies to the fallback only |

#### Review (round 1)
The reviewer re-ran the 297 tests, re-validated the saved scratch candidate and ran `verify --version v1` (all seven pinned files match, 0 BM25 term-frequency mismatches across 44,999 documents). Both findings were reproduced here before fixing: the first on the two real PDFs (read-only), the second in memory on the saved candidate.

| Finding (reviewer) | Reproduced | Fix | After the fix |
|---|---|---|---|
| 🔴 Both skipped "reference lists" contain research results | ✅ In 2605.22748, reference 46 ends at line 210 and `SUPPLEMETARY MATERIAL` (misspelled in the PDF) follows, with Figure S3. In 2502.01456 the list ends at line 233, then the appendix, whose headings are split over two lines (`A` / `LIMITATIONS`), with Figure 11 and Table 4. The heading detector found where each list starts but not what follows it. v1 skipped the same spans | The section is cut after the list's last complete entry, and the text after it is a separate, retained section; with too little evidence, nothing is skipped. Tests: references followed by supplementary results; appendix headings split over two lines; a standalone bibliography (still skipped); too few entries; a 30-line author list; a figure/table line among years; and both real papers (when the PDFs are present) | Each skipped span ends exactly at its last reference. Figure S3, Figure 11 and Table 4 are in the child chunks of the re-run |
| 🟠 The validator accepts an unauthorised skip | ✅ With both skipped headings changed to "Results" (in memory), it still passed: it checked that `reference_list` is a known reason for the fallback, not that the heading qualifies | New check `status_not_by_policy`: every recorded status must equal `policy_status()` for its method, heading, length and evidence, both ways. Failing fixtures: "Results" marked as `reference_list`, too little evidence, an unknown reason, a GROBID section marked skipped, and a qualifying list recorded as retained | Rejected, on the fixtures and on the re-run candidate |

#### Deferred and notes
- **Phase 2:** about **90,497 vectors** (89,694 children + 803 abstracts) against v1's 45,799, about twice the embedding and Pinecone storage. Children are smaller than the 400 target (median 301), because balanced packing splits a 985-char parent into three. 3.8's size sweep can revisit this.
- **Abstracts** stay one chunk. 14 are over 2,000 chars (max 4,424), more than BGE reads (512 tokens). For Phase 3.
- **Extraction scope (not Stage C):** the GROBID parser reads only `<p>` text inside body sections. Formulas, tables and figure captions (separate TEI elements) and the TEI back matter aren't extracted. This is 3.8 item 2, or a later decision.
- **Fallback limits that remain:** appendix headings split over two lines aren't recognised as headings, so the text after a reference list is one section with no heading (label `BODY`). A last entry whose final line has no year is kept as text (conservative). The end rule is tuned on the two real fallback papers, and their real-PDF test runs only on this machine.
- **Dry-run folders:** the first run's summary and cache copy were deleted when the script tried to replace that folder (Windows locked one directory). Its staged candidate, the one the reviewer re-validated, is intact. The re-run is in a new folder; the script now refuses to overwrite one.
- **The current corpus** is generation `20261128T231808Z-def548`. Only the ingestion-side readers follow `CURRENT`. The index builders still read v1's `data/chunks` until Phase 2 switches their inputs and outputs together. Each future run needs GROBID (the two HTTP 500s are retried every run) and arXiv (the two withdrawn PDFs).
- **Tiny chunks (for 3.8):** under the short-section rule, a GROBID section whose whole text is a fragment ("A", "We", "Step 1") is kept as its own parent and child. The real run has 42 parents of 10 chars or less (31 papers) and 166 of 50 or less. They are valid under the rules, but they'll be near-empty vectors in Phase 2. Whether to join them to a neighbour is a 3.8 question.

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
