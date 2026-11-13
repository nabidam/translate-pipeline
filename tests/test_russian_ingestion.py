"""Investigation tests: Russian (Cyrillic) source ingestion.

Documents how the current EN-only pipeline handles the CyberLeninka Russian
sample corpus at /home/dev/projects/scraper/data/pdfs/physics (probe:
scripts/analyze_russian_probe.py). These tests pin current behavior, not a
desired behavior: they show (a) extraction works, (b) the source gate and the
post-translation pass both veto Cyrillic sources as things stand, and
(c) the proposed script-aware fix keeps the dataset clean (echoes still
caught) while stopping the paid-translation drop.

PDF-dependent tests skip when the sample corpus is not present. No network,
no OpenAI calls, no database.
"""

import copy
import csv
import os
import re
import sys
import tempfile

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "scripts"))

import preprocess_translations as pp  # noqa: E402
from source_gate import source_gate_reason  # noqa: E402

import analyze_russian_probe as probe  # noqa: E402

SCRAPER_DIR = "/home/dev/projects/scraper/data/pdfs/physics"
SMALL_PDF = os.path.join(SCRAPER_DIR, "000001.pdf")

pytest.importorskip("pymupdf")

RUSSIAN_PROSE = (
    "Настоящая работа посвящена исследованию влияния величины дозы "
    "предварительного облучения на спектрально-кинетические параметры "
    "уранового зеленого свечения в диапазоне 2,6...2,1 эВ при 300 К в "
    "кристаллах LiF. Актуальность исследований определяется широким "
    "использованием активированных ураном кристаллов в качестве детекторов "
    "ионизирующих излучений, оптических сред для записи и хранения "
    "информации, а также рабочих сред для термоэкзоэмиссионных детекторов."
)

RUSSIAN_WITH_MATH = (
    "Полная энергия частицы определяется соотношением $E = mc^2$, где "
    "масса покоя связана с энергией через постоянную скорости света."
)

ENGLISH_PROSE = (
    "The International Commission on Radiological Protection is the primary "
    "body in protection against ionizing radiation and publishes "
    "recommendations adopted by a large number of countries."
)

CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")


def _gate_cfg():
    cfg = pp.load_config(os.path.join(REPO_ROOT, "preprocess_translations.yaml"))
    cfg["source_language"] = "ru"
    return cfg


def _fake_fa(en, math_enabled=True):
    # preserve_latin=True: for Cyrillic sources Latin tokens are units and
    # identifiers that the fidelity prompt keeps verbatim (LiF, 300 K, ...).
    return probe.fake_persian(en, math_enabled, preserve_latin=True, seed="test")


def _en_only_cfg():
    cfg = copy.deepcopy(_gate_cfg())
    cfg["source_language"] = "en"
    cfg.setdefault("filters", {}).setdefault("language_validation", {})["min_source_cyrillic_ratio"] = 0.0
    cfg.setdefault("filters", {}).setdefault("language_validation", {})["short_text_min_source_cyrillic_ratio"] = 0.0
    return cfg


def _run_pp(rows, cfg_override=None):
    """Run the daemon postprocess pass over rows; return (accepted, reasons)."""
    cfg = copy.deepcopy(cfg_override or _gate_cfg())
    with tempfile.TemporaryDirectory(prefix="ru-test-") as directory:
        cfg.setdefault("output", {})
        cfg["output"].update(
            {"directory": directory, "prefix": "cleaned", "report_prefix": "rep"}
        )
        cfg.setdefault("logging", {}).setdefault("progress", {})["enabled"] = False
        input_path = os.path.join(directory, "in.csv")
        with open(input_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=["id", "en", "fa", "domain"])
            writer.writeheader()
            for r in rows:
                writer.writerow(r)
        _csv, _rep, report = pp.preprocess(input_path, cfg)
    reasons = {item["reason"]: item["count"] for item in report["rejection_reasons"]}
    return report["summary"]["accepted"], reasons


# ---------------------------------------------------------------- ingestion


