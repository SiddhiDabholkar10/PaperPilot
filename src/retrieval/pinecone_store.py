"""
The Pinecone upload for the v2 index (plan item 2.2, Stage C).

    python -m src.retrieval.pinecone_store                              # plan: what an upload would send
    python -m src.retrieval.pinecone_store --upload --max-write-units N # create, upload, verify, record
    python -m src.retrieval.pinecone_store --upload --max-write-units N --limit K   # a trial: K records only
    python -m src.retrieval.pinecone_store --verify                     # check the remote index

The plan (the default) and --verify write nothing: no local file, no Pinecone write. Each
reads the remote index (listing its IDs costs about 1 read unit per 100 IDs). Only --upload
writes to Pinecone, and only within the write units it is given (see "Write units").

Records: one per child and abstract chunk of the published generation (90,497), keyed by
chunk ID, with the vector the embeddings stage recorded (hash-checked) and v1's metadata
fields, except that citation counts are never truncated (database.parse_count; v1's
safe_int() turned 228,510 into 2,285) and the enriched file is joined by clean ID.

The index: `paperpilot-v2` (the layout's index; never v1's, see index_build.check_layout),
created with v1's settings (the embeddings' dimension, cosine, serverless on AWS us-east-1).
An existing index with other settings is refused.

Requests (review of Stage C). pinecone-client 3.x sends JSON: a 1024-dimension record is
about 23 KB of request, five times its stored size, so 100 records came to 2.32 MB, over
Pinecone's limit of 2 MB per upsert. Batches are packed by each record's encoded size, up to
MAX_REQUEST_BYTES, and a request rejected for its size is split in two and sent again.

Write units (review of Stage C). Pinecone: "An upsert request uses 1 WU for each 1 KB of the
request, with a minimum of 5 WUs per request. When an upsert modifies an existing record,
the request also uses 1 WU for each 1 KB of the existing record." The estimate follows that:
each remote record to be replaced is fetched first and its own size counted (round 2: it was
taken to be the new record's size), or, if the fetch doesn't return it, the largest size a
record can have (record_bound). A record logged for this destination but missing from the
listing (it can lag) is priced the same way (round 3), unless the namespace is confirmed
empty (confirm_empty: count 0, empty listing, no logged ID fetched, and still so after
EMPTY_CONFIRM_WAIT); then every record is a fresh insert (round 4). Its basis is "request" (the JSON size; the
default, and the upper bound) or "record" (the stored size: ID, 4 bytes per dimension,
metadata), because the docs don't say which bytes "of the request" means; both are printed.
An upload is refused if the estimate is over --max-write-units, before anything is created
or sent. While sending, every attempt's cost is added to a running upper bound, and an
attempt (a retry included) that would take it over the cap isn't made. After a failed
attempt the batch may have landed, so its retry is costed as replacing the larger of it and
the remote record. --limit K sends only the first K records to send, so a trial's cap is
checked against those alone; the rest, the verification and the stage's record wait for a
run without a limit.

The upload log (data/index_v2/upload_log.sqlite), apart from the database so a database
rebuild never erases it. Each entry: the destination (index name, host, namespace), the
record ID, the build, the record fingerprint (SHA-256 of the ID, the vector's float32 bytes
and the canonical metadata) and uploaded/failed. A resumed upload first lists the remote
IDs, then skips a record only if
1. it is logged as uploaded for this destination,
2. with the same fingerprint (a corrected citation count changes it, the vector doesn't),
3. and its ID is present in the remote index.
Everything else is sent: an empty or recreated index (new host) gets every record, whatever
the log says. Every batch is logged as failed before it is sent and as uploaded once
confirmed, so a batch interrupted mid-request stays logged (round 3). A record the upload's
verification finds different remotely is logged as failed too, so the next run sends it:
a sampled one, and after a failed self-query the queried record and any ranked above it,
fetched and compared (round 2).

Verification (also run by --upload, which records the stage only if it passes):
1. settle: wait until the namespace's vector count reaches the expected count, up to a time
   limit (SETTLE_TIMEOUT);
2. the ID set: the complete remote ID set equals the expected IDs, none missing, none extra
   (a count alone could hide a missing ID replaced by a stale one);
3. a sample: about 200 random records fetched and compared with the local vectors
   (cosine >= 0.9999) and metadata;
4. self-queries: chunks whose text is unique are queried with their own vector; each must
   come back first, or tied at the top score with a chunk of identical text.
Pinecone is eventually consistent, and an update (e.g. a citation count) leaves the count
unchanged, so a check that fails is checked again, only for what failed, every RECHECK_POLL
seconds until the settle time limit (review of Stage C).

A verified upload is recorded in build.json as the stage `pinecone`, with a report in
pinecone/v-<id>/upload_report.json. Before an upload's first write to Pinecone, that record
is removed (review of Stage C): from then until the new verification passes, the remote
index may hold a mix of old and new records. A failed verification removes it too, even with
nothing to send (round 2), before marking anything for repair (round 3). Stale extra IDs are reported, never deleted.
"""
import argparse
import hashlib
import io
import json
import math
import os
import random
import sqlite3
import time
from collections import Counter, deque
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from src.config import ENRICHED_FILE, PINECONE_API_KEY, PINECONE_CLOUD, PINECONE_METRIC, PINECONE_REGION, V2_INDEX
from src.ingestion.metadata import by_clean_id
from src.retrieval import embedder
from src.retrieval.database import parse_count, parse_year
from src.retrieval.index_build import BuildRefused, main_for, open_build, sha256_bytes

