"""Phase 3 OCR risk trigger: structure metrics and band selection.

The trigger is a pure function over one document's normalized text. These
tests pin the three signals separately so a threshold edit cannot silently
change which band fires.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ocr_risk


def test_default_thresholds_match_the_roadmap_band():
    thresholds = ocr_risk.RiskThresholds.from_config({})
    assert thresholds.max_paragraphs_per_page == 1.0
    assert thresholds.max_single_char_line_share == 0.15
    assert thresholds.chunks_at_cap_share == 0.0


def test_paragraph_starved_document_is_selected():
    text = "This is one long block of running prose. " * 40
    decision = ocr_risk.decide(text, page_count=10, max_chars=4000,
                               thresholds=ocr_risk.RiskThresholds())
    assert decision.selected
    assert ocr_risk.RISK_REASON_FEW_PARAGRAPHS in decision.reasons


def test_paragraph_rich_document_is_not_selected_by_that_band():
    text = "\n\n".join("Paragraph %d of the document." % i for i in range(30))
    metrics = ocr_risk.document_structure_metrics(text, 10, 4000)
    assert metrics["paragraphs_per_page"] == 3.0
    assert (
        ocr_risk.RISK_REASON_FEW_PARAGRAPHS
        not in ocr_risk.trigger_reasons(metrics, ocr_risk.RiskThresholds())
    )


def test_single_character_lines_are_selected():
    text = "\n".join(["S", "t", "a", "n", "d", "a", "r", "d"] * 5)
    metrics = ocr_risk.document_structure_metrics(text, 1, 4000)
    assert metrics["single_char_line_share"] == 1.0
    reasons = ocr_risk.trigger_reasons(metrics, ocr_risk.RiskThresholds())
    assert ocr_risk.RISK_REASON_SINGLE_CHAR_LINES in reasons


def test_chunks_at_cap_are_selected():
    text = "word " * 1200  # one paragraph well over 4,000 characters
    metrics = ocr_risk.document_structure_metrics(text, 1, 4000)
    assert metrics["chunks_at_cap"] >= 1
    reasons = ocr_risk.trigger_reasons(metrics, ocr_risk.RiskThresholds())
    assert ocr_risk.RISK_REASON_CHUNKS_AT_CAP in reasons


def test_thresholds_can_be_raised_to_stop_selecting():
    text = "This is one long block of running prose. " * 40
    thresholds = ocr_risk.RiskThresholds(
        max_paragraphs_per_page=0.0,
        max_single_char_line_share=1.0,
        chunks_at_cap_share=1.0,
    )
    decision = ocr_risk.decide(text, page_count=10, max_chars=4000,
                               thresholds=thresholds)
    assert not decision.selected
    assert decision.reasons == ()


def test_empty_document_does_not_raise():
    metrics = ocr_risk.document_structure_metrics("", 0, 4000)
    assert metrics["pages"] == 0
    assert metrics["paragraphs_per_page"] == 0.0
    assert metrics["chunks"] == 0
    decision = ocr_risk.decide("", 0, 4000, ocr_risk.RiskThresholds())
    assert decision.selected  # no paragraph structure at all


def test_negative_threshold_is_rejected():
    import pytest

    with pytest.raises(ValueError):
        ocr_risk.RiskThresholds.from_config({"max_paragraphs_per_page": -1})
