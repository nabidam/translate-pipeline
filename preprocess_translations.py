import argparse
import csv
import hashlib
import json
import os
import re
import statistics
import time
import unicodedata
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import datetime

import yaml
from pylatexenc.latexwalker import LatexEnvironmentNode, LatexMathNode, LatexWalker, LatexWalkerParseError
from rich.console import Console
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table


CURRENT_VERSION = "0.1"
CANONICAL_COLUMNS = ("id", "en", "fa", "domain")
MATH_METADATA_COLUMNS = ("math_parse_status", "math_span_count", "math_match_status")
OUTPUT_COLUMNS = CANONICAL_COLUMNS + MATH_METADATA_COLUMNS
CONSOLE = Console()

ARABIC_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]")
LATIN_RE = re.compile(r"[A-Za-z]")
CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")
# CJK: Chinese source is Han-dominant. Japanese also uses Han but adds kana,
# which is how a Chinese-only pipeline tells a Japanese document/chunk apart.
HAN_RE = re.compile(r"[\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF]")
KANA_RE = re.compile(r"[\u3040-\u30FF\u31F0-\u31FF\uFF66-\uFF9D]")
ALPHA_RE = re.compile(r"[^\W\d_]", re.UNICODE)
URL_RE = re.compile(r"https?://|www\.", re.IGNORECASE)
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", re.IGNORECASE)
DOI_RE = re.compile(r"\b(?:doi\s*:?\s*)?10\.\d{4,9}/[-._;()/:A-Z0-9]+\b", re.IGNORECASE)
# A bibliography ENTRY, in the two shapes reference lists actually take:
# numbered ("[253] A. Czarnecki, Phys. Rev...") and author-initial at line start
# ("Wakeford, R. and Little, M. P. (2003). ..."). Inline citations in prose
# ("as shown in [41,50]") never take this shape, which is what separates a
# reference list from a page of prose that happens to cite one.
REFERENCE_ENTRY_RE = re.compile(
    r"(?:^|\s)\[\d{1,3}\]\s+[A-Z\u0410-\u042F\u0401]"
    r"|(?m:^\s*\d{1,3}\.\s+(?:[A-Z\u0410-\u042F\u0401]\.\s*)+[A-Z\u0410-\u042F\u0401][a-z\u0410-\u044F\u0401\u0451])"
    r"|(?m:^\s*\d{1,3}\.\s+[A-Z\u0410-\u042F\u0401][a-z\u0410-\u044F\u0401\u0451'\-]{1,25},?\s+(?:[A-Z\u0410-\u042F\u0401]\.\s*)+)"
    r"|(?m:^)[A-Z\u0410-\u042F\u0401][A-Za-z\u0410-\u044F\u0401\u0451'\-]{1,20},\s+(?:[A-Z\u0410-\u042F\u0401]\.\s*)+"
)
# A Chinese bibliography ENTRY starts a line with "[n]" then Han, and carries
# bibliographic evidence: a GB/T 7714 publication-type code used as a title
# suffix ("题名[J]." / "题名[EB/OL].") or a year with volume/issue or page
# fields ("2023, 72(10): 1-10"). Neither the marker alone nor any bracketed
# token is enough: PDF extraction wraps prose mid-line, so ordinary text can
# start a line with "[1]表明…" or name a matrix "[XYZ]". Evidence may span the
# entry's continuation lines.
_ZH_ENTRY_MARKER_RE = re.compile(r"^[^\S\r\n]*\[\d{1,3}\][^\S\r\n]*")
# Real document-type codes (GB/T 7714-2015), optionally with a carrier suffix
# ("[J/OL]", "[M/CD]"). A matrix name such as "[XYZ]" is deliberately not one.
_ZH_PUBLICATION_TYPE = (
    r"(?:DB|CP|EB|CM|DS|J|M|C|G|N|D|R|S|P|A|Z)"
    r"(?:/(?:OL|CD|DK|MT))?"
)
_ZH_ENTRY_EVIDENCE_RE = re.compile(
    # Untyped entries: a year with volume/issue or page fields ("2023, 72(10):
    # 1-10"). Type-coded entries are validated structurally below, which avoids
    # the unbounded prefix scan this alternation used to contain.
    r"(?:19|20)\d{2}\s*[,，]\s*\d+\s*[(（]\d+[)）]"
    r"|(?:19|20)\d{2}\s*[,，]\s*\d+\s*[:：]\s*\d+"
    r"|(?:19|20)\d{2}\s*[,，]\s*\d+\s*[-–—]\s*\d+"
)
# A GB/T 7714 type suffix ("题名[J]." / "题名[EB/OL]。"), scanned linearly.
# The type code is captured: newspaper fields are only valid after [N]/[N/OL].
_ZH_TYPE_SUFFIX_RE = re.compile(
    r"\[(" + _ZH_PUBLICATION_TYPE + r")\][^\S\r\n]*[.．。]"
)
# Organisation names that close a publisher field ("北京: 科学出版社",
# "上海: 同济大学出版社", "南京: 东南大学", "香港: 三聯書店"). Both simplified
# and traditional forms are listed. A generic colon label is not publisher
# evidence, and the name must be complete: "实验对象：大学生志愿者" does not end
# at the "大学" substring.
_ZH_PUBLISHER_NAME = (
    r"出版社|印书馆|印書館|书局|書局|书店|書店|报社|報社|大学|大學|学院|學院"
    r"|研究院|研究所|科学院|科學院|工程院|公司|集团|集團|学会|學會|协会|協會"
    r"|委员会|委員會|图书馆|圖書館|博物馆|博物館"
)
# Bibliographic fields that can follow a type suffix in a real entry. Each is
# anchored to its citation context, so a free-standing date or an organisation
# substring in a new sentence does not corroborate the type marker:
#   - "北京: 科学出版社," / "香港: 三聯書店,": a complete place/publisher field
#   - "臺北: 五南圖書出版, 2017年": a publisher ending in 出版, corroborated by
#     its publication year, which must close its field
#     (出版 is also an ordinary verb, e.g. 尚未正式出版。)
#   - "工程力学, 2023," / "物理学报, 2020." / "三民書局, 2018年。": a name
#     followed by a comma and a publication year whose field ends cleanly
#   - "[2020-05-01]" / "https://…": access date and URL
_ZH_ENTRY_FIELD_RE = re.compile(
    r"[\u4e00-\u9fff]{2,12}\s*[:：]\s*[\u4e00-\u9fff]{0,24}(?:"
    + _ZH_PUBLISHER_NAME
    + r")\s*(?:[,，.。;；、]|$)"
    r"|[\u4e00-\u9fff]{2,12}\s*[:：]\s*[\u4e00-\u9fff]{0,24}出版\s*[,，]\s*(?:19|20)\d{2}\s*(?:[.。，,；;]|年\s*(?:[.。，,；;]|$))"
    r"|[,，]\s*(?:19|20)\d{2}\s*(?:[.。，,]|年\s*(?:[.。，,；;]|$))"
    r"|\[\s*\d{4}\s*[-/年]\s*\d{1,2}"
    r"|https?://"
)
# A newspaper name is any bounded masthead-like token: a Han name (optionally
# followed by a Latin edition name), or a Latin/mixed-script name. Names such
# as 南方周末, 人民日报海外版, 文汇报, The New York Times and Load case A all fit;
# the date's field boundary below is what separates a masthead from prose.
_ZH_NEWSPAPER_NAME = (
    r"(?:[\u4e00-\u9fff]{1,16}"
    r"(?:\s*[A-Za-z][A-Za-z0-9&.'’\- ]{0,40})?"
    r"|[A-Za-z][A-Za-z0-9&.'’\-\u4e00-\u9fff ]{0,40})"
)
_ZH_FULL_DATE = (
    r"(?:(?:19|20)\d{2}\s*[-–—/]\s*\d{1,2}\s*[-–—/]\s*\d{1,2}"
    r"|(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日)"
)
# A publication date closes its field: an optional edition "(08)", "(A08)" or
# "（第08版）" followed by end-of-field punctuation or the end of the entry. A
# prose date that runs into a verb ("2021-03-15完成了…") does not close. A
# comma closes a journal field when it introduces the attached DOI ("…12,
# DOI: …"); the newspaper branch requires the entry itself to end at the close.
_ZH_EDITION = (
    r"(?:[（(]\s*(?:\d{1,3}|[A-Za-z]\d{1,3}|第\s*[A-Za-z0-9]{1,6}\s*版)\s*[)）]"
    r"|第\s*[A-Za-z0-9]{1,6}\s*版)"
)
_ZH_FIELD_CLOSE = r"(?:\s*" + _ZH_EDITION + r")?\s*(?:[.。;；,，]|$)"
# A newspaper field ("人民日报, 2021-03-15(08)." / "光明日报。2022年6月21日(05).").
# Only [N] / [N/OL] entries may use it, and only when the masthead starts right
# after the type suffix. Both hyphenated and Chinese date forms are accepted,
# with either separator. The field must also close the entry: a prose label
# ("校准日期，2021-03-15。…") that keeps running past the date is not one.
_ZH_NEWSPAPER_FIELD_RE = re.compile(
    r"\s*"
    + _ZH_NEWSPAPER_NAME
    + r"\s*[,，.。;；、]\s*"
    + _ZH_FULL_DATE
    + _ZH_FIELD_CLOSE
)
# Metadata that may legitimately trail a newspaper field and still end the
# entry: an attached URL ("www.bjnews.com.cn/…", "https://…") or a language
# note ("(in Chinese).", "(in Chinese, with English abstract)"). Whitespace may
# separate the trailer fields. Prose that keeps running after the date is not
# one, so the entry-end check in _zh_type_suffix_evidence still applies.
# The URL charset is ASCII URL characters only, so a run-together URL stops at
# the next field ("…/[N]…", "…/校准日期…") instead of swallowing the entry tail.
_ZH_LANGUAGE_NAME = (
    r"(?:English|Chinese|Russian|Japanese|Korean|Persian|French|German"
    r"|Spanish|Italian|Portuguese|Arabic)"
)
_ZH_LANGUAGE_NOTE = (
    r"\(\s*(?:in\s+)?" + _ZH_LANGUAGE_NAME + r"(?:\s*[,;:]\s*[^()]{0,30})?\s*\)"
)
_ZH_TRAILER_URL = (
    r"(?:https?://|www\.)[A-Za-z0-9._~:/?#@!$&'*+=%\-]*"
)
_ZH_NEWSPAPER_TRAILER_RE = re.compile(
    r"(?:\s*(?:" + _ZH_TRAILER_URL + r"|" + _ZH_LANGUAGE_NOTE + r"|[.。;；,，]))*"
)
# Entry end and leading whitespace are checked by offset, so no candidate
# copies the entry's remaining text (keeps the suffix scan near-linear).
_ZH_ENTRY_END_RE = re.compile(r"\s*\Z")
_ZH_LEADING_SPACE_RE = re.compile(r"\s*")
# An online-first journal entry has a journal name and a full date but no
# volume/issue ("工程力学, 2024-09-12. DOI: …", "J. Bridge Eng., 2024-09-12.").
# A DOI or URL directly after the date's field close must corroborate the
# field, so a loose date in prose is not enough. A Latin journal title is a run
# of words that may carry title punctuation: a colon, an internal comma, or a
# standalone "&" ("Transportation Research Part C: Emerging Technologies",
# "Earth, Planets and Space", "Materials & Design").
# A period is an abbreviation marker only on a capitalized token followed by
# another capitalized word or the field separator ("J. Bridge Eng.,"), so a
# sentence full stop after a lowercase prose word ("constant.") cannot absorb
# the next clause into the journal name. Because "FEM." or "May." can also end
# a sentence, a name with period tokens additionally needs journal-name
# evidence (see _zh_journal_name_is_plausible).
_ZH_JOURNAL_ABBREV_WORD = r"[A-Z][A-Za-z]*\.(?=\s+[A-Z]|[,，:：])"
_ZH_JOURNAL_PLAIN_WORD = r"[A-Za-z&][A-Za-z0-9&'\-]*"
_ZH_JOURNAL_WORD = (
    r"(?:" + _ZH_JOURNAL_ABBREV_WORD + r"|" + _ZH_JOURNAL_PLAIN_WORD + r")"
)
_ZH_JOURNAL_SEP = r"(?:\s+|[,，:：]\s*)"
_ZH_JOURNAL_NAME = (
    r"(?:[\u4e00-\u9fff][\u4e00-\u9fff:：·\- ]{0,39}"
    r"(?:\s+" + _ZH_JOURNAL_WORD + r"(?:" + _ZH_JOURNAL_SEP + _ZH_JOURNAL_WORD + r"){0,12})?"
    r"|" + _ZH_JOURNAL_WORD + r"(?:" + _ZH_JOURNAL_SEP + _ZH_JOURNAL_WORD + r"){0,12})"
)
_ZH_JOURNAL_FIELD_RE = re.compile(
    r"\s*("
    + _ZH_JOURNAL_NAME
    + r")\s*[,，]\s*"
    + _ZH_FULL_DATE
    + _ZH_FIELD_CLOSE
)
# Journal-name evidence for period-bearing tokens. A single-token run such as
# "FEM." or "May." can be a sentence ending, so it only counts when the name
# starts with an initial ("J. Bridge Eng."), when every period token is a
# multi-letter abbreviation ("Ann. Geophys.", "Comput. Phys."), or when the
# name carries an internal-capital token ("Proc. IMechE").
_ZH_JOURNAL_PERIOD_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9&'\-]*\.")
_ZH_JOURNAL_INITIAL_START_RE = re.compile(r"^[A-Z]\.")
_ZH_JOURNAL_INTERNAL_CAPS_RE = re.compile(r"[A-Za-z][a-z][A-Z]")
_ZH_AUTHOR_DIGIT_RE = re.compile(r"\d")
_ZH_AUTHOR_MAX_CHARS = 40
REFERENCE_HEADING_RE = re.compile(
    r"^(?:references|bibliography|список\s+литературы|библиографический\s+список|библиографические\s+ссылки|литература|参考文献|引用文献|参考资料)\b",
    re.IGNORECASE,
)
# A Chinese bibliography heading is the whole line ("参考文献", "参考文献：").
# Han-aware word counting sees that as 4+ words, past the heading word limit,
# so it is matched standalone instead of going through that limit.
REFERENCE_HEADING_ZH_RE = re.compile(r"^(?:参考文献|引用文献|参考资料)\s*[:：]?\s*$")
CONTROL_RE = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]")
CORRUPT_C0_RE = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x15\x17-\x19\x1B-\x1F\x7F]")
INLINE_SPACE_RE = re.compile(r"[ \t\f\v]+")
PUNCT_ONLY_RE = re.compile(r"^[\W_]+$", re.UNICODE)
REPEATED_CHAR_RE_TEMPLATE = r"([^\s])\1{{{min_run},}}"
TABLE_SEPARATORS_RE = re.compile(r"(\|.*\|)|(\t{2,})|(\s{3,}\S+\s{3,})")
# Match actual HTML/XML tags only. The earlier broad ``<[^>]+>`` pattern
# treated mathematical comparisons such as ``< 8 ... <111>`` as one tag, and
# the TeX branch rejected otherwise useful academic equations.
MARKUP_RE = re.compile(
    r"</?[A-Za-z][A-Za-z0-9:_-]*(?:\s+[A-Za-z_:][-A-Za-z0-9_:.]*(?:\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s<>]+))?)*\s*/?>"
)
PERSON_NAME_RE = re.compile(r"^[A-Z][a-z]+(?:\s+[A-Z]\.?)?(?:\s+[A-Z][a-z]+){0,2}$")
# Delimited TeX is safe to protect and compare verbatim. Do not infer TeX from
# noisy PDF-extracted symbols: malformed notation is handled by the existing
# language/repetition rules instead of being silently rewritten.
MATH_SPAN_RE = re.compile(
    r"\\begin\{(?:equation|align|gather|multline)\*?\}[\s\S]*?\\end\{(?:equation|align|gather|multline)\*?\}"
    r"|\\\[[\s\S]*?\\\]"
    r"|\\\([\s\S]*?\\\)"
    r"|\$\$[\s\S]*?\$\$"
    r"|(?<!\\)\$(?=\S)(?:\\.|[^\\$\n])+?\$(?!\w)"
)

