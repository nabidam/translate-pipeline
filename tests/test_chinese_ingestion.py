"""Chinese (zh) source support tests.

Covers the zh-specific pieces added to the pipeline: Han-aware word counting,
the Han/kana script gate, the document-level Chinese/Japanese quarantine, the
Chinese sentence segmenter and no-space sentence packing, prompt language
naming, math prose counting, and the CJK-aware target/source length cap.
Pipeline tests use SQLite and a fake Batch provider.
"""

import copy
import csv
import json
import os
import sys
import tempfile
import types
from datetime import date

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "scripts"))

import preprocess_translations as pp  # noqa: E402
from source_gate import source_gate_reason, strip_repeated_glyph_runs  # noqa: E402

ZH_PROSE = (
    "本文研究了人口流动与城市化的关系。结果表明，这一现象对经济发展"
    "具有显著影响，并改变了区域劳动力结构。"
)

ZH_MATH = "设 $x = y^2$，则函数在区间内单调递增，且满足边界条件。"

JA_PROSE = (
    "本稿では，名詞句と“ 了2” の組み合わせに焦点を当て，統語的側面において"
    "分析した。また，語用的側面において用法を分類した。"
)

ZH_ABSTRACT = (
    "本研究考察大学教育制度与区域经济发展之间的关系。"
    "我们整理了各地历年的教育政策与招生统计，分析政策变化对高校人才培养和毕业生就业的影响。"
    "研究发现，区域产业结构、人口流动和财政投入共同影响学生的升学选择。"
)
JA_ABSTRACT = (
    "本研究では、日中両国の大学教育制度の変遷を比較分析する。"
    "研究対象は、教育政策の形成過程と地域社会への影響である。"
    "分析結果に基づき、今後の共同研究の課題を示す。"
)
JA_KANJI_ABSTRACT = (
    "本研究では、東日本大震災後の地域経済復興過程を検証した。"
    "被災四県の雇用統計、住宅再建実績及び公共施設整備計画を比較し、"
    "産業構造の差異と人口移動の関連性を分析した。実証結果は復興政策の地域別評価に活用できる。"
)
ZH_MEASUREMENTS = (
    "本研究比较三组复合材料在恒定环境下的疲劳性能。"
    "试验温度为25 °C，相对湿度为45%。每组试样重复测试5次，初始载荷为10 N。"
    "载荷逐步增至20 N，加载速度为2 mm/min。最大位移为4 mm，卸载后残余应变为0.3%。"
)
ZH_ABBREVIATIONS = (
    "本研究比较三种数值模型对复合材料疲劳寿命的预测能力。"
    "基于有限元（FEM）计算应力；以相关法（DIC）测量位移；以载荷传感器（LC）测定载荷。"
    "以均方根误差（RMSE）评价精度；以决定系数（R2）衡量拟合度；以平均绝对误差（MAE）评价偏差。"
)

FA_PROSE = (
    "این مقاله رابطه میان جابه‌جایی جمعیت و شهرنشینی را بررسی می‌کند. "
    "نتایج نشان می‌دهد که این پدیده تأثیر معناداری بر توسعه اقتصادی دارد "
    "و ساختار نیروی کار منطقه‌ای را تغییر می‌دهد."
)
FA_ABSTRACT_START = "این پژوهش رابطهٔ نظام آموزش دانشگاهی و توسعهٔ اقتصادی منطقه‌ای را بررسی می‌کند."


def _zh_cfg():
    cfg = pp.load_config(os.path.join(REPO_ROOT, "preprocess_translations.yaml"))
    cfg["source_language"] = "zh"
    return cfg


def _en_cfg():
    cfg = copy.deepcopy(_zh_cfg())
    cfg["source_language"] = "en"
    return cfg


def _run_pp(rows, cfg_override=None):
    cfg = copy.deepcopy(cfg_override or _zh_cfg())
    with tempfile.TemporaryDirectory(prefix="zh-test-") as directory:
        cfg.setdefault("output", {})
        cfg["output"].update(
            {"directory": directory, "prefix": "cleaned", "report_prefix": "rep"}
        )
        cfg.setdefault("logging", {}).setdefault("progress", {})["enabled"] = False
        input_path = os.path.join(directory, "in.csv")
        with open(input_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=["id", "en", "fa", "domain"])
            writer.writeheader()
            for r in rows:
                writer.writerow(r)
        _csv, _rep, report = pp.preprocess(input_path, cfg)
    reasons = {item["reason"]: item["count"] for item in report["rejection_reasons"]}
    return report["summary"]["accepted"], reasons


# --------------------------------------------------------------- primitives


def test_word_count_counts_han_characters():
    # A whole Han run must not collapse to a single token.
    assert pp.word_count("人口流动与城市化") == 8
    assert pp.word_count("人口流动 and cities") == 6


def test_source_script_ok_accepts_han_and_rejects_latin():
    cfg = _zh_cfg()
    assert pp.source_script_ok(ZH_PROSE, cfg) is True
    assert pp.source_script_ok("English prose only.", cfg) is False
    # The Han floor alone cannot distinguish Chinese and Japanese.
    assert pp.source_script_ok(JA_PROSE, cfg) is True


def test_cjk_kana_share_separates_chinese_from_japanese():
    assert pp.cjk_kana_share(ZH_PROSE) == 0.0
    assert pp.cjk_kana_share(JA_PROSE) > 0.20


# ------------------------------------------------------------ source gate


def test_source_gate_accepts_chinese_prose():
    assert source_gate_reason(ZH_PROSE, _zh_cfg()) is None


def test_source_gate_rejects_english_prose_in_chinese_pipeline():
    assert source_gate_reason("English prose only, no Han here.", _zh_cfg()) in {
        "low_english_latin_signal",
        "non_english_language",
    }


@pytest.mark.parametrize("abstract", [JA_ABSTRACT, JA_KANJI_ABSTRACT], ids=["kana-rich", "kanji-rich"])
def test_gate_and_cleaner_distinguish_japanese_abstract_and_short_quotation(monkeypatch, abstract):
    import source_gate

    # The kana check should work even without the optional detector.
    monkeypatch.setattr(source_gate, "_get_detector", lambda _: None)
    cfg = _zh_cfg()
    quote = ZH_PROSE + "文中引用了日文原句：「地域社会への影響が見られる。」"
    assert source_gate_reason(abstract, cfg) == "non_english_language"
    assert source_gate_reason(quote, cfg) is None
    accepted, reasons = _run_pp(
        [
            {"id": f"s:1:{i}", "en": en, "fa": FA_PROSE, "domain": "Education"}
            for i, en in enumerate((abstract, quote))
        ],
        cfg,
    )
    assert accepted == 1
    assert reasons == {"non_english_language": 1}


def test_chinese_prose_keeps_a_bounded_japanese_quote_above_the_kana_floor():
    text = "原文引用如下：「このような違いはどの地域においてもはっきりと見られる。」此句用于比较区域差异。"
    assert pp.cjk_kana_share(text) > 0.20
    assert source_gate_reason(text, _zh_cfg()) is None
    assert pp.reject_foreign_language({"en": text}, _zh_cfg()) is None


# --------------------------------------------------------- postprocess pass


def test_postprocess_accepts_chinese_pair():
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": ZH_PROSE, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 1
    assert not reasons


def test_postprocess_rejects_english_source_in_chinese_pipeline():
    en = "English prose only, no Han characters in this row at all."
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": en, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 0
    assert reasons.get("low_english_latin_signal") == 1


def test_postprocess_keeps_short_han_names_and_exact_tex():
    tex = r"\(x_{\text{区域产业结构人口流动和财政投入}} = 1\)"
    en = f"{ZH_ABSTRACT} {tex}"
    fa = f"{FA_PROSE} در «北京大学» و «清華大學» بررسی شد. {tex}"
    row = {"id": "s:1:0", "en": en, "fa": fa, "domain": "Education"}
    assert _run_pp([row]) == (1, {})

    # A target cannot exempt copied prose by putting it in new math delimiters.
    row["en"] = ZH_ABSTRACT
    assert _run_pp([row]) == (0, {"residual_han_in_target": 1})


def test_postprocess_rejects_partly_translated_chinese_even_with_copy_filter_disabled():
    cfg = _zh_cfg()
    cfg["filters"]["pair_consistency"]["max_source_copy_ratio"] = 1.00
    target = FA_ABSTRACT_START + ZH_ABSTRACT.split("。", 1)[1]
    row = {"id": "s:1:0", "en": ZH_ABSTRACT, "fa": target, "domain": "Education"}
    assert _run_pp([row], cfg) == (0, {"residual_han_in_target": 1})


@pytest.mark.parametrize(
    "url_path",
    ["{name}", "download/({name})", "archive,{name}", "archive;{name}"],
    ids=["bare-path", "parentheses-in-path", "comma-in-path", "semicolon-in-path"],
)
@pytest.mark.parametrize("edit", ["none", "path", "scheme"], ids=["exact-url", "different-url", "width-folded-scheme"])
def test_postprocess_rejects_unbounded_chinese_url_paths(url_path, edit):
    path = "国家能源局区域可再生能源电力消纳监测平台"
    url = "https://data.example.org/" + url_path.format(name=path)
    source = (
        "试验数据及分析代码可从国家能源局的公开资料库取得。读者可访问 "
        f"{url}，下载完整的记录。本研究比较不同运行条件下的能耗，并据此提出改进措施。"
    )
    target_url = {
        "none": url,
        "path": url.replace(path, f"{path}新版"),
        "scheme": url.replace(":", "：", 1),
    }[edit]
    target = f"{FA_PROSE} داده‌ها در نشانی ({target_url}) در دسترس هستند."
    # A preserved URL whose Han run exceeds max_target_han_span is not exempt:
    # bounding the exemption keeps ASCII-punctuation-adjacent prose visible to
    # the Han gate, so even the byte-for-byte copy is rejected here.
    expected = (0, {"residual_han_in_target": 1})
    assert _run_pp([{"id": "s:1:0", "en": source, "fa": target}]) == expected


@pytest.mark.parametrize("attested", [True, False], ids=["source-names", "unattested-labels"])
def test_postprocess_treats_bounded_lists_of_source_names_as_separate_items(attested):
    names = "北京大学、清华大学、中国科学院"
    source = f"{ZH_ABSTRACT} 数据取自{names}的公开资料。" if attested else ZH_ABSTRACT
    target = f"{FA_PROSE} نهادهای همکار ({names}) داده‌ها را گردآوری کردند."
    expected = (1, {}) if attested else (0, {"residual_han_in_target": 1})
    assert _run_pp([{"id": "s:1:0", "en": source, "fa": target}]) == expected


def test_postprocess_allows_individually_quoted_source_names():
    source = ZH_ABSTRACT + "数据取自北京大学、清华大学、中国科学院的公开资料。"
    target = f"{FA_PROSE} داده‌ها از «北京大学»، «清华大学» و «中国科学院» گرفته شدند."
    assert _run_pp([{"id": "s:1:0", "en": source, "fa": target}]) == (1, {})


def test_math_policy_does_not_equate_compatibility_characters_inside_tex():
    row = pp.canonicalize_row(
        {"en": ZH_ABSTRACT + r"\(V\;\text{（cm³）}\)", "fa": FA_PROSE + r"\(V\;\text{(cm3)}\)"},
        _zh_cfg(),
    )
    assert row["math_match_status"] == "changed"
    assert pp.reject_math_policy(row, _zh_cfg()) == "math_spans_changed"


def test_math_metadata_accounts_for_tex_created_on_the_target_only():
    cfg = _zh_cfg()
    tex = r"\(V\;\text{（cm³）}\)"
    row = pp.canonicalize_row({"en": f"{ZH_ABSTRACT} {tex}", "fa": f"{FA_PROSE} {tex} ＄x＋2＄"}, cfg)
    assert row["math_parse_status"] == "parsed"
    assert row["math_span_count"] == 1
    assert row["math_match_status"] == "changed"
    assert pp.reject_math_policy(row, cfg) == "math_spans_changed"


def test_exact_tex_adjacent_to_a_url_is_preserved_and_exempt_from_han_scan():
    url = "https://data.example.org/试验记录"
    tex = r"$V_i\;\text{汇总第一个采样周期的观测体积（cm³）}$"
    row = {"id": "s:1:0", "en": f"{ZH_ABSTRACT} {url}{tex}。", "fa": f"{FA_PROSE} {url}{tex}."}
    cleaned = pp.canonicalize_row(row, _zh_cfg())
    assert url + tex in cleaned["en"] and url + tex in cleaned["fa"]
    assert cleaned["math_match_status"] == "matched"
    assert _run_pp([row]) == (1, {})


# ------------------------------------------------------ document language gate


def test_document_language_gate_chinese_passes():
    text = (ZH_PROSE + "\n") * 5
    assert pp.source_document_language_reason(text, "zh") is None


def test_document_language_gate_japanese_quarantined():
    text = (JA_PROSE + "\n") * 5
    reason = pp.source_document_language_reason(text, "zh")
    assert reason and reason.startswith("foreign_language_document")
    assert "kana_share" in reason


def test_document_language_gate_english_in_chinese_pipeline_quarantined():
    text = ("English prose only, no Han characters here.\n" * 5)
    reason = pp.source_document_language_reason(text, "zh")
    assert reason and "han_ratio" in reason


def test_document_language_gate_russian_unchanged():
    text = ("Русский научный текст без латиницы.\n" * 5)
    assert pp.source_document_language_reason(text, "ru") is None
    assert pp.source_document_language_reason(
        "English prose only, no Cyrillic here.\n" * 5, "ru"
    ).startswith("foreign_language_document")


def test_document_language_gate_short_japanese_quarantined():
    """The 100-char guard is Russian-only: a short Japanese PDF above the
    ingester's text minimum must still be rejected by the document gate."""
    assert len(JA_PROSE.strip()) < 100
    reason = pp.source_document_language_reason(JA_PROSE, "zh")
    assert reason and reason.startswith("foreign_language_document")
    assert "kana_share" in reason


def test_document_language_gate_short_chinese_and_russian_pass():
    assert len(ZH_PROSE.strip()) < 100
    assert pp.source_document_language_reason(ZH_PROSE, "zh") is None
    short_ru = "Русский текст."
    assert pp.source_document_language_reason(short_ru, "ru") is None


def test_document_kana_threshold_allows_chinese_with_japanese_quote():
    text = (ZH_PROSE + "\n") * 10 + "（引用：本稿では分析した。）"
    assert pp.source_document_language_reason(text, "zh") is None


