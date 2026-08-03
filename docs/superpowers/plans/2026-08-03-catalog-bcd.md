# Catalog B / C / D Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Read before starting:**
1. `docs/superpowers/HANDOFF-catalog-bcd.md` — orientation, invariants, environment, known traps.
2. `docs/superpowers/specs/2026-08-03-catalog-bcd-design.md` — the design this implements.

**Goal:** Add generic file ingest (B), catalog reporting (C), and a curated test-set builder (D) to an existing dataset catalog for machine-translation fine-tuning data.

**Architecture:** B extracts the shared ingest core and adds a second front end for arbitrary CSV/TSV/JSONL with declared column mapping. C adds a read-only reporting CLI that aggregates in DuckDB rather than materialising the corpus. D ports an existing standalone selection script so that its output materialises as an immutable frozen set, which is how a global selection algorithm coexists with a pure-function split.

**Tech Stack:** Python 3.11, duckdb, pyarrow, pytest, hypothesis, `uv`. D adds optional numpy/pandas/scikit-learn/sentence-transformers/datasketch.

## Global Constraints

Every task inherits these. They are not style preferences; each was a real defect at some point.

- Python 3.11 compatible. No 3.12+ syntax. `pathlib.Path`, not `os.path`.
- Always `uv run`. Never pip, poetry, or conda.
- `snake_case` functions/variables; `PascalCase` classes; `UPPER_SNAKE_CASE` constants; `_` prefix for private helpers.
- Reason strings and status values are lowercase identifiers, append-only after release.
- Tests are flat `tests/test_*.py`.
- Conventional Commits, lowercased subject under 72 chars. **No `Co-Authored-By: Claude` trailer** — verify with `git log --format=%B -1` after every commit.
- **The split is never persisted.** No computed `train`/`validation`/`test` value in any Parquet column, manifest, or cache.
- **`catalog/split.py` stays pure** — imports only `hashlib`, no I/O, no imports from other catalog modules.
- **Ingest front ends must not import `catalog.split`** except the `SPLIT_LEVELS` constant for argparse choices.
- **Never edit `source_gate.py` or `preprocess_translations.py`.** Their output is persisted as `Chunk.source_hash` in the live pipeline database. `tests/test_catalog_identity.py::test_en_dedup_hash_is_pinned` guards them with literal digests.
- Every CLI error path exits non-zero with a stderr message, never a traceback.

## Baseline

`uv run pytest -q` on `main` → **357 passed, 0 failed**.

If you work in a git worktree, copy `.env` **and** `translate_chunks/doc_*.chunks.jsonl` from the main checkout first. `test_syncer_fans_out_canonical_translation_to_waiting_duplicate` is not hermetic and reads that gitignored chunk cache; without it you get a spurious `legacy_raw_math_mismatch` failure. Do not fix that test, do not delete those files.

## File Structure

| File | Spec | Change |
|---|---|---|
| `catalog/ingest_core.py` | B | **New.** `IngestStats`, `build_record`, `ingest_rows`, reject sampling. |
| `catalog/ingest.py` | B | Refactored to call `ingest_rows`. Behaviour and CLI unchanged. |
| `catalog/ingest_file.py` | B | **New.** Arbitrary file front end with column mapping. |
| `catalog/report.py` | C | **New.** Read-only reporting CLI. |
| `catalog/testset/__init__.py` | D | **New package.** |
| `catalog/testset/features.py` | D | Feature annotation. Pure. |
| `catalog/testset/dedup.py` | D | Exact / MinHash / embedding dedup. |
| `catalog/testset/embeddings.py` | D | LaBSE with TF-IDF fallback, cached. |
| `catalog/testset/selection.py` | D | Quotas, document cap, k-center, hard quotas. |
| `catalog/testset/build.py` | D | Orchestration + CLI; writes the frozen set. |
| `pyproject.toml` | D | Optional dependency extra. |
| `docs/DATASET_CATALOG.md` | B,C,D | Operator documentation for each. |

Tasks are ordered so the suite is green at every commit.

---

# SPEC B — Generic file ingest

### Task B1: Extract the shared ingest core

**Files:**
- Create: `catalog/ingest_core.py`
- Modify: `catalog/ingest.py`
- Test: `tests/test_catalog_ingest_core.py`

**Interfaces:**
- Consumes: `catalog.identity.{src_key_of, row_key_of, doc_key_of, normalize_lang}`, `catalog.store.{append_rows, existing_row_keys, read_manifest, write_manifest, check_normalizer_version, check_ingest_run_available, utc_now_iso, CatalogError}`.
- Produces:
  - `IngestStats` dataclass: `read`, `new`, `dup_existing`, `dup_in_run`, `malformed` (ints, default 0)
  - `NormalisedRow` TypedDict-shaped plain dict with keys `src_text`, `tgt_text`, `domain`, `src_lang`, `tgt_lang`, `source_id`, `source_doc`, `source_sha256`, `curation_note`
  - `build_record(normalised, source_name, ingest_run, created_at) -> dict`
  - `ingest_rows(root, ingest_run, sources, dry_run=False) -> dict[str, IngestStats]`

**Why:** two front ends must dedup, build records, and record stats identically. Duplicating that logic would let them drift, and the dedup rules are correctness-critical.

**This task must not change any observable behaviour.** `catalog/ingest.py`'s existing tests must pass untouched. If you find yourself editing `tests/test_catalog_ingest.py`, stop — you have changed behaviour.