PERSIAN_CHAR_MAP = str.maketrans(
    {
        "ي": "ی",
        "ى": "ی",
        "ئ": "ی",
        "ك": "ک",
        "ة": "ه",
        "ۀ": "ه",
        "ؤ": "و",
        "إ": "ا",
        "أ": "ا",
        "آ": "آ",
        "ٱ": "ا",
        "٠": "۰",
        "١": "۱",
        "٢": "۲",
        "٣": "۳",
        "٤": "۴",
        "٥": "۵",
        "٦": "۶",
        "٧": "۷",
        "٨": "۸",
        "٩": "۹",
    }
)

INVISIBLE_CHARS = {
    "\u200b": "",
    "\u200c": "\u200c",
    "\u200d": "",
    "\ufeff": "",
    "\u2060": "",
}


def load_config(config_path):
    with open(config_path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def cfg_get(cfg, path, default=None):
    node = cfg
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


def is_enabled(cfg, path, default=True):
    return bool(cfg_get(cfg, f"{path}.enabled", default))


def normalize_text(text, cfg):
    if text is None:
        text = ""
    text = str(text)

    if is_enabled(cfg, "normalization.unicode"):
        form = cfg_get(cfg, "normalization.unicode.form", "NFKC")
        if form:
            text = unicodedata.normalize(form, text)
        if cfg_get(cfg, "normalization.unicode.normalize_persian_chars", True):
            text = text.translate(PERSIAN_CHAR_MAP)
        if cfg_get(cfg, "normalization.unicode.normalize_invisible_chars", True):
            for src, dst in INVISIBLE_CHARS.items():
                text = text.replace(src, dst)

        if cfg_get(cfg, "normalization.unicode.deduplicate_hyphenation", True):
            text = re.sub(r"([^\W\d_])[\x16\x1a\xad]+[\s\x0c]*\n?\s*", r"\1", text)
            text = re.sub(r"([^\W\d_])[\x16\x1a\xad]+([^\W\d_])", r"\1\2", text)

    text = CONTROL_RE.sub("", text)

    if is_enabled(cfg, "normalization.whitespace"):
        if cfg_get(cfg, "normalization.whitespace.strip_lines", True):
            lines = [line.strip() for line in text.splitlines()]
        else:
            lines = text.splitlines()
        if cfg_get(cfg, "normalization.whitespace.collapse_inline_spaces", True):
            lines = [INLINE_SPACE_RE.sub(" ", line) for line in lines]
        max_blank_lines = int(cfg_get(cfg, "normalization.whitespace.max_blank_lines", 1))
        cleaned_lines = []
        blank_count = 0
        for line in lines:
            if line:
                blank_count = 0
                cleaned_lines.append(line)
            else:
                blank_count += 1
                if blank_count <= max_blank_lines:
                    cleaned_lines.append("")
        text = "\n".join(cleaned_lines).strip()

    return text


def normalize_for_hash(text):
    text = unicodedata.normalize("NFKC", text or "")
    text = text.translate(PERSIAN_CHAR_MAP)
    text = CONTROL_RE.sub("", text)
    text = INLINE_SPACE_RE.sub(" ", text)
    text = re.sub(r"\s*\n\s*", "\n", text)
    return text.strip().casefold()


def stable_hash(*values):
    h = hashlib.sha256()
    for value in values:
        h.update((value or "").encode("utf-8"))
        h.update(b"\x1f")
    return h.hexdigest()


def count_pattern(regex, text):
    return len(regex.findall(text or ""))


def char_ratio(regex, text):
    chars = [ch for ch in text if not ch.isspace()]
    if not chars:
        return 0.0
    return sum(1 for ch in chars if regex.match(ch)) / len(chars)


def digit_ratio(text):
    chars = [ch for ch in text if not ch.isspace()]
    if not chars:
        return 0.0
    return sum(1 for ch in chars if ch.isdigit()) / len(chars)


def alpha_ratio(text):
    chars = [ch for ch in text if not ch.isspace()]
    if not chars:
        return 0.0
    return sum(1 for ch in chars if ALPHA_RE.match(ch)) / len(chars)


def word_count(text):
    # Chinese has no inter-word spaces, so `\b\w+\b` would count a whole Han
    # run as a single token and make every Chinese paragraph look "short".
    # Count each Han character as a word and tokenize the rest normally.
    text = text or ""
    han = len(HAN_RE.findall(text))
    if not han:
        return len(re.findall(r"\b\w+\b", text, re.UNICODE))
    rest = HAN_RE.sub(" ", text)
    return han + len(re.findall(r"\b\w+\b", rest, re.UNICODE))


MATH_ENVIRONMENTS = {
    "equation", "equation*", "align", "align*", "gather", "gather*", "multline", "multline*"
}


def _parsed_math_nodes(nodes):
    for node in nodes:
        if isinstance(node, LatexMathNode) or (
            isinstance(node, LatexEnvironmentNode) and node.environmentname in MATH_ENVIRONMENTS
        ):
            yield node
        node_list = getattr(node, "nodelist", None)
        if node_list:
            yield from _parsed_math_nodes(node_list)


def parse_math_spans(text):
    """Return parser-validated TeX spans, or conservative untrusted fallback."""
    text = text or ""
    # This only decides whether a parser invocation is necessary. It never
    # establishes a valid span: validation and extraction remain parser-first.
    fallback = tuple(match.group(0) for match in MATH_SPAN_RE.finditer(text))
    if not fallback:
        return (), "none"
    parsed = []
    for candidate in fallback:
        try:
            nodes, _, _ = LatexWalker(candidate, tolerant_parsing=False).get_latex_nodes()
        except LatexWalkerParseError:
            return fallback, "untrusted"
        math_nodes = tuple(_parsed_math_nodes(nodes))
        if len(math_nodes) != 1 or math_nodes[0].pos != 0 or math_nodes[0].len != len(candidate):
            return fallback, "untrusted"
        parsed.append(candidate)
    return tuple(parsed), "parsed"


def math_metadata(en_text, fa_text):
    en_spans, en_status = parse_math_spans(en_text)
    fa_spans, fa_status = parse_math_spans(fa_text)
    if "untrusted" in (en_status, fa_status):
        parse_status, match_status = "untrusted", "untrusted"
    elif not en_spans and not fa_spans:
        parse_status, match_status = "none", "not_applicable"
    else:
        parse_status = "parsed"
        match_status = "matched" if en_spans == fa_spans else "changed"
    return {
        "math_parse_status": parse_status,
        "math_span_count": len(en_spans),
        "math_match_status": match_status,
        "_en_math_spans": en_spans,
        "_fa_math_spans": fa_spans,
    }


def math_spans(text):
    """Compatibility helper returning only parser-validated TeX spans."""
    spans, status = parse_math_spans(text)
    return spans if status == "parsed" else ()


def prose_word_count(text):
    """Count prose after removing only confidently delimited math spans."""
    return word_count(MATH_SPAN_RE.sub(" ", text or ""))


def token_words(text):
    return re.findall(r"\w+", normalize_for_hash(text), re.UNICODE)


def is_short_pair(en_text, fa_text, cfg):
    return (
        word_count(en_text) <= int(cfg_get(cfg, "filters.short_text_policy.max_en_words", 3))
        or word_count(fa_text) <= int(cfg_get(cfg, "filters.short_text_policy.max_fa_words", 5))
    )


def parse_id(row_id):
    parts = str(row_id or "").split(":")
    if len(parts) != 3:
        return None
    shard, corpus_id, chunk_idx = parts
    if not shard or not corpus_id or not chunk_idx:
        return None
    if not re.fullmatch(r"\d+", chunk_idx):
        return None
    return {"shard": shard, "corpus_id": corpus_id, "chunk_idx": int(chunk_idx)}


def canonicalize_row(row, cfg):
    row_id = (row.get("id") or "").strip()
    raw_en = row.get("en", "") or ""
    raw_fa = row.get("fa", "") or ""
    c0_count = max(len(CORRUPT_C0_RE.findall(raw_en)), len(CORRUPT_C0_RE.findall(raw_fa)))
    en_text = normalize_text(raw_en, cfg)
    fa_text = normalize_text(raw_fa, cfg)
    domain = normalize_text(row.get("domain", ""), cfg) or cfg_get(
        cfg, "input.default_domain", "unknown"
    )
    result = {"id": row_id, "en": en_text, "fa": fa_text, "domain": domain, "c0_count": c0_count}
    result.update(math_metadata(en_text, fa_text))
    return result


def reject_required(row, cfg):
    if not is_enabled(cfg, "filters.required_fields"):
        return None
    if not row["id"]:
        return "missing_id"
    if not row["en"]:
        return "missing_en"
    if not row["fa"]:
        return "missing_fa"
    if not row["domain"]:
        return "missing_domain"
    fail_key = cfg_get(cfg, "input.fail_key", "__TRANSLATION_FAILED__")
    if row["fa"] == fail_key or row["en"] == fail_key:
        return "failed_translation_sentinel"
    parsed = parse_id(row["id"])
    if cfg_get(cfg, "input.require_valid_id", False) and parsed is None:
        return "malformed_id"
    return None


def reject_artifacts(row, cfg):
    if not is_enabled(cfg, "filters.artifact_filter"):
        return None
    en_text = row["en"]
    combined = f"{row['en']}\n{row['fa']}"

    max_c0 = int(cfg_get(cfg, "filters.artifact_filter.max_c0_control_count", 50))
    if max_c0 > 0 and (
        row.get("c0_count", 0) >= max_c0
        or len(CORRUPT_C0_RE.findall(row.get("en", ""))) >= max_c0
        or len(CORRUPT_C0_RE.findall(row.get("fa", ""))) >= max_c0
    ):
        return "too_many_control_chars"

    if count_pattern(URL_RE, combined) > int(cfg_get(cfg, "filters.artifact_filter.max_url_count", 2)):
        return "too_many_urls"
    if count_pattern(EMAIL_RE, combined) > int(cfg_get(cfg, "filters.artifact_filter.max_email_count", 1)):
        return "too_many_emails"
    if count_pattern(DOI_RE, combined) > int(cfg_get(cfg, "filters.artifact_filter.max_doi_count", 1)):
        return "too_many_dois"
    if digit_ratio(combined) > float(cfg_get(cfg, "filters.artifact_filter.max_digit_ratio", 0.45)):
        return "digit_dominated"

    if cfg_get(cfg, "filters.artifact_filter.reject_affiliation_like", True):
        lower_words = set(token_words(en_text))
        keywords = set(cfg_get(cfg, "filters.artifact_filter.affiliation_keywords", []))
        if len(lower_words & keywords) >= 2 and word_count(en_text) <= 30:
            return "affiliation_like"

    if cfg_get(cfg, "filters.artifact_filter.reject_table_like", True):
        lines = [line for line in en_text.splitlines() if line.strip()]
        if lines:
            table_lines = sum(1 for line in lines if TABLE_SEPARATORS_RE.search(line))
            if table_lines / len(lines) > 0.50:
                return "table_like"

    if cfg_get(cfg, "filters.artifact_filter.reject_mostly_markup", True):
        if len(MARKUP_RE.findall(combined)) >= 3:
            return "markup_like"

    return None


def _zh_journal_name_is_plausible(name):
    """True when a period-bearing journal name has citation-name evidence.

    ``We used FEM. Dataset A`` and ``Tests began in May. Load case A`` fit the
    loose name grammar, but a lone sentence-ending word is not an abbreviation
    run. Accept a lone period token only when the name starts with an initial
    (``J. Bridge Eng.``); otherwise require every period token to be a
    multi-letter abbreviation (``Ann. Geophys.``, ``Comput. Phys.``) or an
    internal-capital token (``Proc. IMechE``). Names without periods are
    unaffected.
    """
    period_words = _ZH_JOURNAL_PERIOD_WORD_RE.findall(name)
    if not period_words:
        return True
    if _ZH_JOURNAL_INITIAL_START_RE.match(name):
        return True
    if len(period_words) >= 2 and all(len(word) > 2 for word in period_words):
        return True
    return _ZH_JOURNAL_INTERNAL_CAPS_RE.search(name) is not None


def _zh_type_suffix_evidence(entry):
    """True when a type code in the entry sits in real citation context.

    Bibliographic field candidates are located once for the whole entry, so the
    publication metadata after a long journal name is still found and repeated
    type suffixes cannot rescan the same text (near-linear in entry length).
    Each ``[CODE].`` (or ``[CODE]。``) must then be preceded by a plausible
    author field ending at the entry's first full stop and followed by one of
    those fields: a complete place/publisher pair, a name followed by a comma
    and a publication year, an access date, or a URL. A newspaper field
    (masthead + full date) must be attached to ``[N]`` / ``[N/OL]`` and close
    the entry, and an online-first journal field (name + full date) to
    ``[J]`` / ``[J/OL]`` with a DOI or URL starting directly after the date's
    field close; elsewhere the same shape is prose.
    """
    suffix_matches = list(_ZH_TYPE_SUFFIX_RE.finditer(entry))
    if not suffix_matches:
        return False
    field_positions = [m.start() for m in _ZH_ENTRY_FIELD_RE.finditer(entry)]
    for match in suffix_matches:
        head = entry[: min(match.start(), _ZH_AUTHOR_MAX_CHARS + 2)]
        boundary = re.search(r"[.．。]", head)
        if boundary is None:
            continue
        author = head[: boundary.start()]
        if not (1 <= len(author.strip()) <= _ZH_AUTHOR_MAX_CHARS):
            continue
        if HAN_RE.search(author) is None or _ZH_AUTHOR_DIGIT_RE.search(author):
            continue
        if "[" in author or "]" in author:
            continue
        if bisect_left(field_positions, match.end()) < len(field_positions):
            return True
        field_type = match.group(1).split("/", 1)[0]
        if field_type == "N":
            newspaper = _ZH_NEWSPAPER_FIELD_RE.match(entry, match.end())
            # A masthead + full date is entry evidence only when it closes the
            # entry, allowing just structured trailing metadata (an attached
            # URL or a language note). A prose label ("校准日期，2021-03-15。
            # 第一组试验…") keeps running past the date and is not one.
            if newspaper is not None:
                trailer = _ZH_NEWSPAPER_TRAILER_RE.match(entry, newspaper.end())
                if _ZH_ENTRY_END_RE.match(entry, trailer.end()):
                    return True
        elif field_type == "J":
            journal = _ZH_JOURNAL_FIELD_RE.match(entry, match.end())
            # The corroborating identifier must start directly after the
            # field's date close ("…2024-09-12. DOI: …" / "…2024-09-12, DOI:
            # …"): an identifier buried in a later sentence belongs to that
            # sentence, not to the field. Offset matching keeps the suffix
            # loop linear: no candidate copies the entry's remaining text.
            if journal is not None and _zh_journal_name_is_plausible(
                journal.group(1)
            ):
                tail_start = _ZH_LEADING_SPACE_RE.match(entry, journal.end()).end()
                if DOI_RE.match(entry, tail_start) or URL_RE.match(entry, tail_start):
                    return True
    return False


def _zh_reference_entry_count(text):
    """Count line-start Chinese bibliography entries that carry entry evidence.

    Each candidate entry is its continuation lines joined with a space, so a
    year or page range wrapped by PDF extraction still matches; the candidate
    ends at the next "[n]" marker or a blank line, so evidence cannot leak into
    a neighbouring entry. Width-folded (NFKC) so full-width markers (［１］,
    ［Ｊ］) match the ASCII patterns. The fold is local to this count; en/ru
    text has no Han-initial entries, so their count is unaffected.
    """
    folded = unicodedata.normalize("NFKC", text or "")
    count = 0
    in_entry = False
    han_start = False
    entry_lines = []

    def close_entry():
        nonlocal count
        if not (in_entry and han_start):
            return
        entry = " ".join(entry_lines).strip()
        if _ZH_ENTRY_EVIDENCE_RE.search(entry) or _zh_type_suffix_evidence(entry):
            count += 1

    for line in folded.splitlines():
        marker = _ZH_ENTRY_MARKER_RE.match(line)
        if marker:
            close_entry()
            rest = line[marker.end():]
            in_entry = True
            han_start = bool(HAN_RE.match(rest))
            entry_lines = [rest] if rest else []
        elif not line.strip():
            close_entry()
            in_entry = False
            entry_lines = []
        elif in_entry:
            entry_lines.append(line.strip())
    close_entry()
    return count


def reference_entry_count(text):
    """Count bibliography ENTRIES: "[12] A. Author" or a "Surname, I." line.

    Deliberately not a count of citation *mentions*. Review prose cites in
    every paragraph, so mentions cannot distinguish a page of physics from the
    reference list at its end; entry shape can. See `reject_references`.
    Chinese line-start entries are counted separately because their evidence
    test (marker or year/volume fields) is stricter than a bare "[n]" line.
    """
    return len(REFERENCE_ENTRY_RE.findall(text)) + _zh_reference_entry_count(text)


def reject_references(row, cfg):
    """Reject bibliographies, by entry DOMINANCE rather than by a raw count.

    Shared by the source gate (pre-translation) and this post-translation pass
    so a chunk cannot be approved by one and discarded by the other -- the
    second verdict would arrive after the translation was already paid for.
    """
    if not is_enabled(cfg, "filters.reference_filter"):
        return None
    en_text = row["en"]

    if REFERENCE_HEADING_ZH_RE.match(en_text.strip()):
        return "reference_like"

    if REFERENCE_HEADING_RE.match(en_text.strip()) and word_count(en_text) <= int(
        cfg_get(cfg, "filters.reference_filter.heading_only_max_words", 3)
    ):
        return "reference_like"

    entries = reference_entry_count(en_text)
    if entries >= int(
        cfg_get(cfg, "filters.reference_filter.min_reference_entries", 3)
    ) and 1000 * entries / max(len(en_text), 1) >= float(
        cfg_get(cfg, "filters.reference_filter.min_entry_density_per_1k", 6.0)
    ):
        return "reference_like"

    return None


def cjk_kana_share(text):
    """Kana share of all CJK (Han + kana) characters; 0.0 when there is no CJK.

    A Chinese chunk is Han-dominant (share ~0). A Japanese chunk mixes in kana
    (typically 30-50% of its CJK characters), so a Chinese-only pipeline rejects
    it while keeping Chinese documents that carry a small Japanese abstract.
    """
    han = len(HAN_RE.findall(text or ""))
    kana = len(KANA_RE.findall(text or ""))
    total = han + kana
    return (kana / total) if total else 0.0


def source_document_language_reason(
    full_text,
    source_language,
    *,
    min_doc_cyrillic_ratio=0.15,
    min_doc_han_ratio=0.15,
    max_doc_kana_share=0.20,
):
    """Document-level foreign-language quarantine reason, or None.

    Shared by the PDF ingester for ``source_language: ru`` (Cyrillic share) and
    ``source_language: zh`` (Han share + kana share).

    Russian documents shorter than 100 non-whitespace characters are never
    judged (too little signal). Chinese uses the thresholds at any length that
    passed the ingester's minimum-text check: a short Japanese PDF (below the
    100-character guard) would otherwise be admitted, and the chunk gate allows
    Japanese classification by design, leaving no later document-level veto.
    """
    text = full_text or ""
    lang = str(source_language or "").strip().lower()
    if lang in ("ru", "russian"):
        if len(text.strip()) < 100:
            return None
        ratio = char_ratio(CYRILLIC_RE, text)
        if ratio < min_doc_cyrillic_ratio:
            return (
                "foreign_language_document "
                f"(cyrillic_ratio={ratio:.3f} < {min_doc_cyrillic_ratio:.2f})"
            )
        return None
    if lang in ("zh", "chinese", "zho", "cmn", "中文"):
        han = char_ratio(HAN_RE, text)
        if han < min_doc_han_ratio:
            return (
                "foreign_language_document "
                f"(han_ratio={han:.3f} < {min_doc_han_ratio:.2f})"
            )
        kana = cjk_kana_share(text)
        if KANA_RE.search(text) and kana > max_doc_kana_share:
            return (
                "foreign_language_document "
                f"(kana_share={kana:.3f} > {max_doc_kana_share:.2f})"
            )
        return None
    return None


def source_script_ok(text, cfg, *, short=None):
    """True when the source text carries a usable dominant script for the configured source language.

    - For Russian sources (source_language='ru' or when allowed contains Russian without English):
      requires Cyrillic content (char_ratio(CYRILLIC_RE) >= min_cyr). Pure Latin/English text is rejected.
    - For Chinese sources (source_language='zh'): requires Han content
      (char_ratio(HAN_RE) >= min_han). Japanese is quarantined at DOCUMENT level
      (source_document_language_reason measures kana share over the whole PDF),
      because a Chinese paper quoting Japanese fragments is indistinguishable
      from Japanese chunk-by-chunk.
    - For English sources (source_language='en'):
      requires Latin content (char_ratio(LATIN_RE) >= min_en).
    - If unspecified, falls back to checking configured thresholds.
    """
    if short is None:
        short = word_count(text) <= int(cfg_get(cfg, "filters.short_text_policy.max_en_words", 3))
    min_en = float(
        cfg_get(
            cfg,
            "filters.language_validation.short_text_min_en_latin_ratio"
            if short
            else "filters.language_validation.min_en_latin_ratio",
            0.20 if short else 0.30,
        )
    )
    min_cyr = float(
        cfg_get(
            cfg,
            "filters.language_validation.short_text_min_source_cyrillic_ratio"
            if short
            else "filters.language_validation.min_source_cyrillic_ratio",
            0.0,
        )
    )
    min_han = float(
        cfg_get(
            cfg,
            "filters.language_validation.short_text_min_source_han_ratio"
            if short
            else "filters.language_validation.min_source_han_ratio",
            0.20 if short else 0.30,
        )
    )
    src_lang = str(
        cfg_get(cfg, "filters.language_validation.source_language", "")
        or cfg_get(cfg, "source_language", "")
        or cfg_get(cfg, "translate.source_language", "")
    ).strip().lower()

    if not src_lang:
        allowed = [
            str(x).strip().lower()
            for x in cfg_get(cfg, "filters.foreign_language_filter.allowed", [])
        ]
        if "russian" in allowed and "english" not in allowed:
            src_lang = "ru"
        elif "chinese" in allowed and "english" not in allowed:
            src_lang = "zh"
        elif "english" in allowed and "russian" not in allowed and "chinese" not in allowed:
            src_lang = "en"

    if src_lang in ("ru", "russian"):
        effective_min_cyr = min_cyr if min_cyr > 0 else (0.20 if short else 0.30)
        return char_ratio(CYRILLIC_RE, text) >= effective_min_cyr

    if src_lang in ("zh", "chinese", "zho", "cmn", "中文"):
        return char_ratio(HAN_RE, text) >= min_han

    if src_lang in ("en", "english"):
        return char_ratio(LATIN_RE, text) >= min_en

    if min_cyr <= 0:
        return char_ratio(LATIN_RE, text) >= min_en
    return char_ratio(LATIN_RE, text) >= min_en or char_ratio(CYRILLIC_RE, text) >= min_cyr


ZH_SOURCE_ALIASES = ("zh", "chinese", "zho", "cmn", "中文")
# Pre-Chinese-support lingua candidate set. Chinese/Japanese are added only for
# a zh pipeline (see foreign_language_candidates): with them enabled for every
# pipeline, a Russian chunk quoting Han could be classified Chinese and rejected.
# The two callers had different fallbacks before this feature; each passes its
# own so a gate config that omits `languages` keeps its original verdict.
FOREIGN_LANGUAGE_BASELINE = [
    "English",
    "Russian",
    "French",
    "German",
    "Spanish",
    "Italian",
]
SOURCE_GATE_FOREIGN_LANGUAGE_BASELINE = [
    "English",
    "French",
    "German",
    "Spanish",
    "Italian",
]


def source_language_of(cfg):
    """Configured pipeline source language, lowercased ('' when unset)."""
    return str(
        cfg_get(cfg, "source_language", "")
        or cfg_get(cfg, "filters.language_validation.source_language", "")
        or cfg_get(cfg, "translate.source_language", "")
    ).strip().lower()


def foreign_language_candidates(cfg, src_lang, default=None):
    """lingua candidate languages for this pipeline.

    The YAML list is the en/ru baseline; Chinese and Japanese are appended for a
    zh pipeline. Scoping them keeps a non-Chinese pipeline's detector identical
    to the pre-Chinese-support one. ``default`` is the caller's legacy fallback
    for a gate config without a ``languages`` key.
    """
    names = [
        str(name).strip()
        for name in cfg_get(
            cfg,
            "filters.foreign_language_filter.languages",
            FOREIGN_LANGUAGE_BASELINE if default is None else default,
        )
    ]
    if src_lang in ZH_SOURCE_ALIASES:
        present = {name.upper() for name in names}
        for extra in ("Chinese", "Japanese"):
            if extra.upper() not in present:
                names.append(extra)
    return names


def foreign_language_allowed(cfg, src_lang):
    """Accepted lingua language names for this pipeline."""
    if src_lang in ("ru", "russian"):
        return ["Russian"]
    if src_lang in ZH_SOURCE_ALIASES:
        # lingua frequently labels Chinese prose containing a Japanese quote (or
        # just a Latin abstract) as Japanese. Chinese-only filtering happens one
        # level up, on the whole document's kana share
        # (source_document_language_reason), where the signal is reliable.
        return ["Chinese", "Japanese"]
    if src_lang in ("en", "english"):
        return ["English"]
    return [
        str(name).strip()
        for name in cfg_get(cfg, "filters.foreign_language_filter.allowed", ["English"])
    ]


def reject_foreign_language(row, cfg):
    """Rejects chunks whose dominant source language is confidently not in the allowed list."""
    if not is_enabled(cfg, "filters.foreign_language_filter"):
        return None
    min_words = int(cfg_get(cfg, "filters.foreign_language_filter.min_words", 5))
    src_text = row.get("en", "")
    if word_count(src_text) < min_words:
        return None

    try:
        from source_gate import _get_detector, Language
    except ImportError:
        return None

    if Language is None:
        return None

    src_lang = source_language_of(cfg)
    detector = _get_detector(foreign_language_candidates(cfg, src_lang))
    if detector is None:
        return None

    min_conf = float(
        cfg_get(cfg, "filters.foreign_language_filter.min_confidence", 0.65)
    )
    allowed_langs = {
        getattr(Language, name.strip().upper())
        for name in foreign_language_allowed(cfg, src_lang)
        if hasattr(Language, name.strip().upper())
    }
    if not allowed_langs:
        allowed_langs = {Language.ENGLISH}

    ranked = detector.compute_language_confidence_values(src_text)
    if (
        ranked
        and ranked[0].language not in allowed_langs
        and ranked[0].value >= min_conf
    ):
        return "non_english_language"

    return None


def reject_language(row, cfg):
    if not is_enabled(cfg, "filters.language_validation"):
        return None
    short_pair = is_short_pair(row["en"], row["fa"], cfg)
    min_fa = float(
        cfg_get(
            cfg,
            "filters.language_validation.short_text_min_fa_arabic_ratio"
            if short_pair
            else "filters.language_validation.min_fa_arabic_ratio",
            0.20 if short_pair else 0.25,
        )
    )
    if not source_script_ok(row["en"], cfg, short=short_pair):
        return "low_english_latin_signal"

    fa_arabic = char_ratio(ARABIC_RE, row["fa"])
    if fa_arabic < min_fa:
        return "low_persian_script_signal"

    if cfg_get(cfg, "filters.language_validation.reject_probable_swaps", True):
        en_latin = char_ratio(LATIN_RE, row["en"])
        en_cyr = char_ratio(CYRILLIC_RE, row["en"])
        en_han = char_ratio(HAN_RE, row["en"])
        en_arabic = char_ratio(ARABIC_RE, row["en"])
        source_signal = max(en_latin, en_cyr, en_han)
        fa_latin = char_ratio(LATIN_RE, row["fa"])
        fa_cyr = char_ratio(CYRILLIC_RE, row["fa"])
        fa_source_signal = max(fa_latin, fa_cyr)
        if en_arabic > source_signal and fa_source_signal > fa_arabic:
            return "probable_language_swap"

    return None


def reject_length(row, cfg):
    if not is_enabled(cfg, "filters.length_filter"):
        return None
    en_len = len(row["en"])
    fa_len = len(row["fa"])
    if en_len < int(cfg_get(cfg, "filters.length_filter.min_en_chars", 1)):
        return "en_too_short"
    if fa_len < int(cfg_get(cfg, "filters.length_filter.min_fa_chars", 1)):
        return "fa_too_short"
    if en_len > int(cfg_get(cfg, "filters.length_filter.max_en_chars", 8000)):
        return "en_too_long"
    if char_ratio(HAN_RE, row["en"]) >= 0.20:
        max_fa = int(cfg_get(cfg, "filters.length_filter.max_fa_cjk_chars", 16000))
    else:
        max_fa = int(cfg_get(cfg, "filters.length_filter.max_fa_chars", 10000))
    if fa_len > max_fa:
        return "fa_too_long"
    return None


def reject_short_text(row, cfg):
    if not is_enabled(cfg, "filters.short_text_policy"):
        return None
    if not is_short_pair(row["en"], row["fa"], cfg):
        return None

    combined = f"{row['en']} {row['fa']}".strip()
    en_hash = normalize_for_hash(row["en"])

    if cfg_get(cfg, "filters.short_text_policy.reject_numeric_only", True):
        compact = re.sub(r"\s+", "", combined)
        if compact and all(ch.isdigit() or unicodedata.category(ch).startswith("P") for ch in compact):
            return "short_numeric_only"

    if cfg_get(cfg, "filters.short_text_policy.reject_punctuation_only", True):
        if PUNCT_ONLY_RE.fullmatch(combined):
            return "short_punctuation_only"

    if cfg_get(cfg, "filters.short_text_policy.reject_boilerplate_only", True):
        boilerplate = {
            normalize_for_hash(term)
            for term in cfg_get(cfg, "filters.artifact_filter.boilerplate_terms", [])
        }
        if en_hash in boilerplate:
            return "short_boilerplate_only"

    if cfg_get(cfg, "filters.short_text_policy.reject_person_name_like", True):
        if PERSON_NAME_RE.fullmatch(row["en"]) and word_count(row["fa"]) <= 4:
            return "short_person_name_like"

    min_alpha = float(cfg_get(cfg, "filters.short_text_policy.require_min_alpha_ratio", 0.50))
    if alpha_ratio(combined) < min_alpha:
        return "short_low_alpha_ratio"

    return None


def duplicate_line_ratio(text, min_words=0, min_chars=0):
    """Measure repeated prose lines, excluding short formula/layout fragments."""
    lines = [
        normalize_for_hash(line)
        for line in text.splitlines()
        if line.strip()
        and word_count(line) >= min_words
        and len(normalize_for_hash(line)) >= min_chars
    ]
    if len(lines) < 2:
        return 0.0
    counts = Counter(lines)
    duplicate_lines = sum(count for line, count in counts.items() if count > 1)
    return duplicate_lines / len(lines)


def ngram_repetition_ratio(text, ngram_size, min_tokens):
    tokens = token_words(text)
    if len(tokens) < min_tokens or len(tokens) < ngram_size:
        return 0.0
    ngrams = [tuple(tokens[i : i + ngram_size]) for i in range(len(tokens) - ngram_size + 1)]
    counts = Counter(ngrams)
    repeated = sum(count - 1 for count in counts.values() if count > 1)
    return repeated / len(ngrams)


def reject_repetition(row, cfg):
    if not is_enabled(cfg, "filters.repetition_filter"):
        return None
    max_run = int(cfg_get(cfg, "filters.repetition_filter.max_repeated_char_run", 8))
    repeated_char_re = re.compile(REPEATED_CHAR_RE_TEMPLATE.format(min_run=max_run))
    combined = f"{row['en']}\n{row['fa']}"
    if repeated_char_re.search(combined):
        return "repeated_character_run"

    max_line_ratio = float(cfg_get(cfg, "filters.repetition_filter.max_duplicate_line_ratio", 0.50))
    min_words = int(cfg_get(cfg, "filters.repetition_filter.min_duplicate_line_words", 3))
    min_chars = int(cfg_get(cfg, "filters.repetition_filter.min_duplicate_line_chars", 12))
    if max(
        duplicate_line_ratio(row["en"], min_words, min_chars),
        duplicate_line_ratio(row["fa"], min_words, min_chars),
    ) > max_line_ratio:
        return "duplicate_line_repetition"

    ngram_size = int(cfg_get(cfg, "filters.repetition_filter.ngram_size", 4))
    min_tokens = int(cfg_get(cfg, "filters.repetition_filter.min_tokens_for_ngram_check", 12))
    max_ngram_ratio = float(cfg_get(cfg, "filters.repetition_filter.max_ngram_repetition_ratio", 0.35))
    if max(
        ngram_repetition_ratio(row["en"], ngram_size, min_tokens),
        ngram_repetition_ratio(row["fa"], ngram_size, min_tokens),
    ) > max_ngram_ratio:
        return "ngram_repetition"

    return None


def reject_math_policy(row, cfg):
    if not is_enabled(cfg, "filters.math_policy"):
        return None

    en_spans = row["_en_math_spans"]
    fa_spans = row["_fa_math_spans"]
    min_prose_words = int(cfg_get(cfg, "filters.math_policy.min_prose_words", 3))

    if cfg_get(cfg, "filters.math_policy.reject_math_only", True):
        if (en_spans and prose_word_count(row["en"]) < min_prose_words) or (
            fa_spans and prose_word_count(row["fa"]) < min_prose_words
        ):
            return "math_only"

    if (
        cfg_get(cfg, "filters.math_policy.require_exact_math_spans", True)
        and row["math_parse_status"] == "parsed"
        and en_spans
        and row["math_match_status"] != "matched"
    ):
        return "math_spans_changed"

    return None


def source_copy_ratio(en_text, fa_text):
    en_tokens = set(token_words(en_text))
    fa_tokens = set(token_words(fa_text))
    source_script_tokens = {
        tok for tok in fa_tokens if LATIN_RE.search(tok) or CYRILLIC_RE.search(tok)
    }
    if not en_tokens:
        return 0.0
    return len(en_tokens & source_script_tokens) / len(en_tokens)


def reject_pair_consistency(row, cfg):
    if not is_enabled(cfg, "filters.pair_consistency"):
        return None
    en_len = len(row["en"])
    fa_len = len(row["fa"])
    if en_len == 0:
        return "missing_en"

    short_pair = is_short_pair(row["en"], row["fa"], cfg)
    min_ratio = float(
        cfg_get(
            cfg,
            "filters.pair_consistency.short_text_min_fa_en_char_ratio"
            if short_pair
            else "filters.pair_consistency.min_fa_en_char_ratio",
            0.05 if short_pair else 0.20,
        )
    )
    # Chinese is far denser than Persian: a Han character carries roughly a
    # Persian word, so zh->fa legitimately expands past the Latin/Cyrillic cap.
    cjk_source = char_ratio(HAN_RE, row["en"]) >= 0.20
    if cjk_source:
        max_ratio = float(
            cfg_get(
                cfg,
                "filters.pair_consistency.short_text_max_fa_cjk_en_char_ratio"
                if short_pair
                else "filters.pair_consistency.max_fa_cjk_en_char_ratio",
                16.00 if short_pair else 8.00,
            )
        )
    else:
        max_ratio = float(
            cfg_get(
                cfg,
                "filters.pair_consistency.short_text_max_fa_en_char_ratio"
                if short_pair
                else "filters.pair_consistency.max_fa_en_char_ratio",
                8.00 if short_pair else 4.00,
            )
        )
    ratio = fa_len / en_len
    if ratio < min_ratio:
        return "target_too_short_for_source"
    if ratio > max_ratio:
        return "target_too_long_for_source"

    max_copy = float(cfg_get(cfg, "filters.pair_consistency.max_source_copy_ratio", 0.35))
    if source_copy_ratio(row["en"], row["fa"]) > max_copy:
        return "source_copied_to_target"

    return None


FILTERS = (
    reject_required,
    reject_artifacts,
    reject_references,
    reject_language,
    reject_foreign_language,
    reject_length,
    reject_short_text,
    reject_repetition,
    reject_math_policy,
    reject_pair_consistency,
)


def normalize_fieldnames(fieldnames):
    if not fieldnames:
        return {}
    lower_map = {name.strip().lower(): name for name in fieldnames if name}
    aliases = {
        "id": ("id", "row_id", "translation_id"),
        "en": ("en", "english", "source", "source_text"),
        "fa": ("fa", "persian", "farsi", "target", "target_text"),
        "domain": ("domain", "field", "category"),
    }
    mapping = {}
    for canonical, names in aliases.items():
        for name in names:
            if name in lower_map:
                mapping[canonical] = lower_map[name]
                break
    return mapping


def open_output_paths(cfg):
    output_dir = cfg_get(cfg, "output.directory", ".")
    os.makedirs(output_dir, exist_ok=True)
    timestamp_format = cfg_get(cfg, "output.timestamp_format", "%Y%m%d_%H%M%S")
    timestamp = datetime.now().strftime(timestamp_format)
    csv_path = os.path.join(
        output_dir, f"{cfg_get(cfg, 'output.prefix', 'preprocessed_translations')}_{timestamp}.csv"
    )
    report_path = os.path.join(
        output_dir, f"{cfg_get(cfg, 'output.report_prefix', 'preprocess_report')}_{timestamp}.json"
    )
    return csv_path, report_path


def format_rate(count, elapsed):
    if elapsed <= 0:
        return "0.0/s"
    return f"{count / elapsed:,.1f}/s"


def progress_description(stats, start_time, cfg):
    total = stats["input_rows"]
    accepted = stats["accepted"]
    rejected = stats["rejected"]
    elapsed = max(time.monotonic() - start_time, 0.000001)
    accept_pct = accepted / total * 100 if total else 0.0
    reject_pct = rejected / total * 100 if total else 0.0
    description = (
        f"rows={total:,} clean={accepted:,} ({accept_pct:4.1f}%) "
        f"rejected={rejected:,} ({reject_pct:4.1f}%) "
        f"rate={format_rate(total, elapsed)}"
    )

    if cfg_get(cfg, "logging.progress.include_top_rejection_reasons", True):
        limit = int(cfg_get(cfg, "logging.progress.top_rejection_reasons", 5))
        top_reasons = stats["rejection_reasons"].most_common(limit)
        if top_reasons:
            reason_text = ", ".join(f"{reason}={count:,}" for reason, count in top_reasons)
            description = f"{description} | rejects: {reason_text}"
    return description


def make_progress(cfg):
    return Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(bar_width=None),
        TimeElapsedColumn(),
        console=CONSOLE,
        refresh_per_second=float(cfg_get(cfg, "logging.progress.refresh_per_second", 4)),
        transient=bool(cfg_get(cfg, "logging.progress.transient", False)),
    )