def test_russian_pdf_extracts_clean_cyrillic_text():
    if not os.path.exists(SMALL_PDF):
        pytest.skip(f"sample corpus not present at {SCRAPER_DIR}")
    from extractors import extract

    result = extract(SMALL_PDF, "plain", {})
    assert result.page_count > 0
    chars = [c for c in result.text if not c.isspace()]
    cyr = sum(1 for c in chars if CYRILLIC_RE.match(c)) / len(chars)
    assert cyr > 0.5, f"expected a Cyrillic-dominant paper, got ratio {cyr:.2f}"


def test_russian_chunks_respect_budget_and_are_nonempty():
    if not os.path.exists(SMALL_PDF):
        pytest.skip(f"sample corpus not present at {SCRAPER_DIR}")
    from extractors import extract
    from translate_text import split_into_chunks

    result = extract(SMALL_PDF, "plain", {})
    chunks = split_into_chunks(result.text, 4000)
    assert chunks
    assert all(c.strip() for c in chunks)
    assert all(len(c) <= 4000 for c in chunks)


# ------------------------------------------------- gate behavior


def test_en_only_gate_rejects_russian_prose():
    reason = source_gate_reason(RUSSIAN_PROSE, _en_only_cfg(), math_protection_enabled=True)
    assert reason == "low_english_latin_signal"


def test_en_only_gate_rejects_russian_with_math():
    reason = source_gate_reason(RUSSIAN_WITH_MATH, _en_only_cfg(), math_protection_enabled=True)
    assert reason == "low_english_latin_signal"


def test_russian_gate_passes_russian_prose():
    assert source_gate_reason(RUSSIAN_PROSE, _gate_cfg(), math_protection_enabled=True) is None
    assert source_gate_reason(RUSSIAN_WITH_MATH, _gate_cfg(), math_protection_enabled=True) is None


def test_russian_gate_rejects_english_prose():
    assert source_gate_reason(ENGLISH_PROSE, _gate_cfg(), math_protection_enabled=True) in (
        "low_english_latin_signal",
        "non_english_language",
    )


def test_russian_gate_rejects_doc_20993_chunk_6():
    chunk_text = (
        "37\nOn the other hand, the surface of Steel-Nickel coating made by sputtering is shown in figure 1,a. "
        "A more regular texture in almost all specimens made by this technique was obtained. "
        "The morphology of the coating shows that nickel has grown in the same way as the steel substrate without any pores or pollution."
    )
    assert source_gate_reason(chunk_text, _gate_cfg(), math_protection_enabled=True) in (
        "low_english_latin_signal",
        "non_english_language",
    )


# ------------------------------------------- postprocess behavior


def test_en_only_postprocess_drops_perfect_russian_pair():
    """Under EN-only config, even a perfect ru->fa pair is rejected by
    the EN-Latin source check in reject_language."""
    row = {"id": "1:0", "en": RUSSIAN_PROSE, "fa": _fake_fa(RUSSIAN_PROSE), "domain": "Physics"}
    accepted, reasons = _run_pp([row], cfg_override=_en_only_cfg())
    assert accepted == 0
    assert reasons.get("low_english_latin_signal") == 1


def test_russian_postprocess_keeps_perfect_russian_pair():
    row = {"id": "1:0", "en": RUSSIAN_PROSE, "fa": _fake_fa(RUSSIAN_PROSE), "domain": "Physics"}
    accepted, reasons = _run_pp([row])
    assert accepted == 1
    assert not reasons


def test_current_postprocess_catches_echo_translation():
    row = {"id": "1:0", "en": RUSSIAN_PROSE, "fa": RUSSIAN_PROSE, "domain": "Physics"}
    accepted, reasons = _run_pp([row])
    assert accepted == 0
    # The untranslated row never reaches the dataset (low_persian_script_signal).
    assert set(reasons) & {"low_english_latin_signal", "low_persian_script_signal"}


# --------------------------------------------------- proposed fix behavior