- [ ] **Step 1: Write the failing test**

Create `tests/test_catalog_ingest_core.py`:

```python
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from catalog.ingest_core import IngestStats, build_record, ingest_rows
from catalog.identity import doc_key_of, row_key_of, src_key_of
from catalog.store import init_catalog, read_manifest, read_rows


def normalised(src_text, tgt_text="متن", **overrides):
    row = {
        "src_text": src_text,
        "tgt_text": tgt_text,
        "domain": "math",
        "src_lang": "en",
        "tgt_lang": "fa",
        "source_id": "1:0",
        "source_doc": "1",
        "source_sha256": "",
        "curation_note": "test",
    }
    row.update(overrides)
    return row


def test_build_record_matches_identity_functions():
    record = build_record(normalised("hello"), "inst-a", "run-1", "2026-08-03T00:00:00+00:00")
    expected_src = src_key_of("hello")
    assert record["src_key"] == expected_src
    assert record["row_key"] == row_key_of(expected_src, "en", "fa")
    assert record["doc_key"] == doc_key_of("", "inst-a", "1", expected_src)
    assert record["cluster_key"] is None
    assert record["source_instance"] == "inst-a"
    assert record["ingest_run"] == "run-1"


def test_ingest_rows_writes_new_rows(tmp_path):
    root = tmp_path / "cat"
    init_catalog(root, salt="s", test_bp=500)
    stats = ingest_rows(root, "run-1", [("a", [normalised("hello"), normalised("world")])])
    assert stats["a"].new == 2
    assert read_rows(root).num_rows == 2


def test_ingest_rows_deduplicates_within_run(tmp_path):
    root = tmp_path / "cat"
    init_catalog(root, salt="s", test_bp=500)
    stats = ingest_rows(
        root, "run-1",
        [("a", [normalised("same")]), ("b", [normalised("same")])],
    )
    assert stats["a"].new == 1
    assert stats["b"].dup_in_run == 1
    assert read_rows(root).num_rows == 1


def test_ingest_rows_deduplicates_against_catalog(tmp_path):
    root = tmp_path / "cat"
    init_catalog(root, salt="s", test_bp=500)
    ingest_rows(root, "run-1", [("a", [normalised("hello")])])
    stats = ingest_rows(root, "run-2", [("a", [normalised("hello")])])
    assert stats["a"].new == 0
    assert stats["a"].dup_existing == 1


def test_ingest_rows_counts_malformed(tmp_path):
    root = tmp_path / "cat"
    init_catalog(root, salt="s", test_bp=500)
    stats = ingest_rows(
        root, "run-1",
        [("a", [normalised(""), normalised("ok", tgt_text=""), normalised("good")])],
    )
    assert stats["a"].malformed == 2
    assert stats["a"].new == 1


def test_ingest_rows_dry_run_writes_nothing(tmp_path):
    root = tmp_path / "cat"
    init_catalog(root, salt="s", test_bp=500)
    before = (root / "manifest.json").read_bytes()
    stats = ingest_rows(root, "run-1", [("a", [normalised("hello")])], dry_run=True)
    assert stats["a"].new == 1
    assert read_rows(root).num_rows == 0
    assert (root / "manifest.json").read_bytes() == before


def test_ingest_rows_sorts_sources_for_determinism(tmp_path):
    """The winner of a cross-source duplicate must not depend on argument order."""
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    for root, order in ((root_a, ["z", "a"]), (root_b, ["a", "z"])):
        init_catalog(root, salt="s", test_bp=500)
        ingest_rows(root, "run-1", [(name, [normalised("same")]) for name in order])
    owner_a = read_rows(root_a).to_pylist()[0]["source_instance"]
    owner_b = read_rows(root_b).to_pylist()[0]["source_instance"]
    assert owner_a == owner_b == "a"
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_catalog_ingest_core.py -q`
Expected: `ModuleNotFoundError: No module named 'catalog.ingest_core'`.

- [ ] **Step 3: Write `catalog/ingest_core.py`**

Move the record-building and dedup logic out of `catalog/ingest.py` verbatim where possible. The module docstring must state why it exists:

```python
"""Shared ingest mechanics for every way data enters the catalog.

Two front ends feed this: `catalog.ingest` (pipeline instance directories with a
fixed layout) and `catalog.ingest_file` (arbitrary CSV/TSV/JSONL with declared
column mapping). Both must dedup, build records, and record run statistics
identically -- the dedup rules decide what counts as the same row, so two
implementations of them would drift apart silently.

This module deliberately does not import `catalog.split`. Adding data must never
be able to change an existing row's train/test assignment, and making the split
unreachable from the write path is how that is guaranteed structurally rather
than by convention.
"""
```

`ingest_rows` must:
- read the manifest and call `check_normalizer_version`
- refuse when `"split_level" not in manifest` (catalog predates document-level splitting)
- call `check_ingest_run_available(root, ingest_run)` unless `dry_run`
- snapshot `existing_row_keys(root)` once as `pre_existing`, and maintain a mutable `seen` set seeded from it
- iterate sources **sorted by name** so a cross-source duplicate resolves deterministically
- classify duplicates: in `pre_existing` → `dup_existing`; otherwise already in `seen` → `dup_in_run`
- skip and count rows with blank `src_text` or `tgt_text` as `malformed`
- when `dry_run`, compute all statistics but call neither `append_rows` nor `write_manifest`