class _NullProgress:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def add_task(self, *args, **kwargs):
        return None

    def update(self, *args, **kwargs):
        return None


def percentile(values, pct):
    if not values:
        return 0
    sorted_values = sorted(values)
    index = int(round((len(sorted_values) - 1) * pct))
    return sorted_values[index]


def describe_lengths(values):
    if not values:
        return {"min": 0, "mean": 0.0, "median": 0.0, "p95": 0, "max": 0}
    return {
        "min": min(values),
        "mean": round(statistics.fmean(values), 2),
        "median": round(statistics.median(values), 2),
        "p95": percentile(values, 0.95),
        "max": max(values),
    }


def update_stats_for_accepted(stats, row):
    stats["accepted"] += 1
    stats["accepted_domains"][row["domain"]] += 1
    stats["en_lengths"].append(len(row["en"]))
    stats["fa_lengths"].append(len(row["fa"]))
    stats["en_words"].append(word_count(row["en"]))
    stats["fa_words"].append(word_count(row["fa"]))


def reject(stats, row, reason):
    stats["rejected"] += 1
    stats["rejection_reasons"][reason] += 1
    stats["rejected_domains"][row.get("domain") or "unknown"] += 1


def dedup_reason(row, cfg, seen):
    if not is_enabled(cfg, "deduplication"):
        return None
    if cfg_get(cfg, "deduplication.by_id", True):
        if row["id"] in seen["ids"]:
            return "duplicate_id"
    exact_pair = (row["en"], row["fa"])
    if cfg_get(cfg, "deduplication.by_exact_pair", True):
        if exact_pair in seen["exact_pairs"]:
            return "duplicate_exact_pair"
    normalized_pair_hash = stable_hash(normalize_for_hash(row["en"]), normalize_for_hash(row["fa"]))
    if cfg_get(cfg, "deduplication.by_normalized_pair", True):
        if normalized_pair_hash in seen["normalized_pairs"]:
            return "duplicate_normalized_pair"
    seen["pending"] = (exact_pair, normalized_pair_hash)
    return None