class _FakeDB:
    def __init__(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        from models import Base

        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self._factory = sessionmaker(bind=self.engine, expire_on_commit=False)

    def get_session(self):
        return self._factory()


class _InlineExecutor:
    def submit(self, fn, *args):
        return types.SimpleNamespace(result=lambda: fn(*args))

    def shutdown(self):
        pass


def _cjk_pdf(root, name, text, fontname):
    import pymupdf

    path = os.path.join(root, name)
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(
        pymupdf.Rect(50, 50, 545, 750), text, fontname=fontname, fontsize=8
    )
    doc.save(path)
    doc.close()
    return path


def _ingest_one_pdf(tmp_path, filename, text, fontname, source_extra=None):
    from models import Chunk, Document
    from pdf_ingester import PdfIngesterWorker

    root = os.path.join(str(tmp_path), "pdfs")
    os.makedirs(os.path.join(root, "Energy"))
    _cjk_pdf(os.path.join(root, "Energy"), filename, text, fontname)
    db = _FakeDB()
    source_cfg = {
        "input_root": root,
        "min_chars_per_page": 40,
        "domain_dirs": {"Energy": "Energy Engineering"},
        "max_doc_kana_share": 0.20,
    }
    if source_extra:
        source_cfg.update(source_extra)
    worker = PdfIngesterWorker(
        db,
        {
            "chunks_dir": os.path.join(str(tmp_path), "chunks"),
            "max_chars": 4000,
            "split_workers": 1,
            "source_language": "zh",
        },
        source_cfg,
    )
    assert worker.ingest_new_pdfs(executor=_InlineExecutor()) == 1
    with db.get_session() as session:
        return session.query(Document).one(), session.query(Chunk).count()


def _ingest_pdf_chunk_texts(tmp_path, filename, text, fontname, source_extra=None):
    from chunk_cache import cache_path, load_chunk_texts
    from models import Document
    from pdf_ingester import PdfIngesterWorker

    root = os.path.join(str(tmp_path), "pdfs")
    os.makedirs(os.path.join(root, "Energy"))
    _cjk_pdf(os.path.join(root, "Energy"), filename, text, fontname)
    db = _FakeDB()
    chunks_dir = os.path.join(str(tmp_path), "chunks")
    source_cfg = {
        "input_root": root,
        "min_chars_per_page": 100,
        "domain_dirs": {"Energy": "Energy Engineering"},
        "max_doc_kana_share": 0.20,
    }
    if source_extra:
        source_cfg.update(source_extra)
    worker = PdfIngesterWorker(
        db,
        {
            "chunks_dir": chunks_dir,
            "max_chars": 4000,
            "split_workers": 1,
            "source_language": "zh",
        },
        source_cfg,
    )
    assert worker.ingest_new_pdfs(executor=_InlineExecutor()) == 1
    with db.get_session() as session:
        doc = session.query(Document).one()
        return doc, next(iter(load_chunk_texts(cache_path(chunks_dir, doc.id)).values()))


def test_short_japanese_pdf_quarantined_without_chunks(tmp_path):
    from models import DocumentStatus

    doc, chunks = _ingest_one_pdf(tmp_path, "ja.pdf", JA_PROSE, "japan")
    assert doc.status == DocumentStatus.QUARANTINED
    assert "kana_share" in (doc.quarantine_reason or "")
    assert chunks == 0


def test_short_chinese_pdf_still_ingests(tmp_path):
    from models import DocumentStatus

    doc, chunks = _ingest_one_pdf(tmp_path, "zh.pdf", ZH_PROSE, "china-s")
    assert doc.status == DocumentStatus.ACTIVE
    assert chunks >= 1


def test_strip_repeated_glyph_runs_removes_header_junk():
    junk = "櫁" * 42
    text = f"{junk}\n本章讨论飞机的飞行性能与操纵性。\n{junk}第１章"

    cleaned = strip_repeated_glyph_runs(text, min_run=8)

    assert "櫁" not in cleaned
    assert "本章讨论飞机的飞行性能与操纵性。" in cleaned
    assert "第１章" in cleaned
    # The junk chunk fails the gate before cleanup and passes after it.
    assert source_gate_reason(text, _zh_cfg()) == "repeated_character_run"
    assert source_gate_reason(cleaned, _zh_cfg()) is None


def test_strip_repeated_glyph_runs_keeps_punctuation_and_short_runs():
    rulers = "--------------------"
    leaders = "……………………"
    ellipsis = "。。。。。。。。。。。。"
    text = f"{rulers}\n{leaders}\n{ellipsis}\n{'櫁' * 7}。"

    assert strip_repeated_glyph_runs(text, min_run=8) == text


def test_repeated_glyph_cleanup_is_opt_in(tmp_path):
    text = f"{'X' * 24}\n{ZH_PROSE}"

    _, raw_chunks = _ingest_pdf_chunk_texts(
        tmp_path,
        "zh_junk_off.pdf",
        text,
        "china-s",
        source_extra={"min_chars_per_page": 40},
    )
    raw_text = "\n".join(raw_chunks)
    assert "X" * 24 in raw_text

    _, clean_chunks = _ingest_pdf_chunk_texts(
        tmp_path / "clean",
        "zh_junk_on.pdf",
        text,
        "china-s",
        source_extra={
            "min_chars_per_page": 40,
            "repeated_glyph_cleanup": {"enabled": True},
        },
    )
    clean_text = "\n".join(clean_chunks)
    assert "XXXX" not in clean_text
    assert ZH_PROSE[:10] in clean_text


def _zh_pipeline(tmp_path, backend="plain", max_chars=2000, *, gate_path=None):
    from db_manager import DBManager
    from pdf_ingester import PdfIngesterWorker

    pdf_dir = tmp_path / "pdfs" / "Education"
    pdf_dir.mkdir(parents=True)
    (tmp_path / "batches").mkdir()
    gate_path = str(gate_path or os.path.join(REPO_ROOT, "preprocess_translations.yaml"))
    cfg = {
        "source_language": "zh",
        "target_language": "fa",
        "max_chars": max_chars,
        "chunks_dir": str(tmp_path / "chunks"),
        "batches_dir": str(tmp_path / "batches"),
        "chunks_per_batch_file": 10,
        "llm": {"model": "gpt-4o-mini"},
        "fail_key": "__TRANSLATION_FAILED__",
        "math_protection": {"enabled": True},
        "approval": {"source_gate": {"config": gate_path}},
        "postprocess": {
            "preprocess_config": gate_path,
            "export_path": str(tmp_path / "raw.csv"),
            "preprocessed_path": str(tmp_path / "clean.csv"),
        },
    }
    db = DBManager(f"sqlite:///{tmp_path / 'pipeline.db'}")
    db.init_db()
    ingester = PdfIngesterWorker(
        db,
        cfg,
        {
            "input_root": str(pdf_dir.parent),
            "extractor": backend,
            "min_chars_per_page": 100,
            "domain_dirs": {"Education": "Education"},
        },
    )
    return pdf_dir, db, cfg, ingester


def _approve_pdf(db, cfg, ingester):
    from chunk_cache import cache_path, load_chunk_texts
    from models import Chunk, Document
    from worker_approver import ApproverWorker

    assert ingester.ingest_new_pdfs(executor=_InlineExecutor()) == 1
    with db.get_session() as session:
        doc_id = session.query(Document).one().id
    chunks = load_chunk_texts(cache_path(cfg["chunks_dir"], doc_id))[str(doc_id)]
    assert ApproverWorker(db, cfg).approve_pending_chunks() == len(chunks)
    with db.get_session() as session:
        approvals = [chunk.approved for chunk in session.query(Chunk).order_by(Chunk.chunk_idx)]
    return list(zip(chunks, approvals, strict=True))


def _translate_approved_zh(db, cfg, respond):
    from models import APIBatch, Chunk, ChunkStatus, TranslationRequest
    from tests.fakes import FakeOpenAIMessageBatch
    from translate_accounts import Accounts
    from translate_batch import build_system_prompt
    from worker_extractor import ExtractorWorker
    from worker_syncer import SyncerWorker

    fake = FakeOpenAIMessageBatch()
    accounts = Accounts.single(fake)
    prompt = build_system_prompt(cfg["fail_key"], source_language="zh")
    extractor = ExtractorWorker(db, cfg, accounts, prompt)
    assert extractor.run_submission_cycle(date(2026, 12, 3)) == 1
    with db.get_session() as session:
        batch_id = session.query(APIBatch).one().api_batch_id
        request = session.query(TranslationRequest).one()
        fake.complete(batch_id, {request.custom_id: respond(request)})
    SyncerWorker(db, cfg, accounts).poll_active_batches()
    with db.get_session() as session:
        translated = session.query(Chunk).filter_by(approved=True).one()
        assert translated.status == ChunkStatus.DONE
        return translated.fa_text


@pytest.mark.parametrize("partial", [False, True], ids=["complete", "copied-tail"])
@pytest.mark.parametrize("japanese", [JA_ABSTRACT, JA_KANJI_ABSTRACT], ids=["kana-rich", "kanji-rich"])
def test_chinese_pipeline_filters_japanese_source_and_partial_target(tmp_path, partial, japanese):
    import pymupdf

    pdf_dir, db, cfg, ingester = _zh_pipeline(tmp_path)
    chinese = ZH_ABSTRACT + "文章据此讨论公共政策的实施条件，并提出需要纳入长期评估的关键指标。"
    english = (
        "We compare regional education policies and university admissions. We use "
        "historical enrollment data to study the effect of these policies on access to education."
    )
    with pymupdf.open() as doc:
        for text, font in ((chinese, "china-s"), (japanese, "japan"), (english, "helv")):
            doc.new_page().insert_textbox((50, 50, 545, 750), text, fontname=font, fontsize=8)
        doc.save(pdf_dir / "mixed.pdf")

    assert [approved for _, approved in _approve_pdf(db, cfg, ingester)] == [True, False, False]
    target = FA_ABSTRACT_START + chinese.split("。", 1)[1] if partial else FA_PROSE
    assert _translate_approved_zh(db, cfg, lambda _: target) == target
    clean = tmp_path / "clean.csv"
    assert clean.exists() is (not partial)
    with (tmp_path / "raw.csv").open(encoding="utf-8-sig", newline="") as file:
        raw = [{key: row[key] for key in pp.CANONICAL_COLUMNS} for row in csv.DictReader(file)]
    assert len(raw) == 1
    result = (0, {"residual_han_in_target": 1}) if partial else (1, {})
    assert _run_pp(raw) == result


@pytest.mark.parametrize("partial", [False, True], ids=["complete", "copied-tail"])
@pytest.mark.parametrize(
    ("chinese", "persian"),
    [
        (
            ZH_MEASUREMENTS,
            "این پژوهش رفتار خستگی سه گروه از مواد مرکب را در محیطی با شرایط ثابت مقایسه می‌کند. "
            "دمای آزمون 25 °C و رطوبت نسبی 45٪ بود. آزمون هر گروه پنج بار تکرار شد. "
            "بار اولیه از 10 N به 20 N افزایش یافت. سرعت بارگذاری 2 mm/min، بیشینه جابه‌جایی 4 mm "
            "و کرنش پسماند 0.3٪ بود.",
        ),
        (
            ZH_ABBREVIATIONS,
            "این پژوهش توانایی سه مدل عددی را در پیش‌بینی عمر خستگی مواد مرکب مقایسه می‌کند. "
            "تنش با (FEM) محاسبه شد؛ جابه‌جایی با (DIC) و بار با (LC) اندازه‌گیری شد. "
            "دقت با (RMSE)، کیفیت برازش با (R2) و انحراف با (MAE) ارزیابی شد.",
        ),
    ],
    ids=["measurements", "abbreviations"],
)
def test_scientific_notation_does_not_hide_untranslated_han(tmp_path, partial, chinese, persian):
    pdf_dir, db, cfg, ingester = _zh_pipeline(tmp_path)
    _cjk_pdf(pdf_dir, "fatigue.pdf", chinese, "china-s")
    [(source, approved)] = _approve_pdf(db, cfg, ingester)
    assert approved is True
    target = persian.split(". ", 1)[0] + "." + source.split("。", 1)[1] if partial else persian
    assert _translate_approved_zh(db, cfg, lambda _: target) == target

    assert (tmp_path / "clean.csv").exists() is (not partial)
    with (tmp_path / "raw.csv").open(encoding="utf-8-sig", newline="") as file:
        raw = list(csv.DictReader(file))
    result = (0, {"residual_han_in_target": 1}) if partial else (1, {})
    assert _run_pp([{key: raw[0][key] for key in pp.CANONICAL_COLUMNS}]) == result


def test_clean_csv_preserves_raw_equation_bytes_after_batch_restoration(tmp_path):
    import pymupdf

    pdf_dir, db, cfg, ingester = _zh_pipeline(tmp_path)
    tex = r"\(V_i = V_{i-1} + \Delta V_i\;\text{汇总第一个采样周期的观测体积（cm³）}\)"
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_textbox((50, 50, 545, 200), ZH_ABSTRACT, fontsize=8, fontname="china-s")
        writer = pymupdf.TextWriter(page.rect)
        writer.append((50, 140), f"观测量记为 {tex}。", font=pymupdf.Font("cjk"), fontsize=8)
        writer.write_text(page)
        doc.save(pdf_dir / "units.pdf")

    [(source, approved)] = _approve_pdf(db, cfg, ingester)
    assert approved is True and tex in source

    def reply(request):
        [span] = json.loads(request.manifest_json)["spans"]
        assert span["raw"] == tex
        return f"{FA_PROSE} حجم هر دوره با {span['placeholder']} محاسبه مي‌شود."

    assert tex in _translate_approved_zh(db, cfg, reply)
    raw_path = tmp_path / "raw.csv"
    with raw_path.open(encoding="utf-8-sig", newline="") as file:
        [raw] = list(csv.DictReader(file))
    assert tex in raw["en"] and tex in raw["fa"]

    preprocess_cfg = _zh_cfg()
    preprocess_cfg["output"]["directory"] = str(tmp_path)
    preprocess_cfg["logging"]["progress"]["enabled"] = False
    rebuilt_path, _, _ = pp.preprocess(str(raw_path), preprocess_cfg)
    for path in (tmp_path / "clean.csv", rebuilt_path):
        with open(path, encoding="utf-8-sig", newline="") as file:
            [row] = list(csv.DictReader(file))
        assert tex in row["en"] and tex in row["fa"]
        assert row["fa"].endswith("محاسبه می‌شود.")
        assert row["math_parse_status"] == "parsed"
        assert row["math_span_count"] == "1"
        assert row["math_match_status"] == "matched"


@pytest.mark.parametrize("formula", ["＄x＝y＋2＄", ""], ids=["changed", "missing"])
def test_clean_csv_rejects_tex_created_by_prose_normalization(tmp_path, formula):
    import pymupdf

    pdf_dir, db, cfg, ingester = _zh_pipeline(tmp_path)
    tex = "＄x＝y＋1＄"
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_textbox((50, 50, 545, 200), ZH_ABSTRACT, fontsize=8, fontname="china-s")
        writer = pymupdf.TextWriter(page.rect)
        writer.append((50, 140), f"疲劳寿命的计算模型为{tex}，并据此比较各组试验结果。", font=pymupdf.Font("cjk"), fontsize=8)
        writer.write_text(page)
        doc.save(pdf_dir / "width-folded.pdf")

    [(source, approved)] = _approve_pdf(db, cfg, ingester)
    assert approved is True and tex in source
    target = f"{FA_PROSE} {formula}".strip()
    assert _translate_approved_zh(db, cfg, lambda _: target) == target

    assert not (tmp_path / "clean.csv").exists()
    with (tmp_path / "raw.csv").open(encoding="utf-8-sig", newline="") as file:
        [raw] = list(csv.DictReader(file))
    assert tex in raw["en"] and raw["fa"] == target
    assert _run_pp([{key: raw[key] for key in pp.CANONICAL_COLUMNS}]) == (0, {"math_spans_changed": 1})


@pytest.mark.parametrize(("backend", "max_chars"), [("plain", 2000), ("plain", 80), ("pymupdf4llm", 2000)])
def test_same_page_japanese_abstract_stays_separate_from_chinese_prose(tmp_path, backend, max_chars):
    import pymupdf

    from extractors import extract

    pdf_dir, db, cfg, ingester = _zh_pipeline(tmp_path, backend, max_chars)
    path = pdf_dir / "same-page.pdf"
    quote = "文中引用了日文原句：「地域社会への影響が見られる。」"
    with pymupdf.open() as doc:
        page = doc.new_page()
        for y, text, font in (
            (50, f"摘要\n{ZH_ABSTRACT}", "china-s"),
            (220, f"要旨\n{JA_ABSTRACT}", "japan"),
            (390, f"1 引言\n{ZH_PROSE}{quote}", "china-s"),
        ):
            page.insert_textbox((50, y, 545, y + 120), text, fontname=font, fontsize=8)
        doc.save(path)

    chunks = _approve_pdf(db, cfg, ingester)
    rejected = "".join(text for text, approved in chunks if not approved).replace("\n", "")
    kept = "".join(text for text, approved in chunks if approved).replace("\n", "")
    assert JA_ABSTRACT in rejected
    assert ZH_ABSTRACT in kept and quote in kept
    assert not pp.KANA_RE.search(kept.replace(quote, ""))
    assert all(len(text) <= max_chars for text, _ in chunks)
    assert pp.reject_foreign_language({"en": extract(str(path), backend).text}, _zh_cfg()) == "non_english_language"


@pytest.mark.parametrize(
    ("heading", "abstract", "font", "next_block", "split_abstract"),
    [
        pytest.param(
            "要旨", JA_ABSTRACT, "japan",
            "1 研究方法\n试验采用独立样本，并按地区分层抽取学校。我们用相同的统计口径核对各组记录。",
            False, id="japanese-long-methods",
        ),
        pytest.param(
            "要旨", JA_ABSTRACT, "japan", "1 研究方法\n各地样本按统一标准分层抽取。复测结果一致。",
            False, id="japanese-short-methods",
        ),
        pytest.param(
            "要旨", JA_ABSTRACT, "japan",
            "试验采用独立样本，并按地区分层抽取学校。我们用相同的统计口径核对各组记录。",
            False, id="no-body-heading",
        ),
        pytest.param(
            "要旨", JA_ABSTRACT, "japan", "各地样本按统一标准分层抽取。文中引用：「地域社会への影響が見られる。」",
            True, id="multi-block",
        ),
        pytest.param(
            "Abstract",
            "We compare education policies and enrollment across a range of regions. "
            "We use historical records to study the impact of these policies on access to education.",
            "helv",
            "1 研究方法\n各地样本按统一标准分层抽取。复测结果一致。",
            False, id="english",
        ),
    ],
)
def test_plain_layout_isolates_foreign_abstracts_from_chinese_blocks(
    tmp_path, heading, abstract, font, next_block, split_abstract,
):
    import pymupdf

    from extractors import extract

    pdf_dir, db, cfg, ingester = _zh_pipeline(tmp_path)
    path = pdf_dir / "abstracts.pdf"
    abstract_blocks = [(220, f"{heading}\n{abstract}", font)]
    if split_abstract:
        first, stop, rest = abstract.partition("。")
        abstract_blocks = [(220, heading, font), (250, first + stop, font), (300, rest, font)]
    with pymupdf.open() as doc:
        page = doc.new_page()
        for y, text, block_font in (
            (50, f"摘要\n{ZH_ABSTRACT}", "china-s"),
            *abstract_blocks,
            (390, next_block, "china-s"),
        ):
            page.insert_textbox((50, y, 545, y + 120), text, fontname=block_font, fontsize=8)
        doc.save(path)

    layout = extract(str(path), "plain", {"include_block_starts": True})
    assert layout.text == extract(str(path), "plain").text
    assert len(layout.block_starts) == len(abstract_blocks) + 2

    chunks = _approve_pdf(db, cfg, ingester)
    kept = "".join(text for text, approved in chunks if approved).replace("\n", "")
    rejected = "".join(text for text, approved in chunks if not approved).replace("\n", " ")
    body = "".join(next_block.splitlines())
    assert kept == "摘要" + ZH_ABSTRACT + body
    assert abstract.replace(" ", "") in rejected.replace(" ", "")


# -------------------------------------------------------------- chunk split


def test_chinese_split_uses_zh_segmenter_and_no_space_join():
    from translate_text import _detect_language, split_into_chunks

    text = (
        "本文研究人口流动。结果表明影响显著！第三句提出了新的机制？"
        "最后一句总结了全文的研究贡献和现实意义。"
    )
    assert _detect_language(text) == "zh"
    chunks = split_into_chunks(text, 20)
    assert len(chunks) > 1
    # Chinese sentences are packed without inserted spaces.
    assert "".join(chunks) == text
    assert not any("。 " in chunk or "！ " in chunk or "？ " in chunk for chunk in chunks)


def test_chinese_split_preserves_existing_whitespace():
    from translate_text import split_into_chunks

    source = (
        "本文采用标准测量方法。\n"
        "ASTM E8 describes the test. Apply ISO 6892 next."
        "最后比较两种方法的测量数据。"
    )
    chunks = split_into_chunks(source, 70)
    assert "".join(chunks) == source
    assert all(len(chunk) <= 70 for chunk in chunks)
    assert any("\n" in chunk for chunk in chunks)


def test_chinese_split_hard_slices_oversized_sentence():
    from translate_text import split_into_chunks

    sentence = "本" * 45 + "。" + "文" * 30
    chunks = split_into_chunks(sentence, 40)
    assert "".join(chunks) == sentence
    assert all(len(chunk) <= 40 for chunk in chunks)


def test_markdown_packing_gate_language_is_chinese_only():
    """The block-gate language override must not change ru/en Markdown packing."""
    from pdf_ingester import PdfIngesterWorker
    from translate_text import split_markdown_into_chunks

    base = {
        "math_protection": {"enabled": False},
        "approval": {
            "source_gate": {
                "config": os.path.join(REPO_ROOT, "preprocess_translations.yaml")
            }
        },
    }

    class _Stub:
        pass

    def gate_for(language):
        cfg = dict(base, source_language=language)
        block_gate, _ = PdfIngesterWorker._build_chunk_gates(_Stub(), cfg)
        return block_gate

    ru_md = (
        "При увеличении давления в камере происходит изменение фазового состава "
        "вещества. Результаты подтверждают теоретическую модель процесса.\n\n"
        "The results of the experiment show that the material expands as the "
        "temperature increases."
    )
    assert split_markdown_into_chunks(ru_md, 4000, block_gate=gate_for("ru")) == [ru_md]

    zh_md = (
        "本文研究了人口流动与城市化的关系。结果表明这一现象对经济发展具有显著影响。"
        "\n\n"
        "第二段进一步分析了区域劳动力结构的变化，并给出了相应的政策建议。"
    )
    assert split_markdown_into_chunks(zh_md, 4000, block_gate=gate_for("zh")) == [zh_md]


@pytest.mark.parametrize("heading", ["参考文献", "# 参考文献", "### 參考文獻： ###"])
def test_chinese_bibliography_heading_rejected_without_word_limit(heading):
    assert pp.word_count(heading) > 3
    assert source_gate_reason(heading, _zh_cfg(), math_protection_enabled=False) == (
        "reference_like"
    )
    assert pp.reject_references({"en": heading}, _zh_cfg()) == "reference_like"


def test_chinese_bibliography_entries_rejected():
    lines = [
        "[1]{gap}张伟. 电磁理论研究[J]. 物理学报, 2023, 72(10): 1-10.",
        "[2]{gap}李明. 材料结构分析[J]. 科学通报, 2022, 67(5): 2-12.",
        "[3]{gap}王芳. 城市发展模式[J]. 地理研究, 2021, 40(8): 3-13.",
    ]
    for gap in ("", " ", "\u3000"):
        text = "\n".join(line.format(gap=gap) for line in lines)
        assert source_gate_reason(text, _zh_cfg(), math_protection_enabled=False) == (
            "reference_like"
        ), gap
        assert pp.reject_references({"en": text}, _zh_cfg()) == "reference_like", gap

    # Without a publication-type marker, a year plus page range still counts,
    # including when the evidence wraps onto the entry's continuation line.
    page_only = [
        "[1]张伟. 材料科学基础. 2版. 北京: 高等教育出版社, 2019, 12-45.",
        "[2]李明. 结构分析方法. 北京: 科学出版社,\n2021, 33-51.",
        "[3]王芳. 区域发展模式. 上海: 同济大学出版社, 2020, 7-19.",
    ]
    text = "\n".join(page_only)
    assert source_gate_reason(text, _zh_cfg(), math_protection_enabled=False) == (
        "reference_like"
    )
    assert pp.reject_references({"en": text}, _zh_cfg()) == "reference_like"

    # Real GB/T 7714 type suffixes all count.
    for type_code in ("J", "M", "EB/OL", "J/OL", "DB"):
        text = "\n".join(
            f"[{n}]姓名{n}. 题名[{type_code}]. 期刊, 2023, 72(10): {n}-{n + 9}."
            for n in (1, 2, 3)
        )
        assert source_gate_reason(text, _zh_cfg(), math_protection_enabled=False) == (
            "reference_like"
        ), type_code
        assert (
            pp.reject_references({"en": text}, _zh_cfg()) == "reference_like"
        ), type_code

    # A type suffix with a publisher/journal or access field but no volume or
    # page range is still an entry (the type branch must carry these alone).
    no_volume = [
        "[1]张伟. 材料科学基础[M]. 北京: 科学出版社.",
        "[2]李明. 结构分析方法[D]. 北京: 清华大学.",
        "[3]王芳. 电磁理论研究[J]. 物理学报, 2020.",
        "[4]赵敏. 公开数据集[EB/OL]. [2020-05-01]. https://example.org/data.",
    ]
    text = "\n".join(no_volume)
    assert pp.reference_entry_count(text) == 4
    assert source_gate_reason(text, _zh_cfg(), math_protection_enabled=False) == (
        "reference_like"
    )
    assert pp.reject_references({"en": text}, _zh_cfg()) == "reference_like"


ZH_WRAPPED_CITATION_PROSE = (
    "近年来科研人员通过多种实验方法研究材料结构与性能之间的关系，已有研究\n"
    "[1]表明温度变化会显著影响测量结果。新发布的测量规范对环境作出明确要求，后续实验\n"
    "[2]验证了这一结论并提出新的估算方法。这些改进减少了操作的随机误差，近期工作\n"
    "[3]扩展了其适用范围，进一步提高了数据分析的准确性。"
)


def test_chinese_prose_with_citations_not_treated_as_references():
    cfg = _zh_cfg()
    inline = "已有研究[1]表明该方法有效，参考文献[2]也支持这一结论，并在[3]中进一步验证。"
    spaced = "已有研究 [1] 表明该方法有效，后续实验 [2] 验证了这一结论，近期工作 [3] 扩展了其适用范围。"
    line_broken = (
        "已有研究\n[1]\n表明该方法有效，后续实验\n[2]\n验证了这一结论，"
        "近期工作\n[3]\n扩展了其适用范围。"
    )
    heading_sentence = "参考文献[1]指出该方法在高温下不稳定，需要进一步验证其适用范围。"
    wrapped = ZH_WRAPPED_CITATION_PROSE
    wrapped_spaced = wrapped.replace("]", "] ")
    for text in (inline, spaced, line_broken, heading_sentence, wrapped, wrapped_spaced):
        assert source_gate_reason(text, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": text}, cfg) is None


def test_wrapped_citation_prose_survives_pdf_ingest(tmp_path):
    """PDF line wrapping before a marker must not turn prose into a bibliography."""
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "wrapped.pdf", ZH_WRAPPED_CITATION_PROSE, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": chunk}, cfg) is None


def test_fullwidth_chinese_bibliography_rejected_at_gate_and_postprocess():
    text = "\n".join(
        f"［{n}］姓名{n}. 题名[J]. 期刊, 2023, 72({n}): {n}-{n + 9}."
        for n in (1, 2, 3)
    )
    assert source_gate_reason(text, _zh_cfg(), math_protection_enabled=False) == (
        "reference_like"
    )
    assert pp.reject_references({"en": text}, _zh_cfg()) == "reference_like"
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 0
    assert reasons.get("reference_like") == 1


def test_split_year_bibliography_rejected_at_gate_and_postprocess():
    """PDF wraps year and volume onto separate lines; the whole entry is evidence."""
    text = (
        "[1]张伟, 王明. 关于脉冲电磁场在多层介质中传播问题的实验研究. 物理学报, 2023,\n"
        "72(10): 405-419.\n"
        "[2]李明, 周楠. 金属材料内部微观结构变化对断裂韧性的影响分析. 科学通报, 2022,\n"
        "67(5): 512-524.\n"
        "[3]王芳, 郑华. 城市交通网络对区域人口分布和经济活动的影响研究. 地理研究, 2021,\n"
        "40(8): 963-976."
    )
    assert pp.reference_entry_count(text) == 3
    assert source_gate_reason(text, _zh_cfg(), math_protection_enabled=False) == (
        "reference_like"
    )
    assert pp.reject_references({"en": text}, _zh_cfg()) == "reference_like"
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 0
    assert reasons.get("reference_like") == 1


def test_entry_evidence_does_not_cross_an_entry_boundary():
    text = (
        "[1]张伟. 题名. 期刊,\n"
        "[2]李明. 题名. 期刊,\n"
        "[3]王芳. 题名. 期刊,\n"
        "2023, 72(10): 405-419."
    )
    # Only the last entry inherits the year fields; the first two must not.
    assert pp.reference_entry_count(text) == 1


ZH_MATRIX_CITATION_PROSE = (
    "为了比较三种离散算法的误差传播特征，我们依据不同的离散格式构造计算模型。已有研究\n"
    "[1]通过系数矩阵[XYZ]确定了稳定条件，并利用边界条件推导出收敛速度。后续工作\n"
    "[2]借助状态矩阵[PQR]验证了这些条件在非均匀网格上的适用性。近期文献\n"
    "[3]利用传递矩阵[ABC]研究模型误差的累积过程，并讨论步长变化对结果的影响。"
)

ZH_SENTENCE_MATRIX_PROSE = (
    "当结构受到周期激励时，需要区分三个矩阵在动力方程中的作用。已有研究\n"
    "[1]提出的等效模型将阻尼项记为矩阵[C]。集中质量的计算可以参考文献\n"
    "[2]提出的离散化方案，质量项记为矩阵[M]。关于坐标约束的处理，后续工作\n"
    "[3]给出了局部坐标系的旋转矩阵[R]。这些矩阵共同决定了系统的响应特征。"
)

ZH_DECIMAL_MATRIX_PROSE = (
    "研究人员需要考察阻尼、质量和坐标转换三个矩阵对结构响应的影响. 可以参考文献\n"
    "[1]给出的模型，比例系数取0.15，并将阻尼项写成矩阵[C]. 这个矩阵随频率变化. 质量离散沿用文献\n"
    "[2]提出的方案，计算步长取0.02秒，质量项写成矩阵[M]. 计算后还需要检查收敛性. 最后参照文献\n"
    "[3]给出的参数，转角设为0.5弧度，坐标变换写成矩阵[R]. 这个矩阵应满足正交条件."
)

ZH_COLON_LABEL_MATRIX_PROSE = (
    "为评估边界条件对模态的影响，我们比较了三种结构模型。已有研究\n"
    "[1]给出了基础模型。阻尼项写成矩阵[C]。需要注意：该矩阵不满足对称性，后续研究\n"
    "[2]采用了离散质量。质量项写成矩阵[M]。特别说明：计算时忽略较小的非对角项。近期工作\n"
    "[3]加入了坐标变换。旋转项写成矩阵[R]。实验结果：三个矩阵在试验范围内均表现稳定。"
)

ZH_NEWSPAPER_BIBLIOGRAPHY = (
    "[1]张伟. 优化城市公共交通网络提升通勤效率[N]. 人民日报, 2021-03-15(08).\n"
    "[2]赵敏. 科学规划助力可持续城市交通体系建设[N]. 光明日报, 2022-06-21(05).\n"
    "[3]王芳. 区域交通一体化促进产业资源合理配置[N]. 经济日报, 2023-09-27(07)."
)
# PDF extraction can wrap inside the date; entry joining inserts a space.
ZH_WRAPPED_NEWSPAPER_BIBLIOGRAPHY = ZH_NEWSPAPER_BIBLIOGRAPHY.replace(
    "-03-", "-\n03-"
).replace("-06-", "-\n06-").replace("-09-", "-\n09-")

ZH_EXPERIMENT_DATE_PROSE = (
    "为了复现结构动力学实验，我们汇总了三组公开数据及其采集过程。已有研究\n"
    "[1]公布了第一组校准数据。阻尼项写为矩阵[C]。第一组样品在2021-03-15测量，后续研究\n"
    "[2]公布了第二组校准数据。质量项写为矩阵[M]。第二组样品在2022-06-21测量，近期工作\n"
    "[3]补充了第三组校准数据。旋转项写为矩阵[R]。第三组样品在2023-09-27测量，结果具有良好重复性。"
)

ZH_ORG_WORD_PROSE = (
    "为了评估教学实验的重复性，研究小组整理了三份结构动力学报告。早期工作\n"
    "[1]给出了第一套方案。阻尼项写成矩阵[C]。实验对象：大学生志愿者参加了第一轮测量，后续研究\n"
    "[2]调整了边界条件。质量项写成矩阵[M]。数据来源：研究院的公开试验记录用于比对，近期工作\n"
    "[3]增加了外部测试。旋转项写成矩阵[R]。协作单位：学院的实验人员按照同一流程完成校准。"
)

ZH_LONG_JOURNAL_BIBLIOGRAPHY = (
    "[1]张伟, 李明. 针对高频载荷工况的非线性壳体有限元时域误差估计方法及试验结果对比[J]. "
    "Proceedings of the Institution of Mechanical Engineers, Part C: Journal of Mechanical "
    "Engineering Science, 2024.\n"
    "[2]赵敏. 非线性有限元离散模型的时域求解方法研究[J]. 工程力学, 2023, 40(10): 2-12.\n"
    "[3]王芳. 高速列车车体结构振动响应的试验分析[J]. 振动与冲击, 2022, 41(18): 121-131."
)

ZH_TRADITIONAL_BIBLIOGRAPHY = (
    "[1]張偉, 王明. 城市交通網絡的設計與通勤效率研究[M]. 香港: 三聯書店, 2003年。\n"
    "[2]趙敏, 王強. 都市軌道交通中的結構振動建模與控制[M]. 臺北: 五南圖書出版, 2017年。\n"
    "[3]王芳, 孫磊. 區域人口流動與公共交通資源配置研究[M]. 臺北: 三民書局, 2018年。"
)

ZH_MEASUREMENT_DATE_PROSE = (
    "为了复现结构动力学实验，我们汇总了三组公开数据及其采集过程。已有研究\n"
    "[1]建立了状态模型。阻尼项写为矩阵[C]。为记录误差，2021年3月15日完成第一组试验，后续研究\n"
    "[2]调整了边界条件。质量项写为矩阵[M]。为验证重复性，2022年6月21日完成第二组试验，近期工作\n"
    "[3]补充了第三组数据。旋转项写为矩阵[R]。在相同条件下，2023年9月27日完成第三组试验。"
)

ZH_PUBLISHING_VERB_PROSE = (
    "为了比较三份实验报告采用的符号，我们对照了各版本的模型和配套资料。早期工作\n"
    "[1]给出了校准模型。阻尼项写为矩阵[C]。教材说明：相关内容尚未正式出版。后续研究\n"
    "[2]提出了离散方案。质量项写为矩阵[M]。版本说明：修订手册已在去年出版。近期工作\n"
    "[3]改进了转换算法。旋转项写为矩阵[R]。资料说明：补充说明将于明年正式出版。"
)

ZH_NEWSPAPER_FULL_STOP_BIBLIOGRAPHY = (
    "[1]张伟. 优化城市公共交通网络提升通勤效率[N]. 人民日报。2021-03-15(08).\n"
    "[2]赵敏. 科学规划助力可持续城市交通体系建设[N]. 光明日报。2022-06-21(05).\n"
    "[3]王芳. 区域交通一体化促进产业资源合理配置[N]. 经济日报。2023-09-27(07)."
)

ZH_NEWSPAPER_CHINESE_DATE_BIBLIOGRAPHY = (
    "[1]张伟. 优化城市公共交通网络提升通勤效率[N]. 人民日报, 2021年3月15日(08).\n"
    "[2]赵敏. 科学规划助力可持续城市交通体系建设[N]. 光明日报, 2022年6月21日(05).\n"
    "[3]王芳. 区域交通一体化促进产业资源合理配置[N]. 经济日报, 2023年9月27日(07)."
)

# Round 10: a full stop before a date can end a prose sentence.
ZH_FULL_STOP_DATE_PROSE = (
    "为了复现实验，我们核对了三份论文的模型参数和记录。早期研究\n"
    "[1]建立了校准模型。阻尼项写为矩阵[C]。第一组试验在恒温环境下进行。2021-03-15完成了重复测量，后续研究\n"
    "[2]更新了网格配置。质量项写为矩阵[M]。第二组试验采用相同流程。2022-06-21核对了记录，近期工作\n"
    "[3]分析了坐标变换。旋转项写为矩阵[R]。第三组数据与模型预测一致。2023-09-27公开了原始记录。"
)

# Round 10: 出版 as a verb followed by a later event date is not a publisher
# field; the year it accepts is the prefix of that event date.
ZH_PUBLISHER_FIELD_PROSE = (
    "为了比较三份实验报告采用的符号，我们对照了各版本的模型和配套资料。早期工作\n"
    "[1]给出了校准模型。阻尼项写为矩阵[C]。发行说明：原版手册尚未正式出版，2021年3月15日发布了预告，后续研究\n"
    "[2]提出了离散方案。质量项写为矩阵[M]。版本说明：配套教材已经正式出版，2022年6月21日补充了勘误，近期工作\n"
    "[3]改进了转换算法。旋转项写为矩阵[R]。文档说明：该报告将由项目组出版，2023年9月27日公布了目录。"
)

# Round 11: [N] is the unit for newtons in this engineering prose.
ZH_NEWTON_UNIT_DATE_PROSE = (
    "为了比较轨道车辆的动力性能，我们重新核对了三份研究的力学模型。已有研究\n"
    "[1]建立了校准模型。输出变量为作用力[N]。第一组试验在恒温环境下进行。2021-03-15完成了重复测量，后续研究\n"
    "[2]更新了网格配置。图中纵轴表示纵向载荷[N]。第二组试验采用相同流程。2022-06-21核对了记录，近期工作\n"
    "[3]分析了支座受力。仿真直接输出支座反力[N]。第三组结果与模型预测一致。2023-09-27公开了原始数据。"
)

# Round 11: online-first journal entry (journal name, full date, DOI).
ZH_ONLINE_FIRST_JOURNAL_BIBLIOGRAPHY = (
    "[1]张伟, 李明. 基于多源观测数据融合的桥梁结构状态识别方法[J/OL]. 工程力学, "
    "2024-09-12. DOI: 10.6052/j.issn.1000-4750.2024.09.012.\n"
    "[2]赵敏. 非线性有限元离散模型的时域求解方法研究[J]. 工程力学, 2023, 40(10): 2-12.\n"
    "[3]王芳. 高速列车车体结构振动响应的试验分析[J]. 振动与冲击, 2022, 41(18): 121-131."
)

# Round 11: a Latin-script masthead in an otherwise Chinese entry.
ZH_LATIN_NEWSPAPER_BIBLIOGRAPHY = (
    "[1]艾米·哈蒙. 优化城市公共交通网络提升通勤效率[N]. The New York Times, 2021-03-15(08).\n"
    "[2]赵敏. 科学规划助力可持续城市交通体系建设[N]. 光明日报, 2022-06-21(05).\n"
    "[3]王芳. 区域交通一体化促进产业资源合理配置[N]. 经济日报, 2023-09-27(07)."
)

# Round 12: a Latin experiment label before a date is not a masthead.
ZH_LATIN_LABEL_DATE_PROSE = (
    "为了比较轨道车辆的动力性能，我们重新核对了三份研究的力学模型。已有研究\n"
    "[1]建立了校准模型。输出变量为作用力[N]。Load case A, 2021-03-15完成了重复测量，后续研究\n"
    "[2]更新了网格配置。图中纵轴表示纵向载荷[N]。Load case B, 2022-06-21核对了记录，近期工作\n"
    "[3]分析了支座受力。仿真直接输出支座反力[N]。Load case C, 2023-09-27公开了原始数据。"
)

# Round 12: a DOI before the joule unit [J] must not corroborate a later field.
ZH_DOI_BEFORE_JOULE_PROSE = (
    "关于支座系统的能量耗散，早期研究\n"
    "[33]建立了校准模型。原始数据编号见 DOI: 10.5281/zenodo.11111111，"
    "测得的能量单位为焦耳[J]。第一组试验，2024-09-12完成了能量校准，并记录了误差。\n"
    "[1]赵敏. 非线性有限元离散模型的时域求解方法研究[J]. 工程力学, 2023, 40(10): 2-12.\n"
    "[2]王芳. 高速列车车体结构振动响应的试验分析[J]. 振动与冲击, 2022, 41(18): 121-131."
)

# Round 12: abbreviated journal masthead with a period.
ZH_ABBREVIATED_JOURNAL_BIBLIOGRAPHY = (
    "[1]张伟, 李明. 基于多源观测数据融合的桥梁结构状态识别方法[J/OL]. J. Bridge Eng., "
    "2024-09-12. DOI: 10.1061/JBENF2.BEENG-6188.\n"
    "[2]赵敏. 非线性有限元离散模型的时域求解方法研究[J]. 工程力学, 2023, 40(10): 2-12.\n"
    "[3]王芳. 高速列车车体结构振动响应的试验分析[J]. 振动与冲击, 2022, 41(18): 121-131."
)

# Round 13: a lab date label after a [N] unit is not a newspaper masthead
# when the sentence keeps running past the date.
ZH_LAB_DATE_LABEL_PROSE = (
    "为了追溯载荷测量的配置与记录，本文核对了三份早期实验报告。前人工作\n"
    "[1]建立了校准模型。输出变量为作用力[N]。校准日期，2021-03-15。第一组试验在恒温环境下进行，后续研究\n"
    "[2]更新了网格配置。图中纵轴表示纵向载荷[N]。复测日期，2022年6月21日。第二组试验采用相同流程，近期工作\n"
    "[3]分析了支座受力。仿真直接输出支座反力[N]。归档日期，2023-09-27。第三组试验使用同一组标样。"
)

# Round 13: the journal field must not cross a sentence boundary into an
# unrelated data DOI; only the two real [1]/[2] entries count.
ZH_JOURNAL_CROSS_SENTENCE_PROSE = (
    "为比较隔振装置的能量损失，我们采用已有研究的试验方法。文献\n"
    "[33]建立了校准模型。纵轴表示能量[J]。 Preload remained constant. "
    "Load case A, 2024-09-12. 原始波形已另行公开，数据编号为 DOI: 10.5281/zenodo.11111111。\n"
    "[1]赵敏. 非线性有限元离散模型的时域求解方法研究[J]. 工程力学, 2023, 40(10): 2-12.\n"
    "[2]王芳. 高速列车车体结构振动响应的试验分析[J]. 振动与冲击, 2022, 41(18): 121-131。"
)

# Round 13: lettered and 第…版 newspaper editions.
ZH_LETTERED_EDITION_BIBLIOGRAPHY = (
    "[1]张伟. 优化城市公共交通网络提升通勤效率[N]. 新京报, 2021-03-15(A08).\n"
    "[2]赵敏. 科学规划助力可持续城市交通体系建设[N]. 光明日报, 2022年6月21日(05).\n"
    "[3]王芳. 区域交通一体化促进产业资源合理配置[N]. 经济日报, 2023-09-27(07)."
)

# Round 13: a comma after the date introduces the attached DOI.
ZH_JOURNAL_COMMA_DOI_BIBLIOGRAPHY = (
    "[1]张伟, 李明. 基于多源观测数据融合的桥梁结构状态识别方法[J/OL]. 工程力学, "
    "2024-09-12, DOI: 10.6052/j.issn.1000-4750.2024.09.012.\n"
    "[2]赵敏. 非线性有限元离散模型的时域求解方法研究[J]. 工程力学, 2023, 40(10): 2-12.\n"
    "[3]王芳. 高速列车车体结构振动响应的试验分析[J]. 振动与冲击, 2022, 41(18): 121-131."
)

# Round 14: an English sentence period after a lowercase word must not read as
# a journal abbreviation and swallow the next clause up to the data DOI.
ZH_JOURNAL_SENTENCE_PERIOD_PROSE = (
    "为比较隔振装置的能量损失，我们采用已有研究的试验方法。文献\n"
    "[33]建立了校准模型。纵轴表示能量[J]。 Preload remained constant. "
    "Load case A, 2024-09-12, DOI: 10.5281/zenodo.11111111。\n"
    "[1]赵敏. 非线性有限元离散模型的时域求解方法研究[J]. 工程力学, 2023, 40(10): 2-12.\n"
    "[2]王芳. 高速列车车体结构振动响应的试验分析[J]. 振动与冲击, 2022, 41(18): 121-131。"
)

# Round 14: real journal titles carry punctuation (a colon, an internal comma,
# or a standalone "&") that the name grammar must accept.
ZH_PUNCTUATED_JOURNAL_NAMES = (
    "Transportation Research Part C: Emerging Technologies",
    "Earth, Planets and Space",
    "Materials & Design",
)
ZH_PUNCTUATED_JOURNAL_BIBLIOGRAPHY = (
    "[1]张伟, 李明. 基于多源观测数据融合的桥梁结构状态识别方法[J/OL]. {name}, "
    "2024-09-12. DOI: 10.6052/j.issn.1000-4750.2024.09.012.\n"
    "[2]赵敏. 非线性有限元离散模型的时域求解方法研究[J]. 工程力学, 2023, 40(10): 2-12.\n"
    "[3]王芳. 高速列车车体结构振动响应的试验分析[J]. 振动与冲击, 2022, 41(18): 121-131."
)

# Round 14: a newspaper entry may end in structured trailing metadata: an
# attached www. URL or a language note after the date/edition field.
ZH_ONLINE_NEWSPAPER_URL_BIBLIOGRAPHY = (
    "[1]张伟. 优化城市公共交通网络提升通勤效率[N/OL]. 新京报, 2021-03-15(08). "
    "www.bjnews.com.cn/detail/1615770000.html.\n"
    "[2]赵敏. 科学规划助力可持续城市交通体系建设[N]. 光明日报, 2022年6月21日(05).\n"
    "[3]王芳. 区域交通一体化促进产业资源合理配置[N]. 经济日报, 2023-09-27(07)."
)
ZH_ONLINE_NEWSPAPER_LANGUAGE_NOTE_BIBLIOGRAPHY = (
    "[1]张伟. 优化城市公共交通网络提升通勤效率[N]. 新京报, 2021-03-15(08). (in Chinese).\n"
    "[2]赵敏. 科学规划助力可持续城市交通体系建设[N]. 光明日报, 2022年6月21日(05).\n"
    "[3]王芳. 区域交通一体化促进产业资源合理配置[N]. 经济日报, 2023-09-27(07)."
)

# Round 15: an acronym or month ending a sentence is not a journal
# abbreviation, even when a colon appears in the following clause.
ZH_JOURNAL_SENTENCE_ACRONYM_PROSE = (
    "为比较隔振装置的能量损失，我们采用已有研究的试验方法。文献\n"
    "[33]建立了校准模型。纵轴表示能量[J]。 We used FEM. "
    "Dataset A: Static Loading, 2024-09-12, DOI: 10.5281/zenodo.11111111。\n"
    "[1]赵敏. 非线性有限元离散模型的时域求解方法研究[J]. 工程力学, 2023, 40(10): 2-12.\n"
    "[2]王芳. 高速列车车体结构振动响应的试验分析[J]. 振动与冲击, 2022, 41(18): 121-131。"
)
ZH_JOURNAL_SENTENCE_MONTH_PROSE = (
    "为比较隔振装置的能量损失，我们采用已有研究的试验方法。文献\n"
    "[33]建立了校准模型。纵轴表示能量[J]。 Tests began in May. "
    "Load case A, 2024-09-12, DOI: 10.5281/zenodo.11111111。\n"
    "[1]赵敏. 非线性有限元离散模型的时域求解方法研究[J]. 工程力学, 2023, 40(10): 2-12.\n"
    "[2]王芳. 高速列车车体结构振动响应的试验分析[J]. 振动与冲击, 2022, 41(18): 121-131。"
)

# Round 15: a parenthesized lab note is prose, not newspaper language metadata.
ZH_PARENTHESIZED_LAB_NOTE_PROSE = (
    "为比较不同平台的测量误差，我们复核了早期研究的方法。文献\n"
    "[33]建立了校准模型。输出变量为作用力[N]。校准日期，2021-03-15。"
    "（首轮样件仅用于验证平台稳定性）。\n"
    "[1]赵敏. 非线性有限元离散模型的时域求解方法研究[J]. 工程力学, 2023, 40(10): 2-12.\n"
    "[2]王芳. 高速列车车体结构振动响应的试验分析[J]. 振动与冲击, 2022, 41(18): 121-131。"
)

# Round 15: common journal abbreviations longer than five letters.
ZH_LONG_JOURNAL_ABBREVIATIONS = (
    ("J. Comput. Phys.", "10.1016/j.jcp.2024.113362."),
    ("J. Geophys. Res.", "10.1029/2024JB000000."),
)
ZH_LONG_ABBREVIATED_JOURNAL_BIBLIOGRAPHY = (
    "[1]张伟, 李明. 基于多源观测数据融合的桥梁结构状态识别方法[J/OL]. {name}, "
    "2024-09-12. DOI: {doi}\n"
    "[2]赵敏. 非线性有限元离散模型的时域求解方法研究[J]. 工程力学, 2023, 40(10): 2-12.\n"
    "[3]王芳. 高速列车车体结构振动响应的试验分析[J]. 振动与冲击, 2022, 41(18): 121-131."
)

# Round 15: a URL and a language note may trail the newspaper field together,
# in either order.
ZH_ONLINE_NEWSPAPER_URL_WITH_NOTE_BIBLIOGRAPHY = (
    "[1]张伟. 优化城市公共交通网络提升通勤效率[N/OL]. 新京报, 2021-03-15(08). "
    "www.bjnews.com.cn/detail/1615770000.html. (in Chinese).\n"
    "[2]赵敏. 科学规划助力可持续城市交通体系建设[N]. 光明日报, 2022年6月21日(05).\n"
    "[3]王芳. 区域交通一体化促进产业资源合理配置[N]. 经济日报, 2023-09-27(07)."
)

ZH_ASCII_BIBLIOGRAPHY = (
    "[1]张伟, 李聪. 结构动力分析基础与工程案例[M]. 北京: 科学出版社, 2019.\n"
    "[2]王丽. 有限元离散模型的时域求解方法研究[D]. 南京: 东南大学, 2022.\n"
    "[3]赵敏. 集中参数振动系统的建模与误差分析[M]. 上海: 同济大学出版社, 2018."
)
ZH_IDEOGRAPHIC_BIBLIOGRAPHY = ZH_ASCII_BIBLIOGRAPHY.replace(".", "。")


@pytest.mark.parametrize(
    ("backend", "max_chars"),
    [("plain", 2000), ("pymupdf4llm", 2000), ("pymupdf4llm", 80)],
)
def test_bibliography_pdf_rejected_with_plain_and_markdown_extraction(tmp_path, backend, max_chars):
    import pymupdf

    from chunk_cache import cache_path, load_chunk_texts
    from extractors import extract
    from models import Chunk, Document
    from reapprove_rejected_chunks import find_candidates
    from worker_approver import ApproverWorker

    pdf_dir, db, cfg, ingester = _zh_pipeline(tmp_path, backend, max_chars)
    path = pdf_dir / "references.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((50, 68), "参考文献", fontsize=15, fontname="china-s")
        for y, entry in zip((95, 117, 139), ZH_ASCII_BIBLIOGRAPHY.splitlines()):
            page.insert_text((50, y), entry, fontsize=10, fontname="china-s")
        doc.save(path)

    text = extract(str(path), backend).text.strip()
    assert pp.reference_entry_count(text) == 3
    assert ingester.ingest_new_pdfs(executor=_InlineExecutor()) == 1
    with db.get_session() as session:
        doc_id = session.query(Document).one().id
    chunks = load_chunk_texts(cache_path(cfg["chunks_dir"], doc_id))[str(doc_id)]
    assert "".join(chunks) == text
    assert all(len(chunk) <= max_chars for chunk in chunks)
    assert (len(chunks) == 1) is (len(text) <= max_chars)
    approver = ApproverWorker(db, cfg)
    assert approver.approve_pending_chunks() == len(chunks)
    with db.get_session() as session:
        assert all(chunk.approved is False for chunk in session.query(Chunk))

    if len(chunks) > 1:
        gate_cfg = _zh_cfg()
        assert any(source_gate_reason(chunk, gate_cfg) is None for chunk in chunks)
        candidates, counts, _ = find_candidates(db, cfg["chunks_dir"], gate_cfg)
        assert not candidates
        assert counts == {"reference_like": len(chunks)}

        gate_cfg["filters"]["reference_filter"]["min_reference_entries"] = 4
        candidates, _, _ = find_candidates(db, cfg["chunks_dir"], gate_cfg)
        assert candidates


def test_markdown_packing_isolates_bibliography_between_prose_blocks(tmp_path):
    max_chars = 80
    _, _, _, ingester = _zh_pipeline(tmp_path, "pymupdf4llm", max_chars)
    first, _, last = ZH_ASCII_BIBLIOGRAPHY.splitlines()
    english_entry = "[2] Zhang L. Finite element methods[J]. Comput. Phys., 2022, 42(3): 11–18."
    references = "\n\n".join(["# 参考文献", first, english_entry, last])
    md = f"{ZH_PROSE}\n\n{references}\n\n{ZH_PROSE}"

    assert source_gate_reason(references, _zh_cfg()) == "reference_like"
    chunks, [(start, stop)] = ingester._split_markdown(md)

    assert chunks[:start] == chunks[stop:] == [ZH_PROSE]
    assert "".join(chunks[start:stop]) == references
    assert all(len(chunk) <= max_chars for chunk in chunks)


@pytest.mark.parametrize("backend", ["plain", "pymupdf4llm"])
@pytest.mark.parametrize(
    "header", ["", "工程力学与材料性能研究", "工程力学与材料性能研究 第12卷 47"],
    ids=["no-header", "running-title", "volume-and-page"],
)
def test_bibliography_continues_across_pdf_pages(tmp_path, backend, header):
    import pymupdf

    from extractors import extract

    pdf_dir, db, cfg, ingester = _zh_pipeline(tmp_path, backend, max_chars=80 if header else 2000)
    path = pdf_dir / "multipage.pdf"
    first, second, last = ZH_ASCII_BIBLIOGRAPHY.splitlines()
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_textbox((50, 50, 545, 125), ZH_ABSTRACT, fontsize=8, fontname="china-s")
        page.insert_text((50, 145), "参考文献", fontsize=15, fontname="china-s")
        page.insert_text((50, 170), first, fontsize=10, fontname="china-s")
        page.insert_text((50, 192), second, fontsize=10, fontname="china-s")
        page = doc.new_page()
        if header:
            page.insert_text((50, 50), header, fontsize=10, fontname="china-s")
        page.insert_text((50, 88), last, fontsize=10, fontname="china-s")
        doc.save(path)

    extracted = extract(str(path), backend)
    assert pp.reference_entry_count(extracted.text) == 3
    if header:
        # The same title within a page is not enough to join two entry runs.
        assert not pp.reference_sections(extracted.text, _zh_cfg(), page_starts=(0,))
    if "第" in header:
        same_page = f"参考文献\n{first}\n{second}\n{header}\n{last}"
        assert not pp.reference_sections(same_page, _zh_cfg(), page_starts=(0,))
        nonconsecutive = extracted.text.replace("[3]", "[7]", 1)
        assert not pp.reference_sections(nonconsecutive, _zh_cfg(), page_starts=extracted.page_starts)
    chunks = _approve_pdf(db, cfg, ingester)
    kept = "".join(text for text, approved in chunks if approved)
    rejected = "".join(text for text, approved in chunks if not approved)
    assert kept.replace("\n", "") == ZH_ABSTRACT
    assert all(entry in rejected for entry in (first, second, last))
    assert all(len(text) <= cfg["max_chars"] for text, _ in chunks)


@pytest.mark.parametrize("backend", ["plain", "pymupdf4llm"])
@pytest.mark.parametrize("separator", [" ", "：", ""], ids=["space", "colon", "no-space"])
def test_bibliography_ends_before_tight_appendix_heading(tmp_path, backend, separator):
    import pymupdf

    from extractors import extract

    pdf_dir, db, cfg, ingester = _zh_pipeline(tmp_path, backend)
    path = pdf_dir / "appendix.pdf"
    first, second, last = ZH_ASCII_BIBLIOGRAPHY.splitlines()
    wrapped = first.replace("[M]. ", "[M].\n", 1)
    appendix = (
        f"附录A{separator}原始数据说明\n"
        "本文根据公开资料补充了县级样本的测量记录。每组试验记录均包含采集地点和测量条件。"
    )
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_textbox((50, 50, 545, 125), ZH_ABSTRACT, fontsize=8, fontname="china-s")
        page.insert_text((50, 145), "参考文献", fontsize=15, fontname="china-s")
        assert page.insert_textbox((50, 170, 545, 220), wrapped, fontsize=10, fontname="china-s") >= 0
        page.insert_text((50, 240), second, fontsize=10, fontname="china-s")
        page.insert_textbox((50, 262, 545, 360), f"{last}\n{appendix}", fontsize=10, fontname="china-s")
        doc.save(path)

    text = extract(str(path), backend).text
    assert f"{last}\n{appendix}" in text and wrapped in text
    chunks = _approve_pdf(db, cfg, ingester)
    kept = "\n".join(text for text, approved in chunks if approved)
    rejected = "\n".join(text for text, approved in chunks if not approved)
    assert ZH_ABSTRACT in kept.replace("\n", "") and appendix in kept
    assert all(entry in rejected for entry in (wrapped, second, last))
    assert "附录A" not in rejected


def test_tight_appendix_title_inside_wrapped_citation_preserves_entry():
    wrapped = ZH_ASCII_BIBLIOGRAPHY.replace("[M]. ", "\n附录B样本测量说明\n[M].\n", 1)
    assert pp.reference_sections(wrapped, _zh_cfg()) == [(0, len(wrapped))]


def test_regate_uses_current_reference_threshold_with_empty_split_sections(tmp_path):
    import pymupdf
    import yaml

    from chunk_cache import cache_path, load_chunk_cache
    from models import Document
    from regate_approved_chunks import find_rejects, unapprove

    gate_cfg = _zh_cfg()
    gate_cfg["filters"]["reference_filter"]["min_reference_entries"] = 4
    gate_path = tmp_path / "gate.yaml"
    gate_path.write_text(yaml.safe_dump(gate_cfg), encoding="utf-8")
    pdf_dir, db, cfg, ingester = _zh_pipeline(tmp_path, gate_path=gate_path)
    first, second, last = ZH_ASCII_BIBLIOGRAPHY.splitlines()
    body = ZH_ABSTRACT + ZH_PROSE + "实地调查结果与历史记录一致。"
    with pymupdf.open() as doc:
        for text in (body, f"参考文献\n{first}\n{second}", last):
            doc.new_page().insert_textbox((50, 50, 545, 200), text, fontsize=8, fontname="china-s")
        doc.save(pdf_dir / "new-threshold.pdf")

    assert [approved for _, approved in _approve_pdf(db, cfg, ingester)] == [True, True, True]
    with db.get_session() as session:
        doc_id = session.query(Document).one().id
    cached = load_chunk_cache(cache_path(cfg["chunks_dir"], doc_id))[str(doc_id)]
    assert cached.split_sections == ()
    assert find_rejects(db, cfg["chunks_dir"], gate_cfg)[0] == []

    gate_cfg["filters"]["reference_filter"]["min_reference_entries"] = 3
    rejected, counts, _ = find_rejects(db, cfg["chunks_dir"], gate_cfg)
    assert counts == {"passes_current_gate": 1, "reference_like": 2}
    assert unapprove(db, rejected) == 2
    assert _translate_approved_zh(db, cfg, lambda _: FA_PROSE) == FA_PROSE
    with (tmp_path / "clean.csv").open(encoding="utf-8-sig", newline="") as file:
        [row] = list(csv.DictReader(file))
    assert row["en"].replace("\n", "") == pp.normalize_text(body, gate_cfg)


def test_gate_recovers_uncovered_references_on_both_sides_of_recorded_sections(tmp_path):
    from chunk_cache import cache_path
    from source_gate import load_gate_chunks

    first, second, last = ZH_ASCII_BIBLIOGRAPHY.splitlines()
    references = [f"参考文献\n{first}\n{second}", last]
    texts = [*references, "要旨\n" + JA_ABSTRACT[:40], JA_ABSTRACT[40:], *references]
    with open(cache_path(tmp_path, 1), "w", encoding="utf-8") as file:
        json.dump({"corpus_id": "1", "chunks": texts, "split_sections": [[2, 4]]}, file, ensure_ascii=False)

    assert load_gate_chunks(tmp_path, 1, _zh_cfg()) == (
        texts,
        {0: "reference_like", 1: "reference_like", 2: "non_english_language",
         3: "non_english_language", 4: "reference_like", 5: "reference_like"},
    )


@pytest.mark.parametrize("mixed", [False, True], ids=["isolated-references", "legacy-mixed-with-prose"])
def test_regate_finds_reference_fragments_in_legacy_markdown_cache(tmp_path, mixed):
    from chunk_cache import cache_path
    from models import Chunk, ChunkStatus, Document
    from reapprove_rejected_chunks import find_candidates
    from regate_approved_chunks import find_rejects, unapprove
    from worker_approver import ApproverWorker

    _, db, cfg, _ = _zh_pipeline(tmp_path, "pymupdf4llm")
    first, second, last = ZH_ASCII_BIBLIOGRAPHY.splitlines()
    # Cache written by the old Markdown packer, with no section metadata.
    texts = [f"# 参考文献\n\n{first}\n\n{second}", last, ZH_ABSTRACT]
    if mixed:
        texts[0] = f"{ZH_PROSE}\n\n{texts[0]}"
    gate_cfg = _zh_cfg()
    assert all(source_gate_reason(text, gate_cfg) is None for text in texts)
    with db.get_session() as session:
        doc = Document(rel_path="Education/legacy.pdf", sha256="legacy", domain="Education")
        session.add(doc)
        session.flush()
        with open(cache_path(cfg["chunks_dir"], doc.id), "w", encoding="utf-8") as file:
            json.dump({"corpus_id": str(doc.id), "chunks": texts}, file, ensure_ascii=False)
        rows = [
            Chunk(document_id=doc.id, chunk_idx=i, domain=doc.domain, status=ChunkStatus.PENDING, approved=True)
            for i in range(len(texts))
        ]
        session.add_all(rows)
        session.flush()
        ids = [row.id for row in rows]
        session.commit()

    rejected, counts, _ = find_rejects(db, cfg["chunks_dir"], gate_cfg)
    assert rejected == (ids[1:2] if mixed else ids[:2])
    assert counts == {"reference_like": len(rejected), "passes_current_gate": len(ids) - len(rejected)}

    if mixed:
        with db.get_session() as session:
            session.query(Chunk).update({Chunk.approved: None})
            session.commit()
        assert ApproverWorker(db, cfg).approve_pending_chunks() == len(texts)
    else:
        assert unapprove(db, rejected) == len(rejected)

    with db.get_session() as session:
        assert [chunk.approved for chunk in session.query(Chunk).order_by(Chunk.chunk_idx)] == [mixed, False, True]
    assert find_candidates(db, cfg["chunks_dir"], gate_cfg)[0] == []

    if not mixed:
        assert _translate_approved_zh(db, cfg, lambda _: FA_PROSE) == FA_PROSE
        with (tmp_path / "clean.csv").open(encoding="utf-8-sig", newline="") as file:
            [row] = list(csv.DictReader(file))
        assert row["en"] == pp.normalize_text(ZH_ABSTRACT, gate_cfg)


def test_matrix_names_are_not_publication_type_evidence():
    cfg = _zh_cfg()
    for text in (
        ZH_MATRIX_CITATION_PROSE,
        ZH_SENTENCE_MATRIX_PROSE,
        ZH_DECIMAL_MATRIX_PROSE,
        ZH_COLON_LABEL_MATRIX_PROSE,
    ):
        assert pp.reference_entry_count(text) == 0
        assert source_gate_reason(text, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": text}, cfg) is None
        accepted, reasons = _run_pp(
            [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
        )
        assert accepted == 1
        assert "reference_like" not in reasons


def test_matrix_citation_prose_survives_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "matrix.pdf", ZH_MATRIX_CITATION_PROSE, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": chunk}, cfg) is None


def test_sentence_matrix_prose_survives_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "sentence-matrix.pdf", ZH_SENTENCE_MATRIX_PROSE, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": chunk}, cfg) is None


def test_decimal_matrix_prose_survives_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "decimal-matrix.pdf", ZH_DECIMAL_MATRIX_PROSE, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": chunk}, cfg) is None


def test_colon_label_after_matrix_prose_survives_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "colon-matrix.pdf", ZH_COLON_LABEL_MATRIX_PROSE, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": chunk}, cfg) is None


def test_newspaper_references_with_full_date_rejected():
    cfg = _zh_cfg()
    text = ZH_NEWSPAPER_BIBLIOGRAPHY
    assert pp.reference_entry_count(text) == 3
    assert source_gate_reason(text, cfg, math_protection_enabled=False) == (
        "reference_like"
    )
    assert pp.reject_references({"en": text}, cfg) == "reference_like"
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 0
    assert reasons.get("reference_like") == 1


def test_newspaper_references_rejected_through_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "newspaper.pdf", ZH_NEWSPAPER_BIBLIOGRAPHY, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) == (
            "reference_like"
        )
        assert pp.reject_references({"en": chunk}, cfg) == "reference_like"


def test_wrapped_newspaper_date_still_detected():
    cfg = _zh_cfg()
    for text in (ZH_NEWSPAPER_BIBLIOGRAPHY, ZH_WRAPPED_NEWSPAPER_BIBLIOGRAPHY):
        assert pp.reference_entry_count(text) == 3
        assert source_gate_reason(text, cfg, math_protection_enabled=False) == (
            "reference_like"
        )
        assert pp.reject_references({"en": text}, cfg) == "reference_like"


def test_wrapped_newspaper_date_rejected_through_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path,
        "newspaper-wrapped.pdf",
        ZH_WRAPPED_NEWSPAPER_BIBLIOGRAPHY,
        "china-s",
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) == (
            "reference_like"
        )
        assert pp.reject_references({"en": chunk}, cfg) == "reference_like"


def test_experiment_dates_and_org_words_are_not_evidence():
    cfg = _zh_cfg()
    for text in (ZH_EXPERIMENT_DATE_PROSE, ZH_ORG_WORD_PROSE):
        assert pp.reference_entry_count(text) == 0
        assert source_gate_reason(text, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": text}, cfg) is None
        accepted, reasons = _run_pp(
            [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
        )
        assert accepted == 1
        assert "reference_like" not in reasons


def test_experiment_date_prose_survives_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "experiment-date.pdf", ZH_EXPERIMENT_DATE_PROSE, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": chunk}, cfg) is None


def test_org_word_prose_survives_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "org-word.pdf", ZH_ORG_WORD_PROSE, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": chunk}, cfg) is None


def test_publication_year_past_the_old_window_still_counts():
    cfg = _zh_cfg()
    text = ZH_LONG_JOURNAL_BIBLIOGRAPHY
    assert pp.reference_entry_count(text) == 3
    assert source_gate_reason(text, cfg, math_protection_enabled=False) == (
        "reference_like"
    )
    assert pp.reject_references({"en": text}, cfg) == "reference_like"
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 0
    assert reasons.get("reference_like") == 1


def test_long_journal_bibliography_rejected_through_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "long-journal.pdf", ZH_LONG_JOURNAL_BIBLIOGRAPHY, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) == (
            "reference_like"
        )
        assert pp.reject_references({"en": chunk}, cfg) == "reference_like"


def test_traditional_publishers_and_year_forms_count():
    cfg = _zh_cfg()
    text = ZH_TRADITIONAL_BIBLIOGRAPHY
    assert pp.reference_entry_count(text) == 3
    assert source_gate_reason(text, cfg, math_protection_enabled=False) == (
        "reference_like"
    )
    assert pp.reject_references({"en": text}, cfg) == "reference_like"
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 0
    assert reasons.get("reference_like") == 1


def test_traditional_bibliography_rejected_through_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "traditional.pdf", ZH_TRADITIONAL_BIBLIOGRAPHY, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) == (
            "reference_like"
        )
        assert pp.reject_references({"en": chunk}, cfg) == "reference_like"


def test_measurement_dates_and_publishing_verbs_are_not_evidence():
    cfg = _zh_cfg()
    for text in (ZH_MEASUREMENT_DATE_PROSE, ZH_PUBLISHING_VERB_PROSE):
        assert pp.reference_entry_count(text) == 0
        assert source_gate_reason(text, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": text}, cfg) is None
        accepted, reasons = _run_pp(
            [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
        )
        assert accepted == 1
        assert "reference_like" not in reasons


def test_measurement_date_prose_survives_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "measurement-date.pdf", ZH_MEASUREMENT_DATE_PROSE, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": chunk}, cfg) is None


def test_publishing_verb_prose_survives_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "publishing-verb.pdf", ZH_PUBLISHING_VERB_PROSE, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": chunk}, cfg) is None


def test_newspaper_comma_and_full_stop_separators_are_rejected():
    cfg = _zh_cfg()
    # Both separators inside a validated name/date field reject; the
    # measurement-date prose above (a prose comma before 年月日) stays approved.
    for text in (ZH_NEWSPAPER_BIBLIOGRAPHY, ZH_NEWSPAPER_FULL_STOP_BIBLIOGRAPHY):
        assert pp.reference_entry_count(text) == 3
        assert source_gate_reason(text, cfg, math_protection_enabled=False) == (
            "reference_like"
        )
        assert pp.reject_references({"en": text}, cfg) == "reference_like"


def test_newspaper_full_stop_separator_rejected_through_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path,
        "newspaper-full-stop.pdf",
        ZH_NEWSPAPER_FULL_STOP_BIBLIOGRAPHY,
        "china-s",
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) == (
            "reference_like"
        )
        assert pp.reject_references({"en": chunk}, cfg) == "reference_like"


def test_full_stop_before_a_date_is_not_newspaper_evidence():
    cfg = _zh_cfg()
    text = ZH_FULL_STOP_DATE_PROSE
    # The name/date shape is only a newspaper field after [N]/[N/OL].
    assert pp.reference_entry_count(text) == 0
    assert source_gate_reason(text, cfg, math_protection_enabled=False) is None
    assert pp.reject_references({"en": text}, cfg) is None
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 1
    assert "reference_like" not in reasons


def test_full_stop_date_prose_survives_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "full-stop-date.pdf", ZH_FULL_STOP_DATE_PROSE, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": chunk}, cfg) is None


def test_publisher_verb_before_an_event_date_is_not_evidence():
    cfg = _zh_cfg()
    text = ZH_PUBLISHER_FIELD_PROSE
    # A 出版 publisher field must close on its publication year; the year here
    # is the prefix of a later event date (年 followed by 月).
    assert pp.reference_entry_count(text) == 0
    assert source_gate_reason(text, cfg, math_protection_enabled=False) is None
    assert pp.reject_references({"en": text}, cfg) is None
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 1
    assert "reference_like" not in reasons


def test_publisher_field_prose_survives_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "publisher-field.pdf", ZH_PUBLISHER_FIELD_PROSE, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": chunk}, cfg) is None


def test_newspaper_chinese_dates_rejected():
    cfg = _zh_cfg()
    text = ZH_NEWSPAPER_CHINESE_DATE_BIBLIOGRAPHY
    # 年/月/日 dates are accepted inside an [N] newspaper field.
    assert pp.reference_entry_count(text) == 3
    assert source_gate_reason(text, cfg, math_protection_enabled=False) == (
        "reference_like"
    )
    assert pp.reject_references({"en": text}, cfg) == "reference_like"
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 0
    assert reasons.get("reference_like") == 1


def test_newspaper_chinese_dates_rejected_through_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path,
        "newspaper-chinese-date.pdf",
        ZH_NEWSPAPER_CHINESE_DATE_BIBLIOGRAPHY,
        "china-s",
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) == (
            "reference_like"
        )
        assert pp.reject_references({"en": chunk}, cfg) == "reference_like"


def test_newton_unit_before_a_date_is_not_newspaper_evidence():
    cfg = _zh_cfg()
    text = ZH_NEWTON_UNIT_DATE_PROSE
    # [N] here is the force unit; no masthead/date field follows the suffix.
    assert pp.reference_entry_count(text) == 0
    assert source_gate_reason(text, cfg, math_protection_enabled=False) is None
    assert pp.reject_references({"en": text}, cfg) is None
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 1
    assert "reference_like" not in reasons


def test_newton_unit_prose_survives_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "newton-unit.pdf", ZH_NEWTON_UNIT_DATE_PROSE, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": chunk}, cfg) is None


def test_online_first_journal_full_date_rejected():
    cfg = _zh_cfg()
    text = ZH_ONLINE_FIRST_JOURNAL_BIBLIOGRAPHY
    assert pp.reference_entry_count(text) == 3
    assert source_gate_reason(text, cfg, math_protection_enabled=False) == (
        "reference_like"
    )
    assert pp.reject_references({"en": text}, cfg) == "reference_like"
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 0
    assert reasons.get("reference_like") == 1


def test_online_first_journal_rejected_through_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path,
        "online-first-journal.pdf",
        ZH_ONLINE_FIRST_JOURNAL_BIBLIOGRAPHY,
        "china-s",
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) == (
            "reference_like"
        )
        assert pp.reject_references({"en": chunk}, cfg) == "reference_like"


def test_latin_script_newspaper_name_rejected():
    cfg = _zh_cfg()
    text = ZH_LATIN_NEWSPAPER_BIBLIOGRAPHY
    assert pp.reference_entry_count(text) == 3
    assert source_gate_reason(text, cfg, math_protection_enabled=False) == (
        "reference_like"
    )
    assert pp.reject_references({"en": text}, cfg) == "reference_like"
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 0
    assert reasons.get("reference_like") == 1


def test_mixed_script_newspaper_name_rejected():
    cfg = _zh_cfg()
    text = ZH_LATIN_NEWSPAPER_BIBLIOGRAPHY.replace(
        "The New York Times", "中国日报 China Daily"
    )
    assert pp.reference_entry_count(text) == 3
    assert source_gate_reason(text, cfg, math_protection_enabled=False) == (
        "reference_like"
    )
    assert pp.reject_references({"en": text}, cfg) == "reference_like"


def test_latin_script_newspaper_rejected_through_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path,
        "latin-newspaper.pdf",
        ZH_LATIN_NEWSPAPER_BIBLIOGRAPHY,
        "china-s",
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) == (
            "reference_like"
        )
        assert pp.reject_references({"en": chunk}, cfg) == "reference_like"


