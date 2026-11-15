"""Second-turn review probes. No real DB, SSH, provider, or dotenv access.

Assertions describe required behavior. Failures are review evidence, not fixes.
Keep pytest's temporary directories under /tmp/opencode.
"""

import contextlib
import csv
import io
import json
import logging
import os
from pathlib import Path
import runpy
import shutil
import socket
import subprocess
import sys
from concurrent.futures.process import BrokenProcessPool
from concurrent.futures import ProcessPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.dont_write_bytecode = True

import preprocess_translations as pp
import worker_approver
from chunk_cache import cache_path
from domain_limits import DomainLimitPolicy
from extractors import ExtractResult
from models import Base, Chunk, ChunkStatus, DatasetMetric, Document, DocumentStatus
from pdf_ingester import PdfIngesterWorker
from rebuild_dataset_metrics import collect_metrics, replace_metrics
from scripts import check_ingestion_health as diagnostic
from scripts import drain_approver as drain
from scripts import run_russian_5pdf_canary as canary
from source_gate import source_gate_reason
from translate_text import split_into_chunks

with patch("dotenv.load_dotenv"):
    from scripts import watch_pipeline as watcher


class LocalDB:
    def __init__(self, engine):
        self.engine = engine
        self.factory = sessionmaker(bind=engine, expire_on_commit=False)

    def get_session(self):
        return self.factory()


@pytest.fixture(autouse=True)
def local_only(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)

    def no_network(*args, **kwargs):
        pytest.fail("External connections are forbidden during review")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)
    monkeypatch.setattr(drain, "load_dotenv", lambda *a, **k: False)
    monkeypatch.setattr(diagnostic, "load_dotenv", lambda *a, **k: False)
    monkeypatch.setattr(canary, "load_dotenv", lambda *a, **k: False)
    monkeypatch.setattr(os, "environ", {
        "POSTGRES_URL": f"sqlite:///{tmp_path / 'synthetic.db'}",
        "PATH": "/usr/bin:/bin",
    })
    original_read = Path.read_text

    def guarded_read(path, *args, **kwargs):
        if path.name == ".env" and not (str(path).startswith("/tmp/opencode/") or str(path).startswith("/tmp/")):
            pytest.fail("Real dotenv reads are forbidden during review")
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded_read)


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'local.db'}")
    Base.metadata.create_all(engine)
    yield LocalDB(engine)
    engine.dispose()


def add_pending(db, *, domain="Physics", rel_path="physics/a.pdf"):
    with db.get_session() as session:
        doc = Document(rel_path=rel_path, sha256="a" * 64, domain=domain)
        session.add(doc)
        session.flush()
        chunk = Chunk(document_id=doc.id, chunk_idx=0, domain=domain,
                      status=ChunkStatus.PENDING)
        session.add(chunk)
        session.commit()
        return doc.id, chunk.id


PROSE = (
    "Measurements confirm that reflected light depends on material density. "
    "The experimental apparatus records optical transitions at several "
    "temperatures, while calibrated detectors distinguish surface effects "
    "from changes in electronic structure. These observations support the "
    "proposed physical model and explain the measured spectral response."
)


def configure_drain(monkeypatch, tmp_path, db, *, gate=True, legacy=False,
                    text=PROSE):
    doc_id, chunk_id = add_pending(db)
    chunks_dir = tmp_path / "chunks"
    chunks_dir.mkdir()
    Path(cache_path(chunks_dir, doc_id)).write_text(json.dumps({
        "corpus_id": str(doc_id), "chunks": [text],
    }) + "\n", encoding="utf-8")
    cfg = {
        "translate": {
            "chunks_dir": str(chunks_dir),
            "approval": {
                "llm": "llm_a" if legacy else {"enabled": True, "config": "llm_a"},
                "source_gate": {
                    "enabled": gate,
                    "config": str(REPO / "preprocess_translations.yaml"),
                },
                "batch_size": 50,
                "workers": 1,
            },
        },
        "llm_a": {"base_url": "https://example.invalid/v1",
                  "api_key_env": "SYNTHETIC_TOKEN", "model": "fixture"},
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content='{"approve": true}'))])

    client = SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(worker_approver, "_make_client_for_env", lambda *a, **k: client)
    monkeypatch.setattr(drain, "DBManager", lambda url: db)
    return calls, chunk_id


