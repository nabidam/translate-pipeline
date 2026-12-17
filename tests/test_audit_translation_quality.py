import csv
import hashlib
import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts import audit_translation_quality as audit


HEADER = ["id", "en", "fa", "domain", "math_parse_status"]


def write_csv(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=HEADER)
        writer.writeheader()
        for row in rows:
            writer.writerow({
                "id": row["id"],
                "en": row["en"],
                "fa": row["fa"],
                "domain": row.get("domain", "Physics"),
                "math_parse_status": "none",
            })


def issues(hits: list[dict]) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for hit in hits:
        out.setdefault(hit["issue"], set()).add(hit["field"])
    return out


# -- hamza -----------------------------------------------------------------


def test_hamza_omission_uses_the_review_table():
    hits = audit.detect_persian_hamza("", "این مسیله بر تاثیر تامین و موثر و مولفه است", None)
    assert len(hits) == 1
    hit = hits[0]
    assert hit["issue"] == audit.ISSUE_PERSIAN_HAMZA_OMISSION
    assert hit["field"] == audit.TARGET
    evidence = " ".join(hit["evidence"])
    assert "مسیله → مسئله" in evidence
    assert "تاثیر → تأثیر" in evidence


def test_hamza_suffixed_forms_are_caught_by_stem():
    hits = audit.detect_persian_hamza("", "مسیولیت‌پذیری و تاثیرگذار", None)
    assert hits
    assert hits[0]["metrics"]["wrong_forms"] == 2


def test_correct_hamza_is_not_flagged():
    assert audit.detect_persian_hamza("", "مسئله، تأثیر، تأمین، مؤثر، مؤلفه", None) == []


def test_hamza_word_boundary_does_not_match_inside_another_word():
    # "رئیس" spelled correctly is fine; a wrong form glued to a prefix is not a
    # word start and must not be reported.
    assert audit.detect_persian_hamza("", "مسائلم", None) == []


# -- running header / footer ----------------------------------------------


def test_running_header_across_chunks_is_detected():
    rows = [
        {"id": f"7:{index}", "en": line, "fa": "ترجمه"}
        for index, line in zip(
            range(6),
            [
                "立命館国際研究 35-4,March 2023\n正文一。",
                "立命館国際研究 35-4,March 2023\n正文二。",
                "立命館国際研究 35-4,March 2023\n正文三。",
                "正文四。",
                "立命館国際研究 35-4,March 2023\n正文五。",
                "立命館国際研究 35-4,March 2023\n正文六。",
            ],
        )
    ]
    contexts = audit.build_doc_contexts(rows)
    ctx = contexts["7:0"]
    assert "立命館国際研究 35-4,March 2023" in ctx.repeated_lines
    hits = audit.detect_running_header_footer(rows[0]["en"], None, ctx)
    assert hits and hits[0]["issue"] == audit.ISSUE_RUNNING_HEADER_FOOTER


def test_page_footer_is_stripped_from_content_lines():
    text = "正文最后一句很长的内容在这里 ( 717 ) 175"
    stripped = audit._content_lines(text, None)
    assert stripped[-1].endswith("内容在这里")


def test_page_number_only_at_chunk_edge_is_a_footer():
    ctx = audit.RowContext()
    edge = audit.detect_running_header_footer("正文内容。\n42", None, ctx)
    assert edge and edge[0]["metrics"]["page_number_lines"] == 1
    middle = audit.detect_running_header_footer(
        "正文内容。\n42\n另一段正文。", None, ctx
    )
    assert middle == []


# -- truncated sentences ---------------------------------------------------


def test_chunk_opening_mid_sentence_is_flagged():
    rows = [
        {"id": "9:0", "en": "第一段文字没有结束的标点", "fa": "متن"},
        {"id": "9:1", "en": "继续下去的文字,终于结束了。", "fa": "متن"},
    ]
    contexts = audit.build_doc_contexts(rows)
    hits = audit.detect_truncated_sentence(
        rows[1]["en"], rows[1]["fa"], None, contexts["9:1"]
    )
    source = [hit for hit in hits if hit["field"] == audit.SOURCE]
    assert source
    assert source[0]["metrics"]["prev_chunk_ends_open"] == 1.0


