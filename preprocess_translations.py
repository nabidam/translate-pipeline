import argparse
import csv
import hashlib
import json
import os
import re
import statistics
import time
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from itertools import accumulate, chain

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
# Count Han across PDF line wraps, Chinese punctuation and scientific notation.
# Persian words and quotation marks still separate spans.
_TARGET_HAN_SPAN_RE = re.compile(
    HAN_RE.pattern
    + r"(?:[\s,，、.。!?！？:：;；%％٪‰°/+±−–\-^*×=·~]*" + HAN_RE.pattern + r")*"
)
_TARGET_MEASUREMENT = r"\d+(?:[.,٫]\d+)?(?:\s*[°µμ%％٪‰A-Za-z][A-Za-z\d/·^−\-]*)?"
_TARGET_MEASUREMENT_RE = re.compile(
    r"[(（][ \t]*[+−\-]?" + _TARGET_MEASUREMENT + r"[ \t]*[)）]|" + _TARGET_MEASUREMENT
)
_HAN_RUN_RE = re.compile(HAN_RE.pattern + "+")
_HAN_NAME_LIST = _HAN_RUN_RE.pattern + r"(?:[ \t]*[,，、][ \t]*" + _HAN_RUN_RE.pattern + r")*"
_TARGET_HAN_NAMES_RE = re.compile(
    r"[(（][ \t]*" + _HAN_NAME_LIST + r"[ \t]*[)）]"
    + "".join(
        f"|{opening}{_HAN_RUN_RE.pattern}{closing}"
        for opening, closing in ("«»", "“”", "「」", "『』", '""')
    )
)
ALPHA_RE = re.compile(r"[^\W\d_]", re.UNICODE)
URL_RE = re.compile(r"https?://|www\.", re.IGNORECASE)
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", re.IGNORECASE)
DOI_RE = re.compile(r"\b(?:doi\s*:?\s*)?10\.\d{4,9}/[-._;()/:A-Z0-9]+\b", re.IGNORECASE)
# Pair-level artifact ceilings (`reject_artifacts` counts en + fa). The source
# gate must derive its own ceiling from the same numbers (see
# `source_gate.source_pair_allowance`) so a chunk cannot pass the gate and then
# be discarded after the translation was paid for. Keep these in sync with
# `preprocess_translations.yaml`; they are the fallback when a key is absent.
DEFAULT_MAX_URL_COUNT = 2
DEFAULT_MAX_EMAIL_COUNT = 2
DEFAULT_MAX_DOI_COUNT = 2
# A bibliography ENTRY, in the two shapes reference lists actually take:
# numbered ("[253] A. Czarnecki, Phys. Rev...") and author-initial at line start
# ("Wakeford, R. and Little, M. P. (2003). ..."). Inline citations in prose
# ("as shown in [41,50]") never take this shape, which is what separates a
# reference list from a page of prose that happens to cite one. The Latin
# classes cover Western European diacritics so French entries ("[1] É. Galois",
# "Lefèvre, J.", "Benoît, A.") match too.
_REF_ENTRY_UPPER = (
    r"A-Z\u00C0-\u00D6\u00D8-\u00DE\u0100-\u017F\u0410-\u042F\u0401"
)
_REF_ENTRY_LOWER = (
    r"a-z\u00DF-\u00F6\u00F8-\u00FF\u0100-\u017F\u0410-\u044F\u0401\u0451"
)
REFERENCE_ENTRY_RE = re.compile(
    r"(?:^|\s)\[\d{1,3}\]\s+[" + _REF_ENTRY_UPPER + r"]"
    r"|(?m:^\s*\d{1,3}\.\s+(?:[" + _REF_ENTRY_UPPER + r"]\.\s*)+"
    r"[" + _REF_ENTRY_UPPER + r"][" + _REF_ENTRY_LOWER + r"])"
    r"|(?m:^\s*\d{1,3}\.\s+[" + _REF_ENTRY_UPPER + r"]"
    r"[" + _REF_ENTRY_LOWER + r"'\-]{1,25},?\s+"
    r"(?:[" + _REF_ENTRY_UPPER + r"]\.\s*)+)"
    r"|(?m:^)[" + _REF_ENTRY_UPPER + r"]"
    r"[" + _REF_ENTRY_UPPER + _REF_ENTRY_LOWER + r"'\-]{1,20},\s+"
    r"(?:[" + _REF_ENTRY_UPPER + r"]\.\s*)+"
)
# A Chinese bibliography ENTRY starts a line with "[n]" then Han, and carries
# bibliographic evidence: a GB/T 7714 publication-type code used as a title
# suffix ("题名[J]." / "题名[EB/OL].") or a year with volume/issue or page
# fields ("2023, 72(10): 1-10"). Neither the marker alone nor any bracketed
# token is enough: PDF extraction wraps prose mid-line, so ordinary text can
# start a line with "[1]表明…" or name a matrix "[XYZ]". Evidence may span the
# entry's continuation lines.
_ZH_ENTRY_MARKER_RE = re.compile(r"^[^\S\r\n]*\[(\d{1,3})\][^\S\r\n]*")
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
_ZH_TYPE_CODE = r"\[(" + _ZH_PUBLICATION_TYPE + r")\]"
_ZH_TYPE_SUFFIX_RE = re.compile(_ZH_TYPE_CODE + r"[^\S\r\n]*[.．。]")
_ZH_ENTRY_EVIDENCE_HINT_RE = re.compile(_ZH_TYPE_CODE + r"|(?:19|20)\d{2}")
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
# Displayed URLs can have Unicode paths. Keep whitespace and bracketed type
# markers out of the URL so the next field cannot be scanned as part of it.
_ZH_LANGUAGE_NAME = (
    r"(?:English|Chinese|Russian|Japanese|Korean|Persian|French|German"
    r"|Spanish|Italian|Portuguese|Arabic)"
)
_ZH_LANGUAGE_NOTE = (
    r"\(\s*(?:(?i:(?:in\s+)?" + _ZH_LANGUAGE_NAME + r")(?:\s*[,;:]\s*[^()]{0,30})?"
    r"|(?:(?:简体|簡體|繁体|繁體)?中文|汉语|漢語)"
    r"(?:\s*[,;:、]\s*附\s*(?:英文|中文|日文|法文|俄文)\s*摘要)?"
    r")\s*\)"
)
# Keep internal RFC 3986 punctuation, including commas and semicolons. Stop
# at whitespace, citation brackets or unmatched parentheses, and leave
# terminal sentence punctuation outside the link.
_URL_BODY = r"[\w.~:/?#@!$&'*+,;=%\-]*"
_URL_TOKEN = (
    r"(?i:https?://|www\.)" + r"(?=\w)" + _URL_BODY
    + r"(?:\(" + _URL_BODY + r"\)" + _URL_BODY + r")*(?<![.!?:,;])"
)
_INLINE_URL_RE = re.compile(r"(?<![A-Za-z0-9_.])" + _URL_TOKEN)
_URL_WIDTH_FOLD_DELIMITERS = tuple("（），；：！？．")
_ZH_NEWSPAPER_TRAILER_RE = re.compile(
    r"(?:\s*(?:" + _URL_TOKEN + r"|" + _ZH_LANGUAGE_NOTE + r"|[.。;；,，]))*"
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
# A period-bearing token needs corroboration from the name: a leading initial,
# an abbreviation run, an internal-capital token or title-cased surrounding words.
_ZH_JOURNAL_PERIOD_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9&'\-]*\.")
_ZH_JOURNAL_INITIAL_START_RE = re.compile(r"^[A-Z]\.")
_ZH_JOURNAL_INTERNAL_CAPS_RE = re.compile(r"[A-Za-z][a-z][A-Z]")
_ZH_JOURNAL_TITLE_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9&'\-]*")
_ZH_JOURNAL_TITLE_CONNECTORS = {"a", "an", "and", "for", "in", "of", "on", "the", "to"}
_ZH_AUTHOR_DIGIT_RE = re.compile(r"\d")
_ZH_AUTHOR_MAX_CHARS = 40
REFERENCE_HEADING_RE = re.compile(
    r"^(?:references|bibliography|bibliographie"
    r"|références(?:\s+bibliographiques)?"
    r"|references\s+bibliographiques"
    r"|список\s+литературы|библиографический\s+список"
    r"|библиографические\s+ссылки|литература|参考文献|引用文献|参考资料)\b",
    re.IGNORECASE,
)
# A Chinese bibliography heading is the whole line, with optional Markdown
# heading markers ("参考文献：", "# 参考文献").
# Han-aware word counting sees that as 4+ words, past the heading word limit,
# so it is matched standalone instead of going through that limit.
REFERENCE_HEADING_ZH_RE = re.compile(
    r"(?:#{1,6}[ \t]+)?(?:\*\*)?(?:参考文献|參考文獻|引用文献|引用文獻|参考资料|參考資料)"
    r"(?:\*\*)?[ \t]*[:：]?(?:[ \t]+#{1,6})?"
)
# Academic headings end a citation even if extraction put both in one block.
_JA_ABSTRACT_TITLES = r"(?:要旨|抄録|概要|要約)"
_ZH_SECTION_HEADING = (
    r"^[ \t]*(?:#{1,6}[ \t]+\S"
    r"|(?:\*\*)?(?:\d+(?:\.\d+)*[.、]?[ \t]*)?"
    r"(?:摘要|引言|前言|緒論|绪论|关键词|關鍵詞|参考文献|參考文獻|(?i:abstract|keywords)|"
    + _JA_ABSTRACT_TITLES
    + r")(?:\*\*)?(?=[ \t]*(?:[:：]|$))"
    r"|(?:\*\*)?(?:附[录錄]|(?i:appendix))(?:[ \t]*[A-Z0-9一二三四五六七八九十]+)?"
    r"(?:[.、]?[ \t:：]+[^。！？\r\n]{1,80})?(?:\*\*)?[ \t]*$)"
)
_ZH_SECTION_HEADING_RE = re.compile(_ZH_SECTION_HEADING, re.MULTILINE)
_ZH_TIGHT_APPENDIX_RE = re.compile(
    r"(?:\*\*)?附[录錄][ \t]*[A-Z0-9一二三四五六七八九十]{1,6}[.、]?"
    + HAN_RE.pattern + r"[^\[\].。!?！？,，;；\r\n]{0,79}(?:\*\*)?"
)
_ZH_PAGE_HEADER_RE = re.compile(
    r"(?:#{1,6}[ \t]+)?(?:\*\*)?(" + HAN_RE.pattern + r"{6,24})"
    r"(?P<volumes>(?:[ \t]*第[ \t]*\d{1,4}[ \t]*[卷期]){1,2})?"
    r"(?:[ \t]+(?:\d{1,5}|(?P<labelled_page>第[ \t]*\d{1,5}[ \t]*[页頁])))?(?:\*\*)?"
)
_FOREIGN_ABSTRACT_HEADING_RE = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]+)?(?:\*\*)?(?:(?P<english>(?i:abstract))|" + _JA_ABSTRACT_TITLES
    + r")(?:\*\*)?[ \t]*(?:[:：][ \t]*|(?=$))",
    re.MULTILINE,
)
_ABSTRACT_END_RE = re.compile(
    r"\n[ \t]*\n|" + _ZH_SECTION_HEADING
    + r"|^[ \t]*(?:\*\*)?\d{1,2}(?:\.\d{1,2})*(?:[.、][ \t]*|[ \t]+)"
    + HAN_RE.pattern + r"{2,30}(?:\*\*)?[ \t]*$",
    re.MULTILINE,
)
_CJK_QUOTATION_RE = re.compile(
    r"「[^「」\n]*(?:\n[^「」\n]+)?」|『[^『』\n]*(?:\n[^『』\n]+)?』|“[^“”\n]*(?:\n[^“”\n]+)?”"
)
CONTROL_RE = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]")
CORRUPT_C0_RE = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x15\x17-\x19\x1B-\x1F\x7F]")
INLINE_SPACE_RE = re.compile(r"[ \t\f\v]+")
PUNCT_ONLY_RE = re.compile(r"^[\W_]+$", re.UNICODE)
REPEATED_CHAR_RE_TEMPLATE = r"([^\s])\1{{{min_run},}}"
TABLE_SEPARATORS_RE = re.compile(r"(\|.*\|)|(\t{2,})|(\s{3,}\S+\s{3,})")
# `||x||` norms and `|y|` absolute values are math, not table markup, and both
# satisfy `TABLE_SEPARATORS_RE`. A real table cell has whitespace around its
# bar, so a bar pair that encloses no space is dropped before counting: without
# this, prose about normed spaces tripped the 50% share rule once the reflow put
# several norms on one line (4 rows of the zh_papers export).
TABLE_MATH_BARS_RE = re.compile(r"\|\|[^|\n]{1,80}\|\||\|[^|\s\n]{1,24}\|")
# Match actual HTML/XML tags only. The earlier broad ``<[^>]+>`` pattern
# treated mathematical comparisons such as ``< 8 ... <111>`` as one tag, and
# the TeX branch rejected otherwise useful academic equations.
MARKUP_RE = re.compile(
    r"</?[A-Za-z][A-Za-z0-9:_-]*(?:\s+[A-Za-z_:][-A-Za-z0-9_:.]*(?:\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s<>]+))?)*\s*/?>"
)
PERSON_NAME_RE = re.compile(r"^[A-Z][a-z]+(?:\s+[A-Z]\.?)?(?:\s+[A-Z][a-z]+){0,2}$")
# --- page furniture and metadata lines (issues 4, 5, 6) -------------------
# A chunk from a journal PDF carries the running head, the printed page number,
# the DOI/ISSN/ISBN block and the author's biography. None of that is document
# content, and most of it repeats on every page of the same document. The lines
# are recognised and measured, never cut: `en` and `fa` are wrapped
# independently, so removing a line from one field and not from the other would
# desynchronise a translation pair. What is rejected instead is a row whose
# source is mostly furniture with almost nothing else left.
FURNITURE_METADATA_RE = re.compile(
    r"(?<![A-Za-z])(?:DOI|ISSN|ISBN|Accepted|Received|Published|Copyright)(?![A-Za-z])"
    r"|©|版权所有|版權所有|All rights reserved"
    r"|中图分类号|中圖分類號|文章编号|文章編號|文献标识码|文献标志码|引用格式"
    r"|第\s*\d+\s*[卷期]|收稿日期|修回日期",
    re.IGNORECASE,
)
FURNITURE_AUTHOR_START_RE = re.compile(
    r"^(?:作者简介|作者簡介|通讯作者|通訊作者|作者单位|作者單位|"
    r"Corresponding author|About the author|نویسندهٔ مسئول|نویسنده مسئول)"
)
FURNITURE_CONTACT_RE = re.compile(
    r"[\w.+-]+@[\w-]+\.[\w.-]+|\b\d{4}-\d{4}-\d{4}-\d{3}[\dXx]\b"
)
FURNITURE_AFFILIATION_RE = re.compile(
    r"大学|大學|学院|學院|研究所|研究院|重點實驗室|重点实验室|公司|集團|集团|"
    r"University|College|Institute|دانشگاه|پژوهشگاه"
)
FURNITURE_POSTAL_RE = re.compile(r"\b\d{6}\b\s*$")
FURNITURE_PAGE_RE = re.compile(
    r"^\s*(?:\d{1,4}|[-–—─]\s*\d{1,4}\s*[-–—─]|[（(]\s*\d{1,4}\s*[)）]"
    # Chinese journals print the footer as prose around the number ("第 12 页",
    # "第12页 共30页"), which the numeric forms above do not see.
    r"|第\s*\d{1,4}\s*[页頁](?:\s*[/／,，、]?\s*(?:共\s*)?\d{1,4}\s*[页頁])?"
    r")\s*$"
)
_FURNITURE_FOOTER_BODY = (
    r"(?:"
    r"[（(]\s*\d{1,4}\s*[)）]\s*\d{1,4}"
    r"|\d{1,4}\s*[（(]\s*\d{1,4}\s*[)）]"
    r"|[―—–─]\s*\d{1,4}\s*[―—–─]"
    r")"
)
FURNITURE_FOOTER_RE = re.compile(r"^\s*" + _FURNITURE_FOOTER_BODY + r"\s*$")
FURNITURE_RULE_RE = re.compile(r"^(?=.*[-–—─=_.·*~])[\s\-–—─=_.·*~]{2,}$")
# A running head is short, carries a number or a Latin word, and does not end a
# sentence. `1. 引言` and `2 研究方法` are headings even when a document repeats
# them, so numbered lines are not header candidates.
FURNITURE_HEADING_RE = re.compile(r"^\s*(?:\d+(?:\.\d+)*[.、．]?\s|第[一二三四五六七八九十百\d]+[章节節篇部])")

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
        # Arabic letter variants folded onto the Persian letter. These are the
        # same letter in Persian, so the fold costs nothing.
        "ي": "ی",
        "ى": "ی",
        "ك": "ک",
        "ة": "ه",
        "ۀ": "ه",
        "ٱ": "ا",
        "آ": "آ",
        # Arabic-Indic digits -> Persian digits.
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
# The four letters that carry a hamza seat — ئ (yeh), ؤ (waw), أ (alef),
# إ (alef) — must never appear in the map above. Folding them onto a seatless
# letter (`ئ→ی`, `ؤ→و`, `أ→ا`, `إ→ا`) destroys Persian orthography rather than
# normalizing it: مسئله/مسائل/مسئول/مسئولیت/تأثیر/تأمین/مؤثر/مؤلفه all lose a
# phonemic character, and nothing downstream can know which seat it was. That
# fold was live for the whole zh_papers export, where 53.5% of the Persian rows
# carry the damaged spelling; see docs/QUALITY_REVIEW_ZH_PAPERS_2026-12-16.md §5.
#
# Text that was folded before this fix is repaired by `repair_persian_hamza`
# below, which is a word-list job by necessity: ئ, ؤ and أ all collapsed into
# three different letters, so a character-level reverse map does not exist.
PERSIAN_HAMZA_REPAIRS: tuple[tuple[str, str], ...] = (
    # The eight forms reported by the reviewer, longest stem first so that
    # مسیولیت is never handled by the shorter مسیول rule.
    ("مسیولیت", "مسئولیت"),
    ("مسیول", "مسئول"),
    ("مسیله", "مسئله"),
    ("مسایل", "مسائل"),
    ("تاثیر", "تأثیر"),
    ("تامین", "تأمین"),
    ("موثر", "مؤثر"),
    ("مولفه", "مؤلفه"),
)
# Same defect, same cause, but not in the reported table: these seatless forms
# are also accepted spellings in Persian, so a corpus-wide rewrite needs an
# explicit decision before it is applied.
PERSIAN_HAMZA_REPAIRS_OPTIONAL: tuple[tuple[str, str], ...] = (
    ("موسسه", "مؤسسه"),
    ("مومنان", "مؤمنان"),
    ("مومن", "مؤمن"),
    ("مامور", "مأمور"),
    ("مولف", "مؤلف"),
    ("جزیی", "جزئی"),
    ("رییس", "رئیس"),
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


# --------------------------------------------------------------------------
# Paragraph reflow: undo the PDF's hard wrapping
# --------------------------------------------------------------------------
#
# A PDF column is ~35 Chinese characters wide, so the extractor emits a line
# break every 35 characters whether or not the sentence ended there. Those
# breaks are layout, not text: 20,559 rows of the zh_papers export carry them
# inside sentences (issue 3 in docs/QUALITY_REVIEW_ZH_PAPERS_2026-12-16.md), and
# they also make hundreds of chunks look truncated. Joining them back is
# lossless, which is why the fix is a reflow and not a filter.
#
# The other half of the job is *not* joining. A break is meaningful after a
# heading, a list item, a caption, a page number, a rule, a formula and a line
# of page furniture, and inside a table, where the extractor emits one cell per
# line. Every one of those is a rule below.
_REFLOW_SENTENCE_END = "。！？!?．.…；;：:”\"»›」』）)】》〉"
# A rule line may be spaced out ("─ ─"), which is how this export draws a page
# break. Without the spaces in the class, that line was treated as prose and
# joined to the sentence above it, which then looked truncated.
_REFLOW_RULE_LINE = re.compile(r"^(?=.*[-–—─=_.·*~])[\s\-–—─=_.·*~]{2,}$")
_REFLOW_PAGE_LINE = re.compile(
    r"^\s*(?:[（(]?\s*\d{1,4}\s*[)）]?|[-–—]\s*\d{1,4}\s*[-–—]"
    r"|第\s*\d{1,4}\s*[页頁]|(?:Page|p\.)\s*\d{1,4})\s*$"
)
_REFLOW_LIST_START = re.compile(
    r"^\s*(?:"
    r"[•·▪◦‣∙*]\s"                      # bullets
    r"|\d{1,3}[.)、．]\s?"               # 1.  2)  3、
    r"|[（(]\d{1,3}[)）]"                # (1)
    r"|[①-⑳]"                          # circled numbers
    r"|[一二三四五六七八九十]{1,3}[、.．]"   # 一、 二.
    r"|[۰-۹]{1,3}[.)、]"                # Persian numbering
    r")"
)
_REFLOW_HEADING_START = re.compile(
    r"^\s*(?:"
    r"第\s*[一二三四五六七八九十百\d]+\s*[章节節篇部讲講]"  # 第2章
    r"|\d+(?:\.\d+)+"                                     # 3.1 / 4.2.1
    r"|#{1,6}\s"                                          # markdown heading
    r")"
)
# A caption label starts a block that must stay on its own line, and the audit
# reports captions as their own issue.
_REFLOW_CAPTION_START = re.compile(
    r"^\s*(?:表|图|図|附表|附图|Table|Tab\.?|Figure|Fig\.?|Chart|"
    r"جدول|شكل|شکل|نمودار)\s*[۰-۹\d一二三四五六七八九十]",
    re.IGNORECASE,
)
_REFLOW_FURNITURE = re.compile(
    r"(?:ISSN|ISBN|DOI|©|Copyright|版权所有|版權所有|收稿日期|修回日期|录用日期"
    r"|中图分类号|中圖分類號|文章编号|文章編號|文献标识|文獻標識|引用格式"
    r"|第\s*\d+\s*[卷期]|[Vv]ol(?:ume)?\.?\s*\d+|No\.?\s*\d+\s*,?\s*20\d{2}"
    r"|20\d{2}\s*年\s*第\s*\d+\s*[卷期])"
)
# A page footer is short and mostly digits ("( 681 ) 139", "1197"); an author
# affiliation ends with a six-digit Chinese postal code. Both are furniture: the
# chunk stops there, so the line is not joined to the prose above it.
_REFLOW_FOOTER_LINE = re.compile(
    r"^[\s\d()\[\]{}.,؛،\-–—/]{3,40}$|\d{6}\s*$|\S+@\S+\.[A-Za-z]{2,}"
)
_REFLOW_MATHISH = re.compile(r"^[\s\d$\\{}^_=+\-*/<>|,;:.[\]()'′″%°±×÷<>≤≥≈∑∏∫√∞±]+$")
# `می` / `نمی` are the only Persian particles that a PDF line break splits off a
# word, and they are always written with a ZWNJ, so the join has to restore it.
_REFLOW_ZWNJ_PARTICLE = re.compile(r"(?:^|\s)(نمی|می)$")
_NO_SPACE_SCRIPT = re.compile(
    "[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af"
    "\u0e00-\u0e7f\uff00-\uffef]"
)


def _reflow_is_structural(line: str) -> bool:
    """True when a line break *before* this line carries meaning."""
    if not line:
        return True
    if _REFLOW_RULE_LINE.match(line) or _REFLOW_PAGE_LINE.match(line):
        return True
    if len(line) <= 120 and _REFLOW_FOOTER_LINE.search(line):
        return True
    if _REFLOW_LIST_START.match(line) or _REFLOW_HEADING_START.match(line):
        return True
    if _REFLOW_CAPTION_START.match(line) or _REFLOW_MATHISH.match(line):
        return True
    if line.startswith(("#", "|")):
        return True
    # A short line that starts with a section number ("5 结语", "3 结论") is a
    # heading even when it carries no punctuation.
    if len(line) <= 20 and re.match(r"^\d{1,3}\s", line):
        return True
    # A `$` inside a prose gap is an unpaired delimiter that the math pass could
    # not classify. Joining lines moves those delimiters relative to each other
    # and can pair them into new spans, which `math_metadata` then reports as a
    # changed span (24 rows of the export). Lines that carry one are left alone.
    if "$" in line:
        return True
    # Table markup: joining a line that carries `|` or a tab hands the marker to
    # the merged line and silently changes what `reject_table_like` counts.
    if "|" in line or "\t" in line:
        return True
    # Long prose that merely mentions a volume number is not furniture; real
    # furniture lines are short.
    return bool(len(line) <= 80 and _REFLOW_FURNITURE.search(line))


def _reflow_join(prev: str, nxt: str, dehyphenate: bool) -> str:
    """Glue `nxt` onto `prev` with the separator the writing system needs."""
    if _REFLOW_ZWNJ_PARTICLE.search(prev):
        return prev + "\u200c" + nxt
    tail = prev[-1]
    if dehyphenate and tail == "-" and nxt[:1].islower():
        # Latin/Russian end-of-line hyphenation: the hyphen belongs to the
        # layout, not to the word.
        return prev[:-1] + nxt
    if tail == "\u200c":
        return prev + nxt
    if tail in "—–/" or _NO_SPACE_SCRIPT.search(tail) or _NO_SPACE_SCRIPT.search(nxt[0]):
        return prev + nxt
    return prev + " " + nxt


def _reflow_continues(prev: str, nxt: str, min_chars: int) -> bool:
    """Decide whether the break between two lines is a layout artifact."""
    if not prev or not nxt:
        return False
    if _reflow_is_structural(prev) or _reflow_is_structural(nxt):
        return False
    if prev[-1] in _REFLOW_SENTENCE_END:
        return False
    # A word split off its particle or a hyphen is always a layout break, even
    # when the fragment is far shorter than a normal line.
    if _REFLOW_ZWNJ_PARTICLE.search(prev):
        return True
    if prev[-1] == "-" or prev[-1] == "\u200c":
        return True
    return len(prev) >= min_chars


def _reflow_block(
    lines: list[str],
    min_chars: int,
    dehyphenate: bool,
    table_ratio: float,
    min_table_lines: int,
) -> str:
    """Join one blank-line-delimited block back into paragraphs.

    A break that is *not* a wrap (heading, list item, caption, cell) keeps the
    single newline it had; only a whole blank-line-separated block becomes a
    paragraph boundary. Inventing extra blank lines would be a bigger change to
    the text than the one being fixed.
    """
    short = sum(1 for line in lines if len(line) < min_chars)
    if len(lines) >= min_table_lines and short / len(lines) > table_ratio:
        # Cell-per-line table: joining would run the columns together, so the
        # block is left exactly as extracted.
        return "\n".join(lines)
    paragraphs = [lines[0]]
    for nxt in lines[1:]:
        prev = paragraphs[-1]
        if _reflow_continues(prev, nxt, min_chars):
            paragraphs[-1] = _reflow_join(prev, nxt, dehyphenate)
        else:
            paragraphs.append(nxt)
    return "\n".join(paragraphs)


def reflow_line_breaks(text: str, cfg: dict) -> str:
    """Undo PDF hard wrapping: one paragraph per real paragraph.

    Idempotent, and a no-op on text without line breaks. Blank lines are the
    paragraph separators the extractor does preserve, so they are kept as-is.
    """
    if not text or "\n" not in text:
        return text
    if not is_enabled(cfg, "normalization.reflow"):
        return text
    min_chars = int(cfg_get(cfg, "normalization.reflow.min_line_chars", 12))
    dehyphenate = bool(cfg_get(cfg, "normalization.reflow.dehyphenate", True))
    table_ratio = float(cfg_get(cfg, "normalization.reflow.table_block_short_ratio", 0.4))
    min_table_lines = int(cfg_get(cfg, "normalization.reflow.table_block_min_lines", 4))
    # The caller may hand over a gap that starts or ends at a math span or a
    # URL, and normalize_text keeps those edges unsqueezed on purpose. The
    # surrounding whitespace is reattached verbatim: absorbing it into the first
    # or last line would move text next to a literal and change which `$...$`
    # pairs the math pass sees.
    match = re.match(r"^(\s*)(.*?)(\s*)$", text, re.DOTALL)
    if not match:
        return text
    head, body, tail_ws = match.groups()
    if not body:
        return text
    blocks = re.split(r"\n\s*\n", body)
    out: list[str] = []
    for block in blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        out.append(
            _reflow_block(lines, min_chars, dehyphenate, table_ratio, min_table_lines)
        )
    return head + "\n\n".join(out) + tail_ws


# A Persian *letter* (plus the ZWNJ, which joins two parts of one word). Arabic
# punctuation such as `،` and `؛` lives in the same Unicode block as the letters,
# so a `\u0600-\u06FF` class would swallow it and `مسیله،` would look like a
# word that continues after the stem. `[^\W\d_]` is "letter, no digit, no
# underscore", which is the right test here.
_PERSIAN_LETTER = r"(?:[^\W\d_]|\u200c)"
# A repair stem may only be followed by an inflection or a compound head that
# keeps the same word. Without this, prefix matching invents damage: `مومن` is a
# prefix of `مومنتوم` ("momentum"), so a bare prefix rule would "repair" every
# mention of momentum, and `مامور` is a prefix of `مامورو`. The list is drawn
# from the continuations the damaged corpora actually carry; single-letter
# clitics are deliberately absent (`ت` and `م` would let `مومنتوم` through).
_HAMZA_CONTINUATIONS: tuple[str, ...] = (
    # plural / possessive / comparative clitics
    "ها",
    "های",
    "هایی",
    "هایم",
    "هایت",
    "هایش",
    "مان",
    "تان",
    "شان",
    "ان",
    "ات",
    "اتی",
    "ی",
    "ای",
    "ش",
    "تر",
    "تری",
    "ترین",
    "ند",
    "اند",
    # compound heads these stems actually take
    "گذار",
    "گذاری",
    "گذارترین",
    "پذیری",
    "پذیر",
    "کننده",
    "کنندگان",
    "کنندگانی",
    "کنندگی",
    "خواهی",
    "محور",
    "محوری",
    "دار",
    "نگر",
    "نگری",
    "سازی",
    "ساز",
    "بودگی",
    "بودن",
    "نشده",
    "آگاهی",
    "جمهور",
    "جمهوری",
    "شده",
    "مند",
    "مندی",
    "آور",
    "دهنده",
)
_HAMZA_CONTINUATION_RE = (
    "(?:"
    + "|".join(re.escape(token) for token in sorted(_HAMZA_CONTINUATIONS, key=len, reverse=True))
    + ")"
)


def _hamza_repair_pattern(repairs: tuple[tuple[str, str], ...]) -> re.Pattern[str]:
    """One left-to-right alternation over the repair stems, longest first.

    Longest first matters: `مسیولیت` must win over `مسیول`, otherwise the short
    stem would match and leave `یت` behind as a separate word. A stem matches
    only at a word start and only when what follows is the end of the word or a
    known continuation, which is what keeps `مومنتوم` out.
    """
    stems = "|".join(
        re.escape(wrong) for wrong, _ in sorted(repairs, key=lambda item: -len(item[0]))
    )
    return re.compile(
        rf"(?<!{_PERSIAN_LETTER})(?:{stems})"
        rf"(?=\u200c?{_HAMZA_CONTINUATION_RE}|(?!{_PERSIAN_LETTER}))"
    )


_HAMZA_REPAIR_PATTERN = _hamza_repair_pattern(PERSIAN_HAMZA_REPAIRS)
_HAMZA_REPAIR_PATTERN_OPTIONAL = _hamza_repair_pattern(
    PERSIAN_HAMZA_REPAIRS + PERSIAN_HAMZA_REPAIRS_OPTIONAL
)


def _hamza_repair_table(include_optional: bool) -> dict[str, str]:
    table = dict(PERSIAN_HAMZA_REPAIRS)
    if include_optional:
        table.update(PERSIAN_HAMZA_REPAIRS_OPTIONAL)
    return table


def find_persian_hamza_omissions(
    text: str, include_optional: bool = True
) -> list[tuple[str, str, str]]:
    """Every seatless Persian spelling in `text`, as `(word, wrong, right)`.

    The single matcher both callers share: `repair_persian_hamza` rewrites these
    occurrences, and the quality audit reports them. Matching is on the word
    prefix with a left boundary that excludes Persian letters *and* the
    zero-width non-joiner, so `تک‌جزیی` is one word and its `جزیی` tail is not a
    standalone form. Longest stem first means `مسیولیت` wins over `مسیول`.
    """
    if not text:
        return []
    pattern = _HAMZA_REPAIR_PATTERN_OPTIONAL if include_optional else _HAMZA_REPAIR_PATTERN
    table = _hamza_repair_table(include_optional)
    suffix_re = re.compile(rf"{_PERSIAN_LETTER}*")
    found: list[tuple[str, str, str]] = []
    for match in pattern.finditer(text):
        wrong = match.group(0)
        suffix = suffix_re.match(text, match.end()).group(0)
        found.append((wrong + suffix, wrong, table[wrong]))
    return found


def repair_persian_hamza(
    text: str, include_optional: bool = False
) -> tuple[str, list[tuple[str, str]]]:
    """Restore hamza seats that the old `PERSIAN_CHAR_MAP` folded away.

    Matching is on the word prefix, so inflections come along with the stem:
    `مسیولیت‌ها` and `تاثیرگذار` are repaired by their `مسیولیت` / `تاثیر`
    entries. Only a seatless spelling is ever rewritten; a correctly spelled
    `مسئله` cannot match.

    Returns the repaired text plus one `(wrong, right)` pair per replacement, in
    text order, so a caller can report exactly what it changed.
    """
    if not text:
        return text, []
    pattern = (
        _HAMZA_REPAIR_PATTERN_OPTIONAL if include_optional else _HAMZA_REPAIR_PATTERN
    )
    table = _hamza_repair_table(include_optional)
    applied: list[tuple[str, str]] = []

    def replace(match: re.Match[str]) -> str:
        wrong = match.group(0)
        right = table[wrong]
        applied.append((wrong, right))
        return right

    return pattern.sub(replace, text), applied


def _pair_literals(text: str, *, include_urls: bool) -> Iterator[re.Match[str]]:
    # Scan URLs only between equations: '$' can occur in both kinds of literal.
    end = 0
    for math in MATH_SPAN_RE.finditer(text):
        if include_urls:
            yield from _INLINE_URL_RE.finditer(text, end, math.start())
        yield math
        end = math.end()
    if include_urls:
        yield from _INLINE_URL_RE.finditer(text, end)


def _normalize_pair_parts(text: str, cfg: dict, literals: Iterable[re.Match[str]]) -> list[str]:
    """Return alternating normalized prose gaps and verbatim literals.

    Reflow happens per prose gap, never across a literal: a math span or a URL
    is copied byte-for-byte, and a multi-line equation must stay byte-identical
    or `math_metadata` rejects the row as a changed span.
    """
    parts: list[str] = []
    end = 0
    left = ""
    url_boundary = ""
    for literal in literals:
        # Mark the edges next to literals as nonblank during whitespace
        # normalization, so a space or newline next to TeX isn't trimmed away.
        gap = normalize_text(left + text[end:literal.start()] + "|", cfg)
        prose = reflow_line_breaks(gap[len(left):-1], cfg)
        parts.extend((url_boundary + prose, literal.group()))
        end = literal.end()
        left = "|"
        url_boundary = ""
        # Folding a Chinese delimiter against a URL can extend the link into
        # adjacent prose. Retain that delimiter as part of the next prose gap.
        if literal.re is _INLINE_URL_RE and text.startswith(_URL_WIDTH_FOLD_DELIMITERS, end):
            url_boundary = text[end]
            end += 1
    tail = normalize_text(left + text[end:], cfg)
    parts.append(url_boundary + reflow_line_breaks(tail[len(left):], cfg))
    return parts


# --------------------------------------------------------------------------
# Document normalization at ingestion (roadmap phase 1)
# --------------------------------------------------------------------------
#
# The export cleaner (`canonicalize_row`) reflows *after* chunking, gating and
# translation, so until here the chunker, the gate and the translator saw the
# PDF's hard-wrapped text. This is the same normalization moved to the one place
# where every stage can see it, composed from the existing pieces rather than a
# second implementation: `normalize_text`, `reflow_line_breaks` and the
# literal-preserving prose-gap walker.


@dataclass(frozen=True)
class NormalizedText:
    """What the ingester gets back from `normalize_document_text`.

    `text` is the document the chunker now sees. `metrics` is the per-document
    record the phase-1 sidecar log stores (raw/normalized chars, paragraphs per
    page, repeated page headers). `page_starts` are recomputed offsets, because
    normalization changes the length of every page; passing the extractor's old
    offsets to `reference_sections` would misplace every page boundary.
    """

    text: str
    metrics: dict
    repeated_headers: tuple[str, ...] = ()
    page_starts: tuple[int, ...] = ()


def _paragraph_count(text: str) -> int:
    return sum(1 for block in re.split(r"\n\s*\n", text or "") if block.strip())


# Two passes are enough in practice (fold, then reflow on the folded literal
# set); see `_normalize_document_fragment`.
_NORMALIZE_MAX_PASSES = 4


def _literal_line_flags(text: str) -> list[bool]:
    """Per line: whether it overlaps a TeX span or a URL.

    A multi-line displayed equation has interior lines that hold no `$` at all,
    so a character-level test is not enough: dropping one of those lines leaves
    the delimiters behind and `math_metadata` rejects the row as a changed span.
    The spans come from `_pair_literals`, the same scan `_normalize_pair_parts`
    uses, so protection and reflow agree on what a literal is.
    """
    spans = [(match.start(), match.end()) for match in _pair_literals(text or "", include_urls=True)]
    lines = (text or "").split("\n")
    flags: list[bool] = []
    cursor = 0
    for line in lines:
        start, end = cursor, cursor + len(line)
        flags.append(any(span_start < end and start < span_end for span_start, span_end in spans))
        cursor = end + 1
    return flags


def _literal_multiset(text: str) -> Counter:
    """TeX spans and URLs as a multiset, for the post-drop verification."""
    counts: Counter = Counter(match.group() for match in MATH_SPAN_RE.finditer(text or ""))
    counts.update(
        match.group()
        for match in _pair_literals(text or "", include_urls=True)
        if match.re is _INLINE_URL_RE
    )
    return counts


def _drop_furniture_lines(text: str, repeated: frozenset[str]) -> tuple[str, Counter]:
    """Remove the page's own furniture lines, keeping its content and shape.

    `furniture_line_kind` is the export cleaner's classifier, so ingestion and
    export agree on what a running head, a page number, a masthead line or an
    affiliation line is. `edge` marks the unit's first and last non-empty line,
    which is where a page number lives; a bare number in the middle is a table
    or equation value and stays. The classifier is the *only* rule here: content
    blocks, tables, captions and references are still left to the gate.

    A line that overlaps a TeX span or a URL is kept whatever the classifier
    says, so literals survive byte-identically. Blank lines are kept too, so
    reflow still sees the paragraph and page boundaries. A unit that loses all
    of its lines becomes empty.

    The overlap test is not sufficient on a corrupt text layer: a glyph-mangled
    page can carry so many `$` that removing a `$`-free line re-pairs the
    remaining delimiters and two spans come out different. So the drop is
    verified: if the page's literals are not the same multiset afterwards, the
    page keeps its lines. Losing furniture on one broken page is cheaper than
    breaking the one promise the export path depends on.
    """
    lines = (text or "").split("\n")
    protected = _literal_line_flags(text)
    non_empty = [index for index, line in enumerate(lines) if line.strip()]
    edges = {non_empty[0], non_empty[-1]} if non_empty else set()
    kept: list[str] = []
    dropped: Counter = Counter()
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            kept.append(line)
            continue
        kind = furniture_line_kind(stripped, repeated, edge=index in edges)
        if kind is None or protected[index]:
            kept.append(line)
        else:
            dropped[kind] += 1
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip("\n")
    if dropped and _literal_multiset(out) != _literal_multiset(text):
        return text, Counter()
    return out, dropped


def _clean_document_fragments(
    fragments: list[str], cfg: dict
) -> tuple[list[str], Counter, int, frozenset[str]]:
    """Reflow and drop furniture until the pages stop changing.

    The two steps have to be iterated together, not run once each. Reflow decides
    per block whether the block is a table by counting its short lines, and
    dropping a furniture line changes that count: a trailing rule or a printed
    page number that gets removed turns a block with four lines into a block with
    three, and the next reflow can legitimately join what the first one kept.
    Running drop-then-stop would leave a document that changes again on the next
    `normalize_document_text` call, which is exactly the fixpoint the export
    cleaner depends on (`tests/test_normalize_document_text.py::test_idempotent_on_one_hundred_documents`).

    Dropping also changes what `edge` means: once the page number above a table
    is gone, the table's first cell line is the unit edge, and a bare number
    there is furniture by the classifier's own definition.

    The whole rule is the existing `filters.furniture_dominated` switch: an
    instance with that filter off keeps its furniture at ingestion too.
    """
    drop = is_enabled(cfg, "filters.furniture_dominated")
    current = list(fragments)
    dropped: Counter = Counter()
    chars_removed = 0
    repeated: frozenset[str] = frozenset()
    for _ in range(_NORMALIZE_MAX_PASSES):
        normalized = [_normalize_document_fragment(fragment, cfg) for fragment in current]
        if drop:
            repeated = repeated_header_lines(normalized, cfg=cfg)
            cleaned = []
            round_dropped: Counter = Counter()
            for fragment in normalized:
                text, kinds = _drop_furniture_lines(fragment, repeated)
                cleaned.append(text)
                round_dropped.update(kinds)
        else:
            cleaned = normalized
            round_dropped = Counter()
        if cleaned == current:
            break
        chars_removed += sum(
            len(before) - len(after) for before, after in zip(normalized, cleaned)
        )
        dropped.update(round_dropped)
        current = cleaned
    return current, dropped, chars_removed, repeated


def _normalize_document_fragment(text: str, cfg: dict) -> str:
    """Normalize one page, keeping every TeX span and URL byte-identical.

    `_normalize_pair_parts` is the export cleaner's own literal discipline:
    prose gaps are normalized and reflowed, literals are copied verbatim. Using
    it here means ingestion and export agree on what a literal is, and keeps a
    multi-line equation from being joined into prose.

    Run to a fixpoint. `normalize_text` folds widths, so a literal that only
    exists after folding (a URL written with a full-width colon) is not a
    boundary on the first pass: the gap around it is reflowed as one block and
    the page's short-line ratio decides whether the block is a table. Once the
    fold has happened the URL *is* a boundary, the gap is smaller, and the same
    block may then be joined. One page in the 150-document sample did exactly
    that, so `normalize(normalize(x))` was not `normalize(x)`. The loop makes the
    function return its own fixpoint, which is what the export cleaner needs to
    stay a no-op. Folding and joining both converge in two passes; the bound is
    a guard, not the expected path.
    """
    previous = text or ""
    for _ in range(_NORMALIZE_MAX_PASSES):
        literals = tuple(_pair_literals(previous, include_urls=True))
        current = "".join(_normalize_pair_parts(previous, cfg, literals))
        if current == previous:
            return current
        previous = current
    return previous


def normalize_document_text(
    text: str,
    cfg: dict,
    page_starts: tuple[int, ...] | None = None,
    *,
    page_joiner: str = "\n\n",
) -> NormalizedText:
    """Normalize a whole extracted document before language checks and splitting.

    Pages are normalized independently only when the extractor's page joiner is
    a real separator (plain text joins pages with a blank line). A Markdown
    backend joins pages with an empty string, so there is no boundary to slice
    on after normalization; it is normalized as one document and loses its page
    offsets rather than getting mis-sliced offsets.

    Two jobs, in this order: join the extractor's hard-wrapped lines, then drop
    the page's furniture — running heads, printed page numbers, masthead and
    author/affiliation lines — using the export cleaner's own classifier. What
    is *not* dropped here is content: tables, captions, reference entries and
    body text are all left for the gate and the export filters to judge, and a
    furniture line that carries a TeX span or a URL is kept so literals survive
    byte-identically.
    """
    raw = "" if text is None else str(text)
    starts = tuple(int(value) for value in (page_starts or ()))
    use_pages = bool(page_joiner) and bool(starts) and all(
        0 <= start <= len(raw) for start in starts
    )

    if use_pages:
        pages = [
            raw[start : starts[index + 1] if index + 1 < len(starts) else len(raw)]
            for index, start in enumerate(starts)
        ]
        fragments, dropped, dropped_chars, repeated = _clean_document_fragments(
            pages, cfg
        )
        normalized = page_joiner.join(fragments)
        out_starts = tuple(
            accumulate(
                (len(fragment) + len(page_joiner) for fragment in fragments),
                initial=0,
            )
        )[:-1]
        paragraphs = sum(_paragraph_count(fragment) for fragment in fragments)
        paragraphs_per_page = paragraphs / len(fragments) if fragments else 0.0
    else:
        merged, dropped, dropped_chars, repeated = _clean_document_fragments([raw], cfg)
        normalized = merged[0]
        out_starts = ()
        paragraphs = _paragraph_count(normalized)
        paragraphs_per_page = None

    metrics = {
        "raw_chars": len(raw),
        "normalized_chars": len(normalized),
        "chars_removed": len(raw) - len(normalized),
        "pages": len(starts) if use_pages else None,
        "paragraphs": paragraphs,
        "paragraphs_per_page": (
            round(paragraphs_per_page, 3) if paragraphs_per_page is not None else None
        ),
        "repeated_headers_pages": len(repeated),
        "furniture_lines_removed": sum(dropped.values()),
        "furniture_chars_removed": dropped_chars,
        "furniture_kinds": dict(sorted(dropped.items())),
    }
    return NormalizedText(
        text=normalized,
        metrics=metrics,
        repeated_headers=tuple(sorted(repeated)),
        page_starts=out_starts,
    )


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
        except (LatexWalkerParseError, IndexError):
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


def _url_literal_hides_excess_han(literal: str, cfg: dict) -> bool:
    """Whether a preserved URL literal carries more Han than the target gate allows.

    ASCII punctuation inside the URL body (``archive,国家…``) lets a URL token
    absorb an adjacent Chinese clause. A long Han run is kept in ``_zh_prose``
    so the residual-Han gate sees the copy instead of exempting it as a URL.
    """
    max_span = int(
        cfg_get(cfg, "filters.language_validation.max_target_han_span", 12)
    )
    return len(HAN_RE.findall(literal)) > max_span


def canonicalize_row(row, cfg, repeated_lines=frozenset()):
    row_id = (row.get("id") or "").strip()
    raw_en = row.get("en", "") or ""
    raw_fa = row.get("fa", "") or ""
    c0_count = max(len(CORRUPT_C0_RE.findall(raw_en)), len(CORRUPT_C0_RE.findall(raw_fa)))
    is_zh = source_language_of(cfg) in ZH_SOURCE_ALIASES
    en_literals = tuple(_pair_literals(raw_en, include_urls=is_zh))
    en_parts = _normalize_pair_parts(raw_en, cfg, en_literals)
    fa_parts = _normalize_pair_parts(raw_fa, cfg, _pair_literals(raw_fa, include_urls=is_zh))
    domain = normalize_text(row.get("domain", ""), cfg) or cfg_get(
        cfg, "input.default_domain", "unknown"
    )
    result = {
        "id": row_id, "en": "".join(en_parts), "fa": "".join(fa_parts),
        "domain": domain, "c0_count": c0_count,
    }
    # Page furniture is measured on the assembled source field: a masthead line
    # only counts once the reflow has decided where the lines are.
    result["_furniture"] = furniture_stats(result["en"], repeated_lines)
    raw_math = math_metadata(raw_en, raw_fa)
    result.update(raw_math)
    if is_zh and HAN_RE.search(result["fa"]):
        # Exempt only literals that survived intact, with the same multiplicity.
        # Use the raw slices so normalization cannot turn a changed link into a match.
        preserved = Counter(match.group() for match in en_literals if match.re is _INLINE_URL_RE)
        if result["math_match_status"] == "matched":
            preserved.update(result["_en_math_spans"])
        for index in range(1, len(fa_parts), 2):
            literal = fa_parts[index]
            if preserved[literal]:
                preserved[literal] -= 1
                if not (
                    _INLINE_URL_RE.fullmatch(literal)
                    and _url_literal_hides_excess_han(literal, cfg)
                ):
                    fa_parts[index] = " "
        result["_zh_prose"] = (" ".join(en_parts[::2]), "".join(fa_parts))

    # Folding width or removing controls can create TeX in the prose gaps or
    # change where an existing delimiter closes. Audit the actual CSV fields
    # and reject these rows when exact math preservation is required.
    if any(
        result[field] != raw and tuple(MATH_SPAN_RE.findall(result[field])) != raw_spans
        for field, raw, raw_spans in (
            ("en", raw_en, raw_math["_en_math_spans"]),
            ("fa", raw_fa, raw_math["_fa_math_spans"]),
        )
    ):
        result.update(math_metadata(result["en"], result["fa"]))
        result["_math_normalization_changed"] = True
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

    if count_pattern(URL_RE, combined) > int(
        cfg_get(cfg, "filters.artifact_filter.max_url_count", DEFAULT_MAX_URL_COUNT)
    ):
        return "too_many_urls"
    if count_pattern(EMAIL_RE, combined) > int(
        cfg_get(cfg, "filters.artifact_filter.max_email_count", DEFAULT_MAX_EMAIL_COUNT)
    ):
        return "too_many_emails"
    if count_pattern(DOI_RE, combined) > int(
        cfg_get(cfg, "filters.artifact_filter.max_doi_count", DEFAULT_MAX_DOI_COUNT)
    ):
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
            table_lines = sum(
                1
                for line in lines
                if TABLE_SEPARATORS_RE.search(TABLE_MATH_BARS_RE.sub(" ", line))
            )
            if table_lines / len(lines) > 0.50:
                return "table_like"

    if cfg_get(cfg, "filters.artifact_filter.reject_mostly_markup", True):
        if len(MARKUP_RE.findall(combined)) >= 3:
            return "markup_like"

    return None


def _zh_journal_name_is_plausible(name):
    """True when a period-bearing journal name has citation-name evidence.

    ``We used FEM. Dataset A`` and ``Tests began in May. Load case A`` fit the
    loose name grammar. A lone abbreviation (``Opt. Express``) or interior
    initial (``Eur. Phys. J. C``) needs surrounding words shaped like a title.
    """
    period_words = _ZH_JOURNAL_PERIOD_WORD_RE.findall(name)
    if not period_words:
        return True
    if _ZH_JOURNAL_INITIAL_START_RE.match(name):
        return True
    if len(period_words) >= 2 and all(len(word) > 2 for word in period_words):
        return True
    if _ZH_JOURNAL_INTERNAL_CAPS_RE.search(name):
        return True
    if all(len(word) > 2 and word[:-1].isupper() for word in period_words):
        return False  # An isolated uppercase acronym could end a sentence.
    words = _ZH_JOURNAL_TITLE_WORD_RE.findall(name)
    return len(words) >= 2 and all(
        word[0].isupper() or word in _ZH_JOURNAL_TITLE_CONNECTORS for word in words
    )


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


def _zh_entry_has_evidence(lines: list[str]) -> bool:
    entry = " ".join(lines)
    return _ZH_ENTRY_EVIDENCE_RE.search(entry) is not None or _zh_type_suffix_evidence(entry)


def _separate_url_delimiter(match: re.Match[str]) -> str:
    if match.string.startswith(_URL_WIDTH_FOLD_DELIMITERS, match.end()):
        return match.group() + " "
    return match.group()


def _reference_entry_spans(
    text: str, *, include_legacy: bool = False
) -> Iterator[tuple[int, int, bool, int | None]]:
    """Locate bibliography entries, marking those verified by the Han rule.

    Each candidate entry is its continuation lines joined with a space, so a
    year or page range wrapped by PDF extraction still matches; the candidate
    ends at the next entry, heading or blank line, so evidence cannot leak
    into a neighbouring entry or appendix. Width-fold each line for matching
    full-width markers (［１］, ［Ｊ］); offsets still refer to the original text.
    With include_legacy, Latin/Cyrillic entries also delimit a mixed run.
    """
    offset = 0
    entry_start = None
    entry_number = None
    is_han_entry = False
    entry_lines: list[str] = []
    could_have_evidence = False
    for raw_line in chain(text.splitlines(keepends=True), ("",)):
        # Keep the URL terminated even when width folding turns its adjacent
        # punctuation into valid URL characters. Offsets still use raw_line.
        line = _INLINE_URL_RE.sub(_separate_url_delimiter, raw_line) if URL_RE.search(raw_line) else raw_line
        line = unicodedata.normalize("NFKC", line).rstrip()
        marker = _ZH_ENTRY_MARKER_RE.match(line)
        legacy = include_legacy and REFERENCE_ENTRY_RE.match(raw_line.lstrip())
        # A heading-like line can also occur in a wrapped title. Cut only
        # after publication evidence. Keep volume/page labels out of the
        # entry itself so only page position can bridge a run over that line.
        verified_end = False
        if is_han_entry and could_have_evidence:
            stripped = line.lstrip()
            header = _ZH_PAGE_HEADER_RE.fullmatch(stripped) if include_legacy else None
            if _ZH_TIGHT_APPENDIX_RE.fullmatch(stripped) or (
                header and (header["volumes"] or header["labelled_page"])
            ):
                verified_end = _zh_entry_has_evidence(entry_lines)
        if marker or legacy or not line or _ZH_SECTION_HEADING_RE.match(line) or verified_end:
            if entry_start is not None and (
                not is_han_entry
                or verified_end
                or (could_have_evidence and _zh_entry_has_evidence(entry_lines))
            ):
                yield entry_start, offset, is_han_entry, entry_number
            entry_number = int(marker.group(1)) if marker else None
            entry_lines = []
            could_have_evidence = False
            if marker and HAN_RE.match(line, marker.end()):
                is_han_entry = True
                entry_start = offset
                line = line[marker.end():]
            else:
                is_han_entry = False
                entry_start = offset if legacy else None
        if is_han_entry:
            entry_lines.append(line.strip())
            # All of the evidence rules need a type code or a year. Avoid
            # rescanning a long block of prose at each possible heading.
            if not could_have_evidence:
                could_have_evidence = _ZH_ENTRY_EVIDENCE_HINT_RE.search(line) is not None
        offset += len(raw_line)


def reference_entry_count(text):
    """Count bibliography ENTRIES: "[12] A. Author" or a "Surname, I." line.

    Deliberately not a count of citation *mentions*. Review prose cites in
    every paragraph, so mentions cannot distinguish a page of physics from the
    reference list at its end; entry shape can. See `reject_references`.
    Chinese line-start entries are counted separately because their evidence
    test (marker or year/volume fields) is stricter than a bare "[n]" line.
    """
    return len(REFERENCE_ENTRY_RE.findall(text)) + sum(
        1 for _ in _reference_entry_spans(text)
    )


def _reference_entries_dominate(entries, length, cfg):
    return entries >= int(
        cfg_get(cfg, "filters.reference_filter.min_reference_entries", 3)
    ) and 1000 * entries / max(length, 1) >= float(
        cfg_get(cfg, "filters.reference_filter.min_entry_density_per_1k", 6.0)
    )


def _page_header_between(text: str, start: int, stop: int, page_starts: tuple[int, ...]) -> bool:
    page = bisect_left(page_starts, start)
    if page == len(page_starts) or page_starts[page] >= stop:
        return False
    page_start = page_starts[page]
    header = _ZH_PAGE_HEADER_RE.fullmatch(unicodedata.normalize("NFKC", text[page_start:stop].strip()))
    return (
        header is not None
        and not _ZH_SECTION_HEADING_RE.match(header.group(1))
        and not text[start:page_start].strip()
    )


def reference_sections(
    text: str, cfg: dict, *, page_starts: tuple[int, ...] = ()
) -> list[tuple[int, int]]:
    """Find Chinese reference runs before chunking, including page breaks."""
    if source_language_of(cfg) not in ZH_SOURCE_ALIASES or not is_enabled(
        cfg, "filters.reference_filter"
    ):
        return []

    sections = []
    entries = section_start = section_end = 0
    chinese_context = False
    last_number = None

    def close_section():
        if not entries or not chinese_context:
            return
        end = section_end
        while end > section_start and text[end - 1].isspace():
            end -= 1
        if _reference_entries_dominate(entries, end - section_start, cfg):
            sections.append((section_start, end))

    for entry_start, entry_end, is_han_entry, number in _reference_entry_spans(
        text, include_legacy=True
    ):
        if entries and (
            not text[section_end:entry_start].strip()
            or (
                last_number is not None
                and number == last_number + 1
                and _page_header_between(text, section_end, entry_start, page_starts)
            )
        ):
            entries += 1
            section_end = entry_end
            chinese_context |= is_han_entry
            last_number = number
            continue

        close_section()
        entries = 0
        # Only start a run at a block boundary or just after its heading. A
        # numbered line wrapped inside a body paragraph stays with that prose.
        previous_end = entry_start
        while previous_end and text[previous_end - 1].isspace():
            previous_end -= 1
        previous_start = text.rfind("\n", 0, previous_end) + 1
        chinese_context = is_han_entry
        if REFERENCE_HEADING_ZH_RE.fullmatch(text[previous_start:previous_end].strip()):
            section_start = previous_start
            chinese_context = True
        elif previous_end == 0 or text.count("\n", previous_end, entry_start) >= 2:
            section_start = entry_start
        else:
            continue
        entries = 1
        section_end = entry_end
        last_number = number

    close_section()
    return sections


def reject_references(row, cfg):
    """Reject bibliographies, by entry DOMINANCE rather than by a raw count.

    Shared by the source gate (pre-translation) and this post-translation pass
    so a chunk cannot be approved by one and discarded by the other -- the
    second verdict would arrive after the translation was already paid for.
    """
    if not is_enabled(cfg, "filters.reference_filter"):
        return None
    en_text = row["en"]

    if REFERENCE_HEADING_ZH_RE.fullmatch(en_text.strip()):
        return "reference_like"

    if REFERENCE_HEADING_RE.match(en_text.strip()) and word_count(en_text) <= int(
        cfg_get(cfg, "filters.reference_filter.heading_only_max_words", 3)
    ):
        return "reference_like"

    if _reference_entries_dominate(reference_entry_count(en_text), len(en_text), cfg):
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
    min_doc_latin_ratio=0.15,
):
    """Document-level foreign-language quarantine reason, or None.

    Shared by the PDF ingester for ``source_language: ru`` (Cyrillic share),
    ``source_language: zh`` (Han share + kana share) and ``source_language: fr``
    (lingua classification, since French is Latin script).

    Russian documents shorter than 100 non-whitespace characters are never
    judged (too little signal). Chinese uses the thresholds at any length that
    passed the ingester's minimum-text check: a short Japanese PDF (below the
    100-character guard) would otherwise be admitted. The chunk gate separately
    checks for Japanese sections in otherwise Chinese documents. French first
    applies a Latin-script floor (non-Latin documents can never be French), then
    samples up to three windows with lingua and quarantines only when no window
    is French (a French paper with an English abstract page still passes).
    Windows shrink to a third of a mid-length document so all three samples do
    not land inside the same English frontmatter.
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
    if lang in FR_SOURCE_ALIASES:
        # French shares the Latin alphabet with English/German/Spanish/Italian,
        # so no character-range ratio can separate it. A Latin floor does catch
        # non-Latin documents (Russian/Chinese/Arabic), which lingua cannot
        # classify at all with a Western-European candidate set. Classify up to
        # three windows (start, middle, end) with lingua and quarantine only
        # when no window is French and at least two are confidently another
        # language. HAL-style French papers often open with an English
        # title/abstract page; a single lead window would quarantine them
        # wrongly, while a genuinely English paper has no French window anywhere.
        stripped = text.strip()
        if len(stripped) < 100:
            return None
        latin = char_ratio(LATIN_RE, text)
        if latin < min_doc_latin_ratio:
            return (
                "foreign_language_document "
                f"(latin_ratio={latin:.3f} < {min_doc_latin_ratio:.2f})"
            )
        try:
            from source_gate import Language, _get_detector
        except ImportError:
            return None
        detector = _get_detector(
            ["English", "French", "German", "Spanish", "Italian"]
        )
        if detector is None:
            return None
        window = 4000
        if len(stripped) > window:
            # Mid-length papers (4,001-7,999 chars) would otherwise sample the
            # same English frontmatter in all three overlapping 4,000-char
            # windows. Shrink each window to a third of the document so the
            # tail window reaches the French body.
            window = min(window, max(1000, len(stripped) // 3))
        starts = sorted(
            {
                0,
                max(0, len(stripped) // 2 - window // 2),
                max(0, len(stripped) - window),
            }
        )
        verdicts = []
        for start in starts:
            sample = stripped[start:start + window]
            if len(sample) < 100 or word_count(sample) < 20:
                continue
            ranked = detector.compute_language_confidence_values(sample)
            if ranked and ranked[0].value >= 0.65:
                verdicts.append((ranked[0].language, ranked[0].value))
        french = [v for v in verdicts if v[0] == Language.FRENCH]
        other = [v for v in verdicts if v[0] != Language.FRENCH]
        if french:
            return None
        # A document long enough for more than one window needs two independent
        # non-French windows; only a truly single-window document is decided by
        # its one verdict.
        if len(other) < 2 and not (len(other) == 1 and len(starts) == 1):
            return None
        return (
            "foreign_language_document "
            f"(lingua={other[0][0].name.lower()} "
            f"conf={other[0][1]:.3f})"
        )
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
      (char_ratio(HAN_RE) >= min_han). The foreign-language rule checks kana
      separately so Japanese quotes don't change the Han floor.
    - For English sources (source_language='en'):
      requires Latin content (char_ratio(LATIN_RE) >= min_en).
    - For French sources (source_language='fr'): shares the Latin script, so the
      same Latin floor applies; language identity comes from the lingua
      foreign-language rule.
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
        elif "french" in allowed and "english" not in allowed:
            src_lang = "fr"
        elif (
            "english" in allowed
            and "russian" not in allowed
            and "chinese" not in allowed
            and "french" not in allowed
        ):
            src_lang = "en"

    if src_lang in ("ru", "russian"):
        effective_min_cyr = min_cyr if min_cyr > 0 else (0.20 if short else 0.30)
        return char_ratio(CYRILLIC_RE, text) >= effective_min_cyr

    if src_lang in ("zh", "chinese", "zho", "cmn", "中文"):
        return char_ratio(HAN_RE, text) >= min_han

    if src_lang in FR_SOURCE_ALIASES:
        # French is Latin script: the Latin floor is the whole script check.
        # Language identity is decided by the lingua foreign-language rule.
        return char_ratio(LATIN_RE, text) >= min_en

    if src_lang in ("en", "english"):
        return char_ratio(LATIN_RE, text) >= min_en

    if min_cyr <= 0:
        return char_ratio(LATIN_RE, text) >= min_en
    return char_ratio(LATIN_RE, text) >= min_en or char_ratio(CYRILLIC_RE, text) >= min_cyr


ZH_SOURCE_ALIASES = ("zh", "chinese", "zho", "cmn", "中文")
FR_SOURCE_ALIASES = ("fr", "french", "fra", "français", "francais")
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
    elif src_lang in FR_SOURCE_ALIASES and not any(
        name.upper() == "FRENCH" for name in names
    ):
        # A French pipeline must always be able to answer "French"; the YAML
        # baseline already lists it, this only guards a trimmed config.
        names.append("French")
    return names


def foreign_language_allowed(cfg, src_lang):
    """Accepted lingua language names for this pipeline."""
    if src_lang in ("ru", "russian"):
        return ["Russian"]
    if src_lang in ZH_SOURCE_ALIASES:
        # Lingua can label a Chinese document Japanese on sight of a few kana.
        # The zh gate uses its own kana thresholds and section boundaries.
        return ["Chinese", "Japanese"]
    if src_lang in FR_SOURCE_ALIASES:
        # French papers often quote an English abstract; those chunks are
        # rejected as non-French by the same rule. Only French prose is
        # translated, regardless of the shared allowed list in the YAML.
        return ["French"]
    if src_lang in ("en", "english"):
        return ["English"]
    return [
        str(name).strip()
        for name in cfg_get(cfg, "filters.foreign_language_filter.allowed", ["English"])
    ]


def _japanese_kana_prose(text: str, cfg: dict) -> bool:
    min_kana = int(cfg_get(cfg, "filters.foreign_language_filter.zh_min_kana_count", 10))
    min_share = float(cfg_get(cfg, "filters.foreign_language_filter.zh_min_kana_share", 0.20))
    return count_pattern(KANA_RE, text) >= min_kana and cjk_kana_share(text) >= min_share


def foreign_abstract_sections(
    text: str, cfg: dict, *, block_starts: tuple[int, ...] = (),
) -> Iterator[tuple[int, int]]:
    """Find labeled foreign abstracts before they can be packed into Chinese prose."""
    if source_language_of(cfg) not in ZH_SOURCE_ALIASES or not is_enabled(
        cfg, "filters.foreign_language_filter"
    ):
        return

    min_words = int(cfg_get(cfg, "filters.foreign_language_filter.min_words", 5))
    for heading in _FOREIGN_ABSTRACT_HEADING_RE.finditer(text):
        # Markdown may put a blank line between the heading and its body.
        body_start = heading.end()
        while body_start < len(text) and text[body_start].isspace():
            body_start += 1
        boundary = _ABSTRACT_END_RE.search(text, body_start)
        end = boundary.start() if boundary else len(text)
        first = bisect_right(block_starts, body_start)
        following_blocks = block_starts[first:bisect_left(block_starts, end, lo=first)]
        for start, stop in zip(following_blocks, following_blocks[1:] + (end,)):
            # A foreign abstract can itself occupy several layout blocks.
            # Use the first block of Chinese prose as its layout boundary.
            block = _CJK_QUOTATION_RE.sub(" ", text[start:stop])
            if not KANA_RE.search(block) and source_script_ok(block, cfg):
                end = start
                break

        body = text[body_start:end]
        if heading.group("english"):
            foreign = (
                word_count(body) >= min_words
                and count_pattern(LATIN_RE, body) > count_pattern(HAN_RE, body)
                and not source_script_ok(body, cfg)
            )
        else:
            foreign = _japanese_kana_prose(body, cfg)
        if foreign:
            yield heading.start(), end


def reject_foreign_language(row, cfg, *, default_languages=None):
    """Reject chunks with strong kana evidence or a disallowed Lingua verdict."""
    if not is_enabled(cfg, "filters.foreign_language_filter"):
        return None
    min_words = int(cfg_get(cfg, "filters.foreign_language_filter.min_words", 5))
    src_text = row.get("en", "")
    src_lang = source_language_of(cfg)
    if src_lang in ZH_SOURCE_ALIASES:
        if next(foreign_abstract_sections(src_text, cfg), None) is not None:
            return "non_english_language"
        unquoted = _CJK_QUOTATION_RE.sub(" ", src_text)
        if count_pattern(HAN_RE, unquoted) >= min_words:
            src_text = unquoted
        if _japanese_kana_prose(src_text, cfg):
            return "non_english_language"
    if word_count(src_text) < min_words:
        return None

    try:
        from source_gate import Language, _get_detector
    except ImportError:
        return None

    detector = _get_detector(
        foreign_language_candidates(cfg, src_lang, default=default_languages)
    )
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


def _zh_target_has_residual_han(row, cfg):
    source, target = row.get("_zh_prose", (row["en"], row["fa"]))
    if not HAN_RE.search(target):
        return False
    max_span = int(cfg_get(cfg, "filters.language_validation.max_target_han_span", 12))
    max_name = min(max_span, int(cfg_get(cfg, "filters.language_validation.max_target_han_name_chars", 6)))

    # A preserved URL can carry an absorbed Han clause through ASCII
    # punctuation. Count its Han directly so a split span cannot hide it.
    for url in _INLINE_URL_RE.finditer(target):
        if len(HAN_RE.findall(url.group())) > max_span:
            return True

    def omit_preserved_names(match):
        names = _HAN_RUN_RE.findall(match.group())
        if all(len(name) <= max_name and name in source for name in names):
            return " "
        return match.group()

    target = _TARGET_HAN_NAMES_RE.sub(omit_preserved_names, target)
    target = _TARGET_MEASUREMENT_RE.sub(" ", target)
    source_han = "".join(HAN_RE.findall(source))
    copied = 0
    for span in _TARGET_HAN_SPAN_RE.finditer(target):
        han = "".join(HAN_RE.findall(span.group()))
        if len(han) > max_span:
            return True
        # Acronyms can separate copied clauses into individually short spans.
        # Count source-attested phrases across those breaks, ignoring tiny labels.
        if len(han) >= 3 and han in source_han:
            copied += len(han)
            if copied > max_span:
                return True
    return False


def furniture_key(line):
    """Key that is identical for the raw export and the canonical row.

    The repetition index is built from the raw export, the check runs on the
    normalized field, so both sides must fold the same way or "the same line"
    means two different things.
    """
    return normalize_for_hash(line)


# --------------------------------------------------------------------------
# Repeated lines: the one shared document-context helper
# --------------------------------------------------------------------------
#
# A running head repeats across a document's units. The unit is a chunk in the
# export audit and a page at ingestion (pages exist before the chunker runs);
# the counting rule itself is the same, so both callers share it instead of
# keeping two copies of the floor arithmetic.

DEFAULT_REPEAT_SHARE = 0.10


def repetition_floor(unit_count: int, min_repeat_share: float = DEFAULT_REPEAT_SHARE) -> int:
    """How many units a line must appear in to count as a running header.

    A header need not reach all of them (its line may also land at a unit tail),
    and a short document has no room for a percentage, so two is the floor.
    """
    return 2 if unit_count < 5 else max(2, int(unit_count * min_repeat_share))


def repeated_header_candidate(line: str) -> bool:
    """Whether a line could be a running header at all.

    Content prose is excluded up front: a repeated line that ends a sentence is
    a duplicate paragraph, not page furniture. Headings, captions, list items
    and page numbers are structural, not running text.
    """
    text = (line or "").strip()
    if len(text) < 2 or len(text) > 80:
        return False
    if text[-1] in "。！？!?." and len(text) > 30:
        return False
    if not (re.search(r"[\dA-Za-z]", text) or len(text) >= 12):
        return False
    if _REFLOW_PAGE_LINE.match(text):
        return True
    return not (
        _REFLOW_HEADING_START.match(text)
        or _REFLOW_LIST_START.match(text)
        or _REFLOW_CAPTION_START.match(text)
    )


def repeated_line_counts(units: Iterable[str], candidate=None) -> Counter:
    """Count each candidate line once per unit (page or chunk).

    `units` is an iterable of unit texts, not lines: the per-unit dedupe is what
    makes "repeats in N units" mean the same thing for pages and chunks.
    """
    counts: Counter = Counter()
    predicate = candidate or repeated_header_candidate
    for text in units:
        seen = set()
        for line in (text or "").splitlines():
            stripped = line.strip()
            if not stripped or stripped in seen or not predicate(stripped):
                continue
            seen.add(stripped)
            counts[stripped] += 1
    return counts


def repeated_header_lines(
    units: Iterable[str], cfg: dict | None = None, candidate=None
) -> frozenset[str]:
    """The lines that repeat across enough of a document's units."""
    texts = list(units)
    share = float(
        cfg_get(cfg, "filters.furniture_dominated.min_repeat_share", DEFAULT_REPEAT_SHARE)
        if cfg
        else DEFAULT_REPEAT_SHARE
    )
    counts = repeated_line_counts(texts, candidate)
    floor = repetition_floor(len(texts), share)
    return frozenset(line for line, count in counts.items() if count >= floor)