def test_latin_label_before_date_is_not_newspaper_evidence():
    cfg = _zh_cfg()
    text = ZH_LATIN_LABEL_DATE_PROSE
    # The date runs into a verb, so it does not close a newspaper field.
    assert pp.reference_entry_count(text) == 0
    assert source_gate_reason(text, cfg, math_protection_enabled=False) is None
    assert pp.reject_references({"en": text}, cfg) is None
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 1
    assert "reference_like" not in reasons


def test_latin_label_prose_survives_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "latin-label.pdf", ZH_LATIN_LABEL_DATE_PROSE, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": chunk}, cfg) is None


def test_doi_before_joule_unit_is_not_journal_evidence():
    cfg = _zh_cfg()
    text = ZH_DOI_BEFORE_JOULE_PROSE
    # Only the two real [1]/[2] entries count; [33] is body prose.
    assert pp.reference_entry_count(text) == 2
    assert source_gate_reason(text, cfg, math_protection_enabled=False) is None
    assert pp.reject_references({"en": text}, cfg) is None
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 1
    assert "reference_like" not in reasons


def test_doi_before_joule_prose_survives_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "doi-before-joule.pdf", ZH_DOI_BEFORE_JOULE_PROSE, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": chunk}, cfg) is None


def test_newspaper_latin_scan_stays_linear_on_long_run():
    import time

    text = "[1]张伟. 题名[N]。" + "A" * 8000
    start = time.perf_counter()
    assert pp.reference_entry_count(text) == 0
    elapsed = time.perf_counter() - start
    assert elapsed < 0.25, f"reference_entry_count took {elapsed:.3f}s"