STAGE = "pinecone"
FORMAT = 1
NAMESPACE = ""                     # v1 used the default namespace
MAX_REQUEST_BYTES = 1_500_000      # encoded records per upsert; Pinecone's limit is 2 MB (headroom for the wrapper)
MAX_RECORDS_PER_REQUEST = 1000     # Pinecone's limit
REPORT_NAME = "upload_report.json"
UPSERT_TRIES = 3                   # per batch, with backoff, before it is logged as failed
MAX_FAILED_BATCHES_IN_A_ROW = 3
COSINE_MIN = 0.9999                # decision D3
TIE_TOLERANCE = 1e-6
SAMPLE_SIZE = 200
SELF_QUERIES = 5
SETTLE_TIMEOUT, SETTLE_POLL = 300, 10   # seconds: waiting for the count
RECHECK_POLL = 30                  # seconds between re-checks of what failed (a re-listing costs about 906 read units)
WRITE_UNIT_BYTES = 1000            # "1 WU for each 1 KB"
MIN_UNITS_PER_REQUEST = 5
WRITE_UNIT_BASES = ("request", "record")
MAX_ID_BYTES, MAX_METADATA_BYTES = 512, 40_960   # Pinecone's per-record limits
EMPTY_CONFIRM_WAIT = 60            # seconds between the two looks that confirm an emptied namespace
EMPTY_PROBE = 1000                 # logged IDs fetched to confirm an emptied namespace


# --- records -----------------------------------------------------------------------------------

def sanitize_metadata_value(value):
    """A valid Pinecone metadata value: a string, number, bool or list of strings."""
    if value is None:
        return ""
    if isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [str(v) for v in value if v is not None]
    return str(value)


def sanitize_metadata(metadata: dict) -> dict:
    return {k: sanitize_metadata_value(v) for k, v in metadata.items()}


def load_enriched_map(enriched_file: Path = ENRICHED_FILE) -> dict:
    """Enrichment data keyed by clean paper ID, the ID chunks carry (plan 2.0)."""
    with open(enriched_file, encoding="utf-8") as f:
        return by_clean_id(json.load(f))


def build_pinecone_metadata(chunk: dict, enriched_map: dict) -> dict:
    """v1's metadata fields for one chunk, with untruncated counts. A chunked paper missing from
    the enriched file, or a malformed count or year, is refused (as the database does)."""
    arxiv_id, chunk_id = chunk["arxiv_id"], chunk["chunk_id"]
    paper = enriched_map.get(arxiv_id)
    if paper is None:
        raise BuildRefused(f"{arxiv_id} has chunks but no record in the enriched file")
    try:
        metadata = {
            "chunk_id": chunk_id,
            "arxiv_id": arxiv_id,
            "title": (chunk.get("title") or "")[:200],
            "year": parse_year(chunk, chunk_id),
            "section": (chunk.get("section") or "")[:100],
            "section_heading": (chunk.get("section_heading") or "")[:100],
            "chunk_type": chunk.get("chunk_type", "child"),
            "parent_chunk_id": chunk.get("parent_chunk_id", ""),
            "extraction_method": chunk.get("extraction_method", ""),
            "citation_count": parse_count(paper.get("citation_count"), f"{arxiv_id} citation_count"),
            "influential_citation_count": parse_count(paper.get("influential_citation_count"),
                                                      f"{arxiv_id} influential_citation_count"),
            "primary_category": chunk.get("primary_category", ""),
        }
    except ValueError as e:
        raise BuildRefused(f"bad metadata for {chunk_id}: {e}") from None
    return sanitize_metadata(metadata)


def _canonical(data) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def record_fingerprint(record_id: str, vector: np.ndarray, metadata: dict) -> str:
    """SHA-256 of the ID, the vector's float32 bytes and the canonical metadata."""
    h = hashlib.sha256()
    for part in (record_id.encode("utf-8"), np.ascontiguousarray(vector, dtype=np.float32).tobytes(),
                 _canonical(metadata).encode("utf-8")):
        h.update(len(part).to_bytes(8, "big"))
        h.update(part)
    return h.hexdigest()


@dataclass(frozen=True)
class Record:
    id: str
    vector: np.ndarray       # float32, unit length
    metadata: dict
    text_sha256: str         # the embedded text's fingerprint (identical texts tie in a query)
    fingerprint: str         # record_fingerprint(id, vector, metadata)

    def size_bytes(self) -> int:
        """The stored size: ID, 4 bytes per dimension, metadata."""
        return len(self.id.encode("utf-8")) + 4 * self.vector.size + len(_canonical(self.metadata).encode("utf-8"))

    def payload(self) -> dict:
        return {"id": self.id, "values": self.vector.tolist(), "metadata": self.metadata}

    def request_bytes(self) -> int:
        """The record's size in the JSON request the client sends (json.dumps, as the client encodes it)."""
        return len(json.dumps(self.payload()).encode("utf-8"))


def corpus_records(chunks: dict[str, list[dict]], enriched_raw: bytes) -> list[Record]:
    """Every record without its vector (vector None, fingerprint ""), from the chunk files and
    the enriched file alone: for verifying a checkout that has no embeddings (plan 2.5), with
    verify_remote(embed=...)."""
    enriched = by_clean_id(json.loads(enriched_raw.decode("utf-8")))
    return [Record(c["chunk_id"], None, build_pinecone_metadata(c, enriched), embedder.text_fingerprint(c["text"]), "")
            for kind in embedder.KINDS for c in chunks[kind]]


