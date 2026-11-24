"""Tests for scripts/complete_rejected_chunks.py — completing previously
rejected OCR chunks from the per-document store, without re-running OCR.

The gate is faked (scripted ``try_repair`` results); the DB is sqlite with
the real models, the chunk cache and the store file are real on disk.
"""

import importlib.util
import json
import os
import sys

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from chunk_cache import cache_path  # noqa: E402
from models import (  # noqa: E402
    Base,
    Chunk,
    ChunkStatus,
    Document,
    DocumentStatus,
)
from source_gate import en_dedup_hash  # noqa: E402


def load_script(name):
    path = os.path.join(ROOT, "scripts", name)
    spec = importlib.util.spec_from_file_location("complete_rejected_chunks", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


crr = load_script("complete_rejected_chunks.py")

SHA = "a" * 64
SHA_OTHER = "b" * 64


class FakeDB:
    def __init__(self):
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        # autoflush=False mirrors the production DBManager session config
        # (db_manager.py): queries must not implicitly flush staged rows.
        self._factory = sessionmaker(
            bind=self.engine, expire_on_commit=False, autoflush=False
        )

    def get_session(self):
        return self._factory()


class FakeGate:
    instances = []
    repair_results = {}  # (rel_path, chunk_idx, text) -> (ok, fixed, verdict, reason)

    def __init__(self, llm_cfg, workers=8, reject_log="r.jsonl", mode=None,
                 judge2_cfg=None, repair_cfg=None, verify_cfg=None,
                 store_dir=None):
        self.kwargs = dict(workers=workers, mode=mode, store_dir=store_dir,
                           repair_cfg=repair_cfg, verify_cfg=verify_cfg,
                           judge2_cfg=judge2_cfg)
        self.calls = []
        FakeGate.instances.append(self)

    def try_repair(self, rel_path, idx, text):
        self.calls.append((rel_path, idx, text))
        return self.repair_results[(rel_path, idx, text)]

    def upsert_store(self, sha, records):
        path = os.path.join(self.kwargs["store_dir"], f"{sha}.jsonl")
        existing = {}
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    r = json.loads(line)
                    existing[r["chunk_idx"]] = r
        for r in records:
            existing[r["chunk_idx"]] = r
        with open(path, "w", encoding="utf-8") as f:
            for i in sorted(existing):
                f.write(json.dumps(existing[i], ensure_ascii=False) + "\n")


def make_env(tmp_path, doc_sha=SHA, with_doc=True,
             doc_status=DocumentStatus.ACTIVE,
             chunk_status=ChunkStatus.PENDING):
    db = FakeDB()
    doc_id = None
    if with_doc:
        with db.get_session() as s:
            doc = Document(
                rel_path="b.pdf", sha256=doc_sha, domain="Physics",
                status=doc_status, page_count=10,
            )
            s.add(doc)
            s.flush()
            doc_id = doc.id
            s.add(
                Chunk(
                    document_id=doc_id, chunk_idx=0, domain="Physics",
                    status=chunk_status, attempts=0,
                    source_hash=en_dedup_hash("existing"),
                )
            )
            s.commit()
    chunks_dir = tmp_path / "chunks"
    os.makedirs(chunks_dir, exist_ok=True)
    if doc_id is not None:
        with open(cache_path(str(chunks_dir), doc_id), "w", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {"corpus_id": str(doc_id), "chunks": ["existing"]}
                )
                + "\n"
            )
    store_dir = chunks_dir / "ocr_store"
    store_dir.mkdir()

    def rec(idx, text, reason):
        return {
            "chunk_idx": idx,
            "rel_path": "b.pdf",
            "text": text,
            "status": "rejected",
            "reject_reason": reason,
            "final_text": None,
            "repaired_text": None,
            "judges": {"judge": {"clean": False, "issues": ["x"], "summary": "s"}},
            "verify": None,
        }

    (store_dir / f"{doc_sha}.jsonl").write_text(
        "".join(
            json.dumps(r, ensure_ascii=False) + "\n"
            for r in (rec(5, "t0", "repair_verify_dirty"), rec(9, "t1", "judge_dirty"))
        ),
        encoding="utf-8",
    )
    cfg = {
        "chunks_dir": str(chunks_dir),
        "source": {
            "ocr": {
                "enabled": True,
                "quality_gate": {
                    "enabled": True,
                    "mode": "repair",
                    "config": "local_gemma",
                    "repair_config": "local_qwen",
                    "verify_config": "local_qwen",
                    "workers": 1,
                    "reject_log": str(tmp_path / "rej.jsonl"),
                }
            }
        },
        "local_gemma": {"model": "gemma4"},
        "local_qwen": {"model": "qwen"},
    }
    return db, cfg, store_dir


@pytest.fixture
def fake_gate(monkeypatch):
    FakeGate.instances = []
    FakeGate.repair_results = {}
    monkeypatch.setattr(crr, "OcrQualityGate", FakeGate)
    return FakeGate


def test_dry_run_lists_only(tmp_path, capsys, fake_gate):
    db, cfg, store_dir = make_env(tmp_path)
    before = (store_dir / f"{SHA}.jsonl").read_text()

    rc = crr.run(cfg, db, apply=False)

    assert rc == 0
    assert FakeGate.instances == []  # no LLM gate is even constructed
    assert (store_dir / f"{SHA}.jsonl").read_text() == before
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "2/2 rejected" in out