- [ ] **Step 4: Refactor `catalog/ingest.py` to use it**

`ingest()` becomes: read each instance's CSV, convert rows to normalised dicts, and delegate to `ingest_rows`. Keep `InstanceSpec`, `parse_instance`, `_default_ingest_run`, and the entire CLI unchanged. Re-export `IngestStats` from `catalog.ingest` so any existing import keeps working.

- [ ] **Step 5: Run both test files**

Run: `uv run pytest tests/test_catalog_ingest_core.py tests/test_catalog_ingest.py -q`
Expected: all pass, **with `tests/test_catalog_ingest.py` unmodified**.

- [ ] **Step 6: Full suite**

Run: `uv run pytest -q`
Expected: 357 + your new tests, 0 failed.

- [ ] **Step 7: Commit**

```bash
git add catalog/ingest_core.py catalog/ingest.py tests/test_catalog_ingest_core.py
git commit -m "refactor(catalog): extract shared ingest core"
git log --format=%B -1   # confirm no Co-Authored-By trailer
```

---

### Task B2: Reject sampling

**Files:**
- Modify: `catalog/ingest_core.py`, `catalog/store.py`
- Test: `tests/test_catalog_ingest_core.py`

**Interfaces:**
- Produces: `catalog.store.REJECTS_SCHEMA`, `catalog.store.append_rejects(root, ingest_run, records) -> int`; `ingest_rows` writes rejects.

**Why:** `init_catalog` has always created `rejects/` and nothing has ever written to it. The design requires dropped rows be auditable, not merely counted — otherwise a mapping mistake that silently discards 90% of a file is invisible.

`REJECTS_SCHEMA`: `ingest_run`, `source_name`, `reject_reason`, `raw_row` (JSON string), `at`.

Reason strings, lowercase and append-only: `blank_source`, `blank_target`, `missing_column`, `unsupported_language`, `unparseable_line`.

- [ ] **Step 1: Write the failing test**

```python
def test_rejects_are_sampled_with_reason(tmp_path):
    import duckdb

    root = tmp_path / "cat"
    init_catalog(root, salt="s", test_bp=500)
    ingest_rows(root, "run-1", [("a", [normalised(""), normalised("ok", tgt_text="")])])
    pattern = str(root / "rejects" / "*" / "*.parquet")
    rows = duckdb.sql(
        f"SELECT reject_reason, count(*) FROM read_parquet('{pattern}') GROUP BY 1 ORDER BY 1"
    ).fetchall()
    assert rows == [("blank_source", 1), ("blank_target", 1)]


def test_dry_run_writes_no_rejects(tmp_path):
    root = tmp_path / "cat"
    init_catalog(root, salt="s", test_bp=500)
    ingest_rows(root, "run-1", [("a", [normalised("")])], dry_run=True)
    assert not list((root / "rejects").glob("*/*.parquet"))
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_catalog_ingest_core.py -q`
Expected: FAIL — no parquet under `rejects/`.

- [ ] **Step 3: Implement**

Add `REJECTS_SCHEMA` and `append_rejects` to `catalog/store.py`, partitioned by `ingest_run`, using the existing `_append_partition` helper so the write is atomic and additive. In `ingest_rows`, accumulate reject records alongside the stats and write them unless `dry_run`.

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/test_catalog_ingest_core.py -q`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add catalog/ingest_core.py catalog/store.py tests/test_catalog_ingest_core.py
git commit -m "feat(catalog): sample dropped rows into rejects"
git log --format=%B -1
```

---

### Task B3: The file ingest CLI

**Files:**
- Create: `catalog/ingest_file.py`
- Test: `tests/test_catalog_ingest_file.py`

**Interfaces:**
- Consumes: `catalog.ingest_core.{ingest_rows, IngestStats}`, `catalog.identity.{normalize_lang, UnsupportedLanguageError}`, `catalog.store.{init_catalog, catalog_lock, CatalogError, read_manifest}`, `catalog.split.SPLIT_LEVELS` (constant only).
- Produces:
  - `ColumnMapping` dataclass: `src`, `tgt`, `domain`, `id`, `doc`, `sha` (all `str | None` except `src`/`tgt`)
  - `detect_format(path, override=None) -> "csv" | "tsv" | "jsonl"`
  - `read_file_rows(path, fmt, delimiter, encoding) -> Iterator[dict]`
  - `normalise_row(raw, mapping, defaults, id_separator) -> dict` raising `MissingColumnError`
  - `MissingColumnError(CatalogError)`
  - `main(argv=None) -> int`

**Why `--dry-run` matters here specifically:** with a pipeline directory the layout is known. With a downloaded TSV you are guessing at column names, and swapping `--src-column` and `--tgt-column` ingests a *reversed* corpus in which every row is well-formed and every hash correct. Nothing downstream can detect it. The dry run prints the resolved mapping and one fully-built sample record so a human can see `src_text` really is English before anything is written.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_catalog_ingest_file.py`:

```python
import csv
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from catalog.ingest_file import detect_format, main
from catalog.identity import src_key_of
from catalog.store import init_catalog, read_rows


def write_csv(path, rows, fieldnames, delimiter=","):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, delimiter=delimiter)
        writer.writeheader()
        writer.writerows(rows)


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def base_args(root, path, extra=None):
    args = [
        "--catalog", str(root), "--file", str(path),
        "--src-lang", "en", "--tgt-lang", "fa",
        "--src-column", "source", "--tgt-column", "target",
    ]
    return args + (extra or [])