def build_records(build, enriched_raw: bytes) -> tuple[list[Record], int]:
    """Every record, in chunk order (children, then abstracts), from the recorded embeddings
    (hash-checked bytes) and the enriched file. Returns (records, dimension)."""
    build.require(embedder.STAGE)
    enriched = by_clean_id(json.loads(enriched_raw.decode("utf-8")))
    dim = build.manifest["stages"][embedder.STAGE]["inputs"]["encoder"]["dim"]
    records = []
    for kind in embedder.KINDS:
        chunks = build.read_corpus(kind)
        ids = json.loads(build.read_output(embedder.STAGE, embedder.ids_name(kind)))
        if ids != [c["chunk_id"] for c in chunks]:
            raise BuildRefused(f"the {kind} embeddings' ID list isn't the chunk file's IDs in order")
        vectors = np.load(io.BytesIO(build.read_output(embedder.STAGE, embedder.vectors_name(kind))),
                          allow_pickle=False)
        if vectors.dtype != np.float32 or vectors.shape != (len(chunks), dim):
            raise BuildRefused(f"the {kind} vectors are {vectors.dtype} {vectors.shape}, not float32 "
                               f"{(len(chunks), dim)}")
        if len(vectors) and (not np.isfinite(vectors).all()
                             or np.abs(np.linalg.norm(vectors, axis=1) - 1).max() > embedder.NORM_TOLERANCE):
            raise BuildRefused(f"the {kind} vectors aren't all finite and unit length")
        for chunk, vector in zip(chunks, vectors):
            metadata = build_pinecone_metadata(chunk, enriched)
            records.append(Record(chunk["chunk_id"], vector, metadata, embedder.text_fingerprint(chunk["text"]),
                                  record_fingerprint(chunk["chunk_id"], vector, metadata)))
    if len({r.id for r in records}) != len(records):
        raise BuildRefused("two records share a chunk ID")
    return records, dim


def batches(items: list, size: int):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def size_batches(records: list[Record], sizes: dict, max_bytes: int = MAX_REQUEST_BYTES,
                 max_records: int = MAX_RECORDS_PER_REQUEST):
    """Consecutive batches whose encoded records add up to at most max_bytes (and max_records)."""
    batch, total = [], 0
    for r in records:
        size = sizes[r.id]
        if size > max_bytes:
            raise BuildRefused(f"{r.id} alone is {size:,} bytes of request, over the {max_bytes:,} allowed")
        if batch and (total + size > max_bytes or len(batch) >= max_records):
            yield batch
            batch, total = [], 0
        batch.append(r)
        total += size
    if batch:
        yield batch


# --- write units ---------------------------------------------------------------------------------

def _units(nbytes: int) -> int:
    return math.ceil(nbytes / WRITE_UNIT_BYTES)


def record_bound(dim: int, basis: str) -> int:
    """The most bytes any record of `dim` dimensions can take (Pinecone's limits: 512-byte IDs,
    40 KB of metadata; metadata is measured as JSON, up to 6 characters per byte escaped, and a
    JSON value takes about 26): the size assumed for a record to be replaced that the fetch
    didn't return."""
    if basis == "record":
        return MAX_ID_BYTES + 4 * dim + 6 * MAX_METADATA_BYTES
    return 6 * (MAX_ID_BYTES + MAX_METADATA_BYTES) + 26 * dim + 64


def existing_sizes(index, ids, dim: int, namespace: str = NAMESPACE) -> dict[str, dict[str, int]]:
    """The size, in both bases, of each remote record about to be replaced (fetched: reads, no
    writes); a record the fetch doesn't return (eventual consistency) gets record_bound()."""
    found = {}
    for batch in batches(sorted(ids), 100):
        fetched = _get(index.fetch(ids=batch, namespace=namespace), "vectors") or {}
        for rid in batch:
            item = fetched.get(rid)
            if item is None:
                found[rid] = {basis: record_bound(dim, basis) for basis in WRITE_UNIT_BASES}
                continue
            values = [float(v) for v in (_get(item, "values") or [])]
            metadata = dict(_get(item, "metadata") or {})
            found[rid] = {"request": len(json.dumps({"id": rid, "values": values, "metadata": metadata}).encode("utf-8")),
                          "record": len(rid.encode("utf-8")) + 4 * len(values) + len(_canonical(metadata).encode("utf-8"))}
    return found


def attempt_units(batch: list[Record], sizes: dict, old_sizes: dict, attempted: set = frozenset(),
                  basis: str = "request") -> int:
    """One upsert's write units: its records (at least 5), plus each record it replaces: the
    remote one (old_sizes, measured before sending) or, after an attempt that may have landed,
    the one sent then, whichever is larger."""
    size = (lambda r: sizes[r.id]) if basis == "request" else Record.size_bytes
    new = sum(size(r) for r in batch)
    replaced = 0
    for r in batch:
        candidates = ([old_sizes[r.id][basis]] if r.id in old_sizes else []) + ([size(r)] if r.id in attempted else [])
        replaced += max(candidates, default=0)
    return max(MIN_UNITS_PER_REQUEST, _units(new)) + _units(replaced)


def estimate_write_units(records: list[Record], sizes: dict, old_sizes: dict, basis: str = "request",
                         max_bytes: int = MAX_REQUEST_BYTES, max_records: int = MAX_RECORDS_PER_REQUEST) -> int:
    """The write units of sending `records` once each, those in `old_sizes` replacing a remote
    record of that size. An estimate: Pinecone's console shows the real usage."""
    return sum(attempt_units(batch, sizes, old_sizes, basis=basis)
               for batch in size_batches(records, sizes, max_bytes, max_records))


# --- Pinecone (any client with the pinecone-client 3.x interface) --------------------------------

def _real_client():
    if not PINECONE_API_KEY:
        raise BuildRefused("PINECONE_API_KEY is not set")
    from pinecone import Pinecone
    return Pinecone(api_key=PINECONE_API_KEY)