def furniture_line_kind(line, repeated=frozenset(), edge=False):
    """Why this line is page furniture rather than content; None when it is content.

    `edge` marks the first and last content line of the field. A bare number
    only counts there: in the middle of a chunk it is a table or equation
    value, which is a different defect (issue 8). A rule line counts anywhere,
    because it is a page break wherever it falls.
    """
    text = (line or "").strip()
    if not text:
        return None
    if FURNITURE_RULE_RE.match(text):
        return "page"
    if edge and (FURNITURE_PAGE_RE.match(text) or FURNITURE_FOOTER_RE.match(text)):
        return "page"
    if furniture_key(text) in repeated:
        return "repeated"
    if FURNITURE_AUTHOR_START_RE.match(text):
        return "author"
    # The length cap goes first in every branch below. It used to be second,
    # which made the regex the gate: `FURNITURE_CONTACT_RE` starts with
    # `[\w.+-]+`, and `\w` is Unicode, so on one line of OCR text with a
    # million Han characters and no `@` the greedy run backtracks over the
    # whole line — quadratic, minutes per line (zh_books 0028, 2026-12-21).
    # Ordering the cheap test first cannot change the verdict: a longer line
    # fails the cap either way.
    # A contact line is furniture only while it *is* the contact line; a
    # sentence that happens to quote an address is longer.
    if len(text) <= 100 and FURNITURE_CONTACT_RE.search(text):
        return "author"
    if (
        len(text) <= 80
        and FURNITURE_POSTAL_RE.search(text)
        and FURNITURE_AFFILIATION_RE.search(text)
    ):
        return "author"
    # `本文第 3 期试验…。` is prose that mentions a volume, so a line ending a
    # sentence is never metadata.
    if (
        len(text) <= 120
        and FURNITURE_METADATA_RE.search(text)
        and not text.endswith(("。", "！", "？"))
    ):
        return "metadata"
    if (
        len(text) <= 40
        and FURNITURE_AFFILIATION_RE.search(text)
        and not text.endswith("。")
    ):
        return "author"
    return None