@pytest.mark.parametrize(
    "name,expected", [("a.csv", "csv"), ("a.tsv", "tsv"), ("a.jsonl", "jsonl")]
)
def test_detect_format_from_extension(name, expected):
    assert detect_format(Path(name)) == expected


def test_detect_format_override_wins():
    assert detect_format(Path("a.csv"), override="jsonl") == "jsonl"


def test_ingests_csv(tmp_path):
    root = tmp_path / "cat"
    init_catalog(root, salt="s", test_bp=500)
    path = tmp_path / "d.csv"
    write_csv(path, [{"source": "hello", "target": "سلام"}], ["source", "target"])
    assert main(base_args(root, path)) == 0
    rows = read_rows(root).to_pylist()
    assert len(rows) == 1
    assert rows[0]["src_text"] == "hello"
    assert rows[0]["tgt_text"] == "سلام"
    assert rows[0]["src_lang"] == "en" and rows[0]["tgt_lang"] == "fa"


def test_ingests_tsv_and_jsonl_identically(tmp_path):
    payload = [{"source": "hello", "target": "سلام"}]
    keys = {}
    for name, writer in (("d.tsv", None), ("d.jsonl", None)):
        root = tmp_path / f"cat-{name}"
        init_catalog(root, salt="s", test_bp=500)
        path = tmp_path / name
        if name.endswith(".tsv"):
            write_csv(path, payload, ["source", "target"], delimiter="\t")
        else:
            write_jsonl(path, payload)
        assert main(base_args(root, path, ["--name", "same"])) == 0
        keys[name] = read_rows(root).to_pylist()[0]["row_key"]
    assert keys["d.tsv"] == keys["d.jsonl"]


def test_missing_column_refuses_before_writing(tmp_path):
    root = tmp_path / "cat"
    init_catalog(root, salt="s", test_bp=500)
    path = tmp_path / "d.csv"
    write_csv(path, [{"a": "x", "b": "y"}], ["a", "b"])
    assert main(base_args(root, path)) != 0
    assert read_rows(root).num_rows == 0


def test_unsupported_language_refuses(tmp_path):
    root = tmp_path / "cat"
    init_catalog(root, salt="s", test_bp=500)
    path = tmp_path / "d.csv"
    write_csv(path, [{"source": "hello", "target": "x"}], ["source", "target"])
    args = ["--catalog", str(root), "--file", str(path), "--src-lang", "en",
            "--tgt-lang", "klingon", "--src-column", "source", "--tgt-column", "target"]
    assert main(args) != 0
    assert read_rows(root).num_rows == 0


def test_doc_column_groups_rows(tmp_path):
    root = tmp_path / "cat"
    init_catalog(root, salt="s", test_bp=500)
    path = tmp_path / "d.csv"
    write_csv(
        path,
        [
            {"source": "a1", "target": "ب۱", "book": "b1"},
            {"source": "a2", "target": "ب۲", "book": "b1"},
            {"source": "a3", "target": "ب۳", "book": "b2"},
        ],
        ["source", "target", "book"],
    )
    assert main(base_args(root, path, ["--doc-column", "book"])) == 0
    rows = read_rows(root).to_pylist()
    by_doc = {}
    for row in rows:
        by_doc.setdefault(row["source_doc"], set()).add(row["doc_key"])
    assert len(by_doc["b1"]) == 1
    assert by_doc["b1"] != by_doc["b2"]


def test_no_document_makes_each_row_its_own(tmp_path):
    root = tmp_path / "cat"
    init_catalog(root, salt="s", test_bp=500)
    path = tmp_path / "d.csv"
    write_csv(path, [{"source": "solo", "target": "تنها"}], ["source", "target"])
    assert main(base_args(root, path)) == 0
    record = read_rows(root).to_pylist()[0]
    assert record["doc_key"] == record["src_key"] == src_key_of("solo")


def test_name_scopes_document_identity(tmp_path):
    """The same doc id in two files must not merge into one document."""
    keys = []
    for name in ("fileA", "fileB"):
        root = tmp_path / f"cat-{name}"
        init_catalog(root, salt="s", test_bp=500)
        path = tmp_path / f"{name}.csv"
        write_csv(path, [{"source": f"text {name}", "target": "x", "book": "1"}],
                  ["source", "target", "book"])
        assert main(base_args(root, path, ["--doc-column", "book", "--name", name])) == 0
        keys.append(read_rows(root).to_pylist()[0]["doc_key"])
    assert keys[0] != keys[1]


def test_dry_run_writes_nothing(tmp_path):
    root = tmp_path / "cat"
    init_catalog(root, salt="s", test_bp=500)
    path = tmp_path / "d.csv"
    write_csv(path, [{"source": "hello", "target": "سلام"}], ["source", "target"])
    before = (root / "manifest.json").read_bytes()
    assert main(base_args(root, path, ["--dry-run"])) == 0
    assert read_rows(root).num_rows == 0
    assert (root / "manifest.json").read_bytes() == before