def test_chinese_mastheads_outside_the_suffix_heuristic_rejected():
    cfg = _zh_cfg()
    for name in ("南方周末", "人民日报海外版", "文汇报"):
        text = ZH_NEWSPAPER_BIBLIOGRAPHY.replace("人民日报", name)
        assert pp.reference_entry_count(text) == 3, name
        assert source_gate_reason(text, cfg, math_protection_enabled=False) == (
            "reference_like"
        ), name
        assert pp.reject_references({"en": text}, cfg) == "reference_like", name


def test_abbreviated_journal_name_full_date_rejected():
    cfg = _zh_cfg()
    text = ZH_ABBREVIATED_JOURNAL_BIBLIOGRAPHY
    assert pp.reference_entry_count(text) == 3
    assert source_gate_reason(text, cfg, math_protection_enabled=False) == (
        "reference_like"
    )
    assert pp.reject_references({"en": text}, cfg) == "reference_like"
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 0
    assert reasons.get("reference_like") == 1


def test_abbreviated_journal_rejected_through_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path,
        "abbreviated-journal.pdf",
        ZH_ABBREVIATED_JOURNAL_BIBLIOGRAPHY,
        "china-s",
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) == (
            "reference_like"
        )
        assert pp.reject_references({"en": chunk}, cfg) == "reference_like"


