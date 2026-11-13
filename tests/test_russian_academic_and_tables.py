"""Tests analyzing Russian academic text, tables, bibliographies, and post-filtering.

Covers:
1. Sentence boundary segmentation on Russian academic abbreviations (т.е., и т.д., рис., табл.).
2. Extraction and handling of tables from real Russian PDFs.
3. Bibliographies, affiliations, and boilerplate detection on Russian text.
4. Soft-hyphen control characters in Cyrillic PDF extraction.
5. Post-translation drop rate simulation and credit-trap analysis.
"""

import os
import re
import sys
import copy
import tempfile
import csv
import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "scripts"))

import preprocess_translations as pp
from source_gate import source_gate_reason
import analyze_russian_probe as probe

SCRAPER_DIR = "/home/dev/projects/scraper/data/pdfs/physics"
PDF_000031 = os.path.join(SCRAPER_DIR, "000031.pdf")
PDF_000004 = os.path.join(SCRAPER_DIR, "000004.pdf")
PDF_000001 = os.path.join(SCRAPER_DIR, "000001.pdf")

pytest.importorskip("pymupdf")


def _gate_cfg():
    cfg = pp.load_config(os.path.join(REPO_ROOT, "preprocess_translations.yaml"))
    cfg["source_language"] = "ru"
    return cfg


def _en_only_cfg():
    cfg = copy.deepcopy(_gate_cfg())
    cfg["source_language"] = "en"
    cfg.setdefault("filters", {}).setdefault("language_validation", {})[
        "min_source_cyrillic_ratio"
    ] = 0.0
    cfg["filters"]["language_validation"]["short_text_min_source_cyrillic_ratio"] = 0.0
    return cfg


def _run_pp(rows, relaxed_language=False, cfg_override=None):
    cfg = copy.deepcopy(cfg_override) if cfg_override is not None else copy.deepcopy(_gate_cfg())
    original = pp.FILTERS
    if relaxed_language:
        pp.FILTERS = tuple(
            probe.relaxed_reject_language if f is pp.reject_language else f
            for f in pp.FILTERS
        )
    try:
        with tempfile.TemporaryDirectory(prefix="ru-acad-test-") as directory:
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
    finally:
        pp.FILTERS = original


# =========================================================================
# 1. Academic phrases & SBD (Sentence Boundary Disambiguation)
# =========================================================================


def test_russian_academic_abbreviations_sbd():
    """Verify that pysbd 'en' segmenter breaks Russian abbreviations into garbled fragments,
    whereas 'ru' preserves multi-token abbreviations."""
    import pysbd

    text = (
        "На рис. 1 представлена кинетика процесса, т.е. зависимость дозы от времени. "
        "В табл. 2 приведены параметры кристаллов (см. стр. 15), и т.д."
    )
    seg_en = pysbd.Segmenter(language="en", clean=False)
    seg_ru = pysbd.Segmenter(language="ru", clean=False)

    en_cuts = seg_en.segment(text)
    ru_cuts = seg_ru.segment(text)

    # Under 'en', 'т.е.' is broken into 'т.' and 'е.'
    assert any("т." in c and "е." not in c for c in en_cuts), "en segmenter should break т.е."
    # Under 'ru', 'т.е.' is intact
    assert any("т.е." in c for c in ru_cuts), "ru segmenter should keep т.е. intact"

    # Under 'en', 'и т.д.' is broken into 'и т.' and 'д.'
    assert any("и т." in c and "д." not in c for c in en_cuts), "en segmenter should break и т.д."
    # Under 'ru', 'и т.д.' is intact
    assert any("и т.д." in c for c in ru_cuts), "ru segmenter should keep и т.д. intact"


# =========================================================================
# 2. Table extraction and table filtering
# =========================================================================


def test_table_extraction_and_chunking_on_physics_pdf():
    """Check how tables in 000031.pdf are extracted and chunked."""
    if not os.path.exists(PDF_000031):
        pytest.skip(f"Corpus missing: {PDF_000031}")
    from extractors import extract
    from translate_text import split_into_chunks

    res = extract(PDF_000031, "plain", {})
    assert res.page_count == 17
    chunks = split_into_chunks(res.text, 4000)

    # Check presence of Table headings in chunks
    table_chunks = [c for c in chunks if re.match(r"^Таблица\s+\d+", c.strip())]
    assert len(table_chunks) >= 3, "Expected Table 1, 2, and 3 headings"

    # Table heading itself is very short (e.g. 'Таблица 1')
    assert all(len(c.strip()) <= 15 for c in table_chunks)


# =========================================================================
# 3. Reference and bibliography detection
# =========================================================================


def test_russian_reference_filter_detection():
    """Verify that Russian bibliographies and headings are detected by reference_filter
    with Cyrillic support."""
    russian_heading = "БИБЛИОГРАФИЧЕСКИЕ ССЫЛКИ"
    russian_bib_entries = (
        "1. Грабов В. М., Кондаков О. В. Межзонные и внутризонные магнитооптические переходы "
        "электронов в кристаллах висмута // Известия РГПУ им. А.И. Герцена. 2002. № 2(4). С. 56–71.\n"
        "2. Ахмедов С. Ш., Каширин К. И., Миронова Г. А., Судакова М. В., Пономарев Я. Г. "
        "Энергетический спектр электронов в сплавах Bi1-xSbx // Деп. в ВИНИТИ. 1987. № 8735–В874.\n"
        "3. Иванов И. И., Петров П. П. Физика полупроводников. М.: Наука, 1985. 320 с."
    )

    cfg = _gate_cfg()

    # The Russian heading is detected as reference_like
    assert pp.reject_references({"en": russian_heading}, cfg) == "reference_like"

    # Russian reference entries are detected as reference_like
    assert pp.reject_references({"en": russian_bib_entries}, cfg) == "reference_like"
    assert source_gate_reason(russian_bib_entries, cfg) == "reference_like"