def _get(obj, key, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _as_dict(obj) -> dict:
    return obj if isinstance(obj, dict) else obj.to_dict()


def describe(pc, name: str) -> dict | None:
    """The index's description (name, dimension, metric, host, spec, status), or None if there is none."""
    if name not in pc.list_indexes().names():
        return None
    return _as_dict(pc.describe_index(name))


def settings_problems(description: dict, dim: int) -> list[str]:
    """How an existing index differs from the settings v2 needs (v1's, with the embeddings' dimension)."""
    serverless = (description.get("spec") or {}).get("serverless") or {}
    problems = []
    if description.get("dimension") != dim:
        problems.append(f"dimension {description.get('dimension')} (needs {dim})")
    if description.get("metric") != PINECONE_METRIC:
        problems.append(f"metric {description.get('metric')!r} (needs {PINECONE_METRIC!r})")
    if (serverless.get("cloud"), serverless.get("region")) != (PINECONE_CLOUD, PINECONE_REGION):
        problems.append(f"spec {description.get('spec')} (needs serverless on {PINECONE_CLOUD} {PINECONE_REGION})")
    return problems


def create_index(pc, name: str, dim: int) -> dict:
    """Create the index with v1's settings and wait until it is ready (the client waits)."""
    pc.create_index(name=name, dimension=dim, metric=PINECONE_METRIC,
                    spec={"serverless": {"cloud": PINECONE_CLOUD, "region": PINECONE_REGION}}, timeout=300)
    description = describe(pc, name)
    if description is None or not (description.get("status") or {}).get("ready"):
        raise BuildRefused(f"the index {name!r} was created but isn't ready; run again later")
    return description


def remote_ids(index, namespace: str = NAMESPACE) -> set[str]:
    """Every ID in the namespace (about 1 read unit per 100 IDs)."""
    ids = set()
    for page in index.list(namespace=namespace):
        ids.update(page)
    return ids


def namespace_count(stats, namespace: str = NAMESPACE) -> int:
    summary = (_get(stats, "namespaces") or {}).get(namespace)
    return int(_get(summary, "vector_count", 0) or 0) if summary is not None else 0


def confirm_empty(index, logged_ids, namespace: str = NAMESPACE, wait: float = EMPTY_CONFIRM_WAIT,
                  sleep=time.sleep, probe: int = EMPTY_PROBE) -> bool:
    """Whether the namespace is really empty, not just listed so (a listing can lag): its count
    is 0 and its listing empty, a fetch of up to `probe` logged IDs returns none of them, and
    the count and listing still show nothing after `wait` seconds. Reads only."""
    def looks_empty() -> bool:
        return namespace_count(index.describe_index_stats(), namespace) == 0 and not remote_ids(index, namespace)
    if not looks_empty():
        return False
    ids = sorted(logged_ids)
    for batch in batches(random.Random(0).sample(ids, min(probe, len(ids))), 100):
        if _get(index.fetch(ids=batch, namespace=namespace), "vectors"):
            return False
    print(f"  the listing is empty but {len(ids)} records are logged: checking again in {wait:.0f} s "
          f"that the namespace really is empty...")
    sleep(wait)
    return looks_empty()


# --- the upload log --------------------------------------------------------------------------------

LOG_SCHEMA = """
CREATE TABLE IF NOT EXISTS uploads (
    index_name TEXT NOT NULL,
    host TEXT NOT NULL,
    namespace TEXT NOT NULL,
    record_id TEXT NOT NULL,
    build_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('uploaded', 'failed')),
    error TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (index_name, host, namespace, record_id)
);
"""


class UploadLog:
    """The upload log (see the module doc). Read-only opens an existing log without writing, or nothing."""

    def __init__(self, path: Path, read_only: bool = False):
        self.read_only = read_only
        if read_only:
            self.conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True) \
                if Path(path).exists() else None
        else:
            self.conn = sqlite3.connect(path)
            self.conn.executescript(LOG_SCHEMA)

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()

    def entries(self, destination: tuple) -> dict[str, tuple[str, str]]:
        """record ID -> (fingerprint, status), for one destination (index name, host, namespace)."""
        if self.conn is None:
            return {}
        rows = self.conn.execute("SELECT record_id, fingerprint, status FROM uploads "
                                 "WHERE index_name = ? AND host = ? AND namespace = ?", destination)
        return {rid: (fp, status) for rid, fp, status in rows}

    def mark(self, destination: tuple, build_id: str, records: list[Record], status: str, error: str = None) -> None:
        if self.read_only:
            raise BuildRefused("the upload log was opened read-only")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.conn:
            self.conn.executemany(
                "INSERT INTO uploads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (index_name, host, namespace, record_id) DO UPDATE SET build_id = excluded.build_id, "
                "fingerprint = excluded.fingerprint, status = excluded.status, error = excluded.error, "
                "updated_at = excluded.updated_at",
                [(*destination, r.id, build_id, r.fingerprint, status, error, now) for r in records])


def log_path(build, layout) -> Path:
    """The upload log's path, refused if it is a link or has another name (a hard link) that a
    write would go through."""
    path = build.output(Path(layout.upload_log).name)
    unresolved = Path(layout.upload_log)
    if os.path.lexists(unresolved) and (unresolved.is_symlink() or os.stat(unresolved).st_nlink > 1):
        raise BuildRefused(f"{unresolved} is a link; the upload log must be a file of its own")
    return path


def records_to_send(records: list[Record], logged: dict, remote: set) -> list[Record]:
    """Everything except the records logged as uploaded, with the same fingerprint, and present remotely."""
    return [r for r in records if not (r.id in remote and logged.get(r.id) == (r.fingerprint, "uploaded"))]