def test_lab_date_label_after_newton_unit_is_not_newspaper_evidence():
    cfg = _zh_cfg()
    text = ZH_LAB_DATE_LABEL_PROSE
    # [N] is the force unit; each labelled date keeps running into prose, so
    # none of the three candidates carries entry evidence.
    assert pp.reference_entry_count(text) == 0
    assert source_gate_reason(text, cfg, math_protection_enabled=False) is None
    assert pp.reject_references({"en": text}, cfg) is None
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 1
    assert "reference_like" not in reasons


def test_lab_date_label_prose_survives_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "lab-date-label.pdf", ZH_LAB_DATE_LABEL_PROSE, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": chunk}, cfg) is None


def test_closed_lab_date_field_still_counts():
    cfg = _zh_cfg()
    # The masthead + full date only needs to close the entry; a genuine entry
    # that ends exactly at the labelled date still counts.
    text = (
        "[1]张伟. 载荷测量配置与记录核对[N]. 实验简报, 2021-03-15。\n"
        "[2]赵敏. 网格配置更新说明[N]. 学报快讯, 2022-06-21。\n"
        "[3]王芳. 支座受力分析摘要[N]. 工程通讯, 2023-09-27。"
    )
    assert pp.reference_entry_count(text) == 3
    assert source_gate_reason(text, cfg, math_protection_enabled=False) == (
        "reference_like"
    )
    assert pp.reject_references({"en": text}, cfg) == "reference_like"