def mark_seen(row, cfg, seen):
    if not is_enabled(cfg, "deduplication"):
        return
    if cfg_get(cfg, "deduplication.by_id", True):
        seen["ids"].add(row["id"])
    exact_pair, normalized_pair_hash = seen.pop("pending", ((row["en"], row["fa"]), None))
    if cfg_get(cfg, "deduplication.by_exact_pair", True):
        seen["exact_pairs"].add(exact_pair)
    if cfg_get(cfg, "deduplication.by_normalized_pair", True):
        seen["normalized_pairs"].add(
            normalized_pair_hash
            or stable_hash(normalize_for_hash(row["en"]), normalize_for_hash(row["fa"]))
        )


def preprocess(input_path, cfg):
    csv_path, report_path = open_output_paths(cfg)
    start_time = time.monotonic()
    progress_every = int(cfg_get(cfg, "logging.progress.every_rows", 10000))
    stats = {
        "input_rows": 0,
        "accepted": 0,
        "rejected": 0,
        "rejection_reasons": Counter(),
        "accepted_domains": Counter(),
        "rejected_domains": Counter(),
        "en_lengths": [],
        "fa_lengths": [],
        "en_words": [],
        "fa_words": [],
    }
    seen = {
        "ids": set(),
        "exact_pairs": set(),
        "normalized_pairs": set(),
    }

    progress_enabled = is_enabled(cfg, "logging.progress")
    progress = make_progress(cfg) if progress_enabled else None

    if progress_enabled:
        CONSOLE.print(
            f"[bold]Preprocessing started[/bold]: input=[cyan]{input_path}[/cyan] "
            f"output=[cyan]{csv_path}[/cyan]"
        )

    progress_context = progress if progress is not None else _NullProgress()
    with progress_context as active_progress:
        task_id = (
            active_progress.add_task("rows=0 clean=0 (0.0%) rejected=0 (0.0%) rate=0.0/s", total=None)
            if progress_enabled
            else None
        )

        with open(input_path, "r", newline="", encoding="utf-8-sig") as src:
            reader = csv.DictReader(src)
            mapping = normalize_fieldnames(reader.fieldnames)
            missing = [col for col in CANONICAL_COLUMNS if col not in mapping]
            if missing:
                raise ValueError(
                    f"Input CSV is missing required column(s): {', '.join(missing)}. "
                    f"Detected columns: {reader.fieldnames}"
                )

            # Excel recognizes UTF-8 reliably only when the file starts with a
            # BOM; readers use utf-8-sig and remain compatible with plain UTF-8.
            with open(csv_path, "w", newline="", encoding="utf-8-sig") as dst:
                writer = csv.DictWriter(dst, fieldnames=OUTPUT_COLUMNS)
                writer.writeheader()

                for raw_row in reader:
                    stats["input_rows"] += 1
                    projected = {
                        canonical: raw_row.get(source, "")
                        for canonical, source in mapping.items()
                    }
                    row = canonicalize_row(projected, cfg)

                    reason = None
                    for filter_fn in FILTERS:
                        reason = filter_fn(row, cfg)
                        if reason:
                            break
                    if reason is None:
                        reason = dedup_reason(row, cfg, seen)

                    if reason:
                        reject(stats, row, reason)
                    else:
                        writer.writerow({col: row[col] for col in OUTPUT_COLUMNS})
                        update_stats_for_accepted(stats, row)
                        mark_seen(row, cfg, seen)

                    if (
                        progress_enabled
                        and progress_every > 0
                        and stats["input_rows"] % progress_every == 0
                    ):
                        active_progress.update(
                            task_id,
                            completed=stats["input_rows"],
                            description=progress_description(stats, start_time, cfg),
                        )

        if progress_enabled:
            active_progress.update(
                task_id,
                completed=stats["input_rows"],
                description=progress_description(stats, start_time, cfg),
            )

    report = build_report(input_path, csv_path, cfg, stats)
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    return csv_path, report_path, report


