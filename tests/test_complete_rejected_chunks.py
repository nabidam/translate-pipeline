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
        self._factory = sessionmaker(bind=self.engine, expire_on_commit=False)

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


def make_env(tmp_path, doc_sha=SHA, with_doc=True):
    db = FakeDB()
    doc_id = None
    if with_doc:
        with db.get_session() as s:
            doc = Document(
                rel_path="b.pdf", sha256=doc_sha, domain="Physics",
                status=DocumentStatus.ACTIVE, page_count=10,
            )
            s.add(doc)
            s.flush()
            doc_id = doc.id
            s.add(
                Chunk(
                    document_id=doc_id, chunk_idx=0, domain="Physics",
                    status=ChunkStatus.PENDING, attempts=0,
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


def test_no_active_document_is_skipped(tmp_path, capsys, fake_gate):
    db, cfg, store_dir = make_env(tmp_path, doc_sha=SHA_OTHER, with_doc=False)
    FakeGate.repair_results = {}

    rc = crr.run(cfg, db, apply=True)

    assert rc == 0
    out = capsys.readouterr().out
    assert "no ACTIVE document row" in out
    assert FakeGate.instances[0].calls == []  # nothing was repaired
    # Store untouched (still rejected, no reprocessed_at).
    lines = [
        json.loads(line)
        for line in (store_dir / f"{SHA_OTHER}.jsonl").read_text().splitlines()
    ]
    assert all("reprocessed_at" not in line for line in lines)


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