def test_isolated_trailing_title_is_not_a_cut():
    text = "正文段落完整结束。\n\n«人民性»: یک مفهوم مدرن با گردش چندزبانه"
    lines = audit._content_lines(text, None)
    assert audit._ends_mid_sentence(text, lines) is False


def test_sentence_ending_open_is_a_cut():
    text = "这是一段很长的正文,然而它并没有结束"
    lines = audit._content_lines(text, None)
    assert audit._ends_mid_sentence(text, lines) is True


# -- other detectors -------------------------------------------------------


def test_hard_wrapped_lines_are_flagged():
    wrapped = "\n".join(
        [
            "第一行文字继续向前,而且这一行足够长,",
            "第二行仍然在同一句话里,并且还没有结束",
            "第三行也没有结束标点,句子就这样继续",
            "第四行接着写下去,而且这一行也足够长,",
            "第五行同样没有结束标点,句子还在继续",
            "第六行接着写下去,终于在这一行结束。",
        ]
    )
    hits = audit.detect_intra_word_linebreak(wrapped, "", None)
    assert hits and hits[0]["issue"] == audit.ISSUE_INTRA_WORD_LINEBREAK


def test_preserved_pipe_table_is_not_a_broken_table():
    # The delimiters came through with their columns intact, so the row is a
    # usable table: the judge called every target-side markdown table a false
    # positive for `broken_table`.
    table = "| 类别 | 数值 |\n| A | 1 |\n| B | 2 |"
    assert audit.detect_broken_table(table, "", None) == []


def test_pipe_rows_without_columns_are_a_broken_table():
    table = "| 类别 | 数值 |\n| A | 1 |\n| B |"
    hits = audit.detect_broken_table(table, "", None)
    assert hits and hits[0]["issue"] == audit.ISSUE_BROKEN_TABLE


def test_figure_caption_line_is_flagged():
    hits = audit.detect_figure_table_caption("如图2 所示。\n图3 故障录波图", "", None)
    assert hits and hits[0]["issue"] == audit.ISSUE_FIGURE_TABLE_CAPTION


def test_caption_mention_inside_prose_is_not_a_caption_record():
    prose = "如\n表2 所示,本次调查中出现了种类多样的标点符号,且使用量增幅巨大。"
    assert audit.detect_figure_table_caption(prose, "", None) == []


def test_short_fragment_is_flagged():
    hits = audit.detect_too_short("表2", "جدول 2", None)
    assert hits and hits[0]["issue"] == audit.ISSUE_TOO_SHORT


def test_kana_source_is_flagged_as_wrong_language():
    source = "近现代日本儿童文学作品名研究 " + "『サラサラ姫の物語』" * 4
    hits = audit.detect_wrong_source_language(source, "", None, "zh")
    assert hits and hits[0]["metrics"]["kana_chars"] >= 10


def test_chinese_source_is_not_wrong_language():
    source = "本研究以近现代日本儿童文学作品名为对象,调查了标点符号的使用情况。" * 3
    assert audit.detect_wrong_source_language(source, "", None, "zh") == []


def test_replacement_characters_are_ocr_corruption():
    hits = audit.detect_ocr_corruption("正文出现\ufffd\ufffd损坏字符。", "", None)
    assert hits and hits[0]["metrics"]["replacement_chars"] == 2


def test_detect_row_dedupes_issue_field_pairs():
    row = {"id": "1:1", "en": "表2", "fa": "جدول ۲"}
    hits = audit.detect_row(row, None, None, "zh")
    keys = [(hit["issue"], hit["field"]) for hit in hits]
    assert len(keys) == len(set(keys))


# -- judge verdict parsing -------------------------------------------------


def test_parse_judge_verdict_accepts_schema_output():
    raw = json.dumps(
        {
            "issues": [
                {
                    "id": "reference_list",
                    "field": "source",
                    "present": True,
                    "confidence": 0.9,
                    "evidence": "[1] ...",
                },
                {
                    "id": "too_short",
                    "field": "pair",
                    "present": False,
                    "confidence": 0.1,
                    "evidence": "",
                },
            ],
            "clean": False,
            "summary": "bibliography chunk",
        }
    )
    verdict = audit.parse_judge_verdict(raw)
    assert verdict["raw_error"] is None
    assert [item["issue"] for item in verdict["issues"]] == ["reference_list"]
    assert verdict["clean"] is False