def test_journal_field_crossing_a_sentence_is_not_evidence():
    cfg = _zh_cfg()
    text = ZH_JOURNAL_CROSS_SENTENCE_PROSE
    # [33] is body prose: its "field" ends at the date, and the DOI belongs to
    # the later data sentence, so only the two real entries count.
    assert pp.reference_entry_count(text) == 2
    assert source_gate_reason(text, cfg, math_protection_enabled=False) is None
    assert pp.reject_references({"en": text}, cfg) is None
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 1
    assert "reference_like" not in reasons


def test_journal_cross_sentence_prose_survives_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path,
        "journal-cross-sentence.pdf",
        ZH_JOURNAL_CROSS_SENTENCE_PROSE,
        "china-s",
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": chunk}, cfg) is None


def test_lettered_newspaper_editions_rejected():
    cfg = _zh_cfg()
    text = ZH_LETTERED_EDITION_BIBLIOGRAPHY
    for variant in (text, text.replace("(A08)", "（第08版）")):
        assert pp.reference_entry_count(variant) == 3
        assert source_gate_reason(variant, cfg, math_protection_enabled=False) == (
            "reference_like"
        )
        assert pp.reject_references({"en": variant}, cfg) == "reference_like"


def test_lettered_newspaper_editions_rejected_through_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path,
        "lettered-edition.pdf",
        ZH_LETTERED_EDITION_BIBLIOGRAPHY,
        "china-s",
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) == (
            "reference_like"
        )
        assert pp.reject_references({"en": chunk}, cfg) == "reference_like"


