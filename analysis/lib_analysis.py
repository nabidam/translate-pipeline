"""Shared helpers for the standards-PDF pipeline analysis.

Analysis-only. Nothing here writes to the production DB, the chunk cache, or any
pipeline state. It reuses the *same* extraction / splitting / gate code the real
pipeline uses (pdf_ingester, translate_text, source_gate) so measured behavior
matches production, then layers extra "LLM-gap" heuristics on top to surface
junk that the deterministic source_gate cannot catch on its own.
"""

import os
import re
import sys

# Run from repo root regardless of cwd.
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import preprocess_translations as pp  # noqa: E402

STDS_DIR = os.path.join(REPO_ROOT, "stds")
OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out")

# Same knobs the real pipeline uses (config.yaml).
MAX_CHARS = 4000
MIN_CHARS_PER_PAGE = 100
GATE_CONFIG_PATH = os.path.join(REPO_ROOT, "preprocess_translations.yaml")


def discover_std_pdfs():
    """Yield (rel_path, abs_path) for every PDF under stds/."""
    for root, _dirs, files in os.walk(STDS_DIR):
        for name in sorted(files):
            if name.lower().endswith(".pdf"):
                abs_path = os.path.join(root, name)
                yield os.path.relpath(abs_path, STDS_DIR), abs_path


# ---------------------------------------------------------------------------
# LLM-gap heuristics: things a human/LLM approver would reject but the
# deterministic EN-only source_gate does NOT catch. These are advisory flags,
# not gate decisions. Each returns True when the chunk looks bad for that reason.
# ---------------------------------------------------------------------------

# French / German function words. The source_gate's language filter keys on the
# *Latin* alphabet ratio, and French/German are Latin scripts, so bilingual
# standards (e.g. IEC 80000 en-fr) sail straight through it.
_FR_DE_STOPWORDS = {
    # French
    "le", "la", "les", "des", "une", "un", "et", "est", "sont", "pour",
    "dans", "avec", "sur", "par", "aux", "grandeurs", "unites", "unite",
    "selon", "entre", "cette", "ces", "leur", "ou", "qui", "que", "aux",
    # German
    "der", "die", "das", "und", "ist", "sind", "fur", "mit", "von", "den",
    "ein", "eine", "auf", "nicht", "auch", "dem", "des", "einer", "werden",
}
_DIACRITIC_RE = re.compile(r"[àâäéèêëîïôöùûüçßÀÂÄÉÈÊËÎÏÔÖÙÛÜÇ]")


def non_english_latin_flag(text):
    """True when a Latin-script chunk looks like French/German, not English.

    Uses foreign-stopword hits plus diacritic density. Deliberately conservative
    (>=2 signals) to avoid flagging English prose that merely quotes a term.
    """
    words = pp.token_words(text)
    if not words:
        return False
    stop_hits = sum(1 for w in words if w in _FR_DE_STOPWORDS)
    diacritics = len(_DIACRITIC_RE.findall(text))
    stop_ratio = stop_hits / len(words)
    # Either a real cluster of foreign function words, or heavy diacritics.
    return (stop_hits >= 2 and stop_ratio > 0.06) or diacritics >= 5


_LEADER_RE = re.compile(r"(\.\s*){3,}\s*\d+\s*$|,\s*\d+\s*$")


def index_like_flag(text):
    """True for table-of-contents / back-of-book index chunks: many short lines
    each ending in a page number (dotted leaders or 'term, 12')."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < 4:
        return False
    leader_lines = sum(1 for ln in lines if _LEADER_RE.search(ln))
    return leader_lines / len(lines) > 0.4


_WORD_RE = re.compile(r"[A-Za-z]+")


def column_salad_flag(text):
    """True when text looks like broken multi-column / cell extraction: lots of
    very short lines and few real sentences. PyMuPDF get_text('text') interleaves
    columns and tables into short ragged lines that read as gibberish."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < 6:
        return False
    short_lines = sum(1 for ln in lines if len(ln.split()) <= 3)
    # Sentence-ending punctuation is rare in column salad.
    terminators = text.count(".") + text.count("!") + text.count("?")
    words = len(_WORD_RE.findall(text))
    sent_density = terminators / max(words, 1)
    return short_lines / len(lines) > 0.6 and sent_density < 0.04


_LEGAL_MARKERS = (
    "all rights reserved",
    "copyright protected",
    "no part of this publication",
    "standards.iteh.ai",
    "iteh standard preview",
    "this publication is copyright",
    "without permission in writing",
)


def boilerplate_flag(text):
    """True for legal / publisher / preview boilerplate that carries no domain
    knowledge worth translating."""
    low = text.casefold()
    return any(m in low for m in _LEGAL_MARKERS)


LLM_GAP_FLAGS = {
    "non_english_latin": non_english_latin_flag,
    "index_like": index_like_flag,
    "column_salad": column_salad_flag,
    "boilerplate": boilerplate_flag,
}


def llm_gap_flags(text):
    """Return the list of advisory flag names that fire for this chunk."""
    return [name for name, fn in LLM_GAP_FLAGS.items() if fn(text)]