# --- sending ---------------------------------------------------------------------------------------

def rejected_for_size(error: Exception) -> bool:
    """A request Pinecone refused because it was too large (it wrote nothing)."""
    status = getattr(error, "status", None)
    text = str(error).lower()
    return status == 413 or (status == 400 and any(w in text for w in ("size", "too large", "exceed")))


def _upsert_once(index, batch: list[Record], namespace: str) -> None:
    response = index.upsert(vectors=[r.payload() for r in batch], namespace=namespace, show_progress=False)
    count = _get(response, "upserted_count")
    if count is not None and count != len(batch):
        raise RuntimeError(f"Pinecone upserted {count} of {len(batch)} records")


def send(index, records: list[Record], log: UploadLog, destination: tuple, build_id: str, sizes: dict,
         old_sizes: dict, max_write_units: int, basis: str = "request", max_bytes: int = MAX_REQUEST_BYTES,
         max_records: int = MAX_RECORDS_PER_REQUEST, sleep=time.sleep, progress: bool = True) -> dict:
    """
    Upload in size-packed batches, logging each as uploaded or failed. Each attempt's write
    units are added to a running upper bound first, and an attempt that would take it over
    max_write_units isn't made. Each batch is logged as failed ("sent, not confirmed") before
    its first attempt, so one interrupted mid-request stays in the log. A batch rejected for
    its size is split in two; any other failure may have landed, so its retry is costed as
    replacing it too. Stops after several failed batches in a row, or at the cap; the rest is
    left unsent and unlogged.
    """
    attempted = set()
    queue = deque(size_batches(records, sizes, max_bytes, max_records))
    total_batches = len(queue)
    sent = failed = in_a_row = spent = done = splits = 0
    errors, stopped = [], None
    while queue and stopped is None:
        batch = queue.popleft()
        outcome, error, ambiguous = None, None, False
        logged_ahead = False
        for attempt in range(UPSERT_TRIES):
            cost = attempt_units(batch, sizes, old_sizes, attempted, basis)
            if spent + cost > max_write_units:
                stopped = (f"stopped at the write-unit cap: about {spent:,} used at most, and the next attempt "
                           f"needs about {cost:,} more of the {max_write_units:,} allowed")
                break
            spent += cost
            if not logged_ahead:               # before the first write: an interrupted batch stays in the log
                log.mark(destination, build_id, batch, "failed", "sent, not confirmed")
                logged_ahead = True
            try:
                _upsert_once(index, batch, destination[2])
                outcome = "uploaded"
                break
            except Exception as e:  # never counted as uploaded
                error = e
                if rejected_for_size(e) and len(batch) > 1:
                    half = len(batch) // 2
                    queue.appendleft(batch[half:])
                    queue.appendleft(batch[:half])
                    outcome, splits = "split", splits + 1
                    break
                ambiguous = True
                attempted.update(r.id for r in batch)   # it may have landed
                if attempt < UPSERT_TRIES - 1:
                    sleep(2 ** (attempt + 1))
        if outcome == "split":
            continue
        if outcome == "uploaded":
            log.mark(destination, build_id, batch, "uploaded")
            sent, in_a_row, done = sent + len(batch), 0, done + 1
            if progress and (done % 50 == 0 or not queue):
                print(f"  {done} batches ({sent} records) sent; about {spent:,} write units at most")
            continue
        if ambiguous or error is not None:  # every try failed, or the cap stopped a retry
            log.mark(destination, build_id, batch, "failed", f"{type(error).__name__}: {error}"[:500])
            failed += len(batch)
            in_a_row += 1
            errors.append(f"{type(error).__name__}: {error}"[:200])
            if in_a_row >= MAX_FAILED_BATCHES_IN_A_ROW:
                break
    return {"sent": sent, "failed": failed, "unsent": len(records) - sent - failed, "errors": errors[:10],
            "write_units_at_most": spent, "batches": total_batches, "splits": splits, "stopped": stopped}


# --- verification ----------------------------------------------------------------------------------

