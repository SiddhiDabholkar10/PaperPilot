"""
Retrieval eval (plan Phase 3): paper recall@10 of HybridRetriever on the gold sets.

    python -m eval.retrieval_eval --index v2                       # both gold sets
    python -m eval.retrieval_eval --index v1 --gold original20
    python -m eval.retrieval_eval --index v2 --gold checkpoint     # reviewed20 + expanded100
    python -m eval.retrieval_eval --index v2 --trace none          # + per-step latency
    python -m eval.retrieval_eval --index v2 --gold checkpoint --bm25 parent \
        --rrf-weights 1:1 --top-k-dense 30 --top-k-bm25 10         # plan 3.10 (opt-in)

The index is chosen on the command line, never from PAPERPILOT_INDEX, and each run writes a
new report under eval/results/ that records what it actually queried: the layout, the
resolved Pinecone index and its vector count, the local files, the gold file's SHA-256 and
the retrieval settings. Existing reports (and eval/baseline_v1/) are never overwritten.

Recall is computed exactly as before (and as the frozen v1 baseline was): for each question,
|required papers found in the results| / |required papers|, averaged over the questions.

Tracing: --trace EXPORTER turns it on (none = in-process only, console, otlp); without the
flag, PAPERPILOT_TRACING decides. While tracing is on, the report holds per-step latency
from the retriever's spans, and the run fails (exit 3) unless every question's retrieval
has exactly one root span with each of the five step spans under it.

Exit codes: 0 done; 2 a gold set refused (before any query); 3 spans wrong for some
question; 4 the report path appeared during the run (the report is kept under a new name).
"""
import argparse
import hashlib
import json
import math
import os
import statistics
import subprocess
import sys
import time
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from opentelemetry.sdk.trace import SpanProcessor

from src.config import (
    BASE_DIR, EVAL_DIR, GOLD_QUESTIONS_EXPANDED_FILE, GOLD_QUESTIONS_FILE, GOLD_QUESTIONS_REVIEWED20_FILE,
    BM25_LEVELS, INDEX_LAYOUTS, MAX_CHUNKS_PER_PAPER, RRF_WEIGHTS, TOP_K_BM25, TOP_K_DENSE, TRACING_EXPORTER,
    V1_PINECONE_INDEX, index_layout,
)
from src.fileutils import write_text_new

ELAPSED_ATTRIBUTE = "retrieval.elapsed_ms"  # = src.retrieval.retriever.ELAPSED_ATTRIBUTE (checked in tests)

GOLD_SETS = {"original20": GOLD_QUESTIONS_FILE, "expanded100": GOLD_QUESTIONS_EXPANDED_FILE,
             "reviewed20": GOLD_QUESTIONS_REVIEWED20_FILE}
# Named groups for --gold. "both" keeps its Stage A meaning; Checkpoint 3 is judged on "checkpoint"
# (the reviewed 20 and the 100), with v1 and v2 both run on it (plan, Checkpoint 3).
GOLD_GROUPS = {"both": ["original20", "expanded100"], "checkpoint": ["reviewed20", "expanded100"],
               "all": ["original20", "reviewed20", "expanded100"]}
RESULTS_DIR = EVAL_DIR / "results"
FROZEN_DIR = EVAL_DIR / "baseline_v1"
# The frozen v1 hybrid recall@10 (eval/baseline_v1/README.md). Shown next to a result only
# when the run uses the same cutoff: recall@20 beside 0.738 would look like a Checkpoint 3 pass.
# reviewed20 has none: v1 was never frozen on it, so compare with a v1 run on the same key.
FROZEN_V1_RECALL = {"original20": 0.550, "expanded100": 0.738}
FROZEN_TOP_K = 10
# The two gold files name two fields differently; each normalized field accepts these keys.
FIELD_ALIASES = {"type": ("type", "question_type"), "hops": ("required_hops", "hops")}
WARMUP_QUERY = "warm-up query: attention mechanism in transformers"


class GoldSetError(ValueError):
    """A gold set that can't be evaluated as it stands."""