def test_numbered_russian_bibliography_with_yo_is_rejected():
    text = (
        "1. Фёдоров И. И. Квантовая теория поля. 2018. 200 с.\n"
        "2. Сёмёнов А. Б. Физика твердого тела. 2020. 150 с.\n"
        "3. Пётров В. Г. Основы оптической спектроскопии. 2019. 320 с."
    )
    cfg = _gate_cfg()
    assert pp.reject_references({"en": text}, cfg) == "reference_like"
    assert source_gate_reason(text, cfg) == "reference_like"


# =========================================================================
# 4. Russian affiliations and boilerplate
# =========================================================================


def test_russian_affiliations_and_boilerplate_detection():
    """Russian affiliations and publisher markers are detected by artifact/boilerplate filters."""
    cfg = _gate_cfg()

    affiliation_text = "Институт физики Национальной академии наук Кыргызской Республики, Бишкек"
    # Russian affiliation keywords are detected
    assert pp.reject_artifacts({"en": affiliation_text, "fa": "مؤسسه فیزیک"}, cfg) == "affiliation_like"

    boilerplate_text = "Все права защищены. Научная электронная библиотека КиберЛенинка."
    # Russian boilerplate markers are detected
    markers = [str(m).casefold() for m in pp.cfg_get(cfg, "filters.boilerplate_filter.markers", [])]
    assert any(m in boilerplate_text.casefold() for m in markers)


# =========================================================================
# 5. Soft-hyphen control characters in CyberLeninka PDFs
# =========================================================================


def test_soft_hyphen_dehyphenation():
    """In CyberLeninka PDFs, line-break hyphens extract as control characters (e.g. \\x1a, \\x16).
    Normalization re-joins the word stem before stripping control characters."""
    raw_text = "влияния величины дозы предварительного облуче\x1a\nния на параметры"
    cfg = _gate_cfg()
    normalized = pp.normalize_text(raw_text, cfg)

    # De-hyphenation re-joins 'облуче' and 'ния' into 'облучения'
    assert "облучения" in normalized
    assert "облуче\nния" not in normalized

    # Mid-line control char joins WITHOUT inserted hyphen
    assert pp.normalize_text("облуче\x1aния", cfg) == "облучения"

    # Form feed between columns is NOT hyphenated
    out = pp.normalize_text("конец\x0cНачало", cfg)
    assert "-" not in out


def test_pymupdf4llm_table_and_markdown_extraction():
    """Verify that pymupdf4llm extracts markdown with intact tables on a sample physics PDF."""
    if not os.path.exists(PDF_000031):
        pytest.skip(f"Corpus missing: {PDF_000031}")
    from extractors import extract

    res = extract(PDF_000031, "pymupdf4llm", {})
    assert res.is_markdown is True
    assert res.page_count == 17
    # Tables are formatted as markdown pipe tables
    assert "|" in res.text
    assert "Таблица" in res.text


# =========================================================================
# 6. Post-translation drop rate: credit trap verification
# =========================================================================


def test_post_translation_drop_rate_credit_trap():
    """Simulate a set of 5 real Russian physics chunks with perfect translations.
    - Legacy English-only pipeline drops 100% (0 accepted) due to low_english_latin_signal.
    - Script-aware pipeline recovers the genuine prose chunks (accepted >= 80%).
    """
    if not os.path.exists(PDF_000004):
        pytest.skip(f"Corpus missing: {PDF_000004}")
    from extractors import extract
    from translate_text import split_into_chunks

    res = extract(PDF_000004, "plain", {})
    chunks = split_into_chunks(res.text, 4000)[:5]

    rows = []
    for i, c in enumerate(chunks):
        fa = probe.fake_persian(c, math_enabled=True, preserve_latin=True, seed=f"row_{i}")
        rows.append({"id": f"p4:{i}", "en": c, "fa": fa, "domain": "Physics"})

    # 1. Under legacy English-only config: 0 accepted, 100% dropped!
    accepted_legacy, reasons_legacy = _run_pp(rows, cfg_override=_en_only_cfg())
    assert accepted_legacy == 0
    assert "low_english_latin_signal" in reasons_legacy

    # 2. Under production script-aware config: all 5 prose chunks accepted (single author email footnote preserved)
    accepted_prod, reasons_prod = _run_pp(rows)
    assert accepted_prod == 5
    assert reasons_prod == {}

    # Chunks with multiple distinct emails remain rejected as contact/spam artifacts
    multi_email_row = {"id": "p4:spam", "en": "Contact us: a@tpu.ru or b@tpu.ru", "fa": "تماس: a@tpu.ru یا b@tpu.ru", "domain": "Physics"}
    accepted_spam, reasons_spam = _run_pp([multi_email_row])
    assert accepted_spam == 0
    assert "too_many_emails" in reasons_spam