def test_script_aware_gate_passes_russian_rejects_english_unchanged():
    assert probe.script_aware_gate_reason(RUSSIAN_PROSE, _gate_cfg(), math_protection_enabled=True) is None
    assert probe.script_aware_gate_reason(RUSSIAN_WITH_MATH, _gate_cfg(), math_protection_enabled=True) is None
    # English is rejected under the Russian gate.
    assert probe.script_aware_gate_reason(ENGLISH_PROSE, _gate_cfg(), math_protection_enabled=True) in (
        "low_english_latin_signal",
        "non_english_language",
    )
    # A low-signal equation/numeric chunk is still rejected pre-translation.
    digit_junk = "\n".join(f"{i:04d} {i * 3}" for i in range(60))
    assert probe.script_aware_gate_reason(digit_junk, _gate_cfg(), math_protection_enabled=True) == "digit_dominated"


def test_script_aware_postprocess_keeps_perfect_russian_pair():
    cfg = _gate_cfg()
    original = pp.FILTERS
    pp.FILTERS = tuple(
        probe.relaxed_reject_language if f is pp.reject_language else f for f in pp.FILTERS
    )
    try:
        row = {"id": "1:0", "en": RUSSIAN_PROSE, "fa": _fake_fa(RUSSIAN_PROSE), "domain": "Physics"}
        accepted, reasons = _run_pp([row])
        assert accepted == 1, reasons
    finally:
        pp.FILTERS = original


def test_script_aware_postprocess_keeps_math_pair():
    cfg = _gate_cfg()
    original = pp.FILTERS
    pp.FILTERS = tuple(
        probe.relaxed_reject_language if f is pp.reject_language else f for f in pp.FILTERS
    )
    try:
        fa = probe.fake_persian(RUSSIAN_WITH_MATH, True, preserve_latin=True, seed="m")
        row = {"id": "1:0", "en": RUSSIAN_WITH_MATH, "fa": fa, "domain": "Physics"}
        accepted, reasons = _run_pp([row])
        assert accepted == 1, reasons
    finally:
        pp.FILTERS = original


def test_script_aware_postprocess_still_catches_echo():
    """The fa-side Persian-script check must survive the fix: an untranslated
    echo must not reach the cleaned dataset."""
    original = pp.FILTERS
    pp.FILTERS = tuple(
        probe.relaxed_reject_language if f is pp.reject_language else f for f in pp.FILTERS
    )
    try:
        row = {"id": "1:0", "en": RUSSIAN_PROSE, "fa": RUSSIAN_PROSE, "domain": "Physics"}
        accepted, reasons = _run_pp([row])
        assert accepted == 0
        assert "low_persian_script_signal" in reasons
    finally:
        pp.FILTERS = original


def test_script_aware_postprocess_still_catches_english_swap():
    """A Russian source with an English (untranslated, Latin) target must not
    pass: the swap/latin checks on the fa side stay intact."""
    original = pp.FILTERS
    pp.FILTERS = tuple(
        probe.relaxed_reject_language if f is pp.reject_language else f for f in pp.FILTERS
    )
    try:
        row = {"id": "1:0", "en": RUSSIAN_PROSE, "fa": ENGLISH_PROSE, "domain": "Physics"}
        accepted, reasons = _run_pp([row])
        assert accepted == 0
        assert "low_persian_script_signal" in reasons
    finally:
        pp.FILTERS = original


# ------------------------------------------------- chunking language check


def test_pysbd_english_segmenter_is_hardcoded_and_differs_on_russian():
    """translate_text splits with a `language='en'` segmenter for every source.
    On a full Russian sample document the `ru` segmenter makes a different
    number of cuts, i.e. chunk boundaries shift when the source is Russian."""
    import pysbd
    from extractors import extract
    from translate_text import _segmenter

    assert _segmenter.language == "en"
    doc_pdf = os.path.join(SCRAPER_DIR, "000004.pdf")
    if not os.path.exists(doc_pdf):
        pytest.skip(f"sample corpus not present at {SCRAPER_DIR}")
    text = extract(doc_pdf, "plain", {}).text
    ru_seg = pysbd.Segmenter(language="ru", clean=False)
    en_sents = [s for s in _segmenter.segment(text) if s.strip()]
    ru_sents = [s for s in ru_seg.segment(text) if s.strip()]
    assert en_sents and ru_sents
    assert len(en_sents) != len(ru_sents)


