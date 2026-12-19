"""The OCR/digital pass against the 13 findings.

The aggregate table alone can be driven by one document, so the script also
exposes a per-document view. These tests pin the parts that are easy to get
wrong: reading the experiment artifacts back, matching chunks to their arm,
and reporting a tie when the two arms are the same text.
"""

import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts import audit_ocr_vs_digital_issues as cmp

CFG = {"filters": {}}


def write_run(run_dir: Path, docs: dict[str, dict[str, list[str]]]) -> None:
    """Lay out the artifacts ``load_run`` expects for each document."""
    summary = {"documents": []}
    chunk_lines = []
    for doc, arms in docs.items():
        summary["documents"].append({"pdf": f"/pdfs/{doc}.pdf"})
        for arm, pages in arms.items():
            (run_dir / f"{doc}_deadbeef.{arm}.pages.json").write_text(
                json.dumps({"pages": pages}), encoding="utf-8"
            )
            for index, text in enumerate(pages):
                chunk_lines.append(
                    json.dumps({"doc": doc, "arm": arm, "idx": index, "text": text})
                )
    (run_dir / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    (run_dir / "chunks.jsonl").write_text(
        "\n".join(chunk_lines) + "\n", encoding="utf-8"
    )


def test_load_run_pairs_both_arms(tmp_path):
    write_run(
        tmp_path,
        {
            "alpha": {"digital": ["甲。", "乙。"], "ocr": ["甲。", "乙。"]},
            "beta": {"digital": ["丙。"], "ocr": ["丁。"]},
        },
    )
    docs, pages, chunks = cmp.load_run(tmp_path)
    assert docs == ["alpha", "beta"]
    assert pages["alpha"] == {"digital": ["甲。", "乙。"], "ocr": ["甲。", "乙。"]}
    assert {(c["doc"], c["arm"]) for c in chunks} == {
        ("alpha", "digital"),
        ("alpha", "ocr"),
        ("beta", "digital"),
        ("beta", "ocr"),
    }


def test_load_run_refuses_a_document_with_one_arm(tmp_path):
    write_run(tmp_path, {"alpha": {"digital": ["甲。"], "ocr": ["甲。"]}})
    (tmp_path / "alpha_deadbeef.ocr.pages.json").unlink()
    with pytest.raises(SystemExit):
        cmp.load_run(tmp_path)


def test_arm_chunks_uses_raw_text_or_the_cleaned_run(tmp_path):
    write_run(tmp_path, {"alpha": {"digital": ["原始页面"], "ocr": []}})
    # Make the stored chunk differ from the page so the two views are
    # distinguishable: raw rebuilds from pages, clean reads chunks.jsonl.
    (tmp_path / "chunks.jsonl").write_text(
        json.dumps({"doc": "alpha", "arm": "digital", "idx": 0, "text": "清洗后"})
        + "\n",
        encoding="utf-8",
    )
    _, pages, chunks = cmp.load_run(tmp_path)
    assert cmp.arm_chunks("raw", "alpha", "digital", pages, chunks, 4000) == [
        "原始页面"
    ]
    assert cmp.arm_chunks("clean", "alpha", "digital", pages, chunks, 4000) == [
        "清洗后"
    ]


def test_identical_arms_are_reported_as_ties(tmp_path):
    text = ["这是一段足够长的中文正文，用来避开短文本规则。" for _ in range(3)]
    write_run(tmp_path, {"alpha": {"digital": text, "ocr": text}})
    docs, pages, chunks = cmp.load_run(tmp_path)
    rows = cmp.per_document("raw", docs, pages, chunks, CFG, 4000)
    assert len(rows) == 1
    assert rows[0]["winner"] == "tie"
    assert rows[0]["digital"]["chars"] == rows[0]["ocr"]["chars"]
    rendered = cmp.render_per_doc("raw", rows)
    assert "ties **1**" in rendered
    assert "| `alpha` |" in rendered


def test_per_document_counts_a_win_per_side(tmp_path):
    healthy = ["这是一段正常的中文段落，它有完整的句子结构。" for _ in range(3)]
    # A word-per-line layer is what the digital arm looks like on a bad PDF;
    # the splitter then produces one tiny chunk per line.
    word_per_line = ["地", "球", "科", "学", "研", "究"]
    write_run(
        tmp_path,
        {
            "good": {"digital": healthy, "ocr": healthy},
            "bad": {"digital": word_per_line, "ocr": healthy},
        },
    )
    docs, pages, chunks = cmp.load_run(tmp_path)
    rows = {
        row["doc"]: row
        for row in cmp.per_document("raw", docs, pages, chunks, CFG, 4000)
    }
    assert rows["good"]["winner"] == "tie"
    # Six one-character pages are six too-short chunks, so the digital arm
    # carries the whole document's characters in flagged chunks.
    assert rows["bad"]["winner"] == "OCR"
    assert rows["bad"]["digital"]["rows"] > rows["bad"]["ocr"]["rows"]
