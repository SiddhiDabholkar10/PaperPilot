"""
Experiment 1: does the BGE query prefix matter?
Runs the real HybridRetriever with three query prefixes on both gold sets.
Measures hybrid recall@10 (same setting as eval/retrieval_eval.py) and
dense-only paper recall in the top 15 / 30 Pinecone chunks (isolates the
embedding effect from BM25 + RRF). Does not modify any project file.
"""
import sys, json, time
from pathlib import Path

BASE = Path(r"c:/Users/dhrup/OneDrive/Desktop/PaperPilot")
sys.path.insert(0, str(BASE / "src" / "retrieval"))
from retriever import HybridRetriever  # noqa: E402

OUT = Path(sys.argv[1])

VARIANTS = {
    "current ('BGE query: ')": "BGE query: ",
    "official BGE instruction": "Represent this sentence for searching relevant passages: ",
    "no prefix": "",
}

gold = {
    "original20": json.load(open(BASE / "eval/gold_questions.json", encoding="utf-8")),
    "expanded100": json.load(open(BASE / "eval/gold_questions_expanded.json", encoding="utf-8")),
}

r = HybridRetriever()


def make_embed(prefix):
    def f(q):
        return r.model.encode(prefix + q, normalize_embeddings=True, convert_to_numpy=True)
    return f


raw = {}
t0 = time.time()
for vname, prefix in VARIANTS.items():
    r._embed_query = make_embed(prefix)
    for gname, qs in gold.items():
        rows = []
        for q in qs:
            req = set(q["required_papers"])
            emb = r._embed_query(q["question"])
            dense = r._dense_search(emb, top_k=30)
            d15 = {d["metadata"].get("arxiv_id") for d in dense[:15]}
            d30 = {d["metadata"].get("arxiv_id") for d in dense}
            hyb = {c.arxiv_id for c in r.retrieve(q["question"], top_k=10, include_abstracts=True)}
            rows.append({
                "id": q["id"],
                "hybrid10": len(req & hyb) / len(req),
                "dense15": len(req & d15) / len(req),
                "dense30": len(req & d30) / len(req),
            })
        raw[f"{vname} | {gname}"] = rows
        print(f"done {vname} | {gname} ({time.time()-t0:.0f}s)", flush=True)


def summarize(rows, key):
    vals = [x[key] for x in rows]
    return {
        "mean": round(sum(vals) / len(vals), 3),
        "perfect": sum(v == 1.0 for v in vals),
        "zero": sum(v == 0.0 for v in vals),
    }


summary = {}
base_name = list(VARIANTS)[0]
for gname in gold:
    base_rows = {x["id"]: x for x in raw[f"{base_name} | {gname}"]}
    for vname in VARIANTS:
        rows = raw[f"{vname} | {gname}"]
        entry = {k: summarize(rows, k) for k in ("hybrid10", "dense15", "dense30")}
        if vname != base_name:
            for k in ("hybrid10", "dense30"):
                better = sum(x[k] > base_rows[x["id"]][k] for x in rows)
                worse = sum(x[k] < base_rows[x["id"]][k] for x in rows)
                entry[f"{k}_vs_current"] = f"{better} better / {worse} worse / {len(rows)-better-worse} same"
        summary[f"{vname} | {gname}"] = entry

json.dump({"summary": summary, "raw": raw}, open(OUT, "w", encoding="utf-8"), indent=2)
print(json.dumps(summary, indent=2))
