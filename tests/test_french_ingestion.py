"""French (fr) source support tests.

Covers the fr-specific pieces: the dedicated pysbd French segmenter, the
Latin-script source gate under ``source_language: fr``, the document-level
lingua quarantine, and French language naming in the translation/approval
prompts. Pipeline tests use the same temp-CSV harness as the Chinese tests.
"""

import copy
import csv
import os
import sys
import tempfile

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

import preprocess_translations as pp
import translate_text as tt
from source_gate import source_gate_reason

FR_PROSE = (
    "Cette étude examine la relation entre la mobilité de la population et "
    "l'urbanisation. Les résultats montrent que ce phénomène a un effet "
    "significatif sur le développement économique et modifie la structure "
    "régionale de la main-d'œuvre."
)
FR_PROSE_2 = (
    "Les auteurs comparent trois modèles numériques de fatigue des matériaux "
    "composites. La température d'essai est maintenue à 25 °C et l'humidité "
    "relative à 45 %. Chaque éprouvette est testée cinq fois."
)
EN_PROSE = (
    "This study examines the relationship between population mobility and "
    "urbanization. The results show a significant effect on economic "
    "development and change the regional labour structure."
)
EN_PROSE_2 = (
    "The authors compare three numerical models of composite fatigue. The test "
    "temperature is held at 25 °C and the relative humidity at 45 %. Each "
    "specimen is tested five times."
)
RU_PROSE = (
    "В работе рассматривается связь между мобильностью населения и "
    "урбанизацией. Результаты показывают значимое влияние на экономическое "
    "развитие региона."
)
FA_PROSE = (
    "این پژوهش رابطه میان جابه‌جایی جمعیت و شهرنشینی را بررسی می‌کند. "
    "نتایج نشان می‌دهد که این پدیده تأثیر معناداری بر توسعه اقتصادی دارد "
    "و ساختار نیروی کار منطقه‌ای را تغییر می‌دهد."
)


def _fr_cfg():
    cfg = pp.load_config(os.path.join(REPO_ROOT, "preprocess_translations.yaml"))
    cfg["source_language"] = "fr"
    return cfg


def _run_pp(rows, cfg_override=None):
    cfg = copy.deepcopy(cfg_override or _fr_cfg())
    with tempfile.TemporaryDirectory(prefix="fr-test-") as directory:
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


# --------------------------------------------------------------- primitives


def test_french_pipeline_uses_french_segmenter():
    assert tt._split_language("Bonjour le monde. Ceci est un test.", "fr") == "fr"
    # A Cyrillic paragraph in a French pipeline must not switch the segmenter.
    assert tt._split_language(RU_PROSE, "fr") == "fr"
    # English/Russian pipelines keep their legacy per-paragraph choice.
    assert tt._split_language(RU_PROSE, "en") == "ru"
    assert tt._split_language("Bonjour le monde.", "en") == "en"


def test_french_segmenter_keeps_abbreviations_intact():
    text = (
        "M. Dupont a présenté les résultats de l'étude. "
        "Le Dr Martin a discuté des perspectives, par ex. la modélisation. "
        "Enfin, les auteurs concluent."
    )
    chunks = tt.split_into_chunks(text, 500, "fr")
    assert len(chunks) == 1
    assert "M. Dupont" in chunks[0]
    assert "Dr Martin" in chunks[0]


def test_source_script_ok_accepts_french_and_rejects_other_scripts():
    cfg = {"source_language": "fr"}
    assert pp.source_script_ok(FR_PROSE, cfg) is True
    assert pp.source_script_ok(RU_PROSE, cfg) is False


# ------------------------------------------------------------ source gate


def test_source_gate_accepts_french_prose():
    assert source_gate_reason(FR_PROSE, _fr_cfg()) is None


def test_source_gate_rejects_english_prose_in_french_pipeline():
    assert source_gate_reason(EN_PROSE, _fr_cfg()) == "non_english_language"


def test_foreign_language_allowed_is_french_only():
    assert pp.foreign_language_allowed(_fr_cfg(), "fr") == ["French"]
    assert pp.reject_foreign_language({"en": FR_PROSE}, _fr_cfg()) is None
    assert (
        pp.reject_foreign_language({"en": EN_PROSE}, _fr_cfg())
        == "non_english_language"
    )


# ------------------------------------------------- document-level quarantine


def test_document_gate_accepts_french_document():
    text = f"{FR_PROSE}\n\n{FR_PROSE_2}"
    assert pp.source_document_language_reason(text, "fr") is None


def test_document_gate_quarantines_english_document():
    text = f"{EN_PROSE}\n\n{EN_PROSE_2}"
    reason = pp.source_document_language_reason(text, "fr")
    assert reason is not None
    assert reason.startswith("foreign_language_document (lingua=english")


def test_document_gate_skips_short_text():
    assert pp.source_document_language_reason("Bonjour le monde.", "fr") is None


def test_document_gate_without_lingua_is_inert(monkeypatch):
    import source_gate

    monkeypatch.setattr(source_gate, "_get_detector", lambda _: None)
    assert pp.source_document_language_reason(EN_PROSE, "fr") is None