def test_reject_language_short_text_pair_aware():
    """Verify that reject_language respects is_short_pair (relaxed 0.20 threshold
    when either the EN source <= 3 words OR the Persian target <= 5 words)."""
    cfg = _gate_cfg()
    # 4 words in source (> 3 max_en_words), Cyrillic ratio = 4/16 = 0.25 (between 0.20 and 0.30)
    en_text = "терм 1234 5678 9012"
    # 3 words in FA (<= 5 max_fa_words), so is_short_pair is True
    fa_text = "اصطلاح ۱۲۳۴ ۵۶۷۸"

    assert pp.is_short_pair(en_text, fa_text, cfg) is True
    assert pp.source_script_ok(en_text, cfg, short=True) is True
    assert pp.source_script_ok(en_text, cfg, short=False) is False

    # Under reject_language, short_pair=True relaxes Cyrillic ratio to 0.20 -> row accepted
    row = {"id": "1:0", "en": en_text, "fa": fa_text, "domain": "Physics"}
    assert pp.reject_language(row, cfg) is None


def test_russian_postprocess_rejects_english_pair():
    row = {"id": "1:0", "en": ENGLISH_PROSE, "fa": _fake_fa(ENGLISH_PROSE), "domain": "Physics"}
    accepted, reasons = _run_pp([row])
    assert accepted == 0
    assert set(reasons) & {"low_english_latin_signal", "non_english_language"}


def test_russian_postprocess_rejects_doc_20993_chunk_6():
    chunk_text = (
        "37\nOn the other hand, the surface of Steel-Nickel coating made by sputtering is shown in figure 1,a. "
        "A more regular texture in almost all specimens made by this technique was obtained."
    )
    fa_text = "از سوی دیگر، سطح پوشش فولاد-نیکل که با روش اسپاترینگ ساخته شده است..."
    row = {"id": "20993:6", "en": chunk_text, "fa": fa_text, "domain": "Physics"}
    accepted, reasons = _run_pp([row])
    assert accepted == 0
    assert set(reasons) & {"low_english_latin_signal", "non_english_language"}


def test_source_gate_empty_allowed_list_fallback_en():
    """When foreign_language_filter.allowed is empty under English config, the gate
    falls back to English rather than failing closed on all valid English chunks."""
    cfg = _en_only_cfg()
    cfg["filters"]["language_validation"]["source_language"] = "en"
    cfg["filters"]["foreign_language_filter"]["allowed"] = []

    english_chunk = (
        "This is a genuine English academic paragraph explaining quantum mechanics in detail, "
        "discussing energy levels, wavefunctions, and harmonic oscillators."
    )
    # The chunk must not be rejected with 'non_english_language'
    reason = source_gate_reason(english_chunk, cfg)
    assert reason is None


def test_source_gate_empty_allowed_list_fallback_ru():
    """When foreign_language_filter.allowed is empty under Russian config, the gate
    falls back to Russian rather than failing closed on valid Russian chunks."""
    cfg = copy.deepcopy(_gate_cfg())
    cfg["filters"]["foreign_language_filter"]["allowed"] = []
    assert source_gate_reason(RUSSIAN_PROSE, cfg, math_protection_enabled=True) is None