def test_offline_drain_never_calls_provider_from_named_wrapper(monkeypatch, tmp_path, db):
    calls, _ = configure_drain(monkeypatch, tmp_path, db)

    def scheduled_health_check():
        drain.main()

    scheduled_health_check()
    assert calls == [], f"Offline drain made {len(calls)} provider call(s)"


def test_offline_drain_refuses_disabled_source_gate_before_mutation(monkeypatch, tmp_path, db):
    junk = "\x02\x05" * 31 + PROSE
    assert source_gate_reason(junk, pp.load_config(REPO / "preprocess_translations.yaml")) == "too_many_control_chars"
    calls, chunk_id = configure_drain(
        monkeypatch, tmp_path, db, gate=False, text=junk
    )
    refused = False
    try:
        drain.main()
    except (ValueError, SystemExit):
        refused = True
    with db.get_session() as session:
        approved = session.get(Chunk, chunk_id).approved
    assert calls == []
    assert refused and approved is None, (
        f"Disabled deterministic gate: refused={refused}, junk approved={approved!r}"
    )


def test_offline_drain_disables_legacy_llm_and_keeps_deterministic_gate(monkeypatch, tmp_path, db):
    junk = "\x02\x05" * 31 + PROSE
    assert source_gate_reason(junk, pp.load_config(REPO / "preprocess_translations.yaml")) == "too_many_control_chars"
    calls, chunk_id = configure_drain(
        monkeypatch, tmp_path, db, legacy=True, text=junk
    )
    drain.main()
    assert calls == []
    with db.get_session() as session:
        assert session.get(Chunk, chunk_id).approved is False


def test_runbook_max_chunks_option_limits_drained_rows(monkeypatch, tmp_path, db):
    calls, chunk_id = configure_drain(monkeypatch, tmp_path, db)
    with db.get_session() as session:
        doc_id = session.get(Chunk, chunk_id).document_id
        session.add(Chunk(document_id=doc_id, chunk_idx=1, domain="Physics",
                          status=ChunkStatus.PENDING))
        session.commit()
    Path(cache_path(tmp_path / "chunks", doc_id)).write_text(json.dumps({
        "corpus_id": str(doc_id), "chunks": [PROSE, PROSE],
    }) + "\n")
    monkeypatch.setattr(sys, "argv", ["drain_approver.py", "--max-chunks", "1", "--workers", "8"])
    try:
        drain.main()
    except SystemExit:
        # Rejecting unsupported flags before mutation is also safe.
        pass
    assert calls == []
    with db.get_session() as session:
        evaluated = session.query(Chunk).filter(Chunk.approved.is_not(None)).count()
    assert evaluated <= 1, f"--max-chunks 1 evaluated {evaluated} rows"


def test_sbd_shadow_preserves_leading_corruption_evidence():
    text = "\x02\x05" * 31 + " Item \x1d78. " + PROSE * 5
    cfg = pp.load_config(REPO / "preprocess_translations.yaml")
    assert source_gate_reason(text, cfg) == "too_many_control_chars"
    chunks = split_into_chunks(text, 300)
    before = len(pp.CORRUPT_C0_RE.findall(text))
    after = sum(len(pp.CORRUPT_C0_RE.findall(chunk)) for chunk in chunks)
    assert after == before, f"Corrupt controls: before={before}, after={after}"


def run_domain_fix(monkeypatch, tmp_path, db, tag="review"):
    root = tmp_path / "fix-root"
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    script = root / "scripts/fix_domain_case.py"
    shutil.copyfile(REPO / "scripts/fix_domain_case.py", script)
    (root / ".env").write_text(f"POSTGRES_URL={db.engine.url}\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [str(script), "--from-label", "physics",
                                    "--to-label", "Physics", "--force", "--tag", tag])
    with contextlib.redirect_stdout(io.StringIO()):
        runpy.run_path(str(script), run_name="__main__")


@pytest.mark.parametrize("tag", ["review AS SELECT other", "x" * 50])
def test_invalid_or_overlong_backup_tag_is_rejected_before_writes(monkeypatch, tmp_path, db, tag):
    add_pending(db, domain="physics")
    # The 14-character documents_bak_ prefix leaves at most 49 characters
    # within PostgreSQL's standard 63-byte identifier limit.
    with pytest.raises(SystemExit, match="invalid backup tag"):
        run_domain_fix(monkeypatch, tmp_path, db, tag)