def test_repair_mode_gate_is_configured_from_config(tmp_path, fake_gate):
    db, cfg, _store_dir = make_env(tmp_path)
    FakeGate.repair_results = {
        ("b.pdf", 5, "t0"): (True, "fixed0",
                             {"clean": True, "issues": [], "summary": "v"}, None),
        ("b.pdf", 9, "t1"): (False, "fixed1",
                             {"clean": False, "issues": ["y"], "summary": "v"},
                             "repair_verify_dirty"),
    }
    crr.run(cfg, db, apply=True)
    gate = FakeGate.instances[0]
    assert gate.kwargs["mode"] == "repair"
    assert gate.kwargs["repair_cfg"] == {"model": "qwen"}
    assert gate.kwargs["verify_cfg"] == {"model": "qwen"}


def test_apply_completes_chunk_and_updates_store(tmp_path, capsys, fake_gate):
    db, cfg, store_dir = make_env(tmp_path)
    cverdict = {"clean": True, "issues": [], "summary": "v"}
    dverdict = {"clean": False, "issues": ["y"], "summary": "v"}
    FakeGate.repair_results = {
        ("b.pdf", 5, "t0"): (True, "fixed0", cverdict, None),
        ("b.pdf", 9, "t1"): (False, "fixed1", dverdict, "repair_verify_dirty"),
    }

    rc = crr.run(cfg, db, apply=True)

    assert rc == 0
    gate = FakeGate.instances[0]
    assert gate.calls == [("b.pdf", 5, "t0"), ("b.pdf", 9, "t1")]

    # The repaired chunk was appended to the cache file and the DB.
    with db.get_session() as s:
        doc = s.query(Document).one()
        rows = (
            s.query(Chunk)
            .filter_by(document_id=doc.id)
            .order_by(Chunk.chunk_idx)
            .all()
        )
        assert [r.chunk_idx for r in rows] == [0, 1]
        assert rows[1].source_hash == en_dedup_hash("fixed0")
        assert rows[1].status == ChunkStatus.PENDING
        assert rows[1].domain == "Physics"
    cached = json.loads(open(cache_path(cfg["chunks_dir"], doc.id)).read())
    assert cached["chunks"] == ["existing", "fixed0"]

    # The store: idx5 completed, idx9 carries the new attempt + verdict.
    lines = {
        json.loads(line)["chunk_idx"]: json.loads(line)
        for line in (store_dir / f"{SHA}.jsonl").read_text().splitlines()
    }
    assert lines[5]["status"] == "kept_repaired"
    assert lines[5]["final_text"] == "fixed0"
    assert lines[5]["reject_reason"] is None
    assert lines[5]["reprocessed_at"]
    assert lines[9]["status"] == "rejected"
    assert lines[9]["reject_reason"] == "repair_verify_dirty"
    assert lines[9]["repaired_text"] == "fixed1"
    assert lines[9]["verify"] == dverdict
    assert "STILL" in capsys.readouterr().out


def test_second_run_reprocesses_only_still_rejected(tmp_path, fake_gate):
    db, cfg, _store_dir = make_env(tmp_path)
    dverdict = {"clean": False, "issues": ["y"], "summary": "v"}
    FakeGate.repair_results = {
        ("b.pdf", 5, "t0"): (True, "fixed0", {"clean": True, "issues": [], "summary": "v"}, None),
        ("b.pdf", 9, "t1"): (False, "fixed1", dverdict, "repair_verify_dirty"),
    }
    crr.run(cfg, db, apply=True)
    assert FakeGate.instances[0].calls == [("b.pdf", 5, "t0"), ("b.pdf", 9, "t1")]

    crr.run(cfg, db, apply=True)
    assert len(FakeGate.instances) == 2
    # idx5 is kept now; only idx9 is re-attempted. No duplicate chunk rows.
    assert FakeGate.instances[1].calls == [("b.pdf", 9, "t1")]
    with db.get_session() as s:
        assert s.query(Chunk).count() == 2


class FailFirstCommit:
    """Session wrapper whose first commit() rolls back and raises."""

    def __init__(self, real, failures, message):
        self._real = real
        self._left = failures
        self._message = message

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return self._real.__exit__(*exc)

    def __getattr__(self, name):
        return getattr(self._real, name)

    def commit(self):
        if self._left:
            self._left -= 1
            self._real.rollback()
            raise RuntimeError(self._message)
        return self._real.commit()


def with_failing_commits(db, failures=1, message="injected commit failure"):
    """Patch db.get_session so the next ``failures`` commit(s) roll back
    and raise. Returns the original get_session (restore in a finally)."""
    real_get_session = db.get_session

    def patched():
        return FailFirstCommit(real_get_session(), failures, message)

    db.get_session = patched
    return real_get_session