def test_language_pairs_share_a_split_key(tmp_path):
    root = tmp_path / "cat"
    init_catalog(root, salt="s", test_bp=500)
    path = tmp_path / "d.csv"
    write_csv(path, [{"source": "shared", "target": "x"}], ["source", "target"])
    assert main(base_args(root, path, ["--name", "f"])) == 0
    args = ["--catalog", str(root), "--file", str(path), "--src-lang", "en",
            "--tgt-lang", "ar", "--src-column", "source", "--tgt-column", "target",
            "--name", "f"]
    assert main(args) == 0
    rows = read_rows(root).to_pylist()
    assert len(rows) == 2
    assert len({r["src_key"] for r in rows}) == 1


def test_missing_file_returns_error_not_traceback(tmp_path):
    root = tmp_path / "cat"
    init_catalog(root, salt="s", test_bp=500)
    assert main(base_args(root, tmp_path / "nope.csv")) != 0
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_catalog_ingest_file.py -q`
Expected: `ModuleNotFoundError: No module named 'catalog.ingest_file'`.

- [ ] **Step 3: Implement**

Write `catalog/ingest_file.py` per the spec's CLI table. Key points:

- `--name` defaults to the file stem and becomes `source_instance`; it participates in tier-2 `doc_key`, so two files using the same `--doc-column` values stay distinct.
- `curation_note` records your `--curation-note` plus the absolute source path and the ingest timestamp.
- `pipeline_version` stays empty — these rows did not come from the pipeline.
- Column validation happens on the first row read and refuses before any write.
- JSONL lines that fail to parse are counted `malformed` with reason `unparseable_line` and do not abort the run.
- `--dry-run` prints the resolved mapping, one sample record, and projected stats.

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/test_catalog_ingest_file.py -q`
Expected: all pass.

- [ ] **Step 5: Full suite and lint**

Run: `uv run pytest -q` then `uv run ruff check catalog/ tests/test_catalog_*.py`
Expected: green, clean.

- [ ] **Step 6: Commit**

```bash
git add catalog/ingest_file.py tests/test_catalog_ingest_file.py
git commit -m "feat(catalog): add generic csv/tsv/jsonl ingest"
git log --format=%B -1
```

---

### Task B4: Document Spec B

**Files:**
- Modify: `docs/DATASET_CATALOG.md`

- [ ] **Step 1: Verify every flag against the code**

Read `catalog/ingest_file.py`'s argparse block. Every flag you document must exist with the name and meaning you describe. **The plan text above may have drifted from what was implemented — the code wins.** List every correction in your report.

- [ ] **Step 2: Add an "Ingesting arbitrary files" section**

Cover: the three formats; the full flag table; the document-identity rule and why `--name` matters; `--dry-run` and the reversed-corpus hazard it prevents; where rejects land and how to inspect them:

```bash
uv run python -c "
import duckdb
print(duckdb.sql(\"SELECT reject_reason, count(*) FROM read_parquet('/srv/catalog/rejects/*/*.parquet') GROUP BY 1\"))
"
```

- [ ] **Step 3: Commit**

```bash
git add docs/DATASET_CATALOG.md
git commit -m "docs(catalog): document generic file ingest"
git log --format=%B -1
```

---

# SPEC C — Reporting

### Task C1: Report sections and CLI

**Files:**
- Create: `catalog/report.py`
- Test: `tests/test_catalog_report.py`

**Interfaces:**
- Consumes: `catalog.store.{read_manifest, read_rows}`, `catalog.split.{split_of, split_key_of}`, `catalog.freeze_eval.load_frozen`, `duckdb`.
- Produces:
  - `SECTIONS = ("summary", "distribution", "split", "usage", "growth", "duplication")`
  - `build_report(root, sections=SECTIONS) -> dict`
  - `render_text(report) -> str`
  - `main(argv=None) -> int`

**Two hard requirements:**

1. **Read-only.** The report must never take the write lock and never modify anything. A reporting command that can block an ingest is a trap.
2. **Do not materialise the corpus.** `select_rows` already calls `.to_pylist()` on the whole rows table and will not hold at the 10M-row target. Reporting must not add to that. Aggregate in DuckDB; where the Python split function is unavoidable, read **only** `row_key, src_key, doc_key, cluster_key, domain` — never `src_text`/`tgt_text`. Parquet is columnar, so the payload never leaves disk. Put that reasoning in a comment, or someone will "simplify" it into `SELECT *`.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_catalog_report.py`:

```python
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from catalog.report import SECTIONS, build_report, main
from catalog.store import append_rows, append_usage, init_catalog, read_manifest, write_manifest


def seed(root, docs=10, chunks=5, domain="math", tgt_lang="fa"):
    init_catalog(root, salt="salt-v1", test_bp=500, val_bp=500, split_level="document")
    records = []
    for doc in range(docs):
        for chunk in range(chunks):
            records.append(
                {
                    "row_key": f"row-{doc}-{chunk}-{tgt_lang}",
                    "src_key": f"src-{doc}-{chunk}",
                    "doc_key": f"doc-{doc}",
                    "cluster_key": None,
                    "src_lang": "en",
                    "tgt_lang": tgt_lang,
                    "src_text": f"text {doc} {chunk}",
                    "tgt_text": f"متن {doc} {chunk}",
                    "domain": domain,
                    "source_instance": "inst-a",
                    "source_id": f"{doc}:{chunk}",
                    "source_doc": str(doc),
                    "source_sha256": "",
                    "created_at": "2026-08-03T12:00:00+00:00",
                    "ingest_run": "run-1",
                    "curation_note": "",
                    "pipeline_version": "",
                    "gate_reason": "approved",
                }
            )
    append_rows(root, "run-1", records)
    manifest = read_manifest(root)
    manifest["ingest_runs"].append(
        {"ingest_run": "run-1", "at": "2026-08-03T12:00:00+00:00", "new_rows": len(records)}
    )
    write_manifest(root, manifest)
    return records