def seed_metrics(db):
    with db.get_session() as session:
        for dataset in ("exported", "clean"):
            for domain, count in (("physics", 2), ("Physics", 1), ("__all__", 3)):
                session.add(DatasetMetric(dataset=dataset, domain=domain, count=count))
        session.commit()


def test_domain_metric_merge_preserves_both_datasets_and_total(monkeypatch, tmp_path, db):
    add_pending(db, domain="physics")
    seed_metrics(db)
    run_domain_fix(monkeypatch, tmp_path, db)
    with db.get_session() as session:
        actual = {(m.dataset, m.domain): m.count for m in session.query(DatasetMetric)}
    assert actual == {(ds, dom): 3 for ds in ("exported", "clean")
                      for dom in ("Physics", "__all__")}


def write_exports(tmp_path):
    raw = tmp_path / "raw.csv"
    clean = tmp_path / "clean.csv"
    rows = [("1:0", "physics"), ("1:1", "physics"), ("2:0", "Physics")]
    for path, header in (
        (raw, ["id", "en", "fa", "domain", "source_sha256"]),
        (clean, list(pp.OUTPUT_COLUMNS)),
    ):
        with path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=header)
            writer.writeheader()
            for row_id, domain in rows:
                writer.writerow({"id": row_id, "en": PROSE, "fa": "ترجمه", "domain": domain})
    return raw, clean


def test_domain_consolidation_cap_survives_csv_metric_rebuild(monkeypatch, tmp_path, db):
    add_pending(db, domain="physics")
    seed_metrics(db)
    raw, clean = write_exports(tmp_path)
    run_domain_fix(monkeypatch, tmp_path, db)
    policy = DomainLimitPolicy(db, {"domain_clean_limits": {"Physics": 3}})
    assert "Physics" in policy.blocked_domains()
    replace_metrics(db, collect_metrics(raw, clean))
    assert "Physics" in policy.blocked_domains(), policy.statuses()


def fake_process(pid, ppid, cmdline, cwd):
    return SimpleNamespace(info={
        "pid": pid, "ppid": ppid, "name": "python", "cmdline": cmdline,
        "cwd": str(cwd), "create_time": 100, "cpu_percent": 0,
        "memory_info": SimpleNamespace(rss=0),
    })


def test_distinct_python_daemons_are_not_collapsed_by_parent_pid(monkeypatch):
    procs = [fake_process(200021, 200020, ["python", "main.py"], REPO),
             fake_process(200022, 200021, ["python", "main.py"], REPO)]
    monkeypatch.setattr(diagnostic.psutil, "process_iter", lambda attrs: iter(procs))
    roots, all_procs = diagnostic.check_running_processes()
    assert len(all_procs) == 2
    assert {p["pid"] for p in roots} == {200021, 200022}


@pytest.mark.parametrize("cmdline,cwd", [
    (["python", str(REPO) + "_backup/main.py"], str(REPO) + "_backup"),
    (["python", "/unrelated/project/main.py"], str(REPO)),
    (["rg", "main.py", str(REPO)], "/unrelated"),
])
def test_watcher_requires_exact_repository_entrypoint_identity(monkeypatch, cmdline, cwd):
    procs = [fake_process(200031, 200030, cmdline, cwd)]
    monkeypatch.setattr(watcher.psutil, "process_iter", lambda attrs: iter(procs))
    assert watcher.get_pipeline_processes() == []


def test_csv_reader_does_not_report_valid_long_field_as_zero_rows(tmp_path):
    path = tmp_path / "long-field.csv"
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["id", "en", "fa", "domain"])
        writer.writerow(["1:0", "x" * (csv.field_size_limit() + 1), "ترجمه", "Physics"])
    info = watcher.inspect_csv_file(path)
    assert info["lines"] == 1, info
    assert info["size_mb"] > 0