def test_journal_comma_doil_full_date_rejected():
    cfg = _zh_cfg()
    text = ZH_JOURNAL_COMMA_DOI_BIBLIOGRAPHY
    # A comma after the date closes the field when it introduces the attached
    # DOI.
    assert pp.reference_entry_count(text) == 3
    assert source_gate_reason(text, cfg, math_protection_enabled=False) == (
        "reference_like"
    )
    assert pp.reject_references({"en": text}, cfg) == "reference_like"
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 0
    assert reasons.get("reference_like") == 1


def test_journal_field_does_not_cross_a_sentence_period():
    cfg = _zh_cfg()
    text = ZH_JOURNAL_SENTENCE_PERIOD_PROSE
    # The period after the lowercase word "constant" is a sentence full stop,
    # not a journal abbreviation: the data DOI belongs to the later sentence,
    # so only the two real entries count.
    assert pp.reference_entry_count(text) == 2
    assert source_gate_reason(text, cfg, math_protection_enabled=False) is None
    assert pp.reject_references({"en": text}, cfg) is None
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 1
    assert "reference_like" not in reasons


def test_journal_sentence_period_prose_survives_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path,
        "journal-sentence-period.pdf",
        ZH_JOURNAL_SENTENCE_PERIOD_PROSE,
        "china-s",
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": chunk}, cfg) is None


def test_journal_titles_with_punctuation_are_rejected():
    cfg = _zh_cfg()
    for name in ZH_PUNCTUATED_JOURNAL_NAMES:
        text = ZH_PUNCTUATED_JOURNAL_BIBLIOGRAPHY.format(name=name)
        assert pp.reference_entry_count(text) == 3, name
        assert source_gate_reason(text, cfg, math_protection_enabled=False) == (
            "reference_like"
        ), name
        assert pp.reject_references({"en": text}, cfg) == "reference_like", name
        accepted, reasons = _run_pp(
            [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
        )
        assert accepted == 0, name
        assert reasons.get("reference_like") == 1, name


def test_punctuated_journal_title_rejected_through_pdf_ingest(tmp_path):
    text = ZH_PUNCTUATED_JOURNAL_BIBLIOGRAPHY.format(
        name=ZH_PUNCTUATED_JOURNAL_NAMES[0]
    )
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "punctuated-journal.pdf", text, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) == (
            "reference_like"
        )
        assert pp.reject_references({"en": chunk}, cfg) == "reference_like"