def test_summary_counts(tmp_path):
    root = tmp_path / "cat"
    seed(root, docs=10, chunks=5)
    report = build_report(root, ["summary"])
    assert report["summary"]["total_rows"] == 50
    assert report["summary"]["documents"] == 10
    assert report["summary"]["split_level"] == "document"


def test_summary_does_not_leak_the_salt(tmp_path):
    """A report may be pasted into a ticket; the salt must not travel with it."""
    root = tmp_path / "cat"
    seed(root)
    text = json.dumps(build_report(root, ["summary"]))
    assert "salt-v1" not in text


def test_distribution_by_domain_and_language(tmp_path):
    root = tmp_path / "cat"
    seed(root, docs=4, chunks=3, domain="physics")
    dist = build_report(root, ["distribution"])["distribution"]
    assert dist["by_domain"]["physics"] == 12
    assert dist["by_language_pair"]["en->fa"] == 12
    assert dist["by_instance"]["inst-a"] == 12


def test_split_counts_sum_to_total(tmp_path):
    root = tmp_path / "cat"
    seed(root, docs=20, chunks=5)
    split = build_report(root, ["split"])["split"]
    assert sum(split["counts"].values()) == 100


def test_usage_reports_never_used(tmp_path):
    root = tmp_path / "cat"
    records = seed(root, docs=4, chunks=2)
    append_usage(
        root, "ft-001",
        [{"row_key": records[0]["row_key"], "run_id": "ft-001", "purpose": "train",
          "used_at": "2026-08-03T13:00:00+00:00", "model_tag": "m"}],
    )
    usage = build_report(root, ["usage"])["usage"]
    assert usage["never_used"] == 7
    assert usage["by_purpose"]["train"] == 1


def test_growth_reads_ingest_runs(tmp_path):
    root = tmp_path / "cat"
    seed(root, docs=3, chunks=2)
    growth = build_report(root, ["growth"])["growth"]
    assert growth["runs"][0]["ingest_run"] == "run-1"
    assert growth["runs"][0]["new_rows"] == 6


def test_duplication_reports_chunks_per_document(tmp_path):
    root = tmp_path / "cat"
    seed(root, docs=5, chunks=4)
    dup = build_report(root, ["duplication"])["duplication"]
    assert dup["distinct_doc_keys"] == 5
    assert dup["chunks_per_document"]["max"] == 4


def test_report_is_read_only(tmp_path):
    root = tmp_path / "cat"
    seed(root)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    build_report(root)
    after = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert before == after


def test_report_succeeds_while_write_lock_is_held(tmp_path):
    from catalog.store import catalog_lock

    root = tmp_path / "cat"
    seed(root)
    with catalog_lock(root):
        assert build_report(root, ["summary"])["summary"]["total_rows"] > 0


def test_empty_catalog_reports_without_crashing(tmp_path):
    root = tmp_path / "cat"
    init_catalog(root, salt="s", test_bp=500)
    report = build_report(root)
    assert report["summary"]["total_rows"] == 0