def test_broken_pool_is_recreated_and_healthy_pdfs_are_retried(monkeypatch, tmp_path, db):
    root = tmp_path / "input"
    domain = root / "physics"
    domain.mkdir(parents=True)
    for number in range(3):
        (domain / f"healthy_{number}.pdf").write_bytes(f"fixture {number}".encode())
    worker = PdfIngesterWorker(db, {"max_chars": 300, "chunks_dir": str(tmp_path / "chunks")}, {
        "input_root": str(root), "domain_dirs": {"physics": "Physics"},
        "extraction_fallback": {"enabled": False},
    })
    monkeypatch.setattr(worker, "_extract_with_fallback", lambda path: (
        ExtractResult(PROSE * 5, 2, False), 0.0, False))

    class Pool:
        def __init__(self, broken):
            self.broken = broken
            self.submits = 0
            self.shutdowns = []

        def submit(self, fn, *args):
            self.submits += 1

            def result():
                if self.broken:
                    raise BrokenProcessPool("synthetic failed future")
                return fn(*args)

            return SimpleNamespace(result=result)

        def shutdown(self, **kwargs):
            self.shutdowns.append(kwargs)

    bad, good = Pool(True), Pool(False)
    pools = iter((bad, good))
    monkeypatch.setattr(worker, "_make_executor", lambda: next(pools))

    class Stop:
        def __init__(self):
            self.waits = 0

        def is_set(self):
            return self.waits >= 2

        def wait(self, seconds):
            self.waits += 1

    worker.run_forever(Stop(), idle_sleep=0)
    assert bad.submits == 1
    assert good.submits == 3
    assert bad.shutdowns == [{"wait": False}]
    assert good.shutdowns == [{}]
    with db.get_session() as session:
        assert session.query(Document).count() == 3
        assert session.query(Document).filter_by(status=DocumentStatus.QUARANTINED).count() == 0
        assert session.query(Chunk).count() > 0


def test_shutdown_executor_does_not_permanently_quarantine_healthy_pdfs(monkeypatch, tmp_path, db):
    root = tmp_path / "input"
    domain = root / "physics"
    domain.mkdir(parents=True)
    for number in range(2):
        (domain / f"healthy_{number}.pdf").write_bytes(f"fixture {number}".encode())
    worker = PdfIngesterWorker(db, {"max_chars": 300, "chunks_dir": str(tmp_path / "chunks")}, {
        "input_root": str(root), "domain_dirs": {"physics": "Physics"},
        "extraction_fallback": {"enabled": False},
    })
    monkeypatch.setattr(worker, "_extract_with_fallback", lambda path: (
        ExtractResult(PROSE * 5, 2, False), 0.0, False))
    # No child processes start: shutdown occurs before the first submission.
    executor = ProcessPoolExecutor(max_workers=1)
    executor.shutdown()
    try:
        worker.ingest_new_pdfs(executor=executor)
    except RuntimeError:
        pass
    with db.get_session() as session:
        quarantined = session.query(Document).filter_by(status=DocumentStatus.QUARANTINED).count()
    assert quarantined == 0, f"Shutdown executor permanently quarantined {quarantined} healthy PDFs"