def _normalize(value):
    """Metadata as compared: Pinecone returns every number as a float."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return value


def metadata_matches(remote: dict, local: dict) -> bool:
    remote = remote or {}
    return set(remote) == set(local) and all(_normalize(remote[k]) == _normalize(local[k]) for k in local)


def self_query_ok(own_id: str, matches: list[tuple[str, float]], text_of: dict) -> bool:
    """The record comes back first, or tied at the top score with chunks of identical text only."""
    if not matches:
        return False
    if matches[0][0] == own_id:
        return True
    top = matches[0][1]
    tied = [mid for mid, score in matches if abs(score - top) <= TIE_TOLERANCE]
    return own_id in tied and all(text_of.get(mid) == text_of[own_id] for mid in tied)


def verify_remote(index, records: list[Record], namespace: str = NAMESPACE, sample: int = SAMPLE_SIZE,
                  self_queries: int = SELF_QUERIES, seed: int = 0, settle_timeout: float = SETTLE_TIMEOUT,
                  poll: float = SETTLE_POLL, recheck_poll: float = RECHECK_POLL,
                  sleep=time.sleep, embed=None) -> tuple[bool, dict]:
    """Checks 1-4 of the module doc, re-checking what fails until the settle time limit. Reads
    only. Returns (passed, report); report["mismatched"] lists the records found missing or
    different: sampled ones, and those fetched after a failed self-query (the queried record and
    any ranked above it).

    Records may come without vectors (vector None, a checkout without the embeddings, plan 2.5):
    then `embed` (records -> one vector per record) embeds the ones checked, afresh."""
    expected = {r.id for r in records}
    by_id = {r.id: r for r in records}

    def with_vectors(ids) -> None:
        need = [by_id[i] for i in sorted(ids) if by_id[i].vector is None]
        if need:
            if embed is None:
                raise BuildRefused(f"{len(need)} records to check have no vector, and nothing to embed them with")
            for r, v in zip(need, np.asarray(embed(need), dtype=np.float32)):
                by_id[r.id] = replace(r, vector=v)
    # 1. settle: the count
    waited, count = 0.0, namespace_count(index.describe_index_stats(), namespace)
    while count != len(expected) and waited < settle_timeout:
        sleep(poll)
        waited += poll
        count = namespace_count(index.describe_index_stats(), namespace)
    print(f"  [INFO] the namespace reports {count} vectors (expected {len(expected)}) after {waited:.0f} s")

    rng = random.Random(seed)
    chosen = rng.sample(sorted(expected), min(sample, len(expected)))
    text_counts = Counter(r.text_sha256 for r in records)
    unique = [r for r in records if text_counts[r.text_sha256] == 1]
    shared = [r for r in records if text_counts[r.text_sha256] > 1]
    picks = rng.sample(unique, min(self_queries, len(unique)))
    picks += rng.sample(shared, min(self_queries - len(picks), len(shared)))
    text_of = {r.id: r.text_sha256 for r in records}
    with_vectors(set(chosen) | {r.id for r in picks})
    picks = [by_id[r.id] for r in picks]

    id_problem = None                     # (missing, extra) while the ID set differs
    pending_sample, sample_state = list(chosen), {}   # id -> "absent" / "vector" / "metadata"
    pending_queries, lowest, rounds, query_matches = list(picks), 1.0, 0, {}
    first = True
    while first or (id_problem or pending_sample or pending_queries) and waited < settle_timeout:
        if not first:                     # 2-4 again, only for what failed (eventual consistency)
            sleep(recheck_poll)
            waited += recheck_poll
        first, rounds = False, rounds + 1
        if rounds == 1 or id_problem:
            remote = remote_ids(index, namespace)
            missing, extra = sorted(expected - remote), sorted(remote - expected)
            id_problem = (missing, extra) if missing or extra else None
        sample_state, low = _differences(index, pending_sample, by_id, namespace)
        lowest = min(lowest, low)
        pending_sample = [rid for rid in pending_sample if rid in sample_state]
        failing = []
        for r in pending_queries:
            result = index.query(vector=r.vector.tolist(), top_k=max(5, text_counts[r.text_sha256] + 4),
                                 namespace=namespace, include_metadata=False)
            matches = [(_get(m, "id"), float(_get(m, "score"))) for m in (_get(result, "matches") or [])]
            if not self_query_ok(r.id, matches, text_of):
                failing.append(r)
                query_matches[r.id] = matches
        pending_queries = failing

    # a failed self-query: the record itself, or one ranked above it, may differ remotely (review of Stage C)
    suspects = set()
    for r in pending_queries:
        ranked = [mid for mid, _ in query_matches[r.id]]
        suspects.update(mid for mid in [r.id] + ranked[:ranked.index(r.id) if r.id in ranked else None]
                        if mid in by_id)
    with_vectors(suspects - set(pending_sample))
    query_state, _ = _differences(index, sorted(suspects - set(pending_sample)), by_id, namespace)

    report, ok = {"settle": {"vector_count": count, "expected": len(expected), "waited_seconds": waited,
                             "rounds": rounds}}, True

    def check(passed: bool, name: str, msg: str):
        nonlocal ok
        ok = ok and bool(passed)
        report[name] = {"passed": bool(passed), "detail": msg}
        print(f"  [{'OK' if passed else 'FAIL'}] {msg}")

    missing, extra = id_problem or ([], [])
    check(id_problem is None, "id_set",
          f"the remote ID set equals the {len(expected)} expected IDs ({len(missing)} missing, {len(extra)} extra"
          f"{', e.g. missing ' + ', '.join(missing[:3]) if missing else ''}"
          f"{', e.g. extra ' + ', '.join(extra[:3]) if extra else ''})")
    kinds = Counter(sample_state[rid] for rid in pending_sample)
    check(not pending_sample, "sample",
          f"{len(chosen)} sampled records: {kinds['absent']} not found, {kinds['vector']} with a vector under "
          f"cosine {COSINE_MIN} (lowest {lowest:.7f}), {kinds['metadata']} with other metadata"
          f"{', e.g. ' + ', '.join(pending_sample[:3]) if pending_sample else ''}")
    on_unique = sum(1 for r in picks if text_counts[r.text_sha256] == 1)
    check(not pending_queries and len(picks) > 0, "self_queries",
          f"{len(picks)} self-queries ({on_unique} on unique texts): {len(picks) - len(pending_queries)} came back "
          f"first or tied with identical text only"
          f"{' (failed: ' + ', '.join(r.id for r in pending_queries[:3]) + ')' if pending_queries else ''}"
          f"{'; fetched, ' + str(len(query_state)) + ' of them or the records ranked above them differ remotely' if pending_queries else ''}")
    report["mismatched"] = list(pending_sample) + sorted(query_state)
    report["extra_ids"] = extra
    return ok, report


def _differences(index, ids, by_id: dict, namespace: str = NAMESPACE) -> tuple[dict[str, str], float]:
    """Fetch `ids` and compare each with its local record. Returns ({id: "absent" / "vector" /
    "metadata"} for those that differ, the lowest cosine seen)."""
    states, lowest = {}, 1.0
    for batch in batches(list(ids), 100):
        fetched = _get(index.fetch(ids=batch, namespace=namespace), "vectors") or {}
        for rid in batch:
            item = fetched.get(rid)
            if item is None:
                states[rid] = "absent"
                continue
            values = np.asarray(_get(item, "values"), dtype=np.float64)
            local = by_id[rid].vector.astype(np.float64)
            cosine = float(values @ local / (np.linalg.norm(values) * np.linalg.norm(local))) \
                if values.shape == local.shape and np.linalg.norm(values) else -1.0
            lowest = min(lowest, cosine)
            if not cosine >= COSINE_MIN:
                states[rid] = "vector"
            elif not metadata_matches(_get(item, "metadata"), by_id[rid].metadata):
                states[rid] = "metadata"
    return states, lowest


# --- the commands ----------------------------------------------------------------------------------

def stage_inputs(build, enriched_raw: bytes, records: list[Record], dim: int, destination: tuple) -> dict:
    fingerprints = hashlib.sha256("\n".join(r.fingerprint for r in records).encode("utf-8")).hexdigest()
    return {"format": FORMAT, "embeddings": build.manifest["stages"][embedder.STAGE]["outputs"],
            "enriched_sha256": sha256_bytes(enriched_raw), "records": len(records), "records_sha256": fingerprints,
            "index": {"name": destination[0], "host": destination[1], "namespace": destination[2],
                      "dimension": dim, "metric": PINECONE_METRIC, "cloud": PINECONE_CLOUD, "region": PINECONE_REGION}}


def run_store(layout=V2_INDEX, client=None, enriched_file: Path = ENRICHED_FILE, upload: bool = False,
              max_write_units: int | None = None, write_unit_basis: str = "request",
              batch_size: int = MAX_RECORDS_PER_REQUEST, max_request_bytes: int = MAX_REQUEST_BYTES,
              sleep=time.sleep, verify_options: dict | None = None, progress: bool = True,
              limit: int | None = None, empty_wait: float = EMPTY_CONFIRM_WAIT, **checks) -> dict:
    """
    Without upload: the plan (reads only; writes nothing, locally or remotely). With upload:
    create the index if needed, send what the plan lists, verify, and record the stage.
    With limit: only the first `limit` records to send (a trial); if that leaves any unsent,
    the upload stops after sending, unverified and unrecorded. Returns the plan's numbers,
    plus the upload's and the verification's.
    """
    if write_unit_basis not in WRITE_UNIT_BASES:
        raise BuildRefused(f"the write-unit basis must be one of {WRITE_UNIT_BASES}")
    with open_build(layout, read_only=not upload, **checks) as build:   # the guards run first
        enriched_raw = Path(enriched_file).read_bytes()
        records, dim = build_records(build, enriched_raw)
        pc = client if client is not None else _real_client()
        name = layout.pinecone_index
        description = describe(pc, name)
        if description is not None:
            problems = settings_problems(description, dim)
            if problems:
                raise BuildRefused(f"the index {name!r} exists with other settings: " + "; ".join(problems))
        index = pc.Index(host=description["host"]) if description else None
        remote = remote_ids(index) if index is not None else set()
        path = log_path(build, layout)
        destination = (name, description["host"], NAMESPACE) if description else None
        log = UploadLog(path, read_only=True)          # the plan reads the log; it creates nothing
        try:
            logged = log.entries(destination) if destination else {}
        finally:
            log.close()
        to_send = records_to_send(records, logged, remote)
        unlimited = len(to_send)
        if limit is not None:
            if limit < 1:
                raise BuildRefused("the record limit must be at least 1")
            to_send = to_send[:limit]
        partial = len(to_send) < unlimited
        sizes = {r.id: r.request_bytes() for r in to_send}
        # a record logged for this destination but missing from the listing may still be there (the listing
        # can lag): priced as a replacement too, at its fetched size or the bound (review of Stage C, round 3)
        # unless the namespace is confirmed empty (an emptied index on the same host): then every record is
        # a fresh insert, whatever the log says (review of Stage C, round 4)
        emptied = bool(index is not None and logged and not remote
                       and confirm_empty(index, logged, wait=empty_wait, sleep=sleep))
        unlisted = set() if emptied else {r.id for r in to_send if r.id in logged and r.id not in remote}
        replaced = [r.id for r in to_send if r.id in remote or r.id in unlisted]
        old_sizes = existing_sizes(index, replaced, dim) if replaced else {}   # what each replacement overwrites
        estimates = {basis: estimate_write_units(to_send, sizes, old_sizes, basis, max_request_bytes, batch_size)
                     for basis in WRITE_UNIT_BASES}
        units = estimates[write_unit_basis]
        replacing = len(old_sizes)
        summary = {"index": name, "exists": description is not None, "records": len(records),
                   "remote_ids": len(remote), "to_send": len(to_send), "to_send_without_limit": unlimited,
                   "limit": limit, "replacing": replacing, "logged_but_unlisted": len(unlisted),
                   "confirmed_empty": emptied,
                   "skipped": len(records) - unlimited, "write_unit_basis": write_unit_basis,
                   "estimated_write_units": units, "estimated_write_units_by_basis": estimates,
                   "request_megabytes": round(sum(sizes.values()) / 1e6, 1),
                   "estimated_megabytes": round(sum(r.size_bytes() for r in records) / 1e6, 1)}
        print(f"Pinecone {name!r} ({'exists' if description else 'not created yet'}): {len(records)} records, "
              f"{len(remote)} IDs remote, {len(records) - unlimited} already uploaded and unchanged, {unlimited} to "
              f"send{f', limited to the first {len(to_send)} (a trial: not verified, not recorded)' if partial else ''} "
              f"({replacing} replacing a remote record{f', {len(unlisted)} of them logged but not listed' if unlisted else ''}"
              f"{'; the namespace is confirmed empty, so all are new' if emptied else ''}), "
              f"{summary['request_megabytes']} MB of requests")
        print(f"  write units (estimates): about {estimates['request']:,} counting the JSON request, about "
              f"{estimates['record']:,} counting stored record sizes; the cap is checked against "
              f"{write_unit_basis!r}. Whole index stored: about {summary['estimated_megabytes']} MB")
        if not upload:
            return summary
        if max_write_units is None:
            raise BuildRefused("an upload needs --max-write-units (check the month's allowance first)")
        if units > max_write_units:
            hint = ("; the listing is empty but the namespace isn't confirmed empty: if the index was emptied, run "
                    "again once its count shows 0" if logged and not remote and not emptied else "")
            raise BuildRefused(f"the upload needs about {units:,} write units ({write_unit_basis!r} basis), over the "
                               f"{max_write_units:,} allowed; nothing was created or sent{hint}")
        if to_send:
            build.unrecord(STAGE)                      # from the first write on, the old verification doesn't hold
        if description is None:
            print(f"Creating {name!r} ({dim} dims, {PINECONE_METRIC}, serverless {PINECONE_CLOUD} "
                  f"{PINECONE_REGION})...")
            description = create_index(pc, name, dim)
            index = pc.Index(host=description["host"])
            destination = (name, description["host"], NAMESPACE)
        log = UploadLog(path)                          # written from here on
        try:
            result = send(index, to_send, log, destination, build.build_id, sizes, old_sizes, max_write_units,
                          write_unit_basis, max_request_bytes, batch_size, sleep, progress)
            summary.update(result)
            if result["failed"] or result["unsent"]:
                raise BuildRefused(f"{result['failed']} records failed and {result['unsent']} weren't sent "
                                   f"(logged; run again to send them){': ' + result['stopped'] if result['stopped'] else ''}"
                                   f"{': ' + '; '.join(result['errors'][:3]) if result['errors'] else ''}")
            if partial:
                print(f"Trial: {result['sent']} of the {unlimited} records to send were sent and logged; the rest, "
                      f"the verification and the stage's record wait for an upload without a limit")
                return summary
            print("Verifying...")
            passed, report = verify_remote(index, records, sleep=sleep, **(verify_options or {}))
            summary["verification"] = report
            if not passed:
                different = set(report["mismatched"])
                mismatched = [r for r in records if r.id in different]
                build.unrecord(STAGE)                  # first: an earlier verified upload no longer holds (review of Stage C)
                if mismatched:                         # so the next run sends them again
                    log.mark(destination, build.build_id, mismatched, "failed", "different remotely at verification")
                raise BuildRefused(
                    f"the upload finished but verification failed; the stage isn't recorded. "
                    f"{len(mismatched)} records differ remotely and are marked to be sent again "
                    f"(run --upload again){'; extra remote IDs are never deleted: ' + str(len(report['extra_ids'])) if report['extra_ids'] else ''}")
        finally:
            log.close()
        inputs = stage_inputs(build, enriched_raw, records, dim, destination)
        with build.new_version(STAGE, layout.pinecone_dir) as folder:
            out = folder / REPORT_NAME
            out.write_text(json.dumps({**summary, "destination": list(destination), "build_id": build.build_id,
                                       "generation": build.generation,
                                       "completed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")},
                                      indent=2, ensure_ascii=False), encoding="utf-8")
            build.record(STAGE, inputs, folder, [out])
        print(f"Upload verified and recorded in {layout.build_manifest} ({folder.name})")
        return summary


def verify_store(layout=V2_INDEX, client=None, enriched_file: Path = ENRICHED_FILE,
                 verify_options: dict | None = None, **checks) -> bool:
    """The verification alone, against the recorded embeddings. Writes nothing (a mismatch it
    finds is marked for sending by the next --upload's own verification)."""
    with open_build(layout, read_only=True, **checks) as build:
        records, dim = build_records(build, Path(enriched_file).read_bytes())
        pc = client if client is not None else _real_client()
        description = describe(pc, layout.pinecone_index)
        if description is None:
            raise BuildRefused(f"there is no index {layout.pinecone_index!r} to verify")
        problems = settings_problems(description, dim)
        if problems:
            raise BuildRefused(f"the index {layout.pinecone_index!r} has other settings: " + "; ".join(problems))
        passed, _ = verify_remote(pc.Index(host=description["host"]), records, **(verify_options or {}))
    print("VERIFY:", "PASS" if passed else "FAIL")
    return passed


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="The v2 Pinecone upload (plan 2.2). Without options: the plan only")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--upload", action="store_true", help="create the index if needed, upload, verify, record")
    action.add_argument("--verify", action="store_true", help="verify the remote index; writes nothing")
    parser.add_argument("--max-write-units", type=int, help="refuse an upload estimated above this (required)")
    parser.add_argument("--write-unit-basis", choices=WRITE_UNIT_BASES, default="request",
                        help="which estimate the cap is checked against (default: request, the upper bound)")
    parser.add_argument("--limit", type=int, help="send only the first N records to send (a trial: the rest, the "
                                                  "verification and the stage's record wait for a run without it)")
    args = parser.parse_args(argv)
    if args.verify:
        result = {}
        code = main_for(lambda **kw: result.setdefault("ok", verify_store(**kw)))
        return code or (0 if result.get("ok") else 1)
    return main_for(run_store, upload=args.upload, max_write_units=args.max_write_units,
                    write_unit_basis=args.write_unit_basis, limit=args.limit)


if __name__ == "__main__":
    raise SystemExit(main())