def normalize_question(q: dict, where: str) -> dict:
    """One gold question in a single schema: id, question, type, difficulty, hops, required_papers."""
    if not isinstance(q, dict):
        raise GoldSetError(f"{where}: not an object")

    def pick(field):
        present = [k for k in FIELD_ALIASES[field] if k in q]
        if not present:
            raise GoldSetError(f"{where}: no {field!r} field (looked for {', '.join(FIELD_ALIASES[field])})")
        if len(present) > 1 and len({json.dumps(q[k]) for k in present}) > 1:
            raise GoldSetError(f"{where}: {present} disagree")
        return q[present[0]]

    def text(value, field):
        if not isinstance(value, str) or not value.strip():
            raise GoldSetError(f"{where}: {field!r} must be non-empty text, got {value!r}")
        return value

    for key in ("id", "question", "required_papers", "difficulty"):
        if key not in q:
            raise GoldSetError(f"{where}: no {key!r} field")
    required = q["required_papers"]
    if not isinstance(required, list) or not required or not all(isinstance(p, str) and p.strip() for p in required):
        raise GoldSetError(f"{where}: required_papers must be a non-empty list of IDs")
    hops = pick("hops")
    if isinstance(hops, bool) or not isinstance(hops, int) or hops < 1:
        raise GoldSetError(f"{where}: 'hops' must be a whole number of at least 1, got {hops!r}")
    return {
        "id": text(q["id"], "id"),
        "question": text(q["question"], "question"),
        "type": text(pick("type"), "type"),
        "difficulty": text(q["difficulty"], "difficulty"),
        "hops": hops,
        "required_papers": list(required),
    }


def load_gold(path: Path) -> tuple[list[dict], str]:
    """The normalized questions of a gold file and the file's SHA-256. Refuses a bad file whole."""
    data = path.read_bytes()
    questions = json.loads(data.decode("utf-8"))
    if not isinstance(questions, list) or not questions:
        raise GoldSetError(f"{path.name}: expected a non-empty list of questions")
    normalized = [normalize_question(q, f"{path.name}[{i}]") for i, q in enumerate(questions)]
    ids = [q["id"] for q in normalized]
    if len(set(ids)) != len(ids):
        raise GoldSetError(f"{path.name}: duplicate question IDs")
    return normalized, hashlib.sha256(data).hexdigest()


def evaluate_retrieval(
    questions: list[dict],
    retriever,
    top_k: int = 10,
    before_each=None,
) -> dict:
    """
    Paper recall@top_k per question (normalized questions, see normalize_question).
    `before_each(question_id)`, if given, is called just before each retrieval (the step
    timer uses it to file each question's spans under its ID).
    """

    results = []

    for q in questions:
        qid = q["id"]
        question = q["question"]
        required_papers = set(q["required_papers"])
        hops = q["hops"]

        if before_each is not None:
            before_each(qid)
        started = time.perf_counter()
        retrieved = retriever.retrieve(
            question,
            top_k=top_k,
            include_abstracts=True
        )
        latency_ms = (time.perf_counter() - started) * 1000
        retrieved_ids = {r.arxiv_id for r in retrieved}

        found = required_papers & retrieved_ids
        recall = len(found) / len(required_papers)

        result = {
            "id": qid,
            "question": question[:80],
            "type": q["type"],
            "difficulty": q["difficulty"],
            "required_papers": sorted(required_papers),
            "retrieved_papers": sorted(retrieved_ids),
            "found": sorted(found),
            "missed": sorted(required_papers - retrieved_ids),
            "recall": recall,
            "hops": hops,
            "latency_ms": round(latency_ms, 1),
            "top_results": [
                {
                    "arxiv_id": r.arxiv_id,
                    "chunk_id": r.chunk_id,
                    "title": r.title[:50],
                    "rrf_score": round(r.rrf_score, 4),
                    "citation_count": r.citation_count,
                    "retrieval_method": r.retrieval_method
                }
                for r in retrieved
            ]
        }
        results.append(result)

    avg_recall = sum(r["recall"] for r in results) / len(results)
    perfect_recall = sum(1 for r in results if r["recall"] == 1.0)
    zero_recall = sum(1 for r in results if r["recall"] == 0.0)

    return {
        "total_questions": len(results),
        "avg_recall": round(avg_recall, 3),
        "avg_recall_exact": avg_recall,
        "perfect_recall": perfect_recall,
        "zero_recall": zero_recall,
        "latency_ms": summarize([r["latency_ms"] for r in results]),
        "results": results
    }