def test_parse_judge_verdict_salvages_truncated_json():
    raw = '{"issues": [{"id": "ocr_corruption", "field": "source", "present": true'
    verdict = audit.parse_judge_verdict(raw)
    assert [item["issue"] for item in verdict["issues"]] == ["ocr_corruption"]
    assert verdict["raw_error"]


def test_parse_judge_verdict_reports_unparseable_output():
    verdict = audit.parse_judge_verdict("sorry, I cannot help with that")
    assert verdict["issues"] == []
    assert verdict["clean"] is None
    assert verdict["raw_error"]


def test_judge_user_content_is_clipped_and_carries_hints():
    record = {
        "id": "4:2",
        "domain": "Physics",
        "source_chars": 20000,
        "target_chars": 100,
        "doc_chunk_count": 9,
        "repeated_header_lines": ["物理学报 2024"],
        "hits": [
            {
                "issue": "reference_list",
                "field": "source",
                "evidence": ["[1] ..."],
            }
        ],
    }
    row = {"en": "甲" * 20000, "fa": "فارسی"}
    content = audit.build_judge_user_content(record, row)
    assert "characters omitted" in content
    assert "物理学报 2024" in content
    assert "reference_list" in content
    assert "فارسی" in content


# -- merge / summary -------------------------------------------------------


def test_merge_final_issues_marks_detector_and_judge():
    record = {
        "hits": [
            {"issue": "too_short", "field": "pair", "score": 0.9, "evidence": ["x"]}
        ],
        "llm": {
            "issues": [
                {
                    "issue": "too_short",
                    "field": "pair",
                    "present": True,
                    "confidence": 0.8,
                    "evidence": "x",
                },
                {
                    "issue": "reference_list",
                    "field": "source",
                    "present": True,
                    "confidence": 0.7,
                    "evidence": "[1]",
                },
                {
                    "issue": "author_info",
                    "field": "source",
                    "present": False,
                    "confidence": 0.2,
                    "evidence": "",
                },
            ]
        },
    }
    audit.merge_final_issues(record)
    assert record["final_issues"] == ["reference_list", "too_short"]
    modes = {detail["issue"]: detail["detected_by"] for detail in record["issue_details"]}
    assert modes == {"too_short": "both", "reference_list": "llm"}
    assert record["clean"] is False


def test_summarize_counts_rows_not_fields():
    records = []
    for index in range(3):
        records.append(
            {
                "id": f"1:{index}",
                "domain": "Physics",
                "hits": [],
                "issue_details": [
                    {"issue": "ocr_corruption", "field": "source", "detected_by": "deterministic", "evidence": []},
                    {"issue": "ocr_corruption", "field": "target", "detected_by": "deterministic", "evidence": []},
                ],
                "final_issues": ["ocr_corruption"],
                "clean": False,
            }
        )
    summary = audit.summarize("in.csv", 3, records, None, "cfg.yaml", "zh")
    assert summary["issues"]["ocr_corruption"]["rows"] == 3
    assert summary["issues"]["ocr_corruption"]["by_detector"] == {"deterministic": 3}
    assert summary["issues"]["ocr_corruption"]["by_field"] == {"source": 3, "target": 3}
    assert summary["clean_rows"] == 0


# -- end to end ------------------------------------------------------------


