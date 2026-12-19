"""A cut at the character cap must not land in the middle of a word.

`truncated_sentence` measured 0.60 precision because it sees cut chunks; the
fix is in the splitter. Sentence boundaries are already preferred, so what is
left is a single sentence longer than `max_chars`: it used to be sliced at
exactly the cap ("... invite them t" / "o an in-person ..."). The splitter now
prefers the last clause punctuation, then the last space, and only then the cap.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import translate_text as tt

EN = (
    "The method relies on careful calibration, repeated measurement, independent "
    "validation, and a documented uncertainty budget, which the appendix describes "
    "in full, so that any reader can reproduce every reported number."
)
ZH = (
    "本研究采用标准方法，对样品进行多次测量，并对结果进行独立验证，"
    "同时记录了不确定度预算，"
) * 6


def test_slice_at_boundary_stays_within_the_window():
    for start in range(0, len(EN), 17):
        cut = tt._slice_at_boundary(EN, start, 120)
        assert start < cut <= start + 120


def test_english_long_sentence_cuts_at_a_clause_not_mid_word():
    chunks = tt.split_into_chunks(EN, 120)
    assert len(chunks) > 1
    assert all(len(chunk) <= 120 for chunk in chunks)
    # The English path strips and re-joins sentences with one space, so the
    # invariant is the word sequence, not the exact bytes.
    assert " ".join(chunks).split() == EN.split()
    for chunk in chunks[:-1]:
        assert chunk.endswith(","), chunk[-40:]


def test_chinese_long_sentence_cuts_at_clause_punctuation():
    chunks = tt.split_into_chunks(ZH, 100, "zh")
    assert len(chunks) > 1
    assert "".join(chunks) == ZH
    assert all(len(chunk) <= 100 for chunk in chunks)
    assert all(chunk.endswith("，") for chunk in chunks[:-1])


def test_no_boundary_falls_back_to_a_word_break_then_the_cap():
    no_clause = " ".join(["word"] * 120)
    chunks = tt.split_into_chunks(no_clause, 100)
    assert all(len(chunk) <= 100 for chunk in chunks)
    assert " ".join(chunks).split() == no_clause.split()
    assert all(chunk == chunk.strip() for chunk in chunks)
    # No chunk may end in the middle of a word.
    assert all(chunk.split()[-1] == "word" for chunk in chunks)

    unbroken = "本" * 250
    pieces = tt.split_into_chunks(unbroken, 100, "zh")
    assert "".join(pieces) == unbroken
    assert all(len(piece) <= 100 for piece in pieces)


def test_zh_fallback_for_a_latin_block_also_cuts_at_a_word_boundary():
    # A Latin-only paragraph routed to the Chinese splitter has no `。` spans, so
    # it used to fall back to a slice at exactly the cap ("... invite them t" /
    # "o an in-person ..."). It keeps the contiguous-slice guarantee and now cuts
    # at a space.
    paragraph = " ".join(["analysis"] * 40)
    pieces = tt._split_paragraph_zh(paragraph, 100)
    assert "".join(pieces) == paragraph
    assert all(len(piece) <= 100 for piece in pieces)
    # The cut lands on the space, which the contiguous-slice guarantee keeps on
    # the chunk it belongs to.
    assert all(piece.rstrip().endswith("analysis") for piece in pieces)


def test_split_contiguous_tiles_the_range_and_cuts_at_a_boundary():
    # A detected section (reference list, foreign abstract) is stored as
    # contiguous slices so approval can rejoin it exactly. That path used to cut
    # at exactly `max_chars` and split words.
    text = "前言。" + (
        "The method relies on careful calibration, repeated measurement, "
        "independent validation, and a documented uncertainty budget. "
    ) * 4 + "尾注。"
    start, stop = 3, len(text) - 3
    pieces = tt.split_contiguous(text, start, stop, 100)
    assert "".join(pieces) == text[start:stop]
    assert all(len(piece) <= 100 for piece in pieces)
    assert len(pieces) > 1
    for piece in pieces[:-1]:
        assert not (
            piece[-1].isalnum() and text[text.find(piece) + len(piece)].isalnum()
        ), piece[-30:]


def test_split_contiguous_keeps_a_short_section_whole():
    text = "一二三四五" * 4
    assert tt.split_contiguous(text, 0, len(text), 200) == [text]