def test_canary_reaches_gate_after_logging_raw_extracted_length(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(canary, "REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(canary, "PDF_DIR", str(tmp_path))
    monkeypatch.setattr(canary, "SELECTED_PDFS", ["fixture.pdf"])
    (tmp_path / "fixture.pdf").write_bytes(b"synthetic extraction seam")
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({
        "translate": {"llm": {"model": "fixture"}, "max_chars": 4000},
    }))
    shutil.copyfile(REPO / "preprocess_translations.yaml", tmp_path / "preprocess_translations.yaml")
    monkeypatch.setenv("OPENAI_API_KEY_1", "synthetic-only")
    monkeypatch.setattr(canary, "get_openai_client", lambda key: object())
    monkeypatch.setattr(canary, "get_gemma4_client", lambda: object())
    monkeypatch.setattr(canary.extractors, "extract", lambda *args: ExtractResult(PROSE, 2, False))

    class StopBeforeTranslation(Exception):
        pass

    def gate(*args, **kwargs):
        raise StopBeforeTranslation

    monkeypatch.setattr(canary, "source_gate_reason", gate)
    with caplog.at_level(logging.INFO, logger="canary_5pdf"):
        with pytest.raises(StopBeforeTranslation):
            canary.main()
    assert any(f"Chars: {len(PROSE)}" in record.message for record in caplog.records)


FAKE_REMOTE_IO = r'''
import os, pathlib, shutil, subprocess, sys, tarfile, time
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
remote = pathlib.Path(os.environ["QP_REMOTE"])
events = pathlib.Path(os.environ["QP_EVENTS"])
role = os.environ["QP_ROLE"]

def wait_for(flag, timeout):
    deadline = time.monotonic() + timeout
    while not (events / flag).exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    return (events / flag).exists()

if name == "scp":
    shutil.copyfile(args[-2], remote / pathlib.Path(args[-2]).name)
    sys.exit(0)
if name == "ssh":
    cmd = args[-1].replace("/mnt/g/Translator/projects/abaspour_test", str(remote))
    sys.exit(subprocess.run(["/usr/bin/bash", "-c", cmd]).returncode)
if name == "tar":
    archive = args[args.index("-xzf") + 1]
    with tarfile.open(archive) as tree:
        members = [m.name for m in tree.getmembers() if m.isfile()]
    if "--exclude=config.yaml" in args:
        members = [m for m in members if not m.endswith("/config.yaml")]
    alpha = next(m for m in members if m.endswith("/alpha.py"))
    if role == "A":
        subprocess.run(["/usr/bin/tar", *args, alpha], check=True)
        (events / "a_alpha_written").touch()
        # Bound this yield so a serialized implementation can finish A before B.
        wait_for("b_extracted", 2)
        rest = [m for m in members if m != alpha]
        sys.exit(subprocess.run(["/usr/bin/tar", *args, *rest]).returncode)
    if not wait_for("a_alpha_written", 5):
        raise RuntimeError("A did not reach its first archive member")
    rc = subprocess.run(["/usr/bin/tar", *args]).returncode
    (events / "b_extracted").touch()
    sys.exit(rc)
raise RuntimeError("Unexpected fake executable: " + name)
'''


def test_concurrent_deployments_cannot_report_success_with_mixed_release(tmp_path):
    remote = tmp_path / "remote"
    target = remote / "ru_papers_pipeline"
    target.mkdir(parents=True)
    (target / "config.yaml").write_text("PROTECTED_PRODUCTION_SETTINGS\n")
    events = tmp_path / "events"
    events.mkdir()
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    for name in ("ssh", "scp", "tar"):
        executable = fakebin / name
        executable.write_text(f"#!{sys.executable} -B\n" + FAKE_REMOTE_IO)
        executable.chmod(0o755)
    env = {"PATH": f"{fakebin}:/usr/bin:/bin", "HOME": str(tmp_path),
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
           "QP_REMOTE": str(remote), "QP_EVENTS": str(events)}
    repos = []
    for role in ("A", "B"):
        repo = tmp_path / role
        repo.mkdir()
        shutil.copyfile(REPO / "deploy.sh", repo / "deploy.sh")
        (repo / "main.py").write_text("print('same main in both releases')\n")
        (repo / "config.yaml").write_text(f"committed_config: {role}\n")
        (repo / "alpha.py").write_text(role)
        (repo / "zeta.py").write_text(role)
        for cmd in (["git", "init", "-q"], ["git", "add", "."],
                    ["git", "-c", "user.name=review", "-c", "user.email=review@example.invalid",
                     "-c", "core.hooksPath=/dev/null", "commit", "--no-verify", "-qm", "fixture"]):
            subprocess.run(cmd, cwd=repo, env=env, check=True, capture_output=True)
        repos.append(repo)
    a = subprocess.Popen(["/usr/bin/bash", "deploy.sh"], cwd=repos[0],
                         env={**env, "QP_ROLE": "A"}, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
    b = subprocess.Popen(["/usr/bin/bash", "deploy.sh"], cwd=repos[1],
                         env={**env, "QP_ROLE": "B"}, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
    try:
        out_a, err_a = a.communicate(timeout=15)
        out_b, err_b = b.communicate(timeout=15)
    finally:
        for proc in (a, b):
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
    # A blocking lock may serialize both deployments; a nonblocking lock may
    # safely refuse one. Neither strategy may leave a mixed release.
    assert a.returncode == 0 or b.returncode == 0, out_a + err_a + out_b + err_b
    assert (target / "config.yaml").read_text() == "PROTECTED_PRODUCTION_SETTINGS\n"
    versions = ((target / "alpha.py").read_text(), (target / "zeta.py").read_text())
    assert versions in {("A", "A"), ("B", "B")}, (
        f"Deployment exits={(a.returncode, b.returncode)}, deployed file versions={versions}"
    )