def summarize(values: list[float]) -> dict:
    """n, mean, median and p90 (nearest rank) of a list of milliseconds."""
    if not values:
        return {"n": 0}
    ordered = sorted(values)
    p90 = ordered[min(len(ordered) - 1, max(0, -(-9 * len(ordered) // 10) - 1))]
    return {"n": len(values), "mean": round(statistics.fmean(values), 1),
            "median": round(statistics.median(values), 1), "p90": round(p90, 1)}


class StepTimer(SpanProcessor):
    """
    An OpenTelemetry span processor that records each retriever span (name, IDs, duration
    in ms) under the label of the question being retrieved (begin()).
    """

    def __init__(self, names):
        self.names = set(names)
        self.label = None
        self.records = []

    def begin(self, label):
        """File the spans that end from now on under `label` (a question ID)."""
        self.label = label

    def on_start(self, span, parent_context=None):
        pass

    def on_end(self, span):
        if span.name not in self.names:
            return
        # Prefer the span's perf_counter duration: its timestamps can be 15.6 ms coarse on Windows.
        precise = (span.attributes or {}).get(ELAPSED_ATTRIBUTE)
        if precise is not None:
            ms = float(precise)
        elif span.end_time and span.start_time:
            ms = (span.end_time - span.start_time) / 1e6
        else:
            ms = None
        self.records.append({
            "label": self.label, "name": span.name, "ms": ms,
            "trace_id": span.context.trace_id, "span_id": span.context.span_id,
            "parent_id": span.parent.span_id if span.parent is not None else None,
        })

    def take(self) -> list[dict]:
        """The records so far, and start again."""
        taken, self.records = self.records, []
        return taken

    def shutdown(self):
        pass

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


def check_spans(records: list[dict], question_ids: list[str], root: str, steps) -> tuple[dict, dict]:
    """
    Check each retrieval's spans on their own: exactly one `root` span per question, and
    exactly one of each step, a child of that root, in the same trace. Totals per gold set
    could hide a span missing on one question behind a duplicate on another.

    Returns (durations by span name, from the questions that pass; problems by question ID).
    """
    by_label = defaultdict(list)
    for r in records:
        by_label[r["label"]].append(r)
    problems = {}
    durations = defaultdict(list)
    expected = set(question_ids)
    for label in by_label:
        if label not in expected:
            problems[str(label)] = [f"{len(by_label[label])} spans outside any question"]
    for qid in question_ids:
        mine = by_label.get(qid, [])
        issues = []
        roots = [r for r in mine if r["name"] == root]
        if len(roots) != 1:
            issues.append(f"{len(roots)} {root} spans")
        else:
            top = roots[0]
            for step in steps:
                found = [r for r in mine if r["name"] == step]
                under = [r for r in found if r["parent_id"] == top["span_id"] and r["trace_id"] == top["trace_id"]]
                if len(found) != 1 or len(under) != 1:
                    issues.append(f"{step}: {len(found)} spans, {len(under)} under the root")
        if any(r["ms"] is None for r in mine):
            issues.append("a span without a duration")
        if issues:
            problems[qid] = issues
            continue
        for r in mine:
            durations[r["name"]].append(r["ms"])
    return dict(durations), problems


def _git_state() -> dict:
    def git(*args):
        return subprocess.run(["git", *args], cwd=BASE_DIR, capture_output=True, text=True,
                              timeout=30, check=True).stdout.strip()
    try:
        return {"commit": git("rev-parse", "HEAD"), "dirty": bool(git("status", "--porcelain"))}
    except Exception as exc:  # noqa: BLE001 - the report says so instead of failing the run
        return {"error": repr(exc)}


def _rel(path) -> str:
    path = Path(path).resolve()
    try:
        return path.relative_to(BASE_DIR.resolve()).as_posix()
    except ValueError:
        return str(path)


def describe_run(retriever, top_k: int) -> dict:
    """
    What this run queried, read from the retriever itself (not from the CLI's intent): the
    settings are the ones the retriever reports it uses (review of Stage B), so a report can't
    describe a prefix or cap other than the one that produced its results.
    """
    layout = retriever.layout
    settings = retriever.settings()
    run = {
        "index": layout.name,
        "pinecone_index": layout.pinecone_index,
        "db_path": _rel(retriever.db_path),
        "bm25_index": _rel(retriever.bm25_path),
        "top_k": top_k,
        "top_k_dense": settings["top_k_dense_default"],
        "top_k_bm25": settings["top_k_bm25_default"],
        "include_abstracts": True,
        "query_prefix": settings["query_prefix"],
        "max_chunks_per_paper": settings["max_chunks_per_paper"],
        "bm25_level": settings["bm25_level"],
        "rrf_weights": settings["rrf_weights"],
        "retriever_settings": settings,
        "env": {k: os.environ.get(k) for k in ("PAPERPILOT_INDEX", "PINECONE_INDEX_NAME")},
        "git": _git_state(),
    }
    if layout.name == "v1":
        run["v1_index_is_frozen_paperpilot"] = layout.pinecone_index == V1_PINECONE_INDEX
    if layout.root is not None:
        from src.retrieval import index_build
        manifest = index_build.read_manifest(layout)
        run["build_id"] = manifest.get("build_id")
        run["corpus_generation"] = (manifest.get("corpus") or {}).get("generation")
    try:
        run["pinecone_vector_count"] = int(retriever.index.describe_index_stats().total_vector_count)
    except Exception as exc:  # noqa: BLE001 - recorded, so a report without the count says why
        run["pinecone_vector_count"] = None
        run["pinecone_vector_count_error"] = repr(exc)
    return run


def default_output(index: str, gold_names: list[str], now: datetime, bm25_level: str = "child",
                   fusion: str = "") -> Path:
    """A new name per run: the time plus a random suffix, so runs in the same second differ. A parent
    BM25 run (plan 3.9) and set weights or budgets (plan 3.10, `fusion_tag`) say so in its name."""
    if len(gold_names) == 1:
        gold = gold_names[0]
    else:
        gold = next((g for g, names in GOLD_GROUPS.items() if names == list(gold_names)), "+".join(gold_names))
    level = "" if bm25_level == "child" else f"_bm25{bm25_level}"
    fusion = f"_{fusion}" if fusion else ""
    return RESULTS_DIR / f"retrieval_{index}_{gold}{level}{fusion}_{now:%Y%m%dT%H%M%SZ}_{uuid.uuid4().hex[:6]}.json"


def fusion_tag(args) -> str:
    """e.g. 'rrf1-1_d30_b10' for the weights and budgets set on the command line, '' for none."""
    parts = []
    if args.rrf_weights is not None:
        parts.append(f"rrf{args.rrf_weights[0]:g}-{args.rrf_weights[1]:g}")
    if args.top_k_dense is not None:
        parts.append(f"d{args.top_k_dense}")
    if args.top_k_bm25 is not None:
        parts.append(f"b{args.top_k_bm25}")
    return "_".join(parts)


def check_output(path: Path) -> Path:
    """
    An early, friendly refusal before any retrieval. It is not the protection against
    overwriting: publish() is, because a file can appear after this check.
    """
    path = Path(path).resolve()
    if path.exists():
        raise SystemExit(f"refusing to overwrite {path}")
    frozen = FROZEN_DIR.resolve()
    if path == frozen or frozen in path.parents:
        raise SystemExit(f"refusing to write into the frozen baseline folder {frozen}")
    return path


def publish(path: Path, text: str) -> tuple[Path, bool]:
    """
    Write the report to `path` without ever replacing a file (write_text_new). If `path`
    appeared during the run, the report is kept beside it under a new name instead.
    Returns (where it was written, whether `path` was taken).
    """
    try:
        write_text_new(path, text)
        return path, False
    except FileExistsError:
        while True:
            other = path.with_name(f"{path.stem}.{uuid.uuid4().hex[:8]}{path.suffix}")
            try:
                write_text_new(other, text)
                return other, True
            except FileExistsError:
                continue


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip(),
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--index", required=True, choices=sorted(INDEX_LAYOUTS),
                   help="index version to query (required; PAPERPILOT_INDEX is ignored)")
    p.add_argument("--gold", default="both", choices=[*GOLD_SETS, *GOLD_GROUPS],
                   help="a gold set, or a group: both = original20 + expanded100 (default), "
                        "checkpoint = reviewed20 + expanded100, all = the three")
    p.add_argument("--top-k", type=int, default=10, help="results per question (default 10)")
    p.add_argument("--max-per-paper", type=int, default=MAX_CHUNKS_PER_PAPER,
                   help=f"results allowed per paper (plan 3.2; default {MAX_CHUNKS_PER_PAPER})")
    p.add_argument("--bm25", choices=list(BM25_LEVELS), default="child",
                   help="keyword index: child (default) or parent, the parent BM25 with parent-level fusion "
                        "(plan 3.9; v2 only)")
    p.add_argument("--rrf-weights", type=parse_weights, metavar="DENSE:BM25",
                   help=f"RRF weights, e.g. 1:1 (plan 3.10; default {RRF_WEIGHTS[0]:g}:{RRF_WEIGHTS[1]:g}; "
                        "other weights need --bm25 parent)")
    p.add_argument("--top-k-dense", type=int, help=f"dense chunk budget (default {TOP_K_DENSE})")
    p.add_argument("--top-k-bm25", type=int, help=f"BM25 chunk budget (default {TOP_K_BM25})")
    p.add_argument("--out", type=Path, help="report path (default: a new file in eval/results/)")
    p.add_argument("--trace", choices=["none", "console", "otlp"],
                   help="turn tracing on with this exporter (default: PAPERPILOT_TRACING decides)")
    p.add_argument("--no-warmup", action="store_true",
                   help="skip the untimed warm-up query before the first question")
    args = p.parse_args(argv)
    if args.top_k < 1:
        p.error("--top-k must be at least 1")
    if args.max_per_paper < 1:
        p.error("--max-per-paper must be at least 1")
    for flag, value in (("--top-k-dense", args.top_k_dense), ("--top-k-bm25", args.top_k_bm25)):
        if value is not None and value < 1:
            p.error(f"{flag} must be at least 1")
    if args.rrf_weights is not None and args.rrf_weights != tuple(RRF_WEIGHTS) and args.bm25 != "parent":
        p.error("--rrf-weights other than the default need --bm25 parent (plan 3.10)")
    return args


def parse_weights(text: str) -> tuple[float, float]:
    """'DENSE:BM25', two finite positive numbers (plan 3.10)."""
    parts = text.split(":")
    try:
        weights = tuple(float(x) for x in parts)
    except ValueError:
        weights = ()
    if len(weights) != 2 or not all(math.isfinite(w) and w > 0 for w in weights):
        raise argparse.ArgumentTypeError(f"expected DENSE:BM25, two positive numbers such as 1:1, got {text!r}")
    return weights


def retriever_options(args) -> dict:
    """The retriever settings the command line names; the rest keep the retriever's defaults."""
    options = {"layout": index_layout(args.index), "max_chunks_per_paper": args.max_per_paper,
               "bm25_level": args.bm25}
    for name in ("rrf_weights", "top_k_dense", "top_k_bm25"):
        if getattr(args, name) is not None:
            options[name] = getattr(args, name)
    return options


def main(argv=None, retriever_factory=None) -> int:
    from src import tracing
    from src.retrieval.retriever import RETRIEVE_SPAN, STEP_SPANS

    args = parse_args(argv)
    now = datetime.now(timezone.utc)
    gold_names = list(GOLD_GROUPS.get(args.gold, [args.gold]))

    # Everything that can be checked offline is checked before the retriever connects.
    gold = {}
    for name in gold_names:
        try:
            gold[name] = load_gold(GOLD_SETS[name])
        except GoldSetError as exc:
            print(f"Gold set {name} refused: {exc}", file=sys.stderr)
            return 2
    out = check_output(args.out or default_output(args.index, gold_names, now, args.bm25, fusion_tag(args)))

    if args.trace:
        tracing_on = tracing.init_tracing(enabled=True, exporter=args.trace)
    else:
        tracing_on = tracing.init_tracing()
    timer = StepTimer((RETRIEVE_SPAN, *STEP_SPANS))
    if tracing_on:
        tracing.add_span_processor(timer)

    if retriever_factory is None:
        from src.retrieval.retriever import HybridRetriever
        retriever_factory = HybridRetriever
    retriever = retriever_factory(**retriever_options(args))
    run = describe_run(retriever, args.top_k)
    if run["index"] == "v1" and not run["v1_index_is_frozen_paperpilot"]:
        print(f"WARNING: v1 is pointed at Pinecone index {run['pinecone_index']!r} (PINECONE_INDEX_NAME), "
              f"not the frozen {V1_PINECONE_INDEX!r}; the report records this.", file=sys.stderr)
    print(f"Index {run['index']}: Pinecone {run['pinecone_index']} "
          f"({run['pinecone_vector_count']} vectors), top_k={args.top_k}, "
          f"max {run['max_chunks_per_paper']} per paper, query prefix {run['query_prefix']!r}, "
          f"BM25 over {run['bm25_level']} chunks ({run['retriever_settings']['fusion']}-level fusion), "
          f"RRF {run['rrf_weights']['dense']:g}:{run['rrf_weights']['bm25']:g}, "
          f"budgets {run['top_k_dense']} dense / {run['top_k_bm25']} BM25")

    if not args.no_warmup:  # load CUDA kernels etc. outside the timed questions
        timer.begin("warm-up")
        retriever.retrieve(WARMUP_QUERY, top_k=args.top_k, include_abstracts=True)
    timer.begin(None)
    timer.take()

    report = {"format": 1, "created_at": now.isoformat(timespec="seconds"), "run": run, "gold_sets": {}}
    span_problems = {}
    for name in gold_names:
        questions, sha = gold[name]
        print(f"\nEvaluating {name}: {len(questions)} questions...")
        result = evaluate_retrieval(questions, retriever, top_k=args.top_k, before_each=timer.begin)
        timer.begin(None)
        entry = {"file": _rel(GOLD_SETS[name]), "sha256": sha, **result}
        if tracing_on:
            durations, problems = check_spans(timer.take(), [q["id"] for q in questions], RETRIEVE_SPAN, STEP_SPANS)
            entry["step_latency_ms"] = {s: summarize(durations.get(s, [])) for s in (RETRIEVE_SPAN, *STEP_SPANS)}
            if problems:
                span_problems[name] = problems
        report["gold_sets"][name] = entry

    run["tracing"] = {"active": tracing_on, "exporter": (args.trace or TRACING_EXPORTER) if tracing_on else None,
                      **({k: v for k, v in tracing.flush().items() if k != "active"} if tracing_on else {})}
    if span_problems:
        run["tracing"]["span_problems"] = span_problems

    written, taken = publish(out, json.dumps(report, indent=2, ensure_ascii=False) + "\n")

    print(f"\n{'=' * 60}\nRetrieval eval: index {run['index']} (Pinecone {run['pinecone_index']})\n{'=' * 60}")
    for name, entry in report["gold_sets"].items():
        if name not in FROZEN_V1_RECALL:
            frozen = "(no frozen v1 value for this gold set: compare with a v1 run on it)"
        elif args.top_k == FROZEN_TOP_K:
            frozen = f"(frozen v1 {FROZEN_V1_RECALL[name]:.3f})"
        else:
            frozen = f"(no frozen v1 value at @{args.top_k}; the baseline is recall@{FROZEN_TOP_K})"
        print(f"{name:12s} recall@{args.top_k} {entry['avg_recall']:.3f}  {frozen}"
              f"  perfect {entry['perfect_recall']}/{entry['total_questions']}"
              f"  zero {entry['zero_recall']}/{entry['total_questions']}"
              f"  median {entry['latency_ms'].get('median')} ms")
        for step, s in entry.get("step_latency_ms", {}).items():
            print(f"    {step:26s} median {s.get('median')} ms  p90 {s.get('p90')} ms")
    print(f"\nSaved -> {written}")

    if taken:
        print(f"ERROR: {out} appeared during the run and was left untouched; this report is {written}",
              file=sys.stderr)
        return 4
    if span_problems:
        for name, problems in span_problems.items():
            print(f"ERROR: {name}: spans wrong for {len(problems)} question(s): "
                  + "; ".join(f"{qid}: {', '.join(issues)}" for qid, issues in problems.items()), file=sys.stderr)
        return 3
    if run["tracing"].get("failed"):
        print(f"WARNING: {run['tracing']['failed']} spans failed to export: {run['tracing']['last_error']}",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