def test_newspaper_trailing_url_and_language_note_are_rejected():
    cfg = _zh_cfg()
    variants = (
        ZH_ONLINE_NEWSPAPER_URL_BIBLIOGRAPHY,
        ZH_ONLINE_NEWSPAPER_URL_BIBLIOGRAPHY.replace(
            " www.", " https://www."
        ),
        ZH_ONLINE_NEWSPAPER_LANGUAGE_NOTE_BIBLIOGRAPHY,
        ZH_ONLINE_NEWSPAPER_URL_WITH_NOTE_BIBLIOGRAPHY,
        ZH_ONLINE_NEWSPAPER_URL_WITH_NOTE_BIBLIOGRAPHY.replace(
            "www.bjnews.com.cn/detail/1615770000.html. (in Chinese).",
            "(in Chinese). www.bjnews.com.cn/detail/1615770000.html.",
        ),
    )
    for text in variants:
        assert pp.reference_entry_count(text) == 3
        assert source_gate_reason(text, cfg, math_protection_enabled=False) == (
            "reference_like"
        )
        assert pp.reject_references({"en": text}, cfg) == "reference_like"
        accepted, reasons = _run_pp(
            [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
        )
        assert accepted == 0
        assert reasons.get("reference_like") == 1


@pytest.mark.parametrize(
    "trailer",
    [
        "（中文）。",
        "（繁體中文）。",
        "（中文，附英文摘要）。",
        "(In Chinese).",
        "www.bjnews.com.cn/detail/新闻.html.",
        "www.bjnews.com.cn/detail/archive(新闻).html.",
        "www.bjnews.com.cn/detail/%E6%96%B0%E9%97%BB.html.",
        "www.bjnews.com.cn/detail/新闻.html. （中文，附英文摘要）。",
        "www.bjnews.com.cn/detail/archive,新闻;2021.html（中文，附英文摘要）。",
    ],
)
def test_newspaper_trailer_accepts_language_labels_and_unicode_urls(trailer):
    text = ZH_ONLINE_NEWSPAPER_LANGUAGE_NOTE_BIBLIOGRAPHY.replace("(in Chinese).", trailer)
    assert pp.reference_entry_count(text) == 3
    assert source_gate_reason(text, _zh_cfg()) == "reference_like"
    row = {"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}
    assert _run_pp([row]) == (0, {"reference_like": 1})


@pytest.mark.parametrize("path", ["1615770000.html", "archive(新闻).html"])
def test_newspaper_trailing_url_rejected_through_pdf_ingest(tmp_path, path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path,
        "online-newspaper.pdf",
        ZH_ONLINE_NEWSPAPER_URL_BIBLIOGRAPHY.replace("1615770000.html", path),
        "china-s",
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) == (
            "reference_like"
        )
        assert pp.reject_references({"en": chunk}, cfg) == "reference_like"


def test_journal_sentence_acronym_and_month_are_not_evidence():
    cfg = _zh_cfg()
    for text in (
        ZH_JOURNAL_SENTENCE_ACRONYM_PROSE,
        ZH_JOURNAL_SENTENCE_MONTH_PROSE,
    ):
        # "FEM." / "May." end a sentence; the data DOI belongs to the later
        # clause, so only the two real entries count.
        assert pp.reference_entry_count(text) == 2
        assert source_gate_reason(text, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": text}, cfg) is None
        accepted, reasons = _run_pp(
            [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
        )
        assert accepted == 1
        assert "reference_like" not in reasons


def test_journal_sentence_acronym_prose_survives_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path,
        "journal-sentence-acronym.pdf",
        ZH_JOURNAL_SENTENCE_ACRONYM_PROSE,
        "china-s",
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": chunk}, cfg) is None


def test_parenthesized_lab_note_is_not_newspaper_metadata():
    cfg = _zh_cfg()
    text = ZH_PARENTHESIZED_LAB_NOTE_PROSE
    # The parenthesised lab note is not a language note, so the masthead field
    # does not close the entry.
    assert pp.reference_entry_count(text) == 2
    assert source_gate_reason(text, cfg, math_protection_enabled=False) is None
    assert pp.reject_references({"en": text}, cfg) is None
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 1
    assert "reference_like" not in reasons


@pytest.mark.parametrize(
    "after_url", ["，随后检查仪器并记录读数", "；随后检查仪器并记录读数", "（仅用于验证平台稳定性）"],
)
def test_newspaper_url_stops_before_fullwidth_prose_delimiters(after_url):
    url = "www.example.org/archive,新闻;2021.html"
    text = ZH_PARENTHESIZED_LAB_NOTE_PROSE.replace(
        "（首轮样件仅用于验证平台稳定性）", f" {url}{after_url}"
    )
    cfg = _zh_cfg()
    row = {"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}

    assert pp.reference_entry_count(text) == 2
    assert source_gate_reason(text, cfg) is None
    assert _run_pp([row]) == (1, {})
    assert pp._INLINE_URL_RE.findall(pp.canonicalize_row(row, cfg)["en"]) == [url]


ZH_URL_HAN_CLAUSE = "国家能源局区域可再生能源电力消纳监测平台"


@pytest.mark.parametrize("delimiter", [",", ";"], ids=["comma", "semicolon"])
def test_ascii_url_delimiter_does_not_hide_copied_han_clause(delimiter):
    url = "https://data.example.org/archive"
    en = f"本研究比较三种模型。平台见 {url}{delimiter}{ZH_URL_HAN_CLAUSE}。"
    fa = f"{FA_PROSE} نشانی {url}{delimiter}{ZH_URL_HAN_CLAUSE}。"
    row = {"id": "s:1:0", "en": en, "fa": fa, "domain": "Physics"}
    assert source_gate_reason(en, _zh_cfg()) is None
    assert _run_pp([row]) == (0, {"residual_han_in_target": 1})


@pytest.mark.parametrize("separator", [", ", "，"], ids=["space", "fullwidth"])
def test_url_han_clause_is_rejected_with_space_and_fullwidth_delimiter(separator):
    url = "https://data.example.org/archive"
    en = f"本研究比较三种模型。平台见 {url}{separator}{ZH_URL_HAN_CLAUSE}。"
    fa = f"{FA_PROSE} نشانی {url}{separator}{ZH_URL_HAN_CLAUSE}。"
    row = {"id": "s:1:0", "en": en, "fa": fa, "domain": "Physics"}
    assert source_gate_reason(en, _zh_cfg()) is None
    assert _run_pp([row]) == (0, {"residual_han_in_target": 1})


@pytest.mark.parametrize(
    "url",
    ["https://data.example.org/试验记录", "https://data.example.org/archive,新闻;2021.html"],
    ids=["short-path", "comma-semicolon-path"],
)
def test_bounded_chinese_iri_path_is_preserved_when_copied(url):
    row = {
        "id": "s:1:0",
        "en": f"{ZH_PROSE} 平台见 {url}。",
        "fa": f"{FA_PROSE} نشانی {url}。",
        "domain": "Physics",
    }
    assert _run_pp([row]) == (1, {})
    assert source_gate_reason(row["en"], _zh_cfg()) is None
    assert pp._INLINE_URL_RE.findall(pp.canonicalize_row(row, _zh_cfg())["en"]) == [url]


def test_parenthesized_lab_note_prose_survives_pdf_ingest(tmp_path):
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "lab-note.pdf", ZH_PARENTHESIZED_LAB_NOTE_PROSE, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) is None
        assert pp.reject_references({"en": chunk}, cfg) is None


def test_longer_journal_abbreviations_are_rejected():
    cfg = _zh_cfg()
    for name, doi in ZH_LONG_JOURNAL_ABBREVIATIONS:
        text = ZH_LONG_ABBREVIATED_JOURNAL_BIBLIOGRAPHY.format(name=name, doi=doi)
        assert pp.reference_entry_count(text) == 3, name
        assert source_gate_reason(text, cfg, math_protection_enabled=False) == (
            "reference_like"
        ), name
        assert pp.reject_references({"en": text}, cfg) == "reference_like", name
        accepted, reasons = _run_pp(
            [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
        )
        assert accepted == 0, name
        assert reasons.get("reference_like") == 1, name


@pytest.mark.parametrize(
    ("name", "doi"),
    [("Opt. Express", "10.1364/OE.000001."), ("Eur. Phys. J. C", "10.1140/epjc/s10052-024-00001.")],
)
def test_journal_accepts_a_single_abbreviation_or_an_interior_initial(name, doi):
    text = ZH_LONG_ABBREVIATED_JOURNAL_BIBLIOGRAPHY.format(name=name, doi=doi)
    assert pp.reference_entry_count(text) == 3
    assert source_gate_reason(text, _zh_cfg()) == "reference_like"
    row = {"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}
    assert _run_pp([row]) == (0, {"reference_like": 1})


def test_longer_journal_abbreviation_rejected_through_pdf_ingest(tmp_path):
    name, doi = ZH_LONG_JOURNAL_ABBREVIATIONS[0]
    text = ZH_LONG_ABBREVIATED_JOURNAL_BIBLIOGRAPHY.format(name=name, doi=doi)
    doc, chunks = _ingest_pdf_chunk_texts(
        tmp_path, "long-abbreviation.pdf", text, "china-s"
    )
    assert doc.status.name == "ACTIVE"
    assert chunks
    cfg = _zh_cfg()
    for chunk in chunks:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) == (
            "reference_like"
        )
        assert pp.reject_references({"en": chunk}, cfg) == "reference_like"


def test_ideographic_and_ascii_bibliographies_behave_the_same():
    cfg = _zh_cfg()
    assert pp.reference_entry_count(ZH_ASCII_BIBLIOGRAPHY) == 3
    assert pp.reference_entry_count(ZH_IDEOGRAPHIC_BIBLIOGRAPHY) == 3
    for text in (ZH_ASCII_BIBLIOGRAPHY, ZH_IDEOGRAPHIC_BIBLIOGRAPHY):
        assert source_gate_reason(text, cfg, math_protection_enabled=False) == (
            "reference_like"
        )
        assert pp.reject_references({"en": text}, cfg) == "reference_like"
        accepted, reasons = _run_pp(
            [{"id": "s:1:0", "en": text, "fa": FA_PROSE, "domain": "Physics"}]
        )
        assert accepted == 0
        assert reasons.get("reference_like") == 1


def test_reference_count_stays_linear_on_prose_without_periods():
    import time

    # Starts like an entry, has no ASCII periods (so no author/title boundary),
    # no type suffix, and no year fields. The old unanchored prefix scan was
    # quadratic here; linear parsing is orders of magnitude faster.
    text = "[1]给出了以下参数：" + (
        "温度升高时测量结果发生变化，需要进一步验证。" * 380
    )
    assert 7000 < len(text) < 12000
    start = time.perf_counter()
    assert pp.reference_entry_count(text) == 0
    elapsed = time.perf_counter() - start
    assert elapsed < 0.25, f"reference_entry_count took {elapsed:.3f}s"


def test_repeated_type_suffixes_do_not_rescan_the_entry():
    import time

    # Every suffix passes the author check and has no publication field, so the
    # old code searched the whole remaining string for each one. The bounded
    # window keeps this linear; at 8k chars the quadratic version took ~0.3 s.
    unit = "阻尼项记为矩阵[C]。质量项记为矩阵[M]。"
    text = ("[1]给出对称模型。" + unit * 400)[:8000]
    assert len(text) == 8000
    start = time.perf_counter()
    assert pp.reference_entry_count(text) == 0
    elapsed = time.perf_counter() - start
    assert elapsed < 0.25, f"reference_entry_count took {elapsed:.3f}s"


def test_repeated_journal_date_fields_do_not_rescan_the_entry():
    import time

    # Every [J] field carries a full date but no DOI, so the old code searched
    # the rest of the entry for an identifier per candidate (quadratic: ~47 ms
    # at 8k chars). The DOI check is anchored at the field's date close, so
    # each candidate does constant extra work.
    unit = "测量输出能量[J]。 Phase A, 2024-09-12。"
    text = ("[1]给出对称模型。" + unit * 400)[:8000]
    assert len(text) == 8000
    start = time.perf_counter()
    assert pp.reference_entry_count(text) == 0
    elapsed = time.perf_counter() - start
    assert elapsed < 0.25, f"reference_entry_count took {elapsed:.3f}s"


def _fastest_reference_count(text, repeats=3):
    import time

    best = float("inf")
    for _ in range(repeats):
        start = time.perf_counter()
        assert pp.reference_entry_count(text) == 0
        best = min(best, time.perf_counter() - start)
    return best


def test_repeated_fields_grow_linearly_with_input_size():
    # The pre-round-13 suffix loop searched the entry tail per candidate, so 4x
    # the input meant ~16x the work. Offset checks make the cost track input
    # length; a threshold between linear (4x) and quadratic (16x) fails it.
    probes = (
        ("测量输出能量[J]。 Phase A, 2024-09-12。", ""),
        ("输出变量为作用力[N]。校准日期，2021-03-15。", ""),
        ("\n附录A原始数据说明", ""),
    )
    for unit, tail in probes:
        def build(size):
            body = "[1]给出对称模型。" + unit * (size // len(unit) + 1)
            return body[:size] + tail

        small = _fastest_reference_count(build(4000))
        large = _fastest_reference_count(build(16000))
        growth = large / max(small, 1e-6)
        assert growth < 12, (
            f"{unit!r}: 4x input grew cost {growth:.1f}x "
            f"({small * 1000:.2f} ms -> {large * 1000:.2f} ms)"
        )


@pytest.mark.parametrize("path", ["/", "/新闻.html"])
def test_newspaper_urls_do_not_match_overlapping_entry_tails(monkeypatch, path):
    trailer_re = pp._ZH_NEWSPAPER_TRAILER_RE
    span_length = calls = 0

    def match(text, offset):
        nonlocal span_length, calls
        result = trailer_re.match(text, offset)
        span_length += result.end() - result.start()
        calls += 1
        return result

    monkeypatch.setattr(pp, "_ZH_NEWSPAPER_TRAILER_RE", types.SimpleNamespace(match=match))
    field = f"输出变量为作用力[N].校准日期.2021-03-15.www.example.org{path}"
    text = "[1]给出对称模型。" + field * 128 + " 后续说明"
    assert pp.reference_entry_count(text) == 0
    assert calls == 128
    assert span_length <= len(text)


class _SlicedText(str):
    """A str that records how many characters slicing copies."""

    def __new__(cls, value):
        instance = super().__new__(cls, value)
        instance.sliced = 0
        return instance

    def __getitem__(self, key):
        result = super().__getitem__(key)
        if isinstance(key, slice):
            self.sliced += len(result)
        return result


def test_suffix_evidence_does_not_copy_entry_tails():
    # The round-14 code still sliced `entry[match.end():]` per candidate, so
    # copied volume grew quadratically (1.0M chars at 8k). Bounded slices only
    # (the author window) keep the copied volume proportional to input size.
    # The probe is marker-free because the production caller strips the "[1]"
    # before calling this helper; a leading digit would skip every candidate.
    probes = (
        ("测量输出能量[J]。 Phase A, 2024-09-12。", pp._ZH_JOURNAL_FIELD_RE),
        ("输出变量为作用力[N]。校准日期，2021-03-15。", pp._ZH_NEWSPAPER_FIELD_RE),
    )
    for unit, field_re in probes:
        for size in (2000, 4000, 8000, 16000):
            body = "给出对称模型。" + unit * (size // len(unit) + 1)
            entry = body[:size]
            assert field_re.search(entry) is not None
            probe = _SlicedText(entry)
            assert pp._zh_type_suffix_evidence(probe) is False
            assert probe.sliced > 0
            assert probe.sliced < 8 * len(entry), (
                f"{unit!r} at {size}: copied {probe.sliced} chars for "
                f"{len(entry)} input chars"
            )


def test_reextract_uses_the_pipeline_splitter_language():
    """Recovery must re-chunk with the same language the ingester used."""
    from scripts import reextract_corrupt_doc as rec
    from source_gate import en_dedup_hash
    from translate_text import split_into_chunks

    mixed = (
        "Результаты измерений приведены ниже. Авторы цитируют первоначальный отчёт:\n"
        "本实验分为三个阶段，首先制备不同厚度的材料样品并测量其质量与体积。\n"
        "随后在受控条件下改变温度和压力，记录系统达到平衡时的各个测量参数。\n"
        "通过独立重复实验检验数据的一致性，并与理论预测的变化趋势进行比较。\n"
        "这些结果表明，所提出的模型能在不同条件下准确描述材料的力学行为。\n"
        "最后讨论测量中不确定性的主要来源以及模型在其他条件下的适用范围。\n"
        "Затем авторы сравнивают обе модели. Подробности приведены в приложении."
    )
    assert rec.split_language({"source_language": "ru"}) == "ru"
    assert rec.split_language({}) == "en"
    for max_chars in (165, 142):
        recovered = split_into_chunks(
            mixed, max_chars, rec.split_language({"source_language": "ru"})
        )
        ingested = split_into_chunks(mixed, max_chars, "ru")
        script_detected = split_into_chunks(mixed, max_chars)
        assert recovered == ingested
        assert [en_dedup_hash(c) for c in recovered] == [
            en_dedup_hash(c) for c in ingested
        ]
        # The pre-fix behavior (script detection) picked zh and moved split
        # points; recovery must not reproduce that.
        assert recovered != script_detected



RU_MIXED_HAN_QUOTE = (
    "Результаты измерений приведены на рис. 1. Полученные значения "
    "согласуются с предложенной моделью. Авторы приводят в качестве примера "
    "цитату: «在实验条件下测量结果显示该方法适用于不同类型的材料». Этот пример "
    "иллюстрирует связь между независимыми наблюдениями. Подробное описание "
    "процедуры дано в приложении к статье."
)
RU_MIXED_CHUNKS = [
    "Результаты измерений приведены на рис. 1. Полученные значения "
    "согласуются с предложенной моделью.",
    "Авторы приводят в качестве примера цитату: «在实验条件下测量结果显示该方法适用于不同类型的材料». "
    "Этот пример иллюстрирует связь между независимыми наблюдениями.",
    "Подробное описание процедуры дано в приложении к статье.",
]


def test_russian_mixed_script_chunking_matches_baseline():
    """A Han quotation must not switch a Russian paragraph to zh splitting."""
    from translate_text import split_into_chunks

    for language in ("ru", None):
        chunks = split_into_chunks(
            RU_MIXED_HAN_QUOTE, 165, source_language=language
        )
        assert chunks == RU_MIXED_CHUNKS, language
        assert [len(chunk) for chunk in chunks] == [97, 135, 56]

    cfg = pp.load_config(os.path.join(REPO_ROOT, "preprocess_translations.yaml"))
    cfg["source_language"] = "ru"
    for chunk in RU_MIXED_CHUNKS:
        assert source_gate_reason(chunk, cfg, math_protection_enabled=False) is None
        assert pp.reject_foreign_language({"en": chunk}, cfg) is None


def test_lingua_candidates_are_scoped_to_the_chinese_pipeline():
    zh_cfg = _zh_cfg()
    ru_cfg = pp.load_config(os.path.join(REPO_ROOT, "preprocess_translations.yaml"))
    ru_cfg["source_language"] = "ru"

    zh_candidates = pp.foreign_language_candidates(zh_cfg, "zh")
    ru_candidates = pp.foreign_language_candidates(ru_cfg, "ru")
    assert "Chinese" in zh_candidates and "Japanese" in zh_candidates
    assert "Chinese" not in ru_candidates and "Japanese" not in ru_candidates
    assert pp.foreign_language_allowed(ru_cfg, "ru") == ["Russian"]
    assert set(pp.foreign_language_allowed(zh_cfg, "zh")) == {"Chinese", "Japanese"}


def test_gate_without_languages_key_keeps_its_legacy_fallback():
    """A custom gate config that omits `languages` must approve as it did on main.

    The source gate's fallback never included Russian; postprocessing's did.
    """
    mixed = (
        "Measurements were taken in the laboratory under controlled conditions. "
        "Русский перевод приведён в приложении. Точность определения параметров "
        "зависит от объёма выборки. Измеренные результаты согласуются с "
        "теоретической моделью."
    )
    cfg = _en_cfg()
    cfg["filters"]["foreign_language_filter"].pop("languages", None)

    assert source_gate_reason(mixed, cfg, math_protection_enabled=False) is None
    assert pp.reject_foreign_language({"en": mixed}, cfg) == "non_english_language"

    # A zh gate without `languages` still gets the Chinese/Japanese candidates.
    zh_cfg = _zh_cfg()
    zh_cfg["filters"]["foreign_language_filter"].pop("languages", None)
    zh_candidates = pp.foreign_language_candidates(
        zh_cfg, "zh", default=pp.SOURCE_GATE_FOREIGN_LANGUAGE_BASELINE
    )
    assert "Chinese" in zh_candidates and "Japanese" in zh_candidates


# ----------------------------------------------------------------- prompts


def test_translation_prompt_names_chinese():
    from translate_batch import build_system_prompt

    prompt = build_system_prompt("__FAIL__", source_language="zh")
    assert "Chinese academic and scientific text" in prompt


def test_approval_prompt_names_chinese():
    from worker_approver import build_approval_prompt

    prompt = build_approval_prompt("zh", "Persian")
    assert "from Chinese to Persian" in prompt


# ------------------------------------------------------------ math prose


def test_math_prose_count_is_han_aware():
    from math_protection import meaningful_prose_word_count, is_formula_only

    assert meaningful_prose_word_count(ZH_MATH) >= 3
    assert is_formula_only(ZH_MATH, 3) is False


# ----------------------------------------------------- pair length cap (CJK)


def test_length_filter_allows_longer_persian_for_chinese_source():
    zh = ZH_PROSE * 4  # still under max_en_chars
    fa_long = "کلمه " * 2800  # ~14k chars: over the 10k cap, under the CJK cap
    assert pp.reject_length({"en": zh, "fa": fa_long}, _zh_cfg()) is None

    latin = "word " * 1500  # same Persian target, Latin source keeps the 10k cap
    assert (
        pp.reject_length({"en": latin, "fa": fa_long}, _en_cfg()) == "fa_too_long"
    )


def test_pair_consistency_allows_chinese_expansion_only_for_cjk_source():
    # Chinese source with ~6x expansion: above the Latin/Cyrillic cap, inside
    # the CJK cap.
    fa_words = ["کلمه"] * max(1, (len(ZH_PROSE) * 6) // 5)
    fa = " ".join(fa_words)
    assert pp.reject_pair_consistency({"en": ZH_PROSE, "fa": fa}, _zh_cfg()) is None

    # The same ~6x expansion from a Latin source stays capped at 4x.
    latin_en = "word " * 20
    latin_fa = "کلمه " * 120
    assert (
        pp.reject_pair_consistency({"en": latin_en, "fa": latin_fa}, _en_cfg())
        == "target_too_long_for_source"
    )
