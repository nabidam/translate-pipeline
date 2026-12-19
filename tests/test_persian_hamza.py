"""Persian hamza: the character map must not fold a seat, and the repair must.

Background: `PERSIAN_CHAR_MAP` used to translate `ئ→ی`, `ؤ→و`, `أ→ا`, `إ→ا`
on every field, which destroyed Persian orthography in the whole zh_papers
export (14,142 rows). The map is fixed; these tests pin both halves of the fix —
the map keeps seats, and the word-list repair restores seats the map already
took away. See docs/QUALITY_REVIEW_ZH_PAPERS_2026-12-16.md §5.
"""

import csv
import hashlib
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import preprocess_translations as pp

CONFIG = pp.load_config(str(REPO_ROOT / "preprocess_translations.yaml"))


# -- the character map -----------------------------------------------------


def test_normalize_text_keeps_the_hamza_seat():
    text = (
        "مسئله مسائل مسئول مسئولیت تأثیر تأمین مؤثر مؤلفه "
        "مؤسسه مأمور رئیس قرآن"
    )
    assert pp.normalize_text(text, CONFIG) == text


@pytest.mark.parametrize(
    "seatless, correct",
    [
        ("مسیله", "مسئله"),
        ("مسایل", "مسائل"),
        ("مسیول", "مسئول"),
        ("مسیولیت", "مسئولیت"),
        ("تاثیر", "تأثیر"),
        ("تامین", "تأمین"),
        ("موثر", "مؤثر"),
        ("مولفه", "مؤلفه"),
    ],
)
def test_character_map_never_collapses_a_hamza_carrier(seatless, correct):
    assert pp.normalize_text(correct, CONFIG) == correct
    assert pp.normalize_text(seatless, CONFIG) == seatless


def test_no_hamza_carrier_appears_in_the_character_map():
    # PERSIAN_CHAR_MAP is a str.maketrans dict: {codepoint: replacement}.
    mapped = {chr(code) for code in pp.PERSIAN_CHAR_MAP}
    assert mapped & set("ئؤأإ") == set()


def test_character_map_still_folds_arabic_letter_variants():
    # Arabic yeh/kaf are the same letter in Persian; folding them loses nothing
    # and the catalog's pinned hashes depend on it.
    assert pp.normalize_text("كتاب ي", CONFIG) == "کتاب ی"
    assert pp.normalize_text("٤٢", CONFIG) == "۴۲"


def test_hash_normalization_keeps_the_hamza_seat():
    assert pp.normalize_for_hash("مسئله") == "مسئله"
    # Arabic letter variants are still folded for identity, which is what keeps
    # the pinned src_key digests in tests/test_catalog_identity.py valid.
    assert pp.normalize_for_hash("كتاب ي") == "کتاب ی"


# -- the repair ------------------------------------------------------------


def test_find_hamza_omissions_reports_the_word_and_the_pair():
    found = pp.find_persian_hamza_omissions("این مسیله و تاثیرگذار مهم است")
    assert [word for word, _, _ in found] == ["مسیله", "تاثیرگذار"]
    assert [pair for _, pair, _ in found] == ["مسیله", "تاثیر"]
    assert [right for _, _, right in found] == ["مسئله", "تأثیر"]


def test_repair_restores_reported_pairs():
    text = "مسیله مسایل مسیول مسیولیت تاثیر تامین موثر مولفه"
    repaired, applied = pp.repair_persian_hamza(text)
    assert repaired == "مسئله مسائل مسئول مسئولیت تأثیر تأمین مؤثر مؤلفه"
    assert len(applied) == 8


def test_repair_keeps_inflections_and_zwnj():
    repaired, applied = pp.repair_persian_hamza(
        "مسیولیت‌پذیری و مسایلی و مسیله‌ای و تاثیرگذار"
    )
    assert repaired == "مسئولیت‌پذیری و مسائلی و مسئله‌ای و تأثیرگذار"
    assert [wrong for wrong, _ in applied] == ["مسیولیت", "مسایل", "مسیله", "تاثیر"]


def test_repair_does_not_touch_correct_text():
    text = "مسئله، تأثیر، تأمین، مؤثر، مؤلفه، مسئولیت"
    assert pp.repair_persian_hamza(text) == (text, [])


def test_repair_requires_a_word_start():
    # A seatless form glued to a preceding Persian letter is part of another
    # word, so it is left alone rather than half-repaired.
    assert pp.repair_persian_hamza("نامسیول") == ("نامسیول", [])


def test_repair_skips_a_form_inside_a_zwnj_compound():
    # تک‌جزیی is one compound ("single-component"), not a bare جزیی.
    assert pp.find_persian_hamza_omissions("نویسه‌های تک‌جزیی", True) == []
    assert pp.find_persian_hamza_omissions("جزیی", True)


