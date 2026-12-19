"""Tests for the density-based `reference_like` source_gate rule.

The rule used to fire on an absolute count of citation patterns (>= 3), which
asks "does this text cite things?". Scientific review prose cites constantly:
on `stds/physics/rpp2024-rev-standard-model.pdf` that rejected 45 of 64 chunks
while only 13 were the actual bibliography.

The question the rule must ask instead is "IS this text a list of references?".
Two measured populations separate cleanly on that document:

    body prose / tables   0.96-7.78 citation hits per 1000 chars,  0-1 entries
    real bibliography    11.07-13.15 hits per 1000 chars,      33-38 entries

where an *entry* is `[n]` followed by an author initial -- the shape of a
bibliography line, not of an inline citation. Hence: dominance, not a count,
in line with `boilerplate_filter` and `toc_index_filter`.
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from source_gate import GATE_REASONS, source_gate_reason

# Real chunks, not hand-written samples: the thresholds were measured on 2-4k
# character chunks, and a short invented snippet with three citations reaches a
# density no real page ever does. Testing the rule on synthetic text would test
# a document population that does not exist.
DATA_DIR = Path(__file__).parent / "data" / "reference_gate"


def _chunk(name):
    return (DATA_DIR / f"{name}.txt").read_text(encoding="utf-8")


def _cfg(**over):
    """Isolate the rule: every other filter off, so a verdict names this rule."""
    filters = {
        "math_policy": {"enabled": False},
        "artifact_filter": {"enabled": False},
        "short_text_policy": {"enabled": False},
        "language_validation": {"enabled": False},
        "repetition_filter": {"enabled": False},
        "boilerplate_filter": {"enabled": False},
        "toc_index_filter": {"enabled": False},
        "reference_filter": {
            "enabled": True,
            "min_reference_entries": 3,
            "min_entry_density_per_1k": 6.0,
            "heading_only_max_words": 3,
        },
    }
    # Phase-2 chunk-shape rules are on in the shipped config; this test
    # isolates one rule, so they are off here.
    for name in (
        "furniture_dominated",
        "caption_only",
        "short_pair",
        "table_only",
        "publication_metadata",
        "author_info",
    ):
        filters.setdefault(name, {"enabled": False})
    for section, vals in over.items():
        filters[section].update(vals)
    return {"filters": filters}


# rpp2024-rev-standard-model.pdf chunk 51: the reference section. 33 entries in
# 2807 chars (11.76 hits/1k) -- what the rule is supposed to catch.
BIBLIOGRAPHY = _chunk("bibliography_chunk")
# Chunk 5 of the same document: body prose, 16 citations in 3706 chars
# (4.32 hits/1k). The old rule rejected this.
CITING_PROSE = _chunk("prose_citing_chunk")
# Chunk 27: result tables plus commentary, 18 citations in 2703 chars
# (6.66 hits/1k) -- the densest true prose measured, i.e. the closest call.
TABLE_PROSE = _chunk("prose_tables_chunk")


def test_reason_registered():
    assert "reference_like" in GATE_REASONS


def test_numbered_bibliography_rejected():
    assert source_gate_reason(BIBLIOGRAPHY, _cfg()) == "reference_like"


def test_prose_citing_many_references_is_kept():
    """The whole point: 16 inline citations are prose, not a bibliography."""
    assert source_gate_reason(CITING_PROSE, _cfg()) is None


def test_densest_measured_prose_is_kept():
    """Closest true-negative in the corpus; guards the threshold's margin."""
    assert source_gate_reason(TABLE_PROSE, _cfg()) is None


def test_short_prose_with_three_citations_is_kept():
    """Citation mentions are not entries, at any density."""
    text = (
        "In practice, Eq. (10.33b) must be corrected for quark mass effects [24] "
        "using the on-shell scheme of Ref. [28], while the alternative treatment "
        "of Ref. [29] differs only beyond the order considered here."
    )
    assert source_gate_reason(text, _cfg()) is None


def test_author_year_bibliography_rejected():
    """Reference lists without `[n]` markers are entries too: "Surname, I."."""
    text = "\n".join(
        [
            "Beninson, D. and Sowby, F. D. (1985). Age and sex dependent doses.",
            "Clarke, R. H. and Valentin, J. (2009). The history of ICRP.",
            "Gonzalez, A. J. (1994). Biological effects of low doses of radiation.",
            "Kellerer, A. M. (2000). Risk estimates for radiation-induced cancer.",
            "Streffer, C. and Muller, W. U. (1996). Radiation risk from combined.",
            "Valentin, J. (2003). Relative biological effectiveness factors.",
            "Wakeford, R. and Little, M. P. (2003). Risk coefficients for cancer.",
        ]
    )
    assert source_gate_reason(text, _cfg()) == "reference_like"


def test_references_heading_alone_rejected():
    assert source_gate_reason("References", _cfg()) == "reference_like"
    assert source_gate_reason("Bibliography", _cfg()) == "reference_like"


def test_sentence_beginning_with_references_is_kept():
    """ISO prose: "references, only the edition cited applies" is not a heading."""
    text = (
        "References are dated or undated. For dated references, only the edition "
        "cited applies; for undated references, the latest edition of the "
        "referenced document, including any amendments, applies."
    )
    assert source_gate_reason(text, _cfg()) is None


def test_entry_density_threshold_is_configurable():
    """Raising the density past the bibliography's score keeps it."""
    relaxed = _cfg(reference_filter={"min_entry_density_per_1k": 99.0})
    assert source_gate_reason(BIBLIOGRAPHY, relaxed) is None


def test_minimum_entry_count_is_configurable():
    """The count is a floor against tiny chunks scoring a high ratio by luck."""
    two_entries = (
        "[1] S. Glashow, Nucl. Phys. 22, 579 (1961).\n"
        "[2] S. Weinberg, Phys. Rev. Lett. 19, 1264 (1967).\n"
    )
    assert source_gate_reason(two_entries, _cfg()) is None
    strict = _cfg(reference_filter={"min_reference_entries": 2})
    assert source_gate_reason(two_entries, strict) == "reference_like"


def test_rule_can_be_disabled():
    disabled = _cfg(reference_filter={"enabled": False})
    assert source_gate_reason(BIBLIOGRAPHY, disabled) is None


def test_empty_text_does_not_divide_by_zero():
    assert source_gate_reason("", _cfg()) is None


def test_postprocess_pass_agrees_with_the_gate():
    """One rule, two stages.

    The post-translation pass owns the same reason and reads the same YAML. If
    it kept the old count-based test, every chunk the gate now approves would be
    thrown away again after being paid for and translated.
    """
    import preprocess_translations as pp

    cfg = pp.load_config("preprocess_translations.yaml")
    prose_row = {"en": CITING_PROSE, "fa": "متن فارسی", "domain": "Physics"}
    biblio_row = {"en": BIBLIOGRAPHY, "fa": "متن فارسی", "domain": "Physics"}

    assert pp.reject_references(prose_row, cfg) is None
    assert pp.reject_references(biblio_row, cfg) == "reference_like"