def test_main_json_output(tmp_path, capsys):
    root = tmp_path / "cat"
    seed(root)
    assert main(["--catalog", str(root), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == set(SECTIONS)


def test_main_single_section(tmp_path, capsys):
    root = tmp_path / "cat"
    seed(root)
    assert main(["--catalog", str(root), "--json", "--section", "summary"]) == 0
    assert set(json.loads(capsys.readouterr().out)) == {"summary"}


def test_main_missing_catalog_returns_error_not_traceback(tmp_path):
    assert main(["--catalog", str(tmp_path / "nope")]) != 0
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_catalog_report.py -q`
Expected: `ModuleNotFoundError: No module named 'catalog.report'`.

- [ ] **Step 3: Implement**

Write `catalog/report.py` per the spec's section table. The summary must include a **salt fingerprint** — e.g. `sha256(salt)[:8]` — never the salt itself, so a report can be shared without leaking the value that determines every assignment.

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/test_catalog_report.py -q`
Expected: all pass.

- [ ] **Step 5: Prove the projection is real**

Add a test asserting the split section reads only the key columns. The simplest reliable form: monkeypatch or wrap the DuckDB call and assert `src_text` is absent from the projected column list. If that proves awkward, assert it structurally instead — grep your own module for `SELECT *` and fail the test if it appears near the rows glob. Explain in your report which form you chose and why.

- [ ] **Step 6: Commit**

```bash
git add catalog/report.py tests/test_catalog_report.py
git commit -m "feat(catalog): add read-only catalog report"
git log --format=%B -1
```

---

### Task C2: Document Spec C

**Files:**
- Modify: `docs/DATASET_CATALOG.md`

- [ ] **Step 1: Verify every flag against `catalog/report.py`'s argparse.** The code wins over this plan.

- [ ] **Step 2: Add a "Reporting" section** with example output for each section and the `--json` form for CI use.

- [ ] **Step 3: Commit**

```bash
git add docs/DATASET_CATALOG.md
git commit -m "docs(catalog): document reporting"
git log --format=%B -1
```

---

# SPEC D — Curated test-set builder

**Before starting D, read `docs/superpowers/reference/build_test_set.reference.py` end to end**, and read the spec's "Selection is not splitting" section. That file is a vendored copy of the script being ported, kept in-repo so this handoff does not depend on an external path; `docs/superpowers/reference/testset_config.reference.yaml` is the config shape to follow. D is the least obvious part of this work: it adds a *global optimisation* to a system whose defining property is a *pure function*, and the only thing that makes that safe is materialising the result as an immutable frozen set.

### Task D1: Optional dependencies and package skeleton

**Files:**
- Modify: `pyproject.toml`
- Create: `catalog/testset/__init__.py`
- Test: `tests/test_catalog_testset_deps.py`

- [ ] **Step 1: Add an optional extra**

```toml
[project.optional-dependencies]
testset = [
    "numpy>=1.26",
    "pandas>=2.0",
    "scikit-learn>=1.3",
]
```

`sentence-transformers` and `datasketch` stay **out** of the extra — they are large and genuinely optional; the builder degrades without them.

- [ ] **Step 2: Write the failing test**

```python
def test_catalog_core_imports_without_testset_extras():
    """Ingest and export must not depend on the heavy optional stack."""
    import subprocess, sys, textwrap
    code = textwrap.dedent(
        """
        import sys
        for blocked in ("numpy", "pandas", "sklearn", "sentence_transformers", "datasketch"):
            sys.modules[blocked] = None
        import catalog.ingest, catalog.export, catalog.store, catalog.split
        print("ok")
        """
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert "ok" in result.stdout, result.stderr
```

- [ ] **Step 3: Create `catalog/testset/__init__.py`** with a docstring stating that everything in the package is optional and imports its heavy dependencies lazily.

- [ ] **Step 4: Run**

Run: `uv sync --extra testset && uv run pytest tests/test_catalog_testset_deps.py -q`
Expected: pass.

- [ ] **Step 5: Commit**

```bash
git add pyproject.toml uv.lock catalog/testset/__init__.py tests/test_catalog_testset_deps.py
git commit -m "chore(catalog): add optional testset dependency extra"
git log --format=%B -1
```

---

### Task D2: Feature annotation

**Files:**
- Create: `catalog/testset/features.py`
- Test: `tests/test_catalog_testset_features.py`

**Interfaces:**
- Produces: `tokenize(text) -> list[str]`, `length_bucket(n_tokens, edges) -> str`, `annotate(rows, config) -> list[dict]` adding `n_tokens`, `length_bucket`, `has_math`, `has_numbers_units`, `has_acronyms`, `has_mixed_script`, `rare_term_score`, `is_rare_term`.

**Port the regexes verbatim** from `build_test_set.py` (`MATH_RE`, `NUM_UNIT_RE`, `STAT_RE`, `ACRONYM_RE`, `PERSIAN_CHAR_RE`, `LATIN_CHAR_RE`, `TOKEN_RE`). They encode real corpus knowledge; do not "improve" them.

**Features are computed, never stored.** They must not be written into the rows table — derived state in storage is the exact thing this project's design refuses.

- [ ] **Step 1: Write tests** covering: tokenisation with NFKC and casefold; each flag firing on a known-positive and staying off on a known-negative; length bucketing at the edges; rare-term score bounded in [0,1] and rising for rare vocabulary.
- [ ] **Step 2: Run to verify failure.**
- [ ] **Step 3: Implement**, porting the regexes verbatim.
- [ ] **Step 4: Run to verify pass.**
- [ ] **Step 5: Commit** — `feat(catalog): add test-set feature annotation`.

---

### Task D3: Embeddings with fallback

**Files:**
- Create: `catalog/testset/embeddings.py`
- Test: `tests/test_catalog_testset_embeddings.py`

**Interfaces:**
- Produces: `compute_embeddings(texts, config) -> numpy.ndarray` (L2-normalised float32), `tfidf_embeddings(texts) -> numpy.ndarray`.

Port stage 4 from the source script: LaBSE via `sentence-transformers` when importable, TF-IDF + TruncatedSVD otherwise, with an on-disk cache keyed by a content hash of the input texts.

**Tests must not download a model.** Test the TF-IDF path directly and test that a missing `sentence-transformers` falls back rather than raising. Assert rows are L2-normalised, since k-center treats cosine distance as `1 - dot`.

- [ ] Steps 1–5 as above. Commit: `feat(catalog): add embeddings with tfidf fallback`.

---

### Task D4: Deduplication

**Files:**
- Create: `catalog/testset/dedup.py`
- Test: `tests/test_catalog_testset_dedup.py`

**Interfaces:**
- Produces: `dedup_exact(rows, src_field)`, `dedup_minhash(rows, src_field, threshold)`, `dedup_embeddings(rows, emb, threshold)`.

Port stage 3. `dedup_minhash` must **skip with a warning** when `datasketch` is absent rather than failing. Test with `datasketch` unavailable.

- [ ] Steps 1–5 as above. Commit: `feat(catalog): add test-set deduplication`.

---

### Task D5: Quotas, document cap, and selection

**Files:**
- Create: `catalog/testset/selection.py`
- Test: `tests/test_catalog_testset_selection.py`

**Interfaces:**
- Produces: `allocate_quotas(rows, config) -> dict[tuple[str,str], int]`, `restrict_candidate_documents(rows, config, rng)`, `kcenter_greedy(emb, k, rng) -> list[int]`, `select_stratified(rows, emb, quotas, config, rng)`, `enforce_hard_quotas(rows, emb, selected, config)`.

Port stages 5, 5b, 6, 7. `max_test_documents` matters here: your books average ~200 chunks per document, so unrestricted selection would quarantine a large share of the corpus once holdout expands to siblings.

**k-center must be falsifiable in test:** assert that diversity-based selection differs from random selection under the same seed. If they match, the diversity stage is doing nothing and the test would not have caught it.

- [ ] Steps 1–5 as above. Commit: `feat(catalog): add stratified diversity selection`.

---

### Task D6: Orchestration and the frozen set

**Files:**
- Create: `catalog/testset/build.py`
- Test: `tests/test_catalog_testset_build.py`

**Interfaces:**
- Produces: `build_test_set(root, config, out_dir, name="eval_v1", dry_run=False) -> dict`, `main(argv=None) -> int`.

**The critical behaviour, and the reason this task exists:**

1. Rows are read from the **catalog**, honouring `--domain` / `--tgt-lang` filters.
2. Selection runs through D2–D5.
3. **The frozen set contains every row of every selected document**, not only the selected rows. Selecting 1,000 rows from 40 documents freezes all rows of those 40 documents — that is how document-level holdout is expressed in catalog terms, and it is what stops a curated eval document from contributing to training through its siblings.
4. The frozen set is written via `catalog.freeze_eval`'s existing immutability guard, so re-running against an existing name refuses.
5. The report states the **holdout cost**: rows selected vs rows frozen. The gap is large and is the real price of the evaluation set; hiding it would mislead.

- [ ] **Step 1: Write the failing tests**, covering:
  - determinism: same catalog, config, and seed → identical frozen set
  - holdout expansion: every row of every selected document is frozen
  - frozen rows absent from both train and test exports afterwards
  - immutability: re-running against an existing name refuses
  - the rows table is byte-identical before and after (no stored features, no stored split)
  - `--dry-run` writes nothing
  - graceful degradation with `sentence-transformers` and `datasketch` absent
- [ ] **Step 2: Run to verify failure.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run to verify pass.**
- [ ] **Step 5: Full suite and lint.**
- [ ] **Step 6: Commit** — `feat(catalog): add curated test-set builder`.

---

### Task D7: Document Spec D and verify the whole plan

**Files:**
- Modify: `docs/DATASET_CATALOG.md`

- [ ] **Step 1: Verify every documented flag against the code.** The code wins.
- [ ] **Step 2: Write the "Curated evaluation sets" section.** It must explain *why* selection materialises as a frozen set rather than acting as a third split mode — that is the design's least obvious decision and the doc is where a future maintainer will look for it. Cover the holdout cost explicitly.
- [ ] **Step 3: End-to-end proof.** Build a scratch catalog, ingest a small multi-document corpus, run the builder, export train and test, and confirm no frozen row appears in either. Report the real commands and output.
- [ ] **Step 4: Lint and full suite.**

Run: `uv run ruff check catalog/ tests/test_catalog_*.py` then `uv run ruff format catalog/ tests/test_catalog_*.py` then `uv run pytest -q`.

- [ ] **Step 5: Commit** — `docs(catalog): document curated test-set builder`.

---

## Self-Review

**Spec coverage:**

| Spec requirement | Task |
|---|---|
| B: shared ingest core | B1 |
| B: reject sampling | B2 |
| B: CSV/TSV/JSONL formats | B3 |
| B: column mapping and fixed metadata | B3 |
| B: document identity (`--doc-column` / `--id-column` / none) | B3 |
| B: `--name` scoping | B3 |
| B: `--dry-run` | B1 (core), B3 (CLI) |
| B: error handling and refusals | B3 |
| B: docs | B4 |
| C: six report sections | C1 |
| C: DuckDB aggregation, no materialisation | C1 |
| C: read-only | C1 |
| C: `--json` and `--section` | C1 |
| C: docs | C2 |
| D: optional dependency isolation | D1 |
| D: feature annotation, computed not stored | D2 |
| D: embeddings with fallback | D3 |
| D: three-stage dedup | D4 |
| D: quotas, document cap, k-center, hard quotas | D5 |
| D: document holdout expansion, frozen-set output, immutability | D6 |
| D: docs and end-to-end proof | D7 |

**Deliberately not covered:** `cluster_key` population (requires rewriting existing partitions, which the append-only design does not support); streaming the rows table; fixing the non-hermetic syncer test. All are listed as out of scope in the spec.

**Type consistency:** `IngestStats` fields are read as attributes and via `vars()` for the manifest. `ingest_rows(root, ingest_run, sources, dry_run=False)` takes `sources` as an iterable of `(name, iterable_of_dicts)` in both front ends. `read_rows` returns a `pyarrow.Table`; every caller calls `.to_pylist()` or projects columns in SQL. `build_report(root, sections)` returns a dict keyed by section name, and `main` serialises it. `compute_embeddings` returns L2-normalised float32 throughout, which `kcenter_greedy` relies on for `1 - dot` cosine distance.

**Known plan risk:** D's task bodies are less prescriptive than B's and C's, because porting ~900 lines of existing, well-commented code verbatim is better served by pointing at the source than by transcribing it into this document. The implementer must read `docs/superpowers/reference/build_test_set.reference.py` first — it is vendored into this repo precisely so D cannot be blocked by a missing external path. Do not reinvent the algorithms; port them.