def test_repair_does_not_fire_inside_a_longer_word():
    # `مومن` is a prefix of مومنتوم ("momentum") and `مامور` of مامورو. A bare
    # prefix rule would rewrite every momentum mention; the continuation rule
    # keeps them out. Measured on the regenerated export: 31 false positives
    # (all مومنتوم/مامورو) from a prefix rule, 0 with the continuation rule.
    text = "مومنتوم و مامورو و مومنتوم‌ها"
    assert pp.find_persian_hamza_omissions(text) == []
    assert pp.repair_persian_hamza(text, include_optional=True) == (text, [])


def test_repair_matches_across_arabic_punctuation():
    # `،` and `؛` sit in the same Unicode block as Persian letters. A
    # `\u0600-\u06FF` word class swallowed them, so `مسیله،` was never matched;
    # 554 occurrences in the damaged export were missed that way.
    found = pp.find_persian_hamza_omissions("مسیله، موثر؛ مولفه.")
    assert [word for word, _, _ in found] == ["مسیله", "موثر", "مولفه"]
    repaired, applied = pp.repair_persian_hamza("مسیله، موثر؛", include_optional=True)
    assert repaired == "مسئله، مؤثر؛"
    assert len(applied) == 2


def test_repair_keeps_inflected_and_compound_forms():
    paired = {
        "مسیولیت‌ها": "مسئولیت‌ها",
        "مسیولیت‌پذیری": "مسئولیت‌پذیری",
        "مسایلی": "مسائلی",
        "تاثیرگذار": "تأثیرگذار",
        "تاثیرگذارترین": "تأثیرگذارترین",
        "موثرترین": "مؤثرترین",
        "مولفه‌های": "مؤلفه‌های",
        "مسیلهٔ": "مسئلهٔ",
        "جزییات": "جزئیات",
        "مومنان": "مؤمنان",
        "رییس‌جمهور": "رئیس‌جمهور",
        "جزیی‌بودن": "جزئی‌بودن",
        "تامین‌نشده": "تأمین‌نشده",
    }
    for seatless, correct in paired.items():
        repaired, _ = pp.repair_persian_hamza(seatless, include_optional=True)
        assert repaired == correct, seatless


def test_optional_forms_are_off_by_default():
    text = "موسسه و رییس و جزیی"
    assert pp.repair_persian_hamza(text)[0] == text
    repaired, applied = pp.repair_persian_hamza(text, include_optional=True)
    assert repaired == "مؤسسه و رئیس و جزئی"
    assert len(applied) == 3


def test_longest_stem_wins():
    found = pp.find_persian_hamza_omissions("مسیولیت")
    assert found == [("مسیولیت", "مسیولیت", "مسئولیت")]


# -- the planner (scripts/repair_persian_hamza.py) -------------------------


def write_export(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=["id", "en", "fa", "domain"]
        )
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def import_planner():
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import repair_persian_hamza as planner

    return planner


def test_planner_reports_without_touching_the_input(tmp_path):
    planner = import_planner()
    csv_path = tmp_path / "export.csv"
    write_export(
        csv_path,
        [
            {"id": "1:0", "en": "正文", "fa": "این مسیله مهم است", "domain": "Physics"},
            {"id": "1:1", "en": "正文", "fa": "مسئله درست است", "domain": "Physics"},
            {"id": "1:2", "en": "正文", "fa": "تاثیرگذار بود", "domain": "Physics"},
        ],
    )
    before = hashlib.sha256(csv_path.read_bytes()).hexdigest()
    out_dir = tmp_path / "plan"

    exit_code = planner.main([str(csv_path), "--out-dir", str(out_dir)])

    assert exit_code == 0
    assert hashlib.sha256(csv_path.read_bytes()).hexdigest() == before
    report = (out_dir / "repair_report.md").read_text(encoding="utf-8")
    assert "Rows that would change: 2" in report
    assert "Input unchanged by this run: **True**" in report
    assert "`تاثیر` | `تأثیر` | 1" in report


def test_planner_plan_file_lists_only_changing_rows(tmp_path):
    planner = import_planner()
    csv_path = tmp_path / "export.csv"
    write_export(
        csv_path,
        [
            {"id": "2:0", "en": "正文", "fa": "مسیولیت‌ها", "domain": "Physics"},
            {"id": "2:1", "en": "正文", "fa": "متن سالم", "domain": "Physics"},
        ],
    )
    out_dir = tmp_path / "plan"
    planner.main([str(csv_path), "--out-dir", str(out_dir)])
    import json

    plan = json.loads((out_dir / "repair_plan.json").read_text(encoding="utf-8"))
    assert plan["rows_in_file"] == 2
    assert plan["rows_changing"] == 1
    assert plan["edits"][0]["id"] == "2:0"
    assert plan["edits"][0]["forms"] == {"fa": ["مسیولیت→مسئولیت"]}
