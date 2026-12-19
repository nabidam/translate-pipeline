"""Tests for the standards boilerplate + TOC/index source_gate rules.

Both are dominance-based: they reject a chunk only when boilerplate / index lines
DOMINATE it, so real prose (a Foreword paragraph carrying one copyright line, a
definition citing a page/item) is kept rather than naively dropped.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from source_gate import source_gate_reason, GATE_REASONS


def _cfg(**over):
    filters = {
        "math_policy": {"enabled": False},
        "artifact_filter": {"enabled": False},
        "short_text_policy": {"enabled": False},
        "language_validation": {"enabled": False},
        "repetition_filter": {"enabled": False},
        "boilerplate_filter": {
            "enabled": True,
            "min_marker_lines": 1,
            "min_boilerplate_line_ratio": 0.5,
            "markers": [
                "all rights reserved",
                "copyright protected",
                "no part of this publication",
                "without permission in writing",
                "standard preview",
                "standards.iteh.ai",
            ],
        },
        "toc_index_filter": {
            "enabled": True,
            "min_lines": 4,
            "min_index_line_ratio": 0.6,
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


def test_reasons_registered():
    assert "boilerplate" in GATE_REASONS
    assert "toc_index" in GATE_REASONS


def test_pure_boilerplate_rejected():
    stamp = ("COPYRIGHT PROTECTED DOCUMENT\nAll rights reserved. No part of this "
             "publication may be reproduced without permission in writing.")
    assert source_gate_reason(stamp, _cfg()) == "boilerplate"


def test_iteh_preview_rejected():
    assert source_gate_reason(
        "iTeh STANDARD PREVIEW\n(standards.iteh.ai)", _cfg()
    ) == "boilerplate"


def test_foreword_prose_with_one_copyright_line_is_kept():
    prose = ("Foreword\nISO is a worldwide federation of national standards "
             "bodies. The work of preparing International Standards is carried "
             "out through ISO technical committees.\n© ISO 2009 – All rights reserved")
    assert source_gate_reason(prose, _cfg()) is None


def test_boilerplate_disabled_passes():
    assert source_gate_reason("All rights reserved", _cfg(
        boilerplate_filter={"enabled": False})) is None


def test_pure_index_rejected():
    idx = ("adsorbate, 40\nadsorbent, 40\nadsorber, 41\nadsorption, 41\n"
           "adsorption capacity, 41")
    assert source_gate_reason(idx, _cfg()) == "toc_index"


def test_toc_dotted_leaders_rejected():
    toc = ("Introduction . . . . . . 12\nScope . . . . . . . . . . 15\n"
           "Definitions . . . . . . . 22\nAtomic quantities . . . . 40")
    assert source_gate_reason(toc, _cfg()) == "toc_index"


def test_prose_with_page_or_item_reference_is_kept():
    prose = ("The atomic number equals the charge of the nucleus in units of the "
             "elementary charge (see item 10-5.1). Nuclides with the same number "
             "of protons but different neutron counts are isotopes.")
    assert source_gate_reason(prose, _cfg()) is None


def test_toc_disabled_passes():
    idx = "a, 1\nb, 2\nc, 3\nd, 4\ne, 5"
    assert source_gate_reason(idx, _cfg(toc_index_filter={"enabled": False})) is None
