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
    return pp.load_config(os.path.join(REPO_ROOT, "preprocess_translations.yaml"))


def _run_pp(rows, relaxed_language=False):
    cfg = copy.deepcopy(_gate_cfg())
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
# 3. Reference and bibliography detection (The Leakage Problem)
# =========================================================================


def test_russian_reference_filter_leakage():
    """Demonstrate that Russian bibliographies are NOT detected by current reference_filter
    because REFERENCE_ENTRY_RE uses [A-Z] (Latin only) and REFERENCE_HEADING_RE is English only."""
    russian_heading = "БИБЛИОГРАФИЧЕСКИЕ ССЫЛКИ"
    russian_bib_entries = (
        "1. Грабов В. М., Кондаков О. В. Межзонные и внутризонные магнитооптические переходы "
        "электронов в кристаллах висмута // Известия РГПУ им. А.И. Герцена. 2002. № 2(4). С. 56–71.\n"
        "2. Ахмедов С. Ш., Каширин К. И., Миронова Г. А., Судакова М. В., Пономарев Я. Г. "
        "Энергетический спектр электронов в сплавах Bi1-xSbx // Деп. в ВИНИТИ. 1987. № 8735–В874.\n"
        "3. Иванов И. И., Петров П. П. Физика полупроводников. М.: Наука, 1985. 320 с."
    )

    cfg = _gate_cfg()

    # The Russian heading is NOT caught by reject_references
    assert pp.reject_references({"en": russian_heading}, cfg) is None

    # Pure Russian reference entries are NOT caught by reject_references because [A-Z] is Latin!
    assert pp.reject_references({"en": russian_bib_entries}, cfg) is None

    # Under current gate, it is only blocked because of low_english_latin_signal!
    assert source_gate_reason(russian_bib_entries, cfg) == "low_english_latin_signal"

    # But under script-aware gate, it would LEAK into translation unless reference_filter is updated!
    assert probe.script_aware_gate_reason(russian_bib_entries, cfg) is None


# =========================================================================
# 4. Russian affiliations and boilerplate
# =========================================================================


def test_russian_affiliations_and_boilerplate_leakage():
    """Russian affiliations and publisher markers bypass existing artifact/boilerplate filters
    because existing keywords and markers are English-only."""
    cfg = _gate_cfg()

    affiliation_text = "Институт физики Национальной академии наук Кыргызской Республики, Бишкек"
    # English affiliation filter does not detect Russian academic institutions
    assert pp.reject_artifacts({"en": affiliation_text, "fa": "مؤسسه فیزیک"}, cfg) is None

    boilerplate_text = "Все права защищены. Научная электронная библиотека КиберЛенинка."
    # English boilerplate filter does not detect Russian copyright notices
    assert pp.is_enabled(cfg, "filters.boilerplate_filter")
    markers = [str(m).casefold() for m in pp.cfg_get(cfg, "filters.boilerplate_filter.markers", [])]
    assert not any(m in boilerplate_text.casefold() for m in markers)


# =========================================================================
# 5. Soft-hyphen control characters in CyberLeninka PDFs
# =========================================================================


def test_soft_hyphen_control_character_split():
    """In CyberLeninka PDFs, line-break hyphens extract as control characters (e.g. \\x1a, \\x16).
    Current normalization removes control characters, leaving newline-separated broken words like 'облуче\\nния'."""
    raw_text = "влияния величины дозы предварительного облуче\x1a\nния на параметры"
    cfg = _gate_cfg()
    normalized = pp.normalize_text(raw_text, cfg)

    # Current normalize_text produces newline between 'облуче' and 'ния' rather than joining them
    assert "облуче\nния" in normalized
    assert "облучения" not in normalized


# =========================================================================
# 6. Post-translation drop rate: credit trap verification
# =========================================================================


def test_post_translation_drop_rate_credit_trap():
    """Simulate a set of 5 real Russian physics chunks with perfect translations.
    - Current pipeline drops 100% (0 accepted) due to low_english_latin_signal and artifact filters.
    - Script-aware fix recovers the genuine prose chunks (accepted >= 80%).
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

    # 1. Under current postprocess: 0 accepted, 100% dropped!
    accepted_curr, reasons_curr = _run_pp(rows, relaxed_language=False)
    assert accepted_curr == 0
    assert "low_english_latin_signal" in reasons_curr

    # 2. Under script-aware postprocess: prose chunks accepted (4/5, with 1 email chunk filtered)
    accepted_rel, reasons_rel = _run_pp(rows, relaxed_language=True)
    assert accepted_rel == 4
    assert reasons_rel == {"too_many_emails": 1}

