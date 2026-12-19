"""The OCR/digital cleaner must stay linear on junk lines.

`AUTHOR_LINE_RE` used to be ``^[...]*(?:\\d[...]*)+$``. Nested quantifiers like
that backtrack exponentially on a long line of digits and commas, and the
cleaner runs the predicate on every line of every page, so the digital arm of
the harness stalled for minutes on a protocol paper whose reference tables are
exactly such lines. The pattern is now a single character class per side.
"""

import time
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts import ocr_vs_digital_chunks as chunks


def test_author_line_regex_is_linear_on_a_numeric_table_row():
    line = "1,234,567,890" * 4
    start = time.perf_counter()
    chunks.AUTHOR_LINE_RE.match(line)
    elapsed = time.perf_counter() - start
    assert elapsed < 1.0


def test_author_lines_still_match():
    for line in ("张三1,2", "李四 2 3", "A. Smith1", "作者1，2，3"):
        assert chunks.AUTHOR_LINE_RE.match(line), line


def test_prose_and_headings_do_not_match():
    for line in ("摘要", "John Smith, Jane Doe, Bob Lee", "0. 958"):
        assert not chunks.AUTHOR_LINE_RE.match(line), line


def test_clean_pages_finishes_on_a_numeric_table_page(monkeypatch):
    # `main` sets the module globals from the gate config; the defaults are
    # what `cfg_get` falls back to.
    monkeypatch.setattr(chunks, "CLEAN_CFG", {}, raising=False)
    page = "\n".join(["1,234,567,890" * 4, "1,234,567,890" * 4, "正文一句话。"])
    cleaned = chunks.clean_pages([page])
    assert "正文一句话。" in cleaned.text