def test_failed_commit_retries_recover_exactly_once(tmp_path, capsys, fake_gate):
    """A commit failure must not strand the repair: the store keeps
    "rejected" (with the attempt persisted) and the retry recovers the row
    exactly once from the orphaned cache entry — no new LLM call, no
    duplicate cache text, no duplicate chunk row."""
    db, cfg, store_dir = make_env(tmp_path)
    cverdict = {"clean": True, "issues": [], "summary": "v"}
    dverdict = {"clean": False, "issues": ["y"], "summary": "v"}
    FakeGate.repair_results = {
        ("b.pdf", 5, "t0"): (True, "fixed0", cverdict, None),
        ("b.pdf", 9, "t1"): (False, "fixed1", dverdict, "repair_verify_dirty"),
    }

    restore = with_failing_commits(db)
    try:
        with pytest.raises(RuntimeError, match="injected commit failure"):
            crr.run(cfg, db, apply=True)
    finally:
        db.get_session = restore

    with db.get_session() as s:
        doc = s.query(Document).one()
        assert s.query(Chunk).count() == 1  # the staged row rolled back
    # The orphaned cache append survives the failed run ...
    cached = json.loads(open(cache_path(cfg["chunks_dir"], doc.id)).read())
    assert cached["chunks"] == ["existing", "fixed0"]
    # ... and the store persisted the attempt but must NOT claim success.
    lines = {
        json.loads(line)["chunk_idx"]: json.loads(line)
        for line in (store_dir / f"{SHA}.jsonl").read_text().splitlines()
    }
    assert lines[5]["status"] == "rejected"
    assert lines[5]["repaired_text"] == "fixed0"
    assert lines[5]["verify"] == cverdict

    # Retry: the orphaned entry is reused (no new LLM call for t0), the row
    # is recovered exactly once, and the store then claims success.
    crr.run(cfg, db, apply=True)
    assert FakeGate.instances[1].calls == [("b.pdf", 9, "t1")]

    with db.get_session() as s:
        rows = (
            s.query(Chunk)
            .filter_by(document_id=doc.id)
            .order_by(Chunk.chunk_idx)
            .all()
        )
        assert [r.chunk_idx for r in rows] == [0, 1]
        assert rows[0].source_hash == en_dedup_hash("existing")
        assert rows[1].source_hash == en_dedup_hash("fixed0")
        assert rows[1].status == ChunkStatus.PENDING
    cached = json.loads(open(cache_path(cfg["chunks_dir"], doc.id)).read())
    assert cached["chunks"] == ["existing", "fixed0"]  # no duplicate text

    lines = {
        json.loads(line)["chunk_idx"]: json.loads(line)
        for line in (store_dir / f"{SHA}.jsonl").read_text().splitlines()
    }
    assert lines[5]["status"] == "kept_repaired"
    assert lines[5]["final_text"] == "fixed0"
    assert lines[5]["reject_reason"] is None
    assert lines[9]["status"] == "rejected"

    # A third run must not append duplicate rows or duplicate cache text.
    crr.run(cfg, db, apply=True)
    assert FakeGate.instances[2].calls == [("b.pdf", 9, "t1")]
    with db.get_session() as s:
        assert s.query(Chunk).count() == 2
    cached = json.loads(open(cache_path(cfg["chunks_dir"], doc.id)).read())
    assert cached["chunks"] == ["existing", "fixed0"]


def test_failed_store_update_after_commit_is_safe_to_retry(tmp_path, capsys, fake_gate, monkeypatch):
    """A failure after the database commit but before the store claim must
    be safe to retry: the committed row is found by dedup and the store is
    completed without another chunk row or cache text."""
    db, cfg, store_dir = make_env(tmp_path)
    cverdict = {"clean": True, "issues": [], "summary": "v"}
    dverdict = {"clean": False, "issues": ["y"], "summary": "v"}
    FakeGate.repair_results = {
        ("b.pdf", 5, "t0"): (True, "fixed0", cverdict, None),
        ("b.pdf", 9, "t1"): (False, "fixed1", dverdict, "repair_verify_dirty"),
    }

    # Only the post-commit claim passes kept_repaired records to the store,
    # so sabotaging that exact call fails the run at the write boundary
    # AFTER session.commit() has succeeded.
    state = {"fail_next_kept": True}
    real_upsert = FakeGate.upsert_store

    def sabotage(self, sha, records):
        if state["fail_next_kept"] and any(
            r.get("status") == "kept_repaired" for r in records
        ):
            state["fail_next_kept"] = False
            raise OSError("injected store write failure")
        return real_upsert(self, sha, records)

    monkeypatch.setattr(FakeGate, "upsert_store", sabotage)

    with pytest.raises(OSError, match="injected store write failure"):
        crr.run(cfg, db, apply=True)

    with db.get_session() as s:
        doc = s.query(Document).one()
        rows = (
            s.query(Chunk)
            .filter_by(document_id=doc.id)
            .order_by(Chunk.chunk_idx)
            .all()
        )
        assert [r.chunk_idx for r in rows] == [0, 1]  # the row committed
    lines = {
        json.loads(line)["chunk_idx"]: json.loads(line)
        for line in (store_dir / f"{SHA}.jsonl").read_text().splitlines()
    }
    assert lines[5]["status"] == "rejected"  # the claim was lost
    assert lines[5]["repaired_text"] == "fixed0"

    # Retry: dedup finds the committed row; the store claim is finished
    # without a second chunk row or a new cache text.
    crr.run(cfg, db, apply=True)
    with db.get_session() as s:
        rows = (
            s.query(Chunk)
            .filter_by(document_id=doc.id)
            .order_by(Chunk.chunk_idx)
            .all()
        )
        assert [r.chunk_idx for r in rows] == [0, 1]
    lines = {
        json.loads(line)["chunk_idx"]: json.loads(line)
        for line in (store_dir / f"{SHA}.jsonl").read_text().splitlines()
    }
    assert lines[5]["status"] == "kept_repaired"
    assert lines[5]["final_text"] == "fixed0"
    assert lines[5]["reject_reason"] is None