def build_report(input_path, csv_path, cfg, stats):
    total = stats["input_rows"]
    accepted = stats["accepted"]
    rejected = stats["rejected"]
    domain_report = []
    all_domains = set(stats["accepted_domains"]) | set(stats["rejected_domains"])
    for domain in sorted(all_domains):
        accepted_count = stats["accepted_domains"][domain]
        rejected_count = stats["rejected_domains"][domain]
        domain_total = accepted_count + rejected_count
        domain_report.append(
            {
                "domain": domain,
                "accepted": accepted_count,
                "rejected": rejected_count,
                "accepted_pct_of_total": round(accepted_count / accepted * 100, 2)
                if accepted
                else 0.0,
                "rejection_rate": round(rejected_count / domain_total * 100, 2)
                if domain_total
                else 0.0,
            }
        )

    return {
        "version": CURRENT_VERSION,
        "input_path": input_path,
        "output_path": csv_path,
        "config_version": cfg_get(cfg, "version", None),
        "summary": {
            "input_rows": total,
            "accepted": accepted,
            "rejected": rejected,
            "acceptance_rate": round(accepted / total * 100, 2) if total else 0.0,
            "rejection_rate": round(rejected / total * 100, 2) if total else 0.0,
        },
        "rejection_reasons": [
            {"reason": reason, "count": count, "pct_of_rejected": round(count / rejected * 100, 2) if rejected else 0.0}
            for reason, count in stats["rejection_reasons"].most_common()
        ],
        "domains": domain_report,
        "length_stats": {
            "en_chars": describe_lengths(stats["en_lengths"]),
            "fa_chars": describe_lengths(stats["fa_lengths"]),
            "en_words": describe_lengths(stats["en_words"]),
            "fa_words": describe_lengths(stats["fa_words"]),
        },
    }