def test_main_writes_reports_and_never_touches_the_input(tmp_path):
    csv_path = tmp_path / "clean.csv"
    write_csv(
        csv_path,
        [
            {
                "id": "1:0",
                "en": "这是一段正常的正文,句子以句号结束。它还有第二句。",
                "fa": "این یک متن عادی است. جملهٔ دوم هم دارد.",
                "domain": "Physics",
            },
            {
                "id": "1:1",
                "en": "表2",
                "fa": "جدول ۲",
                "domain": "Physics",
            },
            {
                "id": "2:0",
                "en": "第三段出现了机构名称大学与学院,但没有邮箱。",
                "fa": "مؤثر و تأمین درست نوشته شده‌اند.",
                "domain": "Energy Engineering",
            },
        ],
    )
    before = hashlib.sha256(csv_path.read_bytes()).hexdigest()
    out_dir = tmp_path / "out"

    exit_code = audit.main(
        [
            str(csv_path),
            "--llm-mode",
            "off",
            "--source-language",
            "zh",
            "--out-dir",
            str(out_dir),
            "--write-flagged",
        ]
    )

    assert exit_code == 0
    assert hashlib.sha256(csv_path.read_bytes()).hexdigest() == before
    assert (out_dir / "quality_audit_rows.jsonl").exists()
    assert (out_dir / "quality_audit_report.md").exists()
    summary = json.loads((out_dir / "quality_audit_summary.json").read_text("utf-8"))
    assert summary["input"]["rows_audited"] == 3
    assert summary["issues"]["too_short"]["rows"] >= 1
    flagged = list(csv.DictReader((out_dir / "quality_audit_flagged.csv").open(encoding="utf-8")))
    assert {row["id"] for row in flagged} == {"1:0", "1:1", "2:0"}
    assert flagged[0]["too_short"] in {"0", "1"}


def test_select_rows_honours_limits_and_ids(tmp_path):
    rows = [{"id": f"1:{index}", "en": "x", "fa": "y"} for index in range(5)]
    ids_file = tmp_path / "ids.txt"
    ids_file.write_text("1:3\n1:1\n", encoding="utf-8")
    selected = audit.select_rows(rows, ids_file=str(ids_file))
    assert [row["id"] for row in selected] == ["1:1", "1:3"]
    assert len(audit.select_rows(rows, limit=2)) == 2
    sampled = audit.select_rows(rows, sample=2, seed=1)
    assert len(sampled) == 2
    assert [row["id"] for row in sampled] == sorted(
        row["id"] for row in sampled
    )


def test_load_rows_restores_the_global_csv_field_limit(tmp_path):
    csv_path = tmp_path / "one.csv"
    write_csv(csv_path, [{"id": "1:0", "en": "长" * 200_000, "fa": "متن"}])
    original = csv.field_size_limit()
    try:
        csv.field_size_limit(128 * 1024)
        rows = audit.load_rows(str(csv_path))
        assert len(rows) == 1
        assert csv.field_size_limit() == 128 * 1024
    finally:
        csv.field_size_limit(original)


def test_default_mode_does_not_contact_a_judge():
    args = audit.build_parser().parse_args(["x.csv"])
    assert args.llm_mode == "off"


def test_errored_judge_calls_are_retried_not_cached(tmp_path):
    llm_path = tmp_path / "quality_audit_llm.jsonl"
    llm_path.write_text(
        json.dumps({"id": "1:0", "error": "timeout"}) + "\n"
        + json.dumps({"id": "1:1", "issues": [], "clean": True}) + "\n",
        encoding="utf-8",
    )

    class FakeJudge:
        model = "fake"
        workers = 1

        def __init__(self):
            self.seen = []

        def describe(self):
            return "fake"

        def judge(self, record, row):
            self.seen.append(record["id"])
            return {"id": record["id"], "issues": [], "clean": True}

    judge = FakeJudge()
    records = [{"id": "1:0", "hits": [{"issue": "too_short"}]}, {"id": "1:1", "hits": []}]
    result = audit.run_judge_stage(
        judge,
        records,
        {record["id"]: {"en": "x", "fa": "y"} for record in records},
        "all",
        llm_path,
    )
    assert judge.seen == ["1:0"]
    assert result["stats"]["retryable_errors"] == 1
    assert result["stats"]["already_judged"] == 1
    assert set(result["verdicts"]) == {"1:0", "1:1"}


@pytest.mark.parametrize(
    "issue",
    [
        audit.ISSUE_OCR_CORRUPTION,
        audit.ISSUE_REFERENCE_LIST,
        audit.ISSUE_FIGURE_TABLE_CAPTION,
        audit.ISSUE_PERSIAN_HAMZA_OMISSION,
    ],
)
def test_issue_labels_are_defined(issue):
    assert issue in audit.ISSUE_LABELS