# --------------------------------------------------------- postprocess pass


def test_postprocess_accepts_french_pair():
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": FR_PROSE, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 1
    assert not reasons


def test_postprocess_rejects_english_source_in_french_pipeline():
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": EN_PROSE, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 0
    assert reasons.get("non_english_language") == 1


# ------------------------------------------------------------------ prompts


def test_translation_prompt_names_french_source():
    from translate_batch import build_system_prompt

    assert "French academic and scientific text" in build_system_prompt(
        "FAIL", source_language="fr"
    )


def test_approval_prompt_names_french_source():
    from worker_approver import build_approval_prompt

    assert "from French to Persian" in build_approval_prompt("fr")


# --------------------------------------------------- block packing / gate


def _ingester_cfg():
    return {
        "source_language": "fr",
        "approval": {
            "source_gate": {
                "enabled": True,
                "config": os.path.join(REPO_ROOT, "preprocess_translations.yaml"),
            }
        },
        "math_protection": {"enabled": False},
    }


def test_french_block_gate_packs_french_and_isolates_english():
    from pdf_ingester import PdfIngesterWorker

    block_gate, section_gate = PdfIngesterWorker._build_chunk_gates(
        None, _ingester_cfg()
    )
    assert section_gate is None
    assert block_gate(FR_PROSE) is None
    assert block_gate(EN_PROSE) == "non_english_language"

    md = f"{FR_PROSE}\n\n{FR_PROSE_2}\n\n{EN_PROSE}\n\n{FR_PROSE}"
    chunks = tt.split_markdown_into_chunks(
        md, 4000, block_gate=block_gate, source_language="fr"
    )
    assert len(chunks) == 2
    assert EN_PROSE in chunks
    french_chunk = next(chunk for chunk in chunks if chunk != EN_PROSE)
    assert FR_PROSE in french_chunk
    assert FR_PROSE_2 in french_chunk


# ------------------------------------- document gate: non-Latin and windows


def _repeat_to(unit, target):
    parts = []
    size = 0
    while size < target:
        parts.append(unit)
        size += len(unit) + 2
    return "\n\n".join(parts)[:target]


def test_document_gate_quarantines_non_latin_documents():
    ru_text = _repeat_to(RU_PROSE, 9000)
    for text in (ru_text, f"{EN_PROSE}\n\n{ru_text}"):
        reason = pp.source_document_language_reason(text, "fr")
        assert reason is not None
        assert reason.startswith("foreign_language_document (latin_ratio=")

    zh_text = "这项研究考察人口流动与城市化之间的关系。结果表明该现象对经济发展有显著影响。" * 200
    reason = pp.source_document_language_reason(zh_text, "fr")
    assert reason is not None
    assert reason.startswith("foreign_language_document (latin_ratio=")


def test_document_gate_keeps_french_paper_with_english_frontmatter():
    frontmatter = _repeat_to(EN_PROSE, 3200)
    body = _repeat_to(FR_PROSE_2, 2302)
    text = f"{frontmatter}\n\n{body}"
    assert 4000 < len(text) < 8000
    assert pp.source_document_language_reason(text, "fr") is None


def test_document_gate_quarantines_mid_length_english_paper():
    text = _repeat_to(EN_PROSE, 5502)
    reason = pp.source_document_language_reason(text, "fr")
    assert reason is not None
    assert reason.startswith("foreign_language_document (lingua=english")


# ------------------------------------- French bibliography / affiliations


def test_reference_heading_recognizes_french():
    for heading in ("Références", "Bibliographie", "Références bibliographiques"):
        assert pp.reject_references({"en": heading}, _fr_cfg()) == "reference_like"


def test_reference_entries_recognize_french_diacritics():
    numbered = (
        "[1] É. Galois, Œuvres mathématiques, Gauthier-Villars, 1846.\n"
        "[2] À. Cauchy, Cours d'analyse, Bachelier, 1821.\n"
        "[3] É. Cartan, Leçons sur la géométrie, Hermann, 1928."
    )
    author_style = (
        "Lefèvre, J., Côté, M., and Benoît, A. (2003). Modélisation.\n"
        "Benoît, A. (2004). Analyse numérique. Dunod.\n"
        "Côté, M. (2005). Méthodes variationnelles. Springer."
    )
    for text in (numbered, author_style):
        assert pp.reject_references({"en": text}, _fr_cfg()) == "reference_like"


def test_affiliation_gate_recognizes_french_institutions():
    affiliation = (
        "Université Paris-Saclay, Laboratoire de Physique des Solides, "
        "CNRS, Orsay, France"
    )
    assert source_gate_reason(affiliation, _fr_cfg()) == "affiliation_like"


# ------------------------------------------------ alias parity across modules


@pytest.mark.parametrize("alias", pp.FR_SOURCE_ALIASES)
def test_fr_aliases_are_consistent_across_modules(alias):
    from translate_batch import build_system_prompt
    from worker_approver import build_approval_prompt

    assert tt._split_language(FR_PROSE, alias) == "fr"
    assert "French academic and scientific text" in build_system_prompt(
        "FAIL", source_language=alias
    )
    assert "from French to Persian" in build_approval_prompt(alias)
