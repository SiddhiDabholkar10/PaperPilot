"""
The v2 Pinecone upload (plan 2.2, Phase 2 Stage C), offline: a tiny published corpus, a fake
encoder (tests/test_index_v2_builds.py) and a fake Pinecone client that behaves like
pinecone-client 3.x where it matters (hosts, ID listing in pages, numbers returned as
floats, counts that settle late, failures on demand). No network, no GPU.
"""
import json
import os
import sqlite3

import numpy as np
import pytest

from src.retrieval import database, index_build, pinecone_store
from src.retrieval.index_build import BuildRefused
from src.retrieval.pinecone_store import Record, self_query_ok
from tests.test_index_build import tree
from tests.test_index_v2_builds import IDS, FakeEncoder, build_db, embed, enriched_records, manifest, world  # noqa: F401

V1_FIELDS = {"chunk_id", "arxiv_id", "title", "year", "section", "section_heading", "chunk_type", "parent_chunk_id",
             "extraction_method", "citation_count", "influential_citation_count", "primary_category"}


class FakeIndex:
    def __init__(self, owner, host, dimension):
        self.owner, self.host, self.dimension = owner, host, dimension
        self.data = {}            # namespace -> {id: (float32 values, metadata)}
        self.stats_lag = 0        # describe_index_stats under-reports this many times

    def upsert(self, vectors, namespace=None, show_progress=True):
        ids = [v["id"] for v in vectors]
        self.owner.calls.append(("upsert", self.host, ids))
        request = sum(len(json.dumps(v).encode("utf-8")) for v in vectors)
        if self.owner.max_request_bytes and request > self.owner.max_request_bytes:
            raise SizeRejected(f"request size {request} exceeds the maximum")   # nothing written, nothing charged
        self.owner.before_upsert(ids)
        ns = self.data.setdefault(namespace or "", {})
        # Pinecone: 1 WU per 1 KB of the request (at least 5), plus 1 WU per 1 KB of each record replaced
        replaced = sum(len(json.dumps({"id": i, "values": ns[i][0].tolist(), "metadata": ns[i][-1]}).encode("utf-8"))
                       for i in ids if i in ns)
        self.owner.charged.append(max(5, -(-request // 1000)) + -(-replaced // 1000))
        for v in vectors:
            assert len(v["values"]) == self.dimension
            # Pinecone keeps float32 values and returns every metadata number as a float
            meta = {k: (float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else x)
                    for k, x in v["metadata"].items()}
            ns[v["id"]] = (np.asarray(v["values"], dtype=np.float32), meta, v["metadata"])
        if self.owner.interrupt_after_landing:
            self.owner.interrupt_after_landing = False
            raise KeyboardInterrupt            # Ctrl+C after the write landed, before the response
        if self.owner.timeout_after_landing or self.owner.timeout_ids & set(ids):
            self.owner.timeout_after_landing = max(0, self.owner.timeout_after_landing - 1)
            self.owner.timeout_ids -= set(ids)
            raise TimeoutError("read timed out (the write landed)")
        return {"upserted_count": len(vectors)}

    def list(self, namespace=None, limit=None):
        self.owner.calls.append(("list", self.host))
        ids = sorted(self.data.get(namespace or "", {}))
        for start in range(0, len(ids), 3):     # small pages: the caller must follow every page
            yield ids[start:start + 3]

    def fetch(self, ids, namespace=None):
        ns = self.data.get(namespace or "", {})
        return {"vectors": {i: {"id": i, "values": ns[i][0].tolist(), "metadata": ns[i][1]} for i in ids if i in ns}}

    def query(self, vector, top_k, namespace=None, include_metadata=None):
        ns = self.data.get(namespace or "", {})
        q = np.asarray(vector, dtype=np.float64)
        scored = sorted(((float(entry[0].astype(np.float64) @ q), i) for i, entry in ns.items()),
                        key=lambda s: (-s[0], s[1]))
        return {"matches": [{"id": i, "score": s} for s, i in scored[:top_k]]}

    def describe_index_stats(self):
        lag = 1 if self.stats_lag else 0        # one vector short while the counts haven't settled
        self.stats_lag = max(0, self.stats_lag - 1)
        return {"namespaces": {ns: {"vector_count": len(v) - lag} for ns, v in self.data.items() if v}}


class SizeRejected(Exception):
    status = 413


class FakePinecone:
    def __init__(self):
        self.indexes, self.calls, self.created, self.charged = {}, [], 0, []
        self.fail_ids = set()     # an upsert containing any of these raises
        self.interrupt_on = None  # an upsert number (1-based) that raises KeyboardInterrupt
        self.max_request_bytes = None     # larger requests are rejected (HTTP 413), like Pinecone's 2 MB
        self.timeout_after_landing = 0    # this many upserts land, then their response times out
        self.timeout_ids = set()          # the first upsert holding one of these lands, then times out
        self.interrupt_after_landing = False   # the next upsert lands, then Ctrl+C

    def before_upsert(self, ids):
        upserts = sum(1 for c in self.calls if c[0] == "upsert")
        if self.interrupt_on == upserts:
            raise KeyboardInterrupt
        if self.fail_ids & set(ids):
            raise ConnectionError("simulated 503")

    def list_indexes(self):
        names = list(self.indexes)
        return type("IndexList", (), {"names": lambda self: names})()

    def describe_index(self, name):
        return dict(self.indexes[name]["description"])

    def create_index(self, name, dimension, spec, metric="cosine", timeout=None):
        self.calls.append(("create_index", name, dimension, metric, json.dumps(spec, sort_keys=True)))
        assert name not in self.indexes
        self.created += 1
        host = f"{name}-{self.created}.svc.fake"
        self.indexes[name] = {"description": {"name": name, "dimension": dimension, "metric": metric, "host": host,
                                              "spec": spec, "status": {"ready": True, "state": "Ready"}},
                              "index": FakeIndex(self, host, dimension)}

    def delete_index(self, name):
        del self.indexes[name]

    def Index(self, name="", host=""):
        for entry in self.indexes.values():
            if entry["description"]["host"] == host or entry["description"]["name"] == name:
                return entry["index"]
        raise KeyError(host or name)

    def index(self, name="test-v2"):
        return self.indexes[name]["index"]

    def upserted(self):
        return [i for c in self.calls if c[0] == "upsert" for i in c[2]]

    def writes(self):
        return [c for c in self.calls if c[0] in ("create_index", "upsert")]


FAST = {"settle_timeout": 0, "sample": 1000}


def upload(world, client, **kw):
    kw.setdefault("max_write_units", 10**9)
    kw.setdefault("verify_options", FAST)
    kw.setdefault("sleep", lambda seconds: None)
    return pinecone_store.run_store(world.layout, client=client, upload=True, batch_size=2, progress=False,
                                    enriched_file=world.enriched, **world.checks, **kw)


def plan(world, client, **kw):
    kw.setdefault("sleep", lambda seconds: None)
    return pinecone_store.run_store(world.layout, client=client, enriched_file=world.enriched, batch_size=2,
                                    **world.checks, **kw)


def all_ids(world):
    return [c["chunk_id"] for c in world.chunks["child"] + world.chunks["abstract"]]


def log_rows(world):
    conn = sqlite3.connect(world.layout.upload_log)
    try:
        return {rid: (status, fp) for rid, status, fp in
                conn.execute("SELECT record_id, status, fingerprint FROM uploads")}
    finally:
        conn.close()


@pytest.fixture
def built(world):
    embed(world)
    return world


# --- records and metadata --------------------------------------------------------------------------

def test_metadata_keeps_v1_fields_and_large_counts_untruncated(built):
    pc = FakePinecone()
    upload(built, pc)
    stored = pc.index().data[""]
    abstract = next(c for c in built.chunks["abstract"] if c["arxiv_id"] == IDS[0])
    meta = stored[abstract["chunk_id"]][1]
    assert set(meta) == V1_FIELDS
    assert (meta["citation_count"], meta["influential_citation_count"]) == (228510, 12345)  # v1: 2285, 1234
    assert meta["chunk_type"] == "abstract" and meta["parent_chunk_id"] == ""
    versioned = next(c for c in built.chunks["child"] if c["arxiv_id"] == IDS[1])
    assert stored[versioned["chunk_id"]][1]["citation_count"] == 7   # "2401.00002v3" joined by clean ID
    missing = next(c for c in built.chunks["child"] if c["arxiv_id"] == IDS[2])
    assert stored[missing["chunk_id"]][1]["citation_count"] == 0     # None counts as 0, as in v1


@pytest.mark.parametrize("change", ["missing paper", "malformed count"])
def test_a_paper_missing_from_the_enriched_file_or_a_malformed_count_is_refused(built, change):
    records = enriched_records()
    if change == "missing paper":
        records = [r for r in records if r["arxiv_id"] != IDS[2]]
    else:
        records[0]["citation_count"] = "12k"
    built.enriched.write_text(json.dumps(records), encoding="utf-8")
    pc = FakePinecone()
    with pytest.raises(BuildRefused, match="no record in the enriched file|not a whole number"):
        plan(built, pc)
    assert pc.calls == []


def test_the_fingerprint_covers_the_id_the_vector_and_the_metadata():
    v = np.ones(4, dtype=np.float32) / 2
    base = pinecone_store.record_fingerprint("a", v, {"citation_count": 1})
    assert base == pinecone_store.record_fingerprint("a", v.copy(), {"citation_count": 1})
    assert len({base, pinecone_store.record_fingerprint("b", v, {"citation_count": 1}),
                pinecone_store.record_fingerprint("a", -v, {"citation_count": 1}),
                pinecone_store.record_fingerprint("a", v, {"citation_count": 2})}) == 4


# --- the plan and the guards -----------------------------------------------------------------------

def test_the_plan_reads_only_and_writes_nothing_anywhere(built):
    pc = FakePinecone()
    before = tree(built.tmp)
    summary = plan(built, pc)
    assert (summary["exists"], summary["records"], summary["to_send"]) == (False, len(all_ids(built)), len(all_ids(built)))
    assert summary["estimated_write_units"] >= 5
    assert pc.writes() == [] and not built.layout.upload_log.exists()
    assert tree(built.tmp) == before


def test_the_plan_after_an_upload_lists_nothing_to_send(built):
    pc = FakePinecone()
    upload(built, pc)
    summary = plan(built, pc)
    assert (summary["exists"], summary["to_send"], summary["skipped"]) == (True, 0, len(all_ids(built)))


@pytest.mark.parametrize("cap", [None, 1])
def test_an_upload_needs_a_write_unit_cap_and_refuses_an_estimate_over_it_before_any_write(built, cap):
    pc = FakePinecone()
    with pytest.raises(BuildRefused, match="needs --max-write-units|over the 1 allowed"):
        upload(built, pc, max_write_units=cap)
    assert pc.writes() == [] and pc.indexes == {}
    assert not built.layout.upload_log.exists()
    assert pinecone_store.STAGE not in manifest(built)["stages"]


def test_the_v1_index_name_is_refused_before_any_call(built):
    import dataclasses
    pc = FakePinecone()
    with pytest.raises(BuildRefused, match="frozen v1 index"):
        pinecone_store.run_store(dataclasses.replace(built.layout, pinecone_index="paperpilot"), client=pc,
                                 upload=True, max_write_units=10**9, enriched_file=built.enriched, **built.checks)
    assert pc.calls == []


def test_without_a_published_corpus_no_call_is_made(built):
    from src.ingestion import corpus
    (built.paths.corpus_dir / corpus.POINTER_NAME).unlink()
    pc = FakePinecone()
    with pytest.raises(BuildRefused, match="no published v2 corpus"):
        upload(built, pc)
    assert pc.calls == []


@pytest.mark.parametrize("setting", ["dimension", "metric", "region"])
def test_an_existing_index_with_other_settings_is_refused(built, setting):
    pc = FakePinecone()
    spec = {"serverless": {"cloud": "aws", "region": "eu-west-1" if setting == "region" else "us-east-1"}}
    pc.create_index("test-v2", 9 if setting == "dimension" else 8, spec,
                    metric="dotproduct" if setting == "metric" else "cosine")
    pc.calls.clear()
    with pytest.raises(BuildRefused, match="exists with other settings"):
        upload(built, pc)
    assert pc.writes() == []


def test_the_upload_log_must_be_a_file_of_its_own(built):
    elsewhere = built.tmp / "elsewhere.sqlite"
    elsewhere.write_bytes(b"")
    os.link(elsewhere, built.layout.upload_log)
    pc = FakePinecone()
    with pytest.raises(BuildRefused, match="is a link"):
        upload(built, pc)
    assert pc.writes() == []


# --- the upload ------------------------------------------------------------------------------------

def test_an_upload_creates_the_index_with_v1_settings_sends_everything_verifies_and_records(built):
    pc = FakePinecone()
    summary = upload(built, pc)
    create = [c for c in pc.calls if c[0] == "create_index"]
    assert create == [("create_index", "test-v2", 8, "cosine",
                       json.dumps({"serverless": {"cloud": "aws", "region": "us-east-1"}}, sort_keys=True))]
    assert sorted(pc.index().data[""]) == sorted(all_ids(built))
    assert sorted(pc.upserted()) == sorted(all_ids(built))  # each record once
    assert all(len(c[2]) <= 2 for c in pc.calls if c[0] == "upsert")  # in batches
    assert summary["sent"] == len(all_ids(built))
    assert all(summary["verification"][check]["passed"] for check in ("id_set", "sample", "self_queries"))
    rows = log_rows(built)
    assert set(rows) == set(all_ids(built)) and {s for s, _ in rows.values()} == {"uploaded"}
    stage = manifest(built)["stages"][pinecone_store.STAGE]
    assert stage["inputs"]["index"]["host"] == pc.indexes["test-v2"]["description"]["host"]
    report = index_build.committed_file(built.layout, manifest(built), pinecone_store.STAGE, pinecone_store.REPORT_NAME)
    assert json.loads(report.read_text(encoding="utf-8"))["sent"] == len(all_ids(built))


def test_the_upload_writes_nothing_outside_the_build_folder(built):
    before = {p: b for p, b in tree(built.tmp).items() if not p.startswith("index_v2")}
    upload(built, FakePinecone())
    assert {p: b for p, b in tree(built.tmp).items() if not p.startswith("index_v2")} == before


def test_a_resume_skips_only_records_logged_unchanged_and_present_remotely(built):
    pc = FakePinecone()
    upload(built, pc)
    ids = all_ids(built)
    gone, changed, failed = ids[0], ids[1], ids[2]
    del pc.index().data[""][gone]                                    # logged, but not in the index
    conn = sqlite3.connect(built.layout.upload_log)
    with conn:
        conn.execute("UPDATE uploads SET fingerprint = 'other' WHERE record_id = ?", (changed,))
        conn.execute("UPDATE uploads SET status = 'failed' WHERE record_id = ?", (failed,))
    conn.close()
    pc.calls.clear()
    upload(built, pc)
    assert sorted(pc.upserted()) == sorted([gone, changed, failed])


def test_a_changed_vector_under_a_logged_id_is_sent_again(built):
    pc = FakePinecone()
    upload(built, pc)
    target = built.chunks["child"][3]

    class OneChanged(FakeEncoder):
        def encode(self, texts):
            vectors = super().encode(texts)
            return np.stack([-v if t == target["text"] else v for t, v in zip(texts, vectors)]) if texts else vectors
    embed(built, OneChanged(revision="fake-2"))   # a new encoder: every shard re-embedded, one text's vector differs
    pc.calls.clear()
    upload(built, pc)
    changed = sorted(c["chunk_id"] for c in built.chunks["child"] if c["text"] == target["text"])
    assert 0 < len(changed) < len(all_ids(built))  # (the fixture's papers share their texts)
    assert sorted(pc.upserted()) == changed
    assert np.allclose(pc.index().data[""][target["chunk_id"]][0], -FakeEncoder.vector(target["text"]))


def test_a_citation_only_change_resends_that_papers_records_without_embedding_again(built):
    pc = FakePinecone()
    upload(built, pc)
    shards = {p.name: p.read_bytes() for p in (built.layout.embeddings_dir / "shards").iterdir()}
    embeddings_stage = manifest(built)["stages"]["embeddings"]
    records = enriched_records()
    records[0]["citation_count"] = 228511
    built.enriched.write_text(json.dumps(records), encoding="utf-8")
    pc.calls.clear()
    upload(built, pc)
    paper = sorted(c["chunk_id"] for c in built.chunks["child"] + built.chunks["abstract"] if c["arxiv_id"] == IDS[0])
    assert sorted(pc.upserted()) == paper
    assert {p.name: p.read_bytes() for p in (built.layout.embeddings_dir / "shards").iterdir()} == shards
    assert manifest(built)["stages"]["embeddings"] == embeddings_stage   # nothing embedded again
    assert {pc.index().data[""][i][1]["citation_count"] for i in paper} == {228511.0}


def test_failed_batches_are_logged_as_failed_and_the_stage_is_not_recorded(built):
    pc = FakePinecone()
    ids = all_ids(built)
    pc.fail_ids = {ids[2]}                     # the second batch (ids 2-3) fails every try
    waits = []
    with pytest.raises(BuildRefused, match="2 records failed"):
        upload(built, pc, sleep=waits.append)
    rows = log_rows(built)
    assert (rows[ids[2]][0], rows[ids[3]][0]) == ("failed", "failed")
    assert {rows[i][0] for i in ids if i not in (ids[2], ids[3])} == {"uploaded"}
    assert waits == [2, 4]                     # backed off between the tries
    assert pinecone_store.STAGE not in manifest(built)["stages"]

    pc.fail_ids, pc.calls[:] = set(), []
    upload(built, pc)                          # a re-run sends only the failed batch
    assert sorted(pc.upserted()) == sorted([ids[2], ids[3]])
    assert pinecone_store.STAGE in manifest(built)["stages"]


def test_several_failed_batches_in_a_row_stop_the_upload(built):
    pc = FakePinecone()
    pc.fail_ids = set(all_ids(built))
    with pytest.raises(BuildRefused, match="weren't sent"):
        upload(built, pc)
    assert len([c for c in pc.calls if c[0] == "upsert"]) == pinecone_store.MAX_FAILED_BATCHES_IN_A_ROW * \
        pinecone_store.UPSERT_TRIES


def test_an_interrupted_upload_resumes_with_only_the_rest(built):
    pc = FakePinecone()
    pc.interrupt_on = 2                        # Ctrl+C during the second batch
    with pytest.raises(KeyboardInterrupt):
        upload(built, pc)
    first, second = pc.upserted()[:2], pc.upserted()[2:]
    # the interrupted batch was logged before it was sent (round 3): it may have landed
    assert {r: s for r, (s, _) in log_rows(built).items()} == {**{i: "uploaded" for i in first},
                                                                 **{i: "failed" for i in second}}
    pc.interrupt_on, pc.calls[:] = None, []
    upload(built, pc)
    assert sorted(pc.upserted()) == sorted(set(all_ids(built)) - set(first))


def test_a_database_rebuild_halfway_through_an_upload_keeps_the_progress(built, monkeypatch):
    build_db(built)
    pc = FakePinecone()
    ids = all_ids(built)
    pc.fail_ids = set(ids[4:])                 # the first two batches go through, then three fail in a row
    with pytest.raises(BuildRefused):
        upload(built, pc)
    log_before = built.layout.upload_log.read_bytes()
    monkeypatch.setattr(database, "FORMAT", database.FORMAT + 100)
    build_db(built)                            # rebuilt into a new version
    assert built.layout.upload_log.read_bytes() == log_before
    pc.fail_ids, pc.calls[:] = set(), []
    upload(built, pc)
    assert sorted(pc.upserted()) == sorted(ids[4:])


def test_an_empty_remote_index_with_an_existing_log_gets_every_record(built):
    pc = FakePinecone()
    upload(built, pc)
    pc.index().data.clear()                    # e.g. emptied in the console; the log still says uploaded
    pc.calls.clear()
    upload(built, pc)
    assert sorted(pc.upserted()) == sorted(all_ids(built))


def test_a_log_for_another_destination_is_not_used(built):
    pc = FakePinecone()
    upload(built, pc)
    old_host = pc.indexes["test-v2"]["description"]["host"]
    pc.delete_index("test-v2")
    pc.create_index("test-v2", 8, {"serverless": {"cloud": "aws", "region": "us-east-1"}})   # a new host
    other = pc.index()
    for rid in all_ids(built):                 # even with every ID present remotely under the new host
        other.data.setdefault("", {})[rid] = (np.zeros(8, np.float32), {})
    pc.calls.clear()
    upload(built, pc)                          # the old host's log entries don't count: everything is sent
    assert sorted(pc.upserted()) == sorted(all_ids(built))
    assert pc.indexes["test-v2"]["description"]["host"] != old_host
    assert verify(built, pc) is True


# --- verification ----------------------------------------------------------------------------------

def verify(world, pc, **options):
    return pinecone_store.verify_store(world.layout, client=pc, enriched_file=world.enriched,
                                       verify_options={**FAST, **options}, **world.checks)


def test_verification_passes_after_an_upload_and_writes_nothing(built):
    pc = FakePinecone()
    upload(built, pc)
    before = tree(built.tmp)
    pc.calls.clear()
    assert verify(built, pc) is True
    assert pc.writes() == [] and tree(built.tmp) == before


@pytest.mark.parametrize("damage, failing", [("missing id", "id_set"), ("stale extra id, same count", "id_set"),
                                             ("wrong vector", "sample"), ("wrong metadata", "sample")])
def test_verification_fails_on_damage_and_names_the_check(built, damage, failing):
    pc = FakePinecone()
    upload(built, pc)
    data = pc.index().data[""]
    ids = all_ids(built)
    if damage == "missing id":
        del data[ids[0]]
    elif damage == "stale extra id, same count":
        data["2401.00001::parent::9999::child::0000"] = data.pop(ids[0])   # the count doesn't change
    elif damage == "wrong vector":
        values, meta = data[ids[1]][:2]
        data[ids[1]] = (-values, meta)
    else:
        values, meta = data[ids[1]][:2]
        data[ids[1]] = (values, {**meta, "citation_count": 2285.0})          # v1's truncated value
    assert verify(built, pc) is False
    # the ID set alone must catch a missing or swapped ID: the real sample (200 of 90,497) rarely would
    _, report = pinecone_store.verify_remote(pc.index(), _records(built), settle_timeout=0,
                                             sample=0 if failing == "id_set" else 1000)
    assert report[failing]["passed"] is False


def test_verification_waits_for_the_counts_to_settle(built):
    pc = FakePinecone()
    upload(built, pc)
    pc.index().stats_lag = 2
    waits = []
    passed, report = pinecone_store.verify_remote(pc.index(), _records(built), settle_timeout=100, poll=10,
                                                  sleep=waits.append, sample=1000)
    assert passed and waits == [10, 10] and report["settle"]["waited_seconds"] == 20


def _records(world):
    with index_build.open_build(world.layout, read_only=True, **world.checks) as build:
        return pinecone_store.build_records(build, world.enriched.read_bytes())[0]


def test_a_self_query_tie_between_identical_texts_passes():
    text_of = {"a": "t1", "b": "t1", "c": "t2"}
    assert self_query_ok("a", [("a", 0.99), ("c", 0.5)], text_of)
    assert self_query_ok("a", [("b", 0.99), ("a", 0.99), ("c", 0.5)], text_of)          # tie, identical text
    assert not self_query_ok("a", [("c", 0.99), ("a", 0.99)], text_of)                  # tie, other text
    assert not self_query_ok("a", [("c", 0.99), ("a", 0.5)], text_of)                   # not at the top
    assert not self_query_ok("a", [], text_of)


def _synthetic(texts):
    rng = np.random.default_rng(0)
    out = []
    for i, text in enumerate(texts):
        v = rng.normal(size=8).astype(np.float32)
        v /= np.linalg.norm(v)
        out.append(Record(f"r{i}", v, {}, text, f"fp{i}"))
    return out


def _query_recorder():
    queried = []
    index = type("I", (), {
        "describe_index_stats": lambda self: {"namespaces": {}},
        "list": lambda self, namespace=None: iter([]),
        "fetch": lambda self, ids, namespace=None: {"vectors": {}},
        "query": lambda self, vector, top_k, **kw: queried.append(top_k) or {"matches": []}})()
    return index, queried


def test_self_queries_prefer_chunks_whose_text_is_unique():
    records = _synthetic(["u1", "u2", "u3", "twin", "twin"])
    index, queried = _query_recorder()
    passed, report = pinecone_store.verify_remote(index, records, settle_timeout=0, self_queries=3)
    assert queried == [5, 5, 5]                # the three unique texts, nothing else
    assert "3 self-queries (3 on unique texts)" in report["self_queries"]["detail"]


def test_with_too_few_unique_texts_twins_are_queried_with_room_for_all_their_twins():
    records = _synthetic(["u1"] + ["twin"] * 6)
    index, queried = _query_recorder()
    pinecone_store.verify_remote(index, records, settle_timeout=0, self_queries=3)
    assert queried == [5, 10, 10]              # 1 unique (top 5), then 2 twins (6 twins + 4)


def test_identical_texts_tie_at_the_top_and_still_pass_end_to_end(built):
    # the fixture's three papers share their texts, so every self-query here is a tie
    pc = FakePinecone()
    summary = upload(built, pc)
    detail = summary["verification"]["self_queries"]["detail"]
    assert summary["verification"]["self_queries"]["passed"] and "(0 on unique texts)" in detail


# --- review of Stage C, round 1 --------------------------------------------------------------------

def paper_ids(world, arxiv_id=IDS[0]):
    return sorted(c["chunk_id"] for c in world.chunks["child"] + world.chunks["abstract"] if c["arxiv_id"] == arxiv_id)


def change_citation(world, value=228511):
    records = enriched_records()
    records[0]["citation_count"] = value
    world.enriched.write_text(json.dumps(records), encoding="utf-8")


def test_batches_are_packed_by_encoded_size():
    records = _synthetic(["t"] * 10)
    sizes = {r.id: r.request_bytes() for r in records}
    limit = 3 * max(sizes.values())
    packed = list(pinecone_store.size_batches(records, sizes, max_bytes=limit))
    assert [r.id for batch in packed for r in batch] == [r.id for r in records]       # every record, in order
    assert all(sum(sizes[r.id] for r in batch) <= limit for batch in packed)
    assert all(len(batch) <= 3 for batch in packed) and len(packed) >= 4
    with pytest.raises(BuildRefused, match="alone is"):
        list(pinecone_store.size_batches(records, sizes, max_bytes=min(sizes.values()) - 1))


def test_a_full_batch_of_real_size_records_encodes_under_pinecones_2_mb_with_the_installed_client():
    # P1: 100 records of 1024 dimensions came to 2.32 MB in the client's JSON
    pytest.importorskip("pinecone")
    from pinecone.core.client.api_client import ApiClient
    from pinecone.core.client.model.upsert_request import UpsertRequest
    from pinecone.data.vector_factory import VectorFactory
    rng = np.random.default_rng(1)
    records = []
    for i in range(400):
        v = rng.normal(size=1024).astype(np.float32)
        v /= np.linalg.norm(v)
        meta = {"chunk_id": f"2605.{i:05d}::parent::0000::child::0000", "title": "A title " * 25, "year": 2026,
                "citation_count": 228510, "section": "INTRODUCTION", "parent_chunk_id": "2605.00001::parent::0000"}
        records.append(Record(meta["chunk_id"], v, meta, str(i), str(i)))
    sizes = {r.id: r.request_bytes() for r in records}
    api = ApiClient()
    for batch in pinecone_store.size_batches(records, sizes):
        body = api.sanitize_for_serialization(UpsertRequest(
            vectors=[VectorFactory.build(r.payload(), check_type=False) for r in batch], namespace="",
            _check_type=False))
        assert len(json.dumps(body).encode("utf-8")) < 2_000_000


def test_a_request_rejected_for_its_size_is_split_and_every_record_still_sent_once(built):
    pc = FakePinecone()
    one = max(r.request_bytes() for r in _records(built))
    pc.max_request_bytes = 2 * one              # anything over two records is refused (HTTP 413)
    summary = pinecone_store.run_store(built.layout, client=pc, upload=True, max_write_units=10**9, batch_size=8,
                                       enriched_file=built.enriched, sleep=lambda s: None, progress=False,
                                       verify_options=FAST, **built.checks)
    assert summary["splits"] >= 1 and summary["sent"] == len(all_ids(built))
    stored = pc.index().data[""]
    assert sorted(stored) == sorted(all_ids(built))
    assert pinecone_store.STAGE in manifest(built)["stages"]


def test_a_single_record_rejected_for_its_size_is_logged_as_failed(built):
    pc = FakePinecone()
    pc.max_request_bytes = 10                   # nothing fits
    with pytest.raises(BuildRefused, match="records failed"):
        upload(built, pc)
    assert {s for s, _ in log_rows(built).values()} == {"failed"}


def test_the_plan_matches_what_pinecone_charges_for_new_records_and_replacements(built):
    # P1: replacing a record is charged for the old record too
    pc = FakePinecone()
    first = plan(built, pc)["estimated_write_units"]
    upload(built, pc, max_write_units=first)
    assert sum(pc.charged) <= first
    change_citation(built)
    second = plan(built, pc)
    assert second["replacing"] == len(paper_ids(built))
    pc.charged.clear()
    upload(built, pc, max_write_units=second["estimated_write_units"])
    assert 0 < sum(pc.charged) <= second["estimated_write_units"]
    record_only = second["estimated_write_units_by_basis"]["record"]
    assert record_only < second["estimated_write_units"]   # the stored-size estimate is the smaller one


def test_a_retry_after_an_ambiguous_write_is_not_made_if_it_would_pass_the_cap(built):
    # P1: a batch landed, its response timed out, and the retry took the run over the cap
    pc = FakePinecone()
    cap = plan(built, pc)["estimated_write_units"]   # exactly enough to send everything once
    last = all_ids(built)[-1]
    pc.timeout_ids = {last}                    # the last batch lands, but its response times out
    with pytest.raises(BuildRefused, match="write-unit cap"):
        upload(built, pc, max_write_units=cap)
    assert sum(pc.charged) <= cap
    rows = log_rows(built)
    assert rows[last][0] == "failed"           # landed, but never confirmed
    assert sum(1 for s, _ in rows.values() if s == "uploaded") == len(all_ids(built)) - 1
    assert len([c for c in pc.calls if c[0] == "upsert" and last in c[2]]) == 1   # the retry wasn't made
    assert pinecone_store.STAGE not in manifest(built)["stages"]

    pc.calls.clear()
    upload(built, pc)                          # a re-run sends only that record (as a replacement)
    assert pc.upserted() == [last]


def test_a_retry_after_an_ambiguous_write_is_costed_as_a_replacement(built):
    pc = FakePinecone()
    plan_units = plan(built, pc)["estimated_write_units"]
    pc.timeout_after_landing = 1
    summary = upload(built, pc, max_write_units=10 * plan_units)
    assert summary["write_units_at_most"] > plan_units           # the retry and its replacement counted
    assert sum(pc.charged) <= summary["write_units_at_most"]


def test_a_partial_reupload_removes_the_old_verified_upload_until_it_verifies_again(built):
    # P1: mixed old and new records remotely while build.require("pinecone") still accepted the old report
    pc = FakePinecone()
    upload(built, pc)
    change_citation(built)
    pc.fail_ids = {paper_ids(built)[-1]}
    with pytest.raises(BuildRefused):
        upload(built, pc)
    assert {pc.index().data[""][i][1]["citation_count"] for i in paper_ids(built)} == {228510.0, 228511.0}
    with index_build.open_build(built.layout, read_only=True, **built.checks) as build:
        with pytest.raises(BuildRefused, match="hasn't completed"):
            build.require(pinecone_store.STAGE)
    pc.fail_ids = set()
    upload(built, pc)
    with index_build.open_build(built.layout, read_only=True, **built.checks) as build:
        assert build.require(pinecone_store.STAGE)


def test_a_plan_or_an_upload_with_nothing_to_send_keeps_the_verified_upload(built):
    pc = FakePinecone()
    upload(built, pc)
    recorded = manifest(built)["stages"][pinecone_store.STAGE]
    plan(built, pc)
    assert manifest(built)["stages"][pinecone_store.STAGE] == recorded
    writes = len(pc.writes())
    upload(built, pc)                           # nothing to send: verified again, never unrecorded
    assert len(pc.writes()) == writes
    assert pinecone_store.STAGE in manifest(built)["stages"]


def test_a_mismatch_the_verifier_finds_is_sent_again_by_the_next_run(built):
    # P2: a wrong citation under an existing ID failed verification twice, and both runs skipped it
    pc = FakePinecone()
    upload(built, pc)
    target = all_ids(built)[0]
    values, meta, sent = pc.index().data[""][target]
    pc.index().data[""][target] = (values, {**meta, "citation_count": 1.0})
    with pytest.raises(BuildRefused, match="1 records differ remotely and are marked"):
        upload(built, pc)
    assert log_rows(built)[target][0] == "failed"
    pc.calls.clear()
    upload(built, pc)
    assert pc.upserted() == [target]
    assert pc.index().data[""][target][1]["citation_count"] == meta["citation_count"]


def stale_fetches(index, reads=1):
    """fetch shows each replaced record's previous value `reads` times after it is written."""
    real_fetch, real_upsert, stale = index.fetch, index.upsert, {}

    def upsert(vectors, namespace=None, show_progress=True):
        for v in vectors:
            if v["id"] in index.data.get("", {}):
                stale[v["id"]] = [index.data[""][v["id"]], reads]
        return real_upsert(vectors, namespace, show_progress)

    def fetch(ids, namespace=None):
        result = real_fetch(ids, namespace)
        for i in ids:
            if i in stale and stale[i][1] > 0:
                stale[i][1] -= 1
                values, meta = stale[i][0][:2]
                result["vectors"][i] = {"id": i, "values": values.tolist(), "metadata": meta}
        return result
    index.upsert, index.fetch = upsert, fetch


def test_verification_rechecks_an_update_that_is_not_visible_yet(built):
    # P2: a citation update keeps the count, so the settle loop didn't wait; one stale fetch failed the upload
    pc = FakePinecone()
    upload(built, pc)
    stale_fetches(pc.index(), reads=2)
    change_citation(built)
    waits = []
    summary = upload(built, pc, sleep=waits.append, verify_options={"settle_timeout": 100, "sample": 1000})
    assert summary["verification"]["settle"]["rounds"] == 3 and waits == [30, 30]
    assert pinecone_store.STAGE in manifest(built)["stages"]


def test_a_real_mismatch_still_fails_after_the_rechecks_and_they_stop_at_the_time_limit(built):
    pc = FakePinecone()
    upload(built, pc)
    target = all_ids(built)[0]
    values, meta, _ = pc.index().data[""][target]
    pc.index().data[""][target] = (values, {**meta, "citation_count": 1.0})
    waits, listings = [], []
    real_list = pc.index().list
    pc.index().list = lambda namespace=None: listings.append(1) or real_list(namespace=namespace)
    passed, report = pinecone_store.verify_remote(pc.index(), _records(built), settle_timeout=100, recheck_poll=30,
                                                  sleep=waits.append, sample=1000)
    assert not passed and report["mismatched"] == [target]
    assert waits == [30, 30, 30, 30] and report["settle"]["rounds"] == 5
    assert len(listings) == 1                   # the ID set passed, so it isn't listed again


# --- review of Stage C, round 2 --------------------------------------------------------------------

def pad_remote(pc, record_id, nbytes=30_000):
    """Make the remote copy of a record larger than the one about to replace it (an older build)."""
    values, meta, sent = pc.index().data[""][record_id]
    pc.index().data[""][record_id] = (values, {**meta, "pad": "x" * nbytes}, {**sent, "pad": "x" * nbytes})


@pytest.mark.parametrize("case", ["fetched", "not fetched", "retry after a write that may have landed"])
def test_replacing_a_larger_remote_record_stays_within_the_cap(built, case):
    # P1: the old record was priced at the new one's size; Pinecone charged 43 WU against a cap of 13
    pc = FakePinecone()
    upload(built, pc)
    target = paper_ids(built)[0]
    pad_remote(pc, target)
    change_citation(built)
    if case == "not fetched":                  # not visible to the plan's or the upload's fetch yet
        real_fetch, hidden = pc.index().fetch, [2]

        def fetch(ids, namespace=None):
            result = real_fetch(ids, namespace)
            if hidden[0]:
                hidden[0] -= 1
                result["vectors"].pop(target, None)
            return result
        pc.index().fetch = fetch
    estimate = plan(built, pc)["estimated_write_units"]
    pc.charged.clear()
    if case.startswith("retry"):
        pc.timeout_ids = {target}
        summary = upload(built, pc, max_write_units=10**9)
        assert sum(pc.charged) <= summary["write_units_at_most"]
    else:
        upload(built, pc, max_write_units=estimate)
        assert sum(pc.charged) <= estimate
    assert "pad" not in pc.index().data[""][target][1]


def test_the_bound_for_an_unfetched_record_covers_the_largest_record_pinecone_accepts():
    dim = 1024
    record = Record("x" * 512, -np.ones(dim, dtype=np.float32) / 3, {"m": "\x01" * 40_000}, "t", "f")
    assert pinecone_store.record_bound(dim, "request") >= record.request_bytes()
    assert pinecone_store.record_bound(dim, "record") >= record.size_bytes()


def test_a_failed_verification_with_nothing_to_send_removes_the_verified_upload(built):
    # P1: --upload found bad remote data and marked it, but build.require("pinecone") still passed
    pc = FakePinecone()
    upload(built, pc)
    target = all_ids(built)[0]
    values, meta, sent = pc.index().data[""][target]
    pc.index().data[""][target] = (values, {**meta, "citation_count": 1.0}, sent)
    with pytest.raises(BuildRefused, match="verification failed"):
        upload(built, pc)
    with index_build.open_build(built.layout, read_only=True, **built.checks) as build:
        with pytest.raises(BuildRefused, match="hasn't completed"):
            build.require(pinecone_store.STAGE)
    upload(built, pc)                           # the repair, verified and recorded again
    assert pinecone_store.STAGE in manifest(built)["stages"]


QUERIES_ONLY = {"settle_timeout": 0, "sample": 0, "self_queries": 1000}


def test_a_bad_vector_found_by_a_self_query_outside_the_sample_is_repaired(built):
    # P2: the self-query failed, the record wasn't sampled, and reruns never sent it again
    pc = FakePinecone()
    upload(built, pc)
    target = all_ids(built)[0]
    values, meta, sent = pc.index().data[""][target]
    pc.index().data[""][target] = (-values, meta, sent)
    with pytest.raises(BuildRefused, match="1 records differ remotely and are marked"):
        upload(built, pc, verify_options=QUERIES_ONLY)
    assert log_rows(built)[target][0] == "failed"
    pc.calls.clear()
    upload(built, pc, verify_options=QUERIES_ONLY)
    assert pc.upserted() == [target]
    assert pinecone_store.STAGE in manifest(built)["stages"]


def test_a_record_ranked_above_a_failing_self_query_is_fetched_and_found(built):
    pc = FakePinecone()
    upload(built, pc)
    records = _records(built)
    queried = records[0]
    other = next(r for r in records if r.text_sha256 != queried.text_sha256)
    values, meta, sent = pc.index().data[""][other.id]
    pc.index().data[""][other.id] = (queried.vector * np.float32(1.01), meta, sent)   # outranks `queried`
    real_query = pc.index().query

    def query(vector, top_k, namespace=None, include_metadata=None):
        if not np.allclose(vector, queried.vector):      # only `queried` is among the self-queries
            return {"matches": [{"id": r.id, "score": 1.0} for r in records if np.allclose(vector, r.vector)][:1]}
        return real_query(vector, top_k, namespace, include_metadata)
    pc.index().query = query
    passed, report = pinecone_store.verify_remote(pc.index(), records, **QUERIES_ONLY)
    assert not passed and report["self_queries"]["passed"] is False
    assert report["mismatched"] == [other.id]   # `queried` itself matches; the record above it doesn't


def test_a_limited_trial_sends_only_its_records_within_a_cap_below_the_full_estimate(built):
    # P2: the cap was compared with the whole upload, so a low-cap trial sent nothing
    pc = FakePinecone()
    full = plan(built, pc)["estimated_write_units"]
    trial = plan(built, pc, limit=3)
    assert (trial["to_send"], trial["to_send_without_limit"]) == (3, len(all_ids(built)))
    assert trial["estimated_write_units"] < full
    summary = upload(built, pc, limit=3, max_write_units=trial["estimated_write_units"])
    assert pc.upserted() == all_ids(built)[:3] and summary["sent"] == 3
    assert "verification" not in summary
    assert pinecone_store.STAGE not in manifest(built)["stages"]
    assert {rid for rid, (s, _) in log_rows(built).items() if s == "uploaded"} == set(all_ids(built)[:3])
    pc.calls.clear()
    upload(built, pc)                           # the rest, then verified and recorded
    assert pc.upserted() == all_ids(built)[3:]
    assert pinecone_store.STAGE in manifest(built)["stages"]


def test_a_limit_covering_everything_is_an_ordinary_upload_and_a_limit_under_one_is_refused(built):
    pc = FakePinecone()
    with pytest.raises(BuildRefused, match="at least 1"):
        plan(built, pc, limit=0)
    upload(built, pc, limit=len(all_ids(built)))
    assert pinecone_store.STAGE in manifest(built)["stages"]


# --- review of Stage C, round 3 --------------------------------------------------------------------

def hide_from_listing(index, hidden, listings=2, fetches=0):
    """The next `listings` ID listings (and `fetches` fetches) leave out `hidden`, as a lagging listing would."""
    real_list, real_fetch, left = index.list, index.fetch, {"list": listings, "fetch": fetches}

    def listing(namespace=None, limit=None):
        hide = left["list"] > 0
        left["list"] -= 1
        for page in real_list(namespace=namespace):
            yield [i for i in page if not (hide and i in hidden)]

    def fetch(ids, namespace=None):
        result = real_fetch(ids, namespace)
        if left["fetch"] > 0:
            left["fetch"] -= 1
            for i in hidden:
                result["vectors"].pop(i, None)
        return result
    index.list, index.fetch = listing, fetch


@pytest.mark.parametrize("fetched", [True, False])
def test_logged_records_missing_from_a_lagging_listing_are_priced_as_replacements(built, fetched):
    # P1: four uploaded records hidden from the listing looked new; 14 WU billed against a cap of 10
    pc = FakePinecone()
    upload(built, pc)
    hidden = set(all_ids(built)[:4])
    hide_from_listing(pc.index(), hidden, listings=2, fetches=0 if fetched else 2)   # the plan's and the upload's
    summary = plan(built, pc)
    assert summary["to_send"] == 4 and summary["logged_but_unlisted"] == 4 and summary["replacing"] == 4
    pc.charged.clear()
    upload(built, pc, max_write_units=summary["estimated_write_units"])
    assert sum(pc.charged) <= summary["estimated_write_units"]


def test_a_batch_interrupted_after_landing_is_priced_as_a_replacement_even_if_the_listing_lags(built):
    pc = FakePinecone()
    pc.interrupt_after_landing = True
    with pytest.raises(KeyboardInterrupt):
        upload(built, pc)
    landed = set(pc.upserted())
    assert {log_rows(built)[i][0] for i in landed} == {"failed"}     # logged before it was sent
    hide_from_listing(pc.index(), landed, listings=2, fetches=2)
    estimate = plan(built, pc)["estimated_write_units"]
    pc.charged.clear()
    upload(built, pc, max_write_units=estimate)
    assert sum(pc.charged) <= estimate


def test_a_log_error_during_a_failed_verification_still_removes_the_verified_upload(built, monkeypatch):
    # P2: SQLite refused the repair entries and require("pinecone") still passed
    pc = FakePinecone()
    upload(built, pc)
    target = all_ids(built)[0]
    values, meta, sent = pc.index().data[""][target]
    pc.index().data[""][target] = (values, {**meta, "citation_count": 1.0}, sent)
    real_mark = pinecone_store.UploadLog.mark

    def mark(self, destination, build_id, records, status, error=None):
        if error == "different remotely at verification":
            raise sqlite3.OperationalError("disk I/O error")
        return real_mark(self, destination, build_id, records, status, error)
    monkeypatch.setattr(pinecone_store.UploadLog, "mark", mark)
    with pytest.raises(sqlite3.OperationalError):
        upload(built, pc)
    with index_build.open_build(built.layout, read_only=True, **built.checks) as build:
        with pytest.raises(BuildRefused, match="hasn't completed"):
            build.require(pinecone_store.STAGE)


# --- review of Stage C, round 4 --------------------------------------------------------------------

def report_empty_counts(index, times):
    """The next `times` describe_index_stats calls report an empty namespace (a lagging count)."""
    real, left = index.describe_index_stats, [times]

    def stats():
        if left[0] > 0:
            left[0] -= 1
            return {"namespaces": {}}
        return real()
    index.describe_index_stats = stats


def test_a_genuinely_emptied_index_on_the_same_host_is_rebuilt_as_fresh_inserts(built):
    # P2: the old log made every record a possible replacement: over 22 million WU at full size
    pc = FakePinecone()
    fresh = plan(built, pc)["estimated_write_units"]
    upload(built, pc)
    pc.index().data[""].clear()                 # emptied, same host
    waits = []
    summary = plan(built, pc, sleep=waits.append)
    assert summary["confirmed_empty"] is True and summary["logged_but_unlisted"] == 0
    assert summary["estimated_write_units"] == fresh and waits == [pinecone_store.EMPTY_CONFIRM_WAIT]
    pc.charged.clear()
    upload(built, pc, max_write_units=fresh)
    assert sum(pc.charged) <= fresh and len(pc.index().data[""]) == len(all_ids(built))
    assert pinecone_store.STAGE in manifest(built)["stages"]


def test_an_empty_listing_and_count_with_a_logged_record_still_fetchable_is_not_confirmed_empty(built):
    pc = FakePinecone()
    fresh = plan(built, pc)["estimated_write_units"]
    upload(built, pc)
    hide_from_listing(pc.index(), set(all_ids(built)), listings=2)
    report_empty_counts(pc.index(), 1)
    waits = []
    summary = plan(built, pc, sleep=waits.append)
    assert summary["confirmed_empty"] is False and waits == []
    assert summary["estimated_write_units"] > fresh            # priced as replacements


def test_an_empty_look_that_does_not_hold_after_the_wait_is_not_confirmed_empty(built):
    pc = FakePinecone()
    fresh = plan(built, pc)["estimated_write_units"]
    upload(built, pc)
    hide_from_listing(pc.index(), set(all_ids(built)), listings=2, fetches=1)
    report_empty_counts(pc.index(), 1)
    summary = plan(built, pc)
    assert summary["confirmed_empty"] is False
    assert summary["estimated_write_units"] > fresh
