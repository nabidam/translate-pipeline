"""OCR risk mode (roadmap phase 3): trigger metrics and selection.

`source.ocr.mode: risk` sends a document to OCR only when its *digital* text
looks structurally broken. The three signals are the ones the 30-document arm
comparison left standing after the cleaner (see
``docs/EXPERIMENT_OCR_VS_DIGITAL_30DOCS_2026-12-19.md``): a document that
extracts as one undifferentiated block per page, one whose lines are mostly a
single character, and one the splitter can only cut at the character cap.

The trigger is deliberately a document-level pure function over text. It never
looks at a chunk list or at the OCR arm, so the arm cannot be selected after
part of a document has already been split. Ingestion computes the metrics on
the *normalized digital* text (phase 1) before any OCR call; the same helper is
used by ``scripts/evaluate_ocr_risk_mode.py`` so the shadow evaluation and
production cannot drift apart.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import translate_text as tt

# Threshold names are the config keys under `source.ocr.risk`.
RISK_REASON_FEW_PARAGRAPHS = "few_paragraphs_per_page"
RISK_REASON_SINGLE_CHAR_LINES = "many_single_char_lines"
RISK_REASON_CHUNKS_AT_CAP = "chunks_at_cap"


@dataclass(frozen=True)
class RiskThresholds:
    """Thresholds under `source.ocr.risk`.

    Defaults are the roadmap's first band. They are intentionally aggressive:
    a trigger that selects more than 15% of the corpus cannot ship even at
    perfect precision (phase 3 decision gate), so the default is a measurement
    shape, not a shipping shape.
    """

    max_paragraphs_per_page: float = 1.0
    max_single_char_line_share: float = 0.15
    chunks_at_cap_share: float = 0.0

    @classmethod
    def from_config(cls, cfg: dict | None) -> "RiskThresholds":
        cfg = dict(cfg or {})
        thresholds = cls(
            max_paragraphs_per_page=float(
                cfg.get("max_paragraphs_per_page", 1.0)
            ),
            max_single_char_line_share=float(
                cfg.get("max_single_char_line_share", 0.15)
            ),
            chunks_at_cap_share=float(cfg.get("chunks_at_cap_share", 0.0)),
        )
        thresholds.validate()
        return thresholds

    def validate(self) -> None:
        for name in (
            "max_paragraphs_per_page",
            "max_single_char_line_share",
            "chunks_at_cap_share",
        ):
            value = getattr(self, name)
            if value < 0:
                raise ValueError(f"source.ocr.risk.{name} must be >= 0")
        if self.max_single_char_line_share > 1:
            raise ValueError(
                "source.ocr.risk.max_single_char_line_share must be <= 1"
            )
        if self.chunks_at_cap_share > 1:
            raise ValueError("source.ocr.risk.chunks_at_cap_share must be <= 1")


@dataclass(frozen=True)
class TriggerDecision:
    """One document's trigger verdict, logged by ingestion and the harness."""

    selected: bool
    reasons: tuple[str, ...] = ()
    metrics: dict = field(default_factory=dict)

    def as_record(self) -> dict:
        return {
            "selected": self.selected,
            "reasons": list(self.reasons),
            "metrics": dict(self.metrics),
        }


def _paragraph_count(text: str) -> int:
    return sum(1 for block in re.split(r"\n\s*\n", text or "") if block.strip())


def document_structure_metrics(
    text: str,
    page_count: int,
    max_chars: int,
    source_language: str | None = None,
) -> dict:
    """Structural signals for one document, in the phase-1 metric vocabulary.

    `chunks_at_cap_share` is measured with the production splitter over the
    same text, because the splitter is what decides whether a page becomes a
    cap-sized block. The split here is a measurement only: the chunk list it
    returns is discarded, and the real split still runs once, after the arm is
    chosen.
    """
    body = text or ""
    pages = max(int(page_count or 0), 1)
    paragraphs = _paragraph_count(body)
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    single_char_lines = sum(1 for line in lines if len(line) == 1)
    chunks = tt.split_into_chunks(body, max_chars, source_language) if body.strip() else []
    # The splitter cuts at a clause or space boundary *below* the cap, so an
    # exact `>= max_chars` test would almost never fire. The experiment's
    # `chunks_at_cap` metric uses a 20-character tolerance; the trigger uses
    # the same band so its numbers are comparable to the 30-document report.
    cap_floor = max(max_chars - 20, 1)
    chunks_at_cap = sum(1 for chunk in chunks if len(chunk) >= cap_floor)
    return {
        "pages": int(page_count or 0),
        "paragraphs": paragraphs,
        "paragraphs_per_page": round(paragraphs / pages, 3),
        "non_empty_lines": len(lines),
        "single_char_lines": single_char_lines,
        "single_char_line_share": (
            round(single_char_lines / len(lines), 3) if lines else 0.0
        ),
        "chunks": len(chunks),
        "chunks_at_cap": chunks_at_cap,
        "chunks_at_cap_share": (
            round(chunks_at_cap / len(chunks), 3) if chunks else 0.0
        ),
    }


def trigger_reasons(metrics: dict, thresholds: RiskThresholds) -> tuple[str, ...]:
    """Which bands fired. Empty tuple means "keep digital".

    `max_paragraphs_per_page` is a ceiling (at or below it, the page has no
    real paragraph structure); the other two are floors (at or above them, the
    text is broken enough to try OCR). All are inclusive so a threshold of 0
    still means "any cap-sized chunk triggers".
    """
    reasons: list[str] = []
    if metrics.get("paragraphs_per_page", 0.0) <= thresholds.max_paragraphs_per_page:
        reasons.append(RISK_REASON_FEW_PARAGRAPHS)
    if (
        metrics.get("non_empty_lines", 0) > 0
        and metrics.get("single_char_line_share", 0.0)
        >= thresholds.max_single_char_line_share
    ):
        reasons.append(RISK_REASON_SINGLE_CHAR_LINES)
    if metrics.get("chunks_at_cap_share", 0.0) > thresholds.chunks_at_cap_share:
        reasons.append(RISK_REASON_CHUNKS_AT_CAP)
    return tuple(reasons)


def decide(
    text: str,
    page_count: int,
    max_chars: int,
    thresholds: RiskThresholds,
    source_language: str | None = None,
) -> TriggerDecision:
    metrics = document_structure_metrics(
        text, page_count, max_chars, source_language
    )
    reasons = trigger_reasons(metrics, thresholds)
    return TriggerDecision(selected=bool(reasons), reasons=reasons, metrics=metrics)