def test_remediate_english_documents_and_chunks(tmp_path):
    """Verify scripts/remediate_english_russian_pipeline.py flags English docs
    for quarantine and marks pending English chunks as approved = False."""
    import json
    from scripts.remediate_english_russian_pipeline import scan_and_remediate
    from db_manager import DBManager
    from models import Base, Chunk, ChunkStatus, Document, DocumentStatus
    from chunk_cache import cache_path

    db_path = tmp_path / "test.db"
    db = DBManager(f"sqlite:///{db_path}")
    db.init_db()

    chunks_dir = tmp_path / "translate_chunks"
    chunks_dir.mkdir()

    with db.get_session() as session:
        # Doc 1: English PDF (e.g. doc 20993)
        doc1 = Document(
            id=20993,
            rel_path="physics/022369.pdf",
            sha256="hash1",
            domain="Physics",
            status=DocumentStatus.ACTIVE,
        )
        # Doc 2: Russian PDF
        doc2 = Document(
            id=30001,
            rel_path="physics/russian.pdf",
            sha256="hash2",
            domain="Physics",
            status=DocumentStatus.ACTIVE,
        )
        session.add_all([doc1, doc2])
        session.commit()

        # Doc 1 chunk (English) - approved=True, PENDING
        chunk1 = Chunk(
            id=101,
            document_id=20993,
            chunk_idx=0,
            domain="Physics",
            status=ChunkStatus.PENDING,
            approved=True,
            attempts=0,
        )
        # Doc 2 chunk 0 (Russian) - approved=True, PENDING
        chunk2 = Chunk(
            id=102,
            document_id=30001,
            chunk_idx=0,
            domain="Physics",
            status=ChunkStatus.PENDING,
            approved=True,
            attempts=0,
        )
        # Doc 2 chunk 1 (English abstract in Russian doc) - approved=True, PENDING
        chunk3 = Chunk(
            id=103,
            document_id=30001,
            chunk_idx=1,
            domain="Physics",
            status=ChunkStatus.PENDING,
            approved=True,
            attempts=0,
        )
        session.add_all([chunk1, chunk2, chunk3])
        session.commit()

    # Write chunk texts to cache
    with open(cache_path(str(chunks_dir), 20993), "w", encoding="utf-8") as f:
        f.write(json.dumps({"corpus_id": "20993", "chunks": [ENGLISH_PROSE]}) + "\n")
    with open(cache_path(str(chunks_dir), 30001), "w", encoding="utf-8") as f:
        f.write(json.dumps({"corpus_id": "30001", "chunks": [RUSSIAN_PROSE, ENGLISH_PROSE]}) + "\n")

    gate_cfg = copy.deepcopy(_gate_cfg())

    # Dry-run first
    q_docs, u_chunks = scan_and_remediate(
        db,
        chunks_dir=str(chunks_dir),
        gate_cfg=gate_cfg,
        min_doc_cyr=0.15,
        apply=False,
    )
    assert q_docs == 1  # doc 20993
    assert u_chunks == 2  # chunk1 (via doc quarantine) + chunk3 (via gate check)

    # Verify no DB changes during dry run
    with db.get_session() as session:
        d1 = session.query(Document).filter(Document.id == 20993).first()
        assert d1.status == DocumentStatus.ACTIVE
        c1 = session.query(Chunk).filter(Chunk.id == 101).first()
        assert c1.approved is True

    # Apply updates
    q_docs, u_chunks = scan_and_remediate(
        db,
        chunks_dir=str(chunks_dir),
        gate_cfg=gate_cfg,
        min_doc_cyr=0.15,
        apply=True,
    )
    assert q_docs == 1
    assert u_chunks == 2

    # Verify updates in DB
    with db.get_session() as session:
        d1 = session.query(Document).filter(Document.id == 20993).first()
        assert d1.status == DocumentStatus.QUARANTINED
        assert "foreign_language_document" in d1.quarantine_reason

        d2 = session.query(Document).filter(Document.id == 30001).first()
        assert d2.status == DocumentStatus.ACTIVE

        c1 = session.query(Chunk).filter(Chunk.id == 101).first()
        assert c1.approved is False

        c2 = session.query(Chunk).filter(Chunk.id == 102).first()
        assert c2.approved is True

        c3 = session.query(Chunk).filter(Chunk.id == 103).first()
        assert c3.approved is False