@pytest.mark.parametrize(
    "reason, verify, result",
    [
        ("repair_touched_math", None,
         lambda bad: (False, bad, None, "repair_touched_math")),
        ("repair_verify_dirty", {"clean": False, "issues": ["y"], "summary": "v"},
         lambda bad: (False, bad,
                      {"clean": False, "issues": ["y"], "summary": "v"},
                      "repair_verify_dirty")),
        ("verify_unavailable", None,
         lambda bad: (False, bad, None, "verify_unavailable")),
    ],
    ids=["touched-math", "dirty-verify", "verify-unavailable"],
)
def test_failed_attempt_in_cache_is_not_reused(
    tmp_path, capsys, fake_gate, reason, verify, result
):
    """A cached text does not validate a stored attempt that failed
    verification (changed math, dirty verdict, or an unavailable verifier):
    the repair/verify flow is re-run, and cache membership alone never
    promotes the record to kept_repaired."""
    db, cfg, store_dir = make_env(tmp_path)
    invalid_repair = "same prose $$x=2$$"
    with db.get_session() as s:
        doc = s.query(Document).one()
        # The invalid text is DURABLY in the corpus (a sibling chunk owns
        # it) — cache membership without validation evidence.
        s.query(Chunk).one().source_hash = en_dedup_hash(invalid_repair)
        s.commit()
    with open(cache_path(cfg["chunks_dir"], doc.id), "w", encoding="utf-8") as f:
        f.write(
            json.dumps({"corpus_id": str(doc.id), "chunks": [invalid_repair]})
            + "\n"
        )
    original = "same prose $$x=1$$"
    rec = {
        "chunk_idx": 5,
        "rel_path": "b.pdf",
        "text": original,
        "status": "rejected",
        "reject_reason": reason,
        "final_text": None,
        "repaired_text": invalid_repair,
        "judges": {"judge": {"clean": False, "issues": ["x"], "summary": "s"}},
        "verify": verify,
    }
    (store_dir / f"{SHA}.jsonl").write_text(
        json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    FakeGate.repair_results = {("b.pdf", 5, original): result(invalid_repair)}

    rc = crr.run(cfg, db, apply=True)

    assert rc == 0
    # The flow was re-run (not skipped by cache membership) ...
    assert FakeGate.instances[0].calls == [("b.pdf", 5, original)]
    # ... and the record stays rejected with no final text.
    lines = [
        json.loads(line)
        for line in (store_dir / f"{SHA}.jsonl").read_text().splitlines()
    ]
    assert lines[0]["status"] == "rejected"
    assert lines[0]["reject_reason"] == reason
    assert lines[0]["final_text"] is None
    with db.get_session() as s:
        assert s.query(Chunk).count() == 1  # no new row


def test_in_run_duplicate_survives_failed_commit(tmp_path, capsys, fake_gate):
    """Two rejects repairing to the same NEW text share one staged row; a
    failed commit must keep BOTH records rejected, and the retry yields
    one durable row, one cache entry, and two completed records."""
    db, cfg, store_dir = make_env(tmp_path)
    cverdict = {"clean": True, "issues": [], "summary": "v"}
    FakeGate.repair_results = {
        ("b.pdf", 5, "t0"): (True, "shared", cverdict, None),
        ("b.pdf", 9, "t1"): (True, "shared", cverdict, None),
    }

    restore = with_failing_commits(db)
    try:
        with pytest.raises(RuntimeError, match="injected commit failure"):
            crr.run(cfg, db, apply=True)
    finally:
        db.get_session = restore

    with db.get_session() as s:
        assert s.query(Chunk).count() == 1  # the shared row rolled back
    lines = {
        json.loads(line)["chunk_idx"]: json.loads(line)
        for line in (store_dir / f"{SHA}.jsonl").read_text().splitlines()
    }
    assert lines[5]["status"] == "rejected"
    assert lines[5]["repaired_text"] == "shared"
    assert lines[9]["status"] == "rejected"  # not claimed before the commit
    assert lines[9]["repaired_text"] == "shared"
    with db.get_session() as s:
        doc = s.query(Document).one()
    cached = json.loads(open(cache_path(cfg["chunks_dir"], doc.id)).read())
    assert cached["chunks"] == ["existing", "shared"]

    # Retry: both records reuse the validated cached attempt (no LLM
    # calls); one durable row, one cache entry, two completed records.
    crr.run(cfg, db, apply=True)
    assert FakeGate.instances[1].calls == []
    with db.get_session() as s:
        rows = (
            s.query(Chunk)
            .filter_by(document_id=doc.id)
            .order_by(Chunk.chunk_idx)
            .all()
        )
        assert [r.chunk_idx for r in rows] == [0, 1]
        assert rows[1].source_hash == en_dedup_hash("shared")
    cached = json.loads(open(cache_path(cfg["chunks_dir"], doc.id)).read())
    assert cached["chunks"] == ["existing", "shared"]  # one cache entry
    lines = {
        json.loads(line)["chunk_idx"]: json.loads(line)
        for line in (store_dir / f"{SHA}.jsonl").read_text().splitlines()
    }
    assert lines[5]["status"] == "kept_repaired"
    assert lines[9]["status"] == "kept_repaired"
    assert lines[5]["final_text"] == "shared"
    assert lines[9]["final_text"] == "shared"
    assert "done: 2 completed, 0 still rejected, 0 skipped" in capsys.readouterr().out


def test_in_run_duplicate_survives_failed_store_claim(
    tmp_path, capsys, fake_gate, monkeypatch
):
    """Post-commit store failure with an in-run duplicate: both claims are
    lost, the committed row is found by dedup on retry, and no second row
    or cache text appears."""
    db, cfg, store_dir = make_env(tmp_path)
    cverdict = {"clean": True, "issues": [], "summary": "v"}
    FakeGate.repair_results = {
        ("b.pdf", 5, "t0"): (True, "shared", cverdict, None),
        ("b.pdf", 9, "t1"): (True, "shared", cverdict, None),
    }

    state = {"fail_next_kept": True}
    real_upsert = FakeGate.upsert_store

    def sabotage(self, sha, records):
        if state["fail_next_kept"] and any(
            r.get("status") == "kept_repaired" for r in records
        ):
            state["fail_next_kept"] = False
            raise OSError("injected store write failure")
        return real_upsert(self, sha, records)

    monkeypatch.setattr(FakeGate, "upsert_store", sabotage)

    with pytest.raises(OSError, match="injected store write failure"):
        crr.run(cfg, db, apply=True)

    with db.get_session() as s:
        assert s.query(Chunk).count() == 2  # the shared row committed
    lines = {
        json.loads(line)["chunk_idx"]: json.loads(line)
        for line in (store_dir / f"{SHA}.jsonl").read_text().splitlines()
    }
    assert lines[5]["status"] == "rejected"
    assert lines[9]["status"] == "rejected"

    # Retry: both find the committed row by dedup; both are claimed
    # without another row or cache text.
    crr.run(cfg, db, apply=True)
    with db.get_session() as s:
        assert s.query(Chunk).count() == 2
    lines = {
        json.loads(line)["chunk_idx"]: json.loads(line)
        for line in (store_dir / f"{SHA}.jsonl").read_text().splitlines()
    }
    assert lines[5]["status"] == "kept_repaired"
    assert lines[9]["status"] == "kept_repaired"


@pytest.mark.parametrize("failure", ["repair_touched_math", "verify_unavailable"])
def test_failed_attempt_cannot_inherit_old_clean_verdict(
    tmp_path, capsys, fake_gate, monkeypatch, failure
):
    """A failed NEW attempt must not inherit a clean verdict from an
    OLDER validated attempt. The (repaired_text, verify) pair is one unit:
    pass 1 validates a repair but fails before the cache replacement;
    pass 2 produces a different, failed repair with no verdict, which must
    CLEAR the stored verdict; pass 3 must re-run the repair instead of
    trusting the stale verdict against the sibling's cached text."""
    db, cfg, store_dir = make_env(tmp_path)
    original = "original prose $$x=1$$"
    valid_repair = "corrected prose $$x=1$$"
    failed_repair = (
        "other prose $$x=2$$" if failure == "repair_touched_math"
        else "other prose $$x=1$$"
    )
    clean = {"clean": True, "issues": [], "summary": "clean OLD repair"}
    with db.get_session() as s:
        doc_id = s.query(Document).one().id
        # The failed repair's text is durably cached by a sibling chunk.
        s.query(Chunk).one().source_hash = en_dedup_hash(failed_repair)
        s.commit()
    cache_file = cache_path(cfg["chunks_dir"], doc_id)
    with open(cache_file, "w", encoding="utf-8") as f:
        f.write(json.dumps({"corpus_id": str(doc_id), "chunks": [failed_repair]}) + "\n")
    store_file = store_dir / f"{SHA}.jsonl"
    record = json.loads(store_file.read_text().splitlines()[0])
    record["text"] = original
    store_file.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")

    # Pass 1: the repair is validated, but the cache replacement fails.
    # The validated attempt + verdict are persisted; the repaired text is
    # NOT in the cache and no row commits.
    FakeGate.repair_results = {
        ("b.pdf", 5, original): (True, valid_repair, clean, None)
    }
    real_replace = crr.os.replace

    def fail_cache_replace(src, dst):
        if str(dst) == cache_file:
            raise OSError("injected cache replacement failure")
        return real_replace(src, dst)

    with monkeypatch.context() as cache_patch:
        cache_patch.setattr(crr.os, "replace", fail_cache_replace)
        with pytest.raises(OSError, match="injected cache replacement failure"):
            crr.run(cfg, db, apply=True)

    persisted = json.loads(store_file.read_text().splitlines()[0])
    assert persisted["status"] == "rejected"
    assert persisted["repaired_text"] == valid_repair
    assert persisted["verify"] == clean
    cached = json.loads(open(cache_file).read())
    assert valid_repair not in cached["chunks"]

    # Pass 2: the retry produces a DIFFERENT, failed repair with no new
    # verdict. The old clean verdict must not survive on the new text.
    FakeGate.repair_results = {
        ("b.pdf", 5, original): (False, failed_repair, None, failure)
    }
    assert crr.run(cfg, db, apply=True) == 0
    persisted = json.loads(store_file.read_text().splitlines()[0])
    assert persisted["status"] == "rejected"
    assert persisted["repaired_text"] == failed_repair
    assert persisted["reject_reason"] == failure
    assert persisted["verify"] is None  # stale verdict cleared

    # Pass 3: the sibling's cached text plus any stale verdict must not
    # trigger the reuse shortcut; the flow is re-run and stays rejected.
    assert crr.run(cfg, db, apply=True) == 0
    final = json.loads(store_file.read_text().splitlines()[0])
    assert final["status"] == "rejected"
    assert final["final_text"] is None
    assert FakeGate.instances[-1].calls == [("b.pdf", 5, original)]


def test_cached_repair_with_changed_math_is_not_trusted(tmp_path, capsys, fake_gate):
    """Defense in depth: even a stored clean verdict cannot validate a
    cached repair whose math spans differ from the original text — the
    invariance is re-checked when a persisted repair is trusted, and the
    chunk then completes through a fresh legitimate flow."""
    db, cfg, store_dir = make_env(tmp_path)
    original = "original prose $$y=2$$"
    bad_repair = "fixed prose $$y=3$$"
    with db.get_session() as s:
        doc_id = s.query(Document).one().id
        s.query(Chunk).one().source_hash = en_dedup_hash(bad_repair)
        s.commit()
    cache_file = cache_path(cfg["chunks_dir"], doc_id)
    with open(cache_file, "w", encoding="utf-8") as f:
        f.write(json.dumps({"corpus_id": str(doc_id), "chunks": [bad_repair]}) + "\n")
    store_file = store_dir / f"{SHA}.jsonl"
    record = json.loads(store_file.read_text().splitlines()[0])
    record["text"] = original
    record["repaired_text"] = bad_repair
    record["verify"] = {"clean": True, "issues": [], "summary": "stale"}
    store_file.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
    good_repair = "cleaned prose $$y=2$$"
    FakeGate.repair_results = {
        ("b.pdf", 5, original): (
            True, good_repair, {"clean": True, "issues": [], "summary": "v"}, None
        )
    }

    assert crr.run(cfg, db, apply=True) == 0

    # The shortcut was bypassed (math changed); a new repair was run and is
    # what got completed — not the math-changing cached text.
    assert FakeGate.instances[0].calls == [("b.pdf", 5, original)]
    final = json.loads(store_file.read_text().splitlines()[0])
    assert final["status"] == "kept_repaired"
    assert final["final_text"] == good_repair
    with db.get_session() as s:
        doc = s.query(Document).one()
        rows = s.query(Chunk).filter_by(document_id=doc.id).order_by(
            Chunk.chunk_idx
        )
        assert [r.chunk_idx for r in rows] == [0, 1]
        assert rows[1].source_hash == en_dedup_hash(good_repair)


def test_missing_hash_occupant_is_backfilled_not_reinserted(
    tmp_path, capsys, fake_gate
):
    """A cached index occupied by a committed row whose source_hash is
    NULL is not an orphan: the row keeps its text and index, its hash is
    backfilled, no uniqueness violation occurs, and the run is safe to
    retry."""
    db, cfg, store_dir = make_env(tmp_path)
    with db.get_session() as s:
        s.query(Chunk).one().source_hash = None
        s.commit()
    cverdict = {"clean": True, "issues": [], "summary": "v"}
    dverdict = {"clean": False, "issues": ["y"], "summary": "v"}
    FakeGate.repair_results = {
        ("b.pdf", 5, "t0"): (True, "existing", cverdict, None),
        ("b.pdf", 9, "t1"): (False, "fixed1", dverdict, "repair_verify_dirty"),
    }

    rc = crr.run(cfg, db, apply=True)

    assert rc == 0
    with db.get_session() as s:
        doc = s.query(Document).one()
        rows = (
            s.query(Chunk)
            .filter_by(document_id=doc.id)
            .order_by(Chunk.chunk_idx)
            .all()
        )
        assert [r.chunk_idx for r in rows] == [0]  # no duplicate index
        assert rows[0].source_hash == en_dedup_hash("existing")  # backfilled
    lines = {
        json.loads(line)["chunk_idx"]: json.loads(line)
        for line in (store_dir / f"{SHA}.jsonl").read_text().splitlines()
    }
    assert lines[5]["status"] == "kept_repaired"
    assert lines[9]["status"] == "rejected"

    # Safe to retry: the claimed record is gone, the surviving row intact.
    crr.run(cfg, db, apply=True)
    with db.get_session() as s:
        rows = s.query(Chunk).filter_by(document_id=doc.id).all()
        assert [r.chunk_idx for r in rows] == [0]
        assert rows[0].source_hash == en_dedup_hash("existing")


def test_summary_counts_appended_repairs(tmp_path, capsys, fake_gate):
    db, cfg, _store_dir = make_env(tmp_path)
    cverdict = {"clean": True, "issues": [], "summary": "v"}
    FakeGate.repair_results = {
        ("b.pdf", 5, "t0"): (True, "fixed0", cverdict, None),
        ("b.pdf", 9, "t1"): (False, None, None, "repair_unavailable"),
    }

    rc = crr.run(cfg, db, apply=True)

    assert rc == 0
    assert "done: 1 completed, 1 still rejected, 0 skipped" in capsys.readouterr().out


def test_summary_counts_mixed_append_and_dedup(tmp_path, capsys, fake_gate):
    db, cfg, _store_dir = make_env(tmp_path)
    cverdict = {"clean": True, "issues": [], "summary": "v"}
    FakeGate.repair_results = {
        ("b.pdf", 5, "t0"): (True, "fixed0", cverdict, None),
        ("b.pdf", 9, "t1"): (True, "existing", cverdict, None),  # in corpus
    }

    rc = crr.run(cfg, db, apply=True)

    assert rc == 0
    assert "done: 2 completed, 0 still rejected, 0 skipped" in capsys.readouterr().out
    with db.get_session() as s:
        assert s.query(Chunk).count() == 2  # only fixed0 was added


def test_missing_document_is_skipped(tmp_path, capsys, fake_gate):
    db, cfg, store_dir = make_env(tmp_path, doc_sha=SHA_OTHER, with_doc=False)
    FakeGate.repair_results = {}

    rc = crr.run(cfg, db, apply=True)

    assert rc == 0
    out = capsys.readouterr().out
    assert "no ACTIVE or COMPLETED document row" in out
    assert "re-ingest it instead" in out
    assert FakeGate.instances[0].calls == []  # nothing was repaired
    # Store untouched (still rejected, no reprocessed_at).
    lines = [
        json.loads(line)
        for line in (store_dir / f"{SHA_OTHER}.jsonl").read_text().splitlines()
    ]
    assert all("reprocessed_at" not in line for line in lines)


def test_quarantined_document_is_skipped(tmp_path, capsys, fake_gate):
    db, cfg, store_dir = make_env(tmp_path, doc_status=DocumentStatus.QUARANTINED)
    FakeGate.repair_results = {}

    rc = crr.run(cfg, db, apply=True)

    assert rc == 0
    out = capsys.readouterr().out
    assert "no ACTIVE or COMPLETED document row" in out
    assert "re-ingest it instead" in out
    assert FakeGate.instances[0].calls == []
    lines = [
        json.loads(line)
        for line in (store_dir / f"{SHA}.jsonl").read_text().splitlines()
    ]
    assert all("reprocessed_at" not in line for line in lines)


def test_completed_doc_reactivated_on_append(tmp_path, capsys, fake_gate):
    """A completed document (all surviving chunks terminal, rejects stored)
    can receive a repaired PENDING chunk; the document flips back to
    ACTIVE and the existing chunks stay intact."""
    db, cfg, store_dir = make_env(
        tmp_path,
        doc_status=DocumentStatus.COMPLETED,
        chunk_status=ChunkStatus.DONE,
    )
    cverdict = {"clean": True, "issues": [], "summary": "v"}
    dverdict = {"clean": False, "issues": ["y"], "summary": "v"}
    FakeGate.repair_results = {
        ("b.pdf", 5, "t0"): (True, "fixed0", cverdict, None),
        ("b.pdf", 9, "t1"): (False, "fixed1", dverdict, "repair_verify_dirty"),
    }

    rc = crr.run(cfg, db, apply=True)

    assert rc == 0
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.ACTIVE  # reactivated
        rows = (
            s.query(Chunk)
            .filter_by(document_id=doc.id)
            .order_by(Chunk.chunk_idx)
            .all()
        )
        assert [r.chunk_idx for r in rows] == [0, 1]
        assert rows[0].status == ChunkStatus.DONE  # untouched
        assert rows[0].source_hash == en_dedup_hash("existing")
        assert rows[1].status == ChunkStatus.PENDING
        assert rows[1].source_hash == en_dedup_hash("fixed0")
    cached = json.loads(open(cache_path(cfg["chunks_dir"], doc.id)).read())
    assert cached["chunks"] == ["existing", "fixed0"]
    lines = {
        json.loads(line)["chunk_idx"]: json.loads(line)
        for line in (store_dir / f"{SHA}.jsonl").read_text().splitlines()
    }
    assert lines[5]["status"] == "kept_repaired"
    assert lines[9]["status"] == "rejected"


def test_completed_doc_stays_completed_when_nothing_appended(tmp_path, capsys, fake_gate):
    db, cfg, store_dir = make_env(
        tmp_path,
        doc_status=DocumentStatus.COMPLETED,
        chunk_status=ChunkStatus.DONE,
    )
    dverdict = {"clean": False, "issues": ["y"], "summary": "v"}
    FakeGate.repair_results = {
        ("b.pdf", 5, "t0"): (False, "fixed0", dverdict, "repair_verify_dirty"),
        ("b.pdf", 9, "t1"): (False, "fixed1", dverdict, "repair_verify_dirty"),
    }

    rc = crr.run(cfg, db, apply=True)

    assert rc == 0
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.COMPLETED  # still completed
        assert s.query(Chunk).count() == 1
    lines = {
        json.loads(line)["chunk_idx"]: json.loads(line)
        for line in (store_dir / f"{SHA}.jsonl").read_text().splitlines()
    }
    assert all(lines[i]["status"] == "rejected" for i in (5, 9))
    assert all(lines[i]["reprocessed_at"] for i in (5, 9))  # attempts written back


def test_completed_doc_stays_completed_when_repair_already_in_corpus(
    tmp_path, capsys, fake_gate
):
    """A dedup completion adds no row, so a completed document stays
    completed even though a stored reject is now claimable."""
    db, cfg, store_dir = make_env(
        tmp_path,
        doc_status=DocumentStatus.COMPLETED,
        chunk_status=ChunkStatus.DONE,
    )
    cverdict = {"clean": True, "issues": [], "summary": "v"}
    dverdict = {"clean": False, "issues": ["y"], "summary": "v"}
    FakeGate.repair_results = {
        # "existing" is the text of the chunk already in the corpus.
        ("b.pdf", 5, "t0"): (True, "existing", cverdict, None),
        ("b.pdf", 9, "t1"): (False, "fixed1", dverdict, "repair_verify_dirty"),
    }

    rc = crr.run(cfg, db, apply=True)

    assert rc == 0
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.COMPLETED  # still completed
        rows = s.query(Chunk).filter_by(document_id=doc.id).all()
        assert [r.chunk_idx for r in rows] == [0]  # no new row
    lines = {
        json.loads(line)["chunk_idx"]: json.loads(line)
        for line in (store_dir / f"{SHA}.jsonl").read_text().splitlines()
    }
    assert lines[5]["status"] == "kept_repaired"
    assert lines[5]["final_text"] == "existing"
    assert lines[9]["status"] == "rejected"


def test_omitted_gate_flag_follows_ocr_enablement(tmp_path, capsys, fake_gate):
    """No quality_gate.enabled flag: completion follows OCR enablement,
    like the ingester (ocr.enabled True -> gate on)."""
    db, cfg, _store_dir = make_env(tmp_path)
    del cfg["source"]["ocr"]["quality_gate"]["enabled"]
    cverdict = {"clean": True, "issues": [], "summary": "v"}
    dverdict = {"clean": False, "issues": ["y"], "summary": "v"}
    FakeGate.repair_results = {
        ("b.pdf", 5, "t0"): (True, "fixed0", cverdict, None),
        ("b.pdf", 9, "t1"): (False, "fixed1", dverdict, "repair_verify_dirty"),
    }

    rc = crr.run(cfg, db, apply=True)

    assert rc == 0
    assert FakeGate.instances[0].calls == [("b.pdf", 5, "t0"), ("b.pdf", 9, "t1")]
    assert "disabled" not in capsys.readouterr().out


def test_omitted_gate_flag_dry_run_lists_rejects(tmp_path, capsys, fake_gate):
    db, cfg, _store_dir = make_env(tmp_path)
    del cfg["source"]["ocr"]["quality_gate"]["enabled"]

    rc = crr.run(cfg, db, apply=False)

    assert rc == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "2/2 rejected" in out
    assert FakeGate.instances == []


def test_ocr_disabled_and_flag_omitted_stays_disabled(tmp_path, capsys, fake_gate):
    db, cfg, _store_dir = make_env(tmp_path)
    cfg["source"]["ocr"]["enabled"] = False
    del cfg["source"]["ocr"]["quality_gate"]["enabled"]

    assert crr.run(cfg, db, apply=True) == 0
    assert FakeGate.instances == []
    assert "source.ocr is disabled" in capsys.readouterr().out


def test_explicit_gate_flag_wins_over_ocr_disable(tmp_path, capsys, fake_gate):
    """An explicit quality_gate.enabled: true is honored even with
    source.ocr off (the ingester refuses that combination at startup; the
    completion script may still finish stored rejects)."""
    db, cfg, _store_dir = make_env(tmp_path)
    cfg["source"]["ocr"]["enabled"] = False
    # quality_gate.enabled stays True (explicit) from the fixture.
    cverdict = {"clean": True, "issues": [], "summary": "v"}
    dverdict = {"clean": False, "issues": ["y"], "summary": "v"}
    FakeGate.repair_results = {
        ("b.pdf", 5, "t0"): (True, "fixed0", cverdict, None),
        ("b.pdf", 9, "t1"): (False, "fixed1", dverdict, "repair_verify_dirty"),
    }

    rc = crr.run(cfg, db, apply=True)

    assert rc == 0
    assert FakeGate.instances[0].calls == [("b.pdf", 5, "t0"), ("b.pdf", 9, "t1")]
    assert "disabled" not in capsys.readouterr().out


def test_reject_mode_config_is_a_noop(tmp_path, capsys, fake_gate):
    db, cfg, _store_dir = make_env(tmp_path)
    cfg["source"]["ocr"]["quality_gate"]["mode"] = "reject"

    rc = crr.run(cfg, db, apply=True)

    assert rc == 0
    assert FakeGate.instances == []
    assert "mode is 'reject'" in capsys.readouterr().out


def test_gate_disabled_is_a_noop(tmp_path, capsys, fake_gate):
    db, cfg, _store_dir = make_env(tmp_path)
    cfg["source"]["ocr"]["quality_gate"]["enabled"] = False

    assert crr.run(cfg, db, apply=True) == 0
    assert FakeGate.instances == []
    assert "disabled" in capsys.readouterr().out