def furniture_stats(text, repeated=frozenset()):
    """How much of one field is page furniture, and what kind."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    total = sum(len(line) for line in lines)
    if not total:
        return {
            "share": 0.0,
            "furniture_chars": 0,
            "content_chars": 0,
            "content_lines": [],
            "longest_content_line": 0,
            "content_opens_a_sentence": False,
            "kinds": {},
            "examples": [],
        }
    kinds = Counter()
    furniture_chars = 0
    content_lines = []
    examples = []
    last = len(lines) - 1
    for index, line in enumerate(lines):
        kind = furniture_line_kind(line, repeated, edge=index in (0, last))
        if kind is None:
            content_lines.append(line)
            continue
        furniture_chars += len(line)
        kinds[kind] += 1
        if len(examples) < 3:
            examples.append(f"{kind}: {line[:100]}")
    return {
        "share": furniture_chars / total,
        "furniture_chars": furniture_chars,
        "content_chars": total - furniture_chars,
        "content_lines": content_lines,
        "longest_content_line": max((len(line) for line in content_lines), default=0),
        # A full stop is what separates prose from a label, a name or a title.
        "content_opens_a_sentence": any(
            line.endswith(("。", "！", "？", "؛")) for line in content_lines
        ),
        "kinds": dict(kinds),
        "examples": examples,
    }


def build_repetition_index(input_path, cfg):
    """Per document, the lines that repeat across its chunks.

    A running head appears in most chunks of a document; a content line almost
    never does, because the row-level dedup would already have removed it. Read
    once from the raw export before the cleaning loop, keyed exactly the way
    `furniture_stats` will key the canonical row.
    """
    if not is_enabled(cfg, "filters.furniture_dominated"):
        return {}
    min_share = float(
        cfg_get(cfg, "filters.furniture_dominated.min_repeat_share", 0.10)
    )
    max_chars = int(cfg_get(cfg, "filters.furniture_dominated.header_max_chars", 80))
    chunks = Counter()
    line_counts = defaultdict(Counter)
    with open(input_path, "r", newline="", encoding="utf-8-sig") as src:
        reader = csv.DictReader(src)
        mapping = normalize_fieldnames(reader.fieldnames)
        en_col = mapping.get("en")
        id_col = mapping.get("id")
        if not en_col or not id_col:
            return {}
        for row in reader:
            doc_key, _, _ = str(row.get(id_col) or "").partition(":")
            chunks[doc_key] += 1
            seen = set()
            for line in (row.get(en_col) or "").splitlines():
                text = line.strip()
                if len(text) < 2 or len(text) > max_chars:
                    continue
                if text[-1] in "。！？!?." and len(text) > 30:
                    continue
                if not (re.search(r"[\dA-Za-z]", text) or len(text) >= 12):
                    continue
                if FURNITURE_HEADING_RE.match(text):
                    continue
                key = furniture_key(text)
                if key in seen:
                    continue
                seen.add(key)
                line_counts[doc_key][key] += 1
    index = {}
    for doc_key, counts in line_counts.items():
        # A header appears in several chunks but need not reach all of them; its
        # line may also land at a chunk tail. Two chunks is the floor.
        chunk_count = chunks[doc_key]
        floor = 2 if chunk_count < 5 else max(2, int(chunk_count * min_share))
        repeated = frozenset(key for key, count in counts.items() if count >= floor)
        if repeated:
            index[doc_key] = repeated
    return index


# --- mastheads and author blocks (issues 4 and 5) --------------------------
# `furniture_dominated` only drops a chunk with no content line at all, so a
# masthead that also carries the journal name, or an author block that also
# carries a name line, survived both ingestion and export. These two rules take
# the next slice — and no further: a title page keeps its title, a paragraph
# that mentions an institution stays prose.
AUTHOR_INFO_MARKER_RE = re.compile(
    r"作者简介|作者簡介|通讯作者|通訊作者|通信作者|Corresponding auth|"
    r"About the author|研究方向|电子邮箱|E-?mail|ORCID|orcid\.org",
    re.IGNORECASE,
)


def _publication_metadata_lines(lines):
    """(metadata line count, metadata chars, author line count)."""
    last = len(lines) - 1
    count = 0
    chars = 0
    author = 0
    for index, line in enumerate(lines):
        kind = furniture_line_kind(line, edge=index in (0, last))
        if kind == "metadata":
            count += 1
            chars += len(line)
        elif kind == "author":
            author += 1
    return count, chars, author


def reject_publication_metadata(row, cfg):
    """The chunk is a masthead: journal identifiers and nothing else.

    Issue 4's flags are the DOI/ISSN/ISBN/copyright/received-accepted block and
    the volume-issue line a Chinese journal prints above every page.
    `furniture_dominated` already drops a chunk whose every line is furniture;
    this rule takes the masthead that also prints the journal name, which the
    classifier calls content.

    Two vetoes keep it off title pages, the band the export judged sample
    rejected: a chunk carrying an author/affiliation line is `author_info`'s
    shape (every title page has one), and a content line that ends a sentence
    or is long enough to be a title keeps the chunk.
    """
    if not is_enabled(cfg, "filters.publication_metadata"):
        return None
    lines = source_lines(row.get("en"))
    if not lines:
        return None
    total = sum(len(line) for line in lines)
    if total > int(cfg_get(cfg, "filters.publication_metadata.max_chars", 600)):
        return None
    count, chars, author_lines = _publication_metadata_lines(lines)
    if author_lines:
        return None
    if count < int(cfg_get(cfg, "filters.publication_metadata.min_metadata_lines", 2)):
        return None
    if chars / total < float(
        cfg_get(cfg, "filters.publication_metadata.min_metadata_share", 0.5)
    ):
        return None
    max_content = int(
        cfg_get(cfg, "filters.publication_metadata.max_content_line_chars", 20)
    )
    last = len(lines) - 1
    for index, line in enumerate(lines):
        if furniture_line_kind(line, edge=index in (0, last)) == "metadata":
            continue
        if line.endswith(SOURCE_SENTENCE_END) or len(line) > max_content:
            return None
    return "publication_metadata"


def _author_info_line(line):
    """Whether one line is part of an author block rather than document content."""
    if furniture_line_kind(line) == "author":
        return True
    return bool(AUTHOR_INFO_MARKER_RE.search(line))


def _author_info_strong_line(line):
    """A line that is author-specific, not merely an institution mention."""
    if FURNITURE_AUTHOR_START_RE.match(line):
        return True
    if FURNITURE_CONTACT_RE.search(line) or AUTHOR_INFO_MARKER_RE.search(line):
        return True
    return bool(FURNITURE_AFFILIATION_RE.search(line) and FURNITURE_POSTAL_RE.search(line))


def reject_author_info(row, cfg):
    """The chunk is an author block: names, contacts, affiliations, a biography.

    Issue 5's flags are exactly that block. What ships is the whole-chunk band:
    at least two author lines, most of the chunk's characters, and at least one
    line that is author-specific — an email, a correspondence marker, a
    biography label or a postal affiliation. A paragraph that merely mentions
    an institution has no such line.

    No sentence veto: a Chinese biography ends its sentences, so a veto would
    make the rule unreachable on this corpus. The size cap and the block share
    are what keep an abstract that happens to quote an address out of the rule.
    """
    if not is_enabled(cfg, "filters.author_info"):
        return None
    lines = source_lines(row.get("en"))
    if len(lines) < 2:
        return None
    if sum(len(line) for line in lines) > int(
        cfg_get(cfg, "filters.author_info.max_chars", 800)
    ):
        return None
    author_lines = [line for line in lines if _author_info_line(line)]
    if len(author_lines) < int(cfg_get(cfg, "filters.author_info.min_author_lines", 2)):
        return None
    share = sum(len(line) for line in author_lines) / sum(len(line) for line in lines)
    if share < float(cfg_get(cfg, "filters.author_info.min_author_share", 0.6)):
        return None
    if not any(_author_info_strong_line(line) for line in author_lines):
        return None
    return "author_info"


def reject_furniture_dominated(row, cfg):
    """Reject a chunk that is page furniture with nothing else left.

    Measured against a judged sample, a bare share threshold is wrong: a title
    page is mostly masthead, but the title and the author names are content and
    the pair is worth keeping. What is dropped is a chunk whose remaining lines
    are all fragments — a name, a label, a table cell — i.e. no line long
    enough to be a title and no line that ends a sentence.
    """
    if not is_enabled(cfg, "filters.furniture_dominated"):
        return None
    stats = row.get("_furniture")
    if not stats:
        return None
    if stats["share"] < float(
        cfg_get(cfg, "filters.furniture_dominated.max_share", 0.5)
    ):
        return None
    if stats["content_chars"] > int(
        cfg_get(cfg, "filters.furniture_dominated.max_content_chars", 600)
    ):
        return None
    if stats["content_opens_a_sentence"]:
        return None
    if stats["longest_content_line"] > int(
        cfg_get(cfg, "filters.furniture_dominated.max_content_line_chars", 20)
    ):
        return None
    return "furniture_dominated"


# --- caption records and fragments (issues 9 and 10) -----------------------
# A caption opens with its number: 图4, 表 2, Fig. 3, Table 1. The `表` marker is
# not in the audit's broader figure detector, which reports `表` mentions inside
# prose; this rule is only about a chunk that is nothing else.
CAPTION_LINE_RE = re.compile(
    r"^\s*(?:图|圖|図|表|Fig(?:ure)?\.?|Table|Tab\.?)\s*[\d０-９]+", re.IGNORECASE
)
# The same sentence-end set the audit's two narrow detectors use; a caption or
# a fragment that ends a Chinese sentence is prose, not a fragment.
SOURCE_SENTENCE_END = ("。", "！", "？")


def source_lines(text):
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


def reject_caption_only(row, cfg):
    """The whole source is figure/table captions and nothing else.

    Issue 9's flags are mostly a caption line inside a body chunk; cutting that
    line out would leave a Persian sentence without its source, so only a chunk
    that is caption and nothing else is rejected.
    """
    if not is_enabled(cfg, "filters.caption_only"):
        return None
    lines = source_lines(row.get("en"))
    if not lines or not all(CAPTION_LINE_RE.match(line) for line in lines):
        return None
    if sum(len(line) for line in lines) > int(
        cfg_get(cfg, "filters.caption_only.max_chars", 160)
    ):
        return None
    if any(line.endswith(SOURCE_SENTENCE_END) for line in lines):
        return None
    return "caption_only"


def reject_short_pair(row, cfg):
    """The source is too thin to teach anything, measured in characters.

    Issue 10's word floor never fires on Chinese, where a whole clause is one
    whitespace token. A judged sample put the line at ten characters: below it
    every sampled row was a label, a unit, a table header or a name, and at ten
    and above the rows were phrases and clauses worth keeping.
    """
    if not is_enabled(cfg, "filters.short_pair"):
        return None
    text = row.get("en") or ""
    compact = re.sub(r"\s+", "", text)
    if len(compact) >= int(cfg_get(cfg, "filters.short_pair.min_source_chars", 10)):
        return None
    if any(
        line.endswith(SOURCE_SENTENCE_END) for line in source_lines(text)
    ):
        return None
    return "short_pair"


# --- flattened tables (issue 8) --------------------------------------------
# Mirrors `scripts/audit_translation_quality.py`: the rule that ships must be
# the rule that was judged. A pipe/tab table that kept its columns is fine; a
# grid inside a chunk that also has a sentence is fine. Only a source with no
# prose line at all is dropped.
TABLE_ONLY_CAPTION_RE = re.compile(
    r"(?:^|[\s。；;])"
    r"(?:图|圖|図|Fig(?:ure)?\.?|Table|Tab\.)\s*\d+(?:[.\-–]\d+)?",
    re.IGNORECASE,
)
TABLE_ONLY_SECTION_RE = re.compile(r"^\s*\d+(?:\.\d+)+\s*[\u3400-\u9fff]")
TABLE_ONLY_SUBFIGURE_RE = re.compile(r"^\s*\([a-z]\)\s*\S")
TABLE_ONLY_ARROW_RE = re.compile(r"[→←]|->|<-")
TABLE_ONLY_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]{8,}")
TABLE_ONLY_INNER_PUNCT_RE = re.compile(r"[，,、；;：:！？。]")
# Same set as the audit's `TERMINAL_PUNCT`, so a line that ends a sentence is
# never counted as a cell.
TABLE_ONLY_TERMINAL_PUNCT = "。！？!?.;；:：…”\"'»›」』）)】》〉、,，"


def _table_only_prose_line(line):
    """True when a source line is prose, a caption or a heading.

    The measured false positives were 10-37 char sentence fragments, figure
    captions, numbered headings, subfigure labels and path-diagram labels, none
    of which ended in terminal punctuation.
    """
    if (
        TABLE_ONLY_CAPTION_RE.match(line)
        or TABLE_ONLY_SECTION_RE.match(line)
        or TABLE_ONLY_SUBFIGURE_RE.match(line)
        or TABLE_ONLY_ARROW_RE.search(line)
    ):
        return True
    if not TABLE_ONLY_CJK_RUN_RE.search(line):
        return len(line) > 40
    return len(line) >= 12 or bool(TABLE_ONLY_INNER_PUNCT_RE.search(line))


def reject_table_only(row, cfg):
    """The source is a flattened table and nothing else.

    A table cell becomes its own tiny line after the PDF is flattened; a chunk
    of only such lines teaches no translation. The cell test is the audit's:
    at most 16 chars, at least 0.35 digits, not a caption, not sentence-final.
    """
    if not is_enabled(cfg, "filters.table_only"):
        return None
    lines = source_lines(row.get("en"))
    if len(lines) < 3:
        return None
    if any(_table_only_prose_line(line) for line in lines):
        return None
    cells = [
        line
        for line in lines
        if len(line) <= 16
        and digit_ratio(line) >= 0.35
        and not TABLE_ONLY_CAPTION_RE.match(line)
        and not line.endswith(TABLE_ONLY_TERMINAL_PUNCT)
    ]
    floor = int(cfg_get(cfg, "filters.table_only.min_cell_lines", 5))
    share_floor = float(cfg_get(cfg, "filters.table_only.min_cell_share", 0.55))
    if len(cells) < floor or len(cells) / len(lines) < share_floor:
        return None
    if any(
        len(line) > 40 or line.endswith(("。", "！", "？", "；")) for line in lines
    ):
        return None
    return "table_only"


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

    if source_language_of(cfg) in ZH_SOURCE_ALIASES and _zh_target_has_residual_han(
        row, cfg
    ):
        return "residual_han_in_target"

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

    if cfg_get(cfg, "filters.math_policy.require_exact_math_spans", True) and (
        row.get("_math_normalization_changed")
        or (row["math_parse_status"] == "parsed" and en_spans and row["math_match_status"] != "matched")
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
    # After `reject_references`: a reference list that happens to be wrapped in
    # masthead lines is better reported by the more specific rule.
    reject_references,
    reject_furniture_dominated,
    reject_caption_only,
    reject_short_pair,
    reject_table_only,
    # Phase 4 moved the gate-only masthead/author predicates into the served
    # CSV pass: before this, `source_gate` stopped paying for their translation
    # but the row still reached the export from older approved chunks. They run
    # after the four moved rules so a masthead that is also furniture-dominant
    # keeps its existing attribution.
    reject_publication_metadata,
    reject_author_info,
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

    repetition_index = build_repetition_index(input_path, cfg)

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
                    doc_key, _, _ = str(projected.get("id") or "").partition(":")
                    row = canonicalize_row(
                        projected, cfg, repetition_index.get(doc_key, frozenset())
                    )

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
        help="Source language override ('en', 'ru', 'zh', or 'fr')",
    )
    args = parser.parse_args()

    cfg = load_config(args.config)
    if args.source_language:
        cfg["source_language"] = args.source_language
    csv_path, report_path, report = preprocess(args.input_path, cfg)
    print_report(csv_path, report_path, report)


if __name__ == "__main__":
    main()