def print_report(csv_path, report_path, report):
    summary = report["summary"]
    CONSOLE.print()
    CONSOLE.print(f"[bold green]Preprocess complete[/bold green] → [cyan]{csv_path}[/cyan]")
    CONSOLE.print(f"[bold]JSON report[/bold] → [cyan]{report_path}[/cyan]")

    summary_table = Table(title="Summary", show_header=True, header_style="bold")
    summary_table.add_column("Metric")
    summary_table.add_column("Value", justify="right")
    summary_table.add_column("Percent", justify="right")
    summary_table.add_row("Total input", f"{summary['input_rows']:,}", "100.0%")
    summary_table.add_row(
        "Clean exported",
        f"{summary['accepted']:,}",
        f"{summary['acceptance_rate']:5.1f}%",
    )
    summary_table.add_row(
        "Rejected",
        f"{summary['rejected']:,}",
        f"{summary['rejection_rate']:5.1f}%",
    )
    CONSOLE.print(summary_table)

    reasons_table = Table(title="Rejection Reasons", show_header=True, header_style="bold")
    reasons_table.add_column("Reason")
    reasons_table.add_column("Count", justify="right")
    reasons_table.add_column("% rejected", justify="right")
    if report["rejection_reasons"]:
        for item in report["rejection_reasons"]:
            reasons_table.add_row(
                item["reason"],
                f"{item['count']:,}",
                f"{item['pct_of_rejected']:5.1f}%",
            )
    else:
        reasons_table.add_row("none", "0", "0.0%")
    CONSOLE.print(reasons_table)

    domains_table = Table(title="Clean Chunks Per Domain", show_header=True, header_style="bold")
    domains_table.add_column("Domain")
    domains_table.add_column("Clean", justify="right")
    domains_table.add_column("% clean", justify="right")
    domains_table.add_column("Reject rate", justify="right")
    domains = sorted(report["domains"], key=lambda item: item["accepted"], reverse=True)
    if domains:
        for item in domains:
            domains_table.add_row(
                item["domain"],
                f"{item['accepted']:,}",
                f"{item['accepted_pct_of_total']:5.1f}%",
                f"{item['rejection_rate']:5.1f}%",
            )
    else:
        domains_table.add_row("none", "0", "0.0%", "0.0%")
    CONSOLE.print(domains_table)

    lengths = report["length_stats"]
    length_table = Table(title="Accepted Length Stats", show_header=True, header_style="bold")
    length_table.add_column("Field")
    length_table.add_column("Mean", justify="right")
    length_table.add_column("Median", justify="right")
    length_table.add_column("P95", justify="right")
    length_table.add_column("Max", justify="right")
    length_table.add_row(
        "en chars",
        f"{lengths['en_chars']['mean']:,}",
        f"{lengths['en_chars']['median']:,}",
        f"{lengths['en_chars']['p95']:,}",
        f"{lengths['en_chars']['max']:,}",
    )
    length_table.add_row(
        "fa chars",
        f"{lengths['fa_chars']['mean']:,}",
        f"{lengths['fa_chars']['median']:,}",
        f"{lengths['fa_chars']['p95']:,}",
        f"{lengths['fa_chars']['max']:,}",
    )
    CONSOLE.print(length_table)


def main():
    parser = argparse.ArgumentParser(
        description="Preprocess exported English→Persian translation CSV for LLM fine-tuning."
    )
    parser.add_argument("input_path", help="Input CSV from export_translations.py")
    parser.add_argument(
        "--config",
        default="preprocess_translations.yaml",
        help="Preprocessing YAML config path",
    )
    parser.add_argument(
        "--source-language",
        default=None,
        help="Source language override ('en', 'ru', or 'zh')",
    )
    args = parser.parse_args()

    cfg = load_config(args.config)
    if args.source_language:
        cfg["source_language"] = args.source_language
    csv_path, report_path, report = preprocess(args.input_path, cfg)
    print_report(csv_path, report_path, report)


if __name__ == "__main__":
    main()
