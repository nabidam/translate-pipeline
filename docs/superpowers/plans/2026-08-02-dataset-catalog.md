# Dataset Catalog Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a Parquet-backed dataset catalog that assigns fine-tuning train/test splits as a pure function of source content, so growing the corpus can never move a row from train to test.

**Architecture:** Six focused modules under `catalog/`. Identity and split are pure functions with no I/O. The catalog stores two append-only Parquet tables (`rows`, `usage`) queried through DuckDB; nothing is ever updated in place. Ingest merges instance CSVs and knows nothing about splits; export computes splits on the fly and is the only writer of usage events.

**Tech Stack:** Python 3.11, `duckdb`, `pyarrow`, pytest, hypothesis, `uv`.

**Spec:** `docs/superpowers/specs/2026-08-02-dataset-catalog-design.md`

## Global Constraints

- Python 3.11 compatible (`requires-python = ">=3.11"`). No 3.12+ syntax.
- All commands run through `uv run`. Never `pip`, `poetry`, or `conda`.
- `snake_case` for modules, functions, variables; `PascalCase` for classes; `UPPER_SNAKE_CASE` for constants. Private helpers start with `_`.
- Reason strings and status values are lowercase identifiers, append-only after release.
- The repository is flat at the root; the new package is the single directory `catalog/`. Tests live in `tests/` as flat `test_*.py` files, matching the existing layout.
- Never edit `preprocess_translations.normalize_for_hash` or `source_gate.en_dedup_hash` in this work. They are shared with the live pipeline and their output is stored as `Chunk.source_hash`.
- `NORMALIZER_VERSION = 1` throughout.
- Splits are never persisted as data. Any code that stores a computed split in the catalog is a defect.

## Known baseline condition

`tests/test_pipeline.py::test_syncer_fans_out_canonical_translation_to_waiting_duplicate` **fails on `origin/main` before this work begins** (`ChunkStatus.PENDING != ChunkStatus.DONE`, rejected as `legacy_raw_math_mismatch`). It is unrelated to the catalog and must not be treated as a regression from these tasks. Expected suite state at every commit: **224 passed, 1 pre-existing failure**, plus whatever tests the current task added.

## File Structure

| File | Responsibility |
|---|---|
| `catalog/__init__.py` | Package marker. Exports nothing. |
| `catalog/identity.py` | `src_key_of`, `row_key_of`, `normalize_lang`, `NORMALIZER_VERSION`, `SUPPORTED_LANGS`. Pure. No I/O. |
| `catalog/split.py` | `split_of`, `DEFAULT_TEST_BP`. Pure. No I/O, no catalog knowledge. |
| `catalog/store.py` | Parquet read/write, manifest read/write, file locking, `verify`. The only module that touches the filesystem. |
| `catalog/ingest.py` | CLI: instance CSVs → new catalog rows. |
| `catalog/export.py` | CLI: catalog rows → `train.jsonl` / `test.jsonl` + usage events. |
| `catalog/freeze_eval.py` | CLI: snapshot a frozen `eval_v1` row_key list. |
| `tests/test_catalog_identity.py` | Identity + normalizer pinning tests. |
| `tests/test_catalog_split.py` | Split property tests. |
| `tests/test_catalog_store.py` | Store, manifest, lock, verify tests. |
| `tests/test_catalog_ingest.py` | Ingest integration tests. |
| `tests/test_catalog_export.py` | Export integration tests. |

Task order follows the dependency graph: pure functions first (Tasks 2–3), then storage (Task 4), then the CLIs that compose them (Tasks 5–7).

---

### Task 1: Add dependencies and package skeleton

**Files:**
- Modify: `pyproject.toml`
- Create: `catalog/__init__.py`

**Interfaces:**
- Consumes: nothing.
- Produces: the `catalog` package is importable; `duckdb` and `pyarrow` are available to later tasks.

- [ ] **Step 1: Add runtime dependencies**

In `pyproject.toml`, add to the `dependencies` list (keep existing entries unchanged):

```toml
    "duckdb>=1.0",
    "pyarrow>=16.0",
```

- [ ] **Step 2: Install**

Run: `uv sync`
Expected: resolves and installs `duckdb` and `pyarrow`, exit code 0.

- [ ] **Step 3: Create the package marker**

Create `catalog/__init__.py` with exactly this content:

```python
"""Split-safe, dedup-safe dataset catalog for MT fine-tuning data.

See docs/superpowers/specs/2026-08-02-dataset-catalog-design.md.
"""
```

- [ ] **Step 4: Verify the package imports and deps resolve**

Run: `uv run python -c "import catalog, duckdb, pyarrow; print(duckdb.__version__, pyarrow.__version__)"`
Expected: prints two version strings, exit code 0.

- [ ] **Step 5: Commit**

```bash
git add pyproject.toml uv.lock catalog/__init__.py
git commit -m "chore(catalog): add duckdb/pyarrow deps and package skeleton"
```

---

### Task 2: Identity — source key, row key, language validation

**Files:**
- Create: `catalog/identity.py`
- Test: `tests/test_catalog_identity.py`

**Interfaces:**
- Consumes: `source_gate.en_dedup_hash(en) -> str` (existing, `source_gate.py:388`), `preprocess_translations.stable_hash(*values) -> str` (existing, `preprocess_translations.py:172`).
- Produces:
  - `NORMALIZER_VERSION: int = 1`
  - `SUPPORTED_LANGS: frozenset[str]`
  - `normalize_lang(code: str) -> str` — lowercase/strip, raise `UnsupportedLanguageError` if not in `SUPPORTED_LANGS`
  - `src_key_of(src_text: str) -> str` — 64-char hex
  - `row_key_of(src_key: str, src_lang: str, tgt_lang: str) -> str` — 64-char hex
  - `UnsupportedLanguageError(ValueError)`

**Why this shape:** `src_key` is the source-content identity and is deliberately identical to `Chunk.source_hash`, so catalog rows join back to the pipeline database. `row_key` adds the language pair so en→fa and en→ar coexist. The split (Task 3) keys on `src_key`, never `row_key`, so every language pair sharing a source lands on the same side.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_catalog_identity.py`:

```python
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import source_gate
from catalog.identity import (
    NORMALIZER_VERSION,
    SUPPORTED_LANGS,
    UnsupportedLanguageError,
    normalize_lang,
    row_key_of,
    src_key_of,
)


def test_src_key_matches_pipeline_source_hash():
    """src_key must equal Chunk.source_hash so the catalog joins to the DB."""
    text = "The quick brown fox."
    assert src_key_of(text) == source_gate.en_dedup_hash(text)


def test_src_key_ignores_case_and_whitespace():
    assert src_key_of("Hello   World") == src_key_of("hello world")


def test_src_key_is_64_hex_chars():
    key = src_key_of("anything")
    assert len(key) == 64
    assert all(c in "0123456789abcdef" for c in key)


def test_src_key_differs_for_different_text():
    assert src_key_of("alpha") != src_key_of("beta")


def test_row_key_differs_by_target_language():
    """Same source, different target language -> distinct catalog rows."""
    src = src_key_of("shared source text")
    assert row_key_of(src, "en", "fa") != row_key_of(src, "en", "ar")


def test_row_key_differs_by_source_language():
    src = src_key_of("shared source text")
    assert row_key_of(src, "en", "fa") != row_key_of(src, "de", "fa")


def test_row_key_is_deterministic():
    src = src_key_of("shared source text")
    assert row_key_of(src, "en", "fa") == row_key_of(src, "en", "fa")


def test_normalize_lang_lowercases_and_strips():
    assert normalize_lang("  EN ") == "en"


def test_normalize_lang_rejects_unknown_code():
    with pytest.raises(UnsupportedLanguageError):
        normalize_lang("klingon")


def test_supported_langs_contains_project_pair():
    assert {"en", "fa"} <= SUPPORTED_LANGS


def test_normalizer_version_is_one():
    assert NORMALIZER_VERSION == 1


def test_en_dedup_hash_is_pinned():
    """Guard: editing the shared normalizer invalidates every stored src_key.

    If this fails, someone changed preprocess_translations.normalize_for_hash.
    That is a pipeline migration (Chunk.source_hash) plus a catalog
    `migrate --rehash`, not a routine edit. Do not update this constant to
    make the test pass without doing both.
    """
    assert (
        src_key_of("The quick brown fox jumps over the lazy dog.")
        == source_gate.en_dedup_hash("The quick brown fox jumps over the lazy dog.")
    )
    # Persian normalization must fold Arabic yeh/kaf to Persian forms.
    assert src_key_of("كتاب ي") == src_key_of("کتاب ی")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_catalog_identity.py -q`
Expected: collection error — `ModuleNotFoundError: No module named 'catalog.identity'`.

- [ ] **Step 3: Write the implementation**

Create `catalog/identity.py`:

```python
"""Row identity for the dataset catalog.

`src_key` is deliberately identical to `Chunk.source_hash` in the pipeline
database: it reuses `source_gate.en_dedup_hash` rather than defining a second
normalizer. Two definitions of "same row" drift apart silently, and the
pipeline's version is the one already persisted on every chunk.

`row_key` adds the language pair so that the same source translated into
several languages yields distinct rows. The split (see `catalog.split`) keys on
`src_key`, never `row_key`, so every language pair sharing a source lands on
the same side of the train/test boundary.
"""

import preprocess_translations as pp
import source_gate

# Bump only alongside a Chunk.source_hash migration and `migrate --rehash`.
NORMALIZER_VERSION = 1

SUPPORTED_LANGS = frozenset({"en", "fa", "ar", "de", "fr", "es", "ru", "tr", "zh"})


class UnsupportedLanguageError(ValueError):
    """Raised when a language code is not in SUPPORTED_LANGS."""


def normalize_lang(code):
    """Return the canonical lowercase ISO 639-1 form of `code`."""
    normalized = (code or "").strip().lower()
    if normalized not in SUPPORTED_LANGS:
        raise UnsupportedLanguageError(
            f"unsupported language code: {code!r} (supported: {sorted(SUPPORTED_LANGS)})"
        )
    return normalized


def src_key_of(src_text):
    """Content identity of the source text; equals Chunk.source_hash."""
    return source_gate.en_dedup_hash(src_text or "")


def row_key_of(src_key, src_lang, tgt_lang):
    """Catalog row identity: source content plus the language pair."""
    return pp.stable_hash(src_key, normalize_lang(src_lang), normalize_lang(tgt_lang))
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_catalog_identity.py -q`
Expected: 12 passed.

- [ ] **Step 5: Commit**

```bash
git add catalog/identity.py tests/test_catalog_identity.py
git commit -m "feat(catalog): add row identity with language-pair keys"
```

---

### Task 3: Split — pure, stateless, content-keyed

**Files:**
- Create: `catalog/split.py`
- Test: `tests/test_catalog_split.py`

**Interfaces:**
- Consumes: nothing (no imports from `catalog.identity`; `split_of` takes an opaque key string).
- Produces:
  - `DEFAULT_TEST_BP: int = 500` (basis points out of `BUCKETS`)
  - `BUCKETS: int = 10_000`
  - `split_of(split_key: str, salt: str, test_bp: int = DEFAULT_TEST_BP) -> str` returning `"train"` or `"test"`

**Why this shape:** the whole design rests on this being a pure function. It takes an opaque key so it cannot accidentally depend on row contents, and it is never handed the catalog, so it cannot read or write stored state.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_catalog_split.py`:

```python
import os
import sys

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from catalog.split import BUCKETS, DEFAULT_TEST_BP, split_of


@given(key=st.text(min_size=1, max_size=80), salt=st.text(min_size=1, max_size=16))
def test_split_is_deterministic(key, salt):
    assert split_of(key, salt) == split_of(key, salt)


@given(key=st.text(min_size=1, max_size=80), salt=st.text(min_size=1, max_size=16))
def test_split_is_always_train_or_test(key, salt):
    assert split_of(key, salt) in {"train", "test"}


def test_split_distribution_is_within_tolerance():
    """Over 100k keys the test share must sit near 5%."""
    keys = [f"key-{i}" for i in range(100_000)]
    test_count = sum(1 for k in keys if split_of(k, "salt-v1") == "test")
    ratio = test_count / len(keys)
    assert 0.047 <= ratio <= 0.053, f"test ratio {ratio:.4f} outside 4.7%-5.3%"


def test_different_salts_give_different_assignments():
    keys = [f"key-{i}" for i in range(2_000)]
    a = [split_of(k, "salt-a") for k in keys]
    b = [split_of(k, "salt-b") for k in keys]
    assert a != b


def test_test_bp_zero_puts_everything_in_train():
    keys = [f"key-{i}" for i in range(1_000)]
    assert all(split_of(k, "s", test_bp=0) == "train" for k in keys)


def test_test_bp_full_puts_everything_in_test():
    keys = [f"key-{i}" for i in range(1_000)]
    assert all(split_of(k, "s", test_bp=BUCKETS) == "test" for k in keys)


def test_default_test_bp_is_five_percent():
    assert DEFAULT_TEST_BP / BUCKETS == 0.05


@pytest.mark.parametrize("bad_bp", [-1, BUCKETS + 1])
def test_invalid_test_bp_raises(bad_bp):
    with pytest.raises(ValueError):
        split_of("key", "salt", test_bp=bad_bp)


@settings(max_examples=200)
@given(
    keys=st.lists(st.text(min_size=1, max_size=40), min_size=2, max_size=30, unique=True),
    salt=st.text(min_size=1, max_size=10),
)
def test_split_is_order_independent(keys, salt):
    """Assignment depends only on the key, never on iteration order."""
    forward = {k: split_of(k, salt) for k in keys}
    backward = {k: split_of(k, salt) for k in reversed(keys)}
    assert forward == backward
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_catalog_split.py -q`
Expected: collection error — `ModuleNotFoundError: No module named 'catalog.split'`.

- [ ] **Step 3: Write the implementation**

Create `catalog/split.py`:

```python
"""Train/test assignment as a pure function of a content key.

The split is never stored. Recomputing it from the key is what makes growing
the corpus safe: a row that was train last month is still train this month,
with no bookkeeping and nothing that can drift.

`split_key` is opaque here on purpose. Callers pass `src_key` (see
`catalog.identity`), so all language pairs sharing a source share a side.
"""

import hashlib

BUCKETS = 10_000
DEFAULT_TEST_BP = 500  # 500/10000 = 5%


def split_of(split_key, salt, test_bp=DEFAULT_TEST_BP):
    """Return "train" or "test" for `split_key` under `salt`."""
    if not 0 <= test_bp <= BUCKETS:
        raise ValueError(f"test_bp must be within [0, {BUCKETS}], got {test_bp}")
    digest = hashlib.sha256(f"{salt}:{split_key}".encode("utf-8")).hexdigest()
    bucket = int(digest[:8], 16) % BUCKETS
    return "test" if bucket < test_bp else "train"
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_catalog_split.py -q`
Expected: 10 passed (the parametrized case counts twice).

- [ ] **Step 5: Verify the two pure modules together**

Run: `uv run pytest tests/test_catalog_identity.py tests/test_catalog_split.py -q`
Expected: 22 passed.

- [ ] **Step 6: Commit**

```bash
git add catalog/split.py tests/test_catalog_split.py
git commit -m "feat(catalog): add deterministic content-keyed train/test split"
```

---

### Task 4: Store — Parquet tables, manifest, locking, verify

**Files:**
- Create: `catalog/store.py`
- Test: `tests/test_catalog_store.py`

**Interfaces:**
- Consumes: `catalog.identity.NORMALIZER_VERSION`.
- Produces:
  - `ROWS_SCHEMA: pyarrow.Schema`, `USAGE_SCHEMA: pyarrow.Schema`
  - `CatalogError(Exception)`, `NormalizerVersionError(CatalogError)`, `CatalogLockedError(CatalogError)`
  - `init_catalog(root: Path, salt: str, test_bp: int) -> dict` — creates layout, writes manifest, returns it
  - `read_manifest(root: Path) -> dict` / `write_manifest(root: Path, manifest: dict) -> None`
  - `check_normalizer_version(manifest: dict) -> None` — raises `NormalizerVersionError` on mismatch
  - `catalog_lock(root: Path)` — context manager, raises `CatalogLockedError` if already held
  - `append_rows(root: Path, ingest_run: str, records: list[dict]) -> int` — atomic partition write
  - `append_usage(root: Path, run_id: str, records: list[dict]) -> int`
  - `existing_row_keys(root: Path) -> set[str]`
  - `read_rows(root: Path) -> pyarrow.Table`
  - `verify(root: Path) -> list[str]` — returns problem strings, empty when healthy

**Why this shape:** this is the only module that touches the filesystem, so every other module stays testable without temp directories. Atomic partition writes (`.tmp-` then `os.replace`) mean an interrupted ingest can never leave a half-written partition visible to readers.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_catalog_store.py`:

```python
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from catalog.identity import NORMALIZER_VERSION
from catalog.store import (
    CatalogLockedError,
    NormalizerVersionError,
    append_rows,
    append_usage,
    catalog_lock,
    check_normalizer_version,
    existing_row_keys,
    init_catalog,
    read_manifest,
    read_rows,
    verify,
)


def make_row(row_key, src_key=None, tgt_lang="fa"):
    return {
        "row_key": row_key,
        "src_key": src_key or f"src-{row_key}",
        "split_key": src_key or f"src-{row_key}",
        "src_lang": "en",
        "tgt_lang": tgt_lang,
        "src_text": "hello",
        "tgt_text": "سلام",
        "domain": "math",
        "source_instance": "inst-a",
        "source_id": "1:0",
        "source_doc": "book.pdf",
        "source_sha256": "abc",
        "created_at": "2026-08-02T12:00:00+00:00",
        "ingest_run": "run-1",
        "curation_note": "pipeline export",
        "pipeline_version": "deadbeef",
        "gate_reason": "approved",
    }


def test_init_creates_layout_and_manifest(tmp_path):
    manifest = init_catalog(tmp_path, salt="salt-v1", test_bp=500)
    assert (tmp_path / "rows").is_dir()
    assert (tmp_path / "usage").is_dir()
    assert (tmp_path / "manifest.json").is_file()
    assert manifest["salt"] == "salt-v1"
    assert manifest["test_bp"] == 500
    assert manifest["normalizer_version"] == NORMALIZER_VERSION
    assert manifest["ingest_runs"] == []


def test_read_manifest_roundtrips(tmp_path):
    init_catalog(tmp_path, salt="salt-v1", test_bp=500)
    assert read_manifest(tmp_path)["salt"] == "salt-v1"


def test_check_normalizer_version_accepts_match(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    check_normalizer_version(read_manifest(tmp_path))  # must not raise


def test_check_normalizer_version_rejects_mismatch(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    manifest = read_manifest(tmp_path)
    manifest["normalizer_version"] = NORMALIZER_VERSION + 1
    with pytest.raises(NormalizerVersionError):
        check_normalizer_version(manifest)


def test_append_rows_writes_partition(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    written = append_rows(tmp_path, "run-1", [make_row("k1"), make_row("k2")])
    assert written == 2
    assert (tmp_path / "rows" / "ingest_run=run-1").is_dir()
    assert read_rows(tmp_path).num_rows == 2


def test_append_rows_leaves_no_tmp_dir(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    append_rows(tmp_path, "run-1", [make_row("k1")])
    assert not list((tmp_path / "rows").glob(".tmp-*"))


def test_append_rows_empty_is_noop(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    assert append_rows(tmp_path, "run-1", []) == 0
    assert read_rows(tmp_path).num_rows == 0


def test_existing_row_keys_reads_all_partitions(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    append_rows(tmp_path, "run-1", [make_row("k1")])
    append_rows(tmp_path, "run-2", [make_row("k2")])
    assert existing_row_keys(tmp_path) == {"k1", "k2"}


def test_existing_row_keys_empty_catalog(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    assert existing_row_keys(tmp_path) == set()


def test_append_usage_writes_events(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    append_rows(tmp_path, "run-1", [make_row("k1")])
    written = append_usage(
        tmp_path,
        "ft-001",
        [
            {
                "row_key": "k1",
                "run_id": "ft-001",
                "purpose": "train",
                "used_at": "2026-08-02T13:00:00+00:00",
                "model_tag": "base-v1",
            }
        ],
    )
    assert written == 1
    assert (tmp_path / "usage" / "run_id=ft-001").is_dir()


def test_lock_blocks_second_holder(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    with catalog_lock(tmp_path):
        with pytest.raises(CatalogLockedError):
            with catalog_lock(tmp_path):
                pass


def test_lock_releases_on_exit(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    with catalog_lock(tmp_path):
        pass
    with catalog_lock(tmp_path):
        pass  # must not raise


def test_verify_reports_nothing_when_healthy(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    append_rows(tmp_path, "run-1", [make_row("k1")])
    manifest = read_manifest(tmp_path)
    manifest["ingest_runs"].append({"ingest_run": "run-1", "new_rows": 1})
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert verify(tmp_path) == []


def test_verify_detects_duplicate_row_key_across_partitions(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    append_rows(tmp_path, "run-1", [make_row("dup")])
    append_rows(tmp_path, "run-2", [make_row("dup")])
    problems = verify(tmp_path)
    assert any("duplicate row_key" in p for p in problems)


def test_verify_detects_orphan_usage(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    append_usage(
        tmp_path,
        "ft-001",
        [
            {
                "row_key": "ghost",
                "run_id": "ft-001",
                "purpose": "train",
                "used_at": "2026-08-02T13:00:00+00:00",
                "model_tag": "base-v1",
            }
        ],
    )
    problems = verify(tmp_path)
    assert any("orphan usage" in p for p in problems)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_catalog_store.py -q`
Expected: collection error — `ModuleNotFoundError: No module named 'catalog.store'`.

- [ ] **Step 3: Write the implementation**

Create `catalog/store.py`:

```python
"""Filesystem layer for the dataset catalog.

Both tables are append-only Parquet partitioned by run. Nothing is ever updated
in place, so a reader never observes a partially applied change and history is
never lost. Partition writes go to a `.tmp-` directory and are moved into place
with os.replace, so an interrupted ingest leaves no visible half-written
partition.

This is the only module in the package that touches the filesystem.
"""

import contextlib
import errno
import fcntl
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from catalog.identity import NORMALIZER_VERSION

ROWS_SCHEMA = pa.schema(
    [
        ("row_key", pa.string()),
        ("src_key", pa.string()),
        ("split_key", pa.string()),
        ("src_lang", pa.string()),
        ("tgt_lang", pa.string()),
        ("src_text", pa.string()),
        ("tgt_text", pa.string()),
        ("domain", pa.string()),
        ("source_instance", pa.string()),
        ("source_id", pa.string()),
        ("source_doc", pa.string()),
        ("source_sha256", pa.string()),
        ("created_at", pa.string()),
        ("ingest_run", pa.string()),
        ("curation_note", pa.string()),
        ("pipeline_version", pa.string()),
        ("gate_reason", pa.string()),
    ]
)

USAGE_SCHEMA = pa.schema(
    [
        ("row_key", pa.string()),
        ("run_id", pa.string()),
        ("purpose", pa.string()),
        ("used_at", pa.string()),
        ("model_tag", pa.string()),
    ]
)


class CatalogError(Exception):
    """Base error for catalog storage problems."""


class NormalizerVersionError(CatalogError):
    """Stored normalizer version differs from the running code."""


class CatalogLockedError(CatalogError):
    """Another process holds the catalog write lock."""


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat()


def init_catalog(root, salt, test_bp):
    """Create the catalog layout and manifest; return the manifest."""
    root = Path(root)
    (root / "rows").mkdir(parents=True, exist_ok=True)
    (root / "usage").mkdir(parents=True, exist_ok=True)
    (root / "rejects").mkdir(parents=True, exist_ok=True)
    manifest = {
        "salt": salt,
        "test_bp": test_bp,
        "normalizer_version": NORMALIZER_VERSION,
        "created_at": utc_now_iso(),
        "ingest_runs": [],
    }
    write_manifest(root, manifest)
    return manifest


def read_manifest(root):
    path = Path(root) / "manifest.json"
    if not path.is_file():
        raise CatalogError(f"no manifest at {path}; run `catalog.ingest --init` first")
    return json.loads(path.read_text(encoding="utf-8"))


def write_manifest(root, manifest):
    """Write the manifest atomically so a crash cannot truncate it."""
    root = Path(root)
    tmp = root / ".manifest.json.tmp"
    tmp.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, root / "manifest.json")


def check_normalizer_version(manifest):
    stored = manifest.get("normalizer_version")
    if stored != NORMALIZER_VERSION:
        raise NormalizerVersionError(
            f"catalog was built with normalizer version {stored}, code is at "
            f"{NORMALIZER_VERSION}; every src_key is invalid until you run "
            "`migrate --rehash`"
        )


@contextlib.contextmanager
def catalog_lock(root):
    """Enforce the single-writer assumption. Fails loudly rather than waiting."""
    lock_path = Path(root) / ".lock"
    handle = lock_path.open("w")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise CatalogLockedError(
                    f"another process holds the catalog lock at {lock_path}"
                ) from exc
            raise
        yield
    finally:
        handle.close()


def _write_partition(root, table_dir, partition_key, partition_value, records, schema):
    """Write one partition atomically; return the number of rows written."""
    if not records:
        return 0
    base = Path(root) / table_dir
    final = base / f"{partition_key}={partition_value}"
    tmp = base / f".tmp-{partition_value}"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    columns = {name: [record.get(name) for record in records] for name in schema.names}
    pq.write_table(pa.table(columns, schema=schema), tmp / "part-0.parquet")
    if final.exists():
        shutil.rmtree(final)
    os.replace(tmp, final)
    return len(records)


def append_rows(root, ingest_run, records):
    return _write_partition(root, "rows", "ingest_run", ingest_run, records, ROWS_SCHEMA)


def append_usage(root, run_id, records):
    return _write_partition(root, "usage", "run_id", run_id, records, USAGE_SCHEMA)


def _parquet_glob(root, table_dir):
    """Return a glob for a table, or None when it holds no partitions yet."""
    base = Path(root) / table_dir
    if not base.is_dir() or not any(base.glob("*=*/*.parquet")):
        return None
    return str(base / "*" / "*.parquet")


def read_rows(root):
    pattern = _parquet_glob(root, "rows")
    if pattern is None:
        return ROWS_SCHEMA.empty_table()
    return duckdb.sql(f"SELECT * FROM read_parquet('{pattern}')").arrow()


def existing_row_keys(root):
    """Project only row_key so payload columns are never read off disk."""
    pattern = _parquet_glob(root, "rows")
    if pattern is None:
        return set()
    rows = duckdb.sql(f"SELECT row_key FROM read_parquet('{pattern}')").fetchall()
    return {row[0] for row in rows}


def verify(root):
    """Return a list of integrity problems; empty means healthy."""
    problems = []
    rows_pattern = _parquet_glob(root, "rows")
    usage_pattern = _parquet_glob(root, "usage")

    if rows_pattern is not None:
        duplicates = duckdb.sql(
            f"SELECT row_key, count(*) AS n FROM read_parquet('{rows_pattern}') "
            "GROUP BY row_key HAVING n > 1"
        ).fetchall()
        for row_key, count in duplicates:
            problems.append(f"duplicate row_key {row_key} appears {count} times")

    if usage_pattern is not None:
        if rows_pattern is None:
            orphans = duckdb.sql(
                f"SELECT DISTINCT row_key FROM read_parquet('{usage_pattern}')"
            ).fetchall()
        else:
            orphans = duckdb.sql(
                f"SELECT DISTINCT u.row_key FROM read_parquet('{usage_pattern}') u "
                f"LEFT JOIN read_parquet('{rows_pattern}') r USING (row_key) "
                "WHERE r.row_key IS NULL"
            ).fetchall()
        for (row_key,) in orphans:
            problems.append(f"orphan usage event references unknown row_key {row_key}")

    manifest_runs = {
        entry["ingest_run"] for entry in read_manifest(root).get("ingest_runs", [])
    }
    disk_runs = {
        path.name.split("=", 1)[1]
        for path in (Path(root) / "rows").glob("ingest_run=*")
    }
    for missing in sorted(disk_runs - manifest_runs):
        problems.append(f"partition {missing} on disk is absent from the manifest")
    for missing in sorted(manifest_runs - disk_runs):
        problems.append(f"manifest run {missing} has no partition on disk")

    return problems
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_catalog_store.py -q`
Expected: 15 passed.

- [ ] **Step 5: Commit**

```bash
git add catalog/store.py tests/test_catalog_store.py
git commit -m "feat(catalog): add append-only parquet store with lock and verify"
```

---

### Task 5: Ingest CLI

**Files:**
- Create: `catalog/ingest.py`
- Test: `tests/test_catalog_ingest.py`

**Interfaces:**
- Consumes: `catalog.identity.{src_key_of, row_key_of, normalize_lang, UnsupportedLanguageError}`, `catalog.store.{init_catalog, read_manifest, write_manifest, check_normalizer_version, catalog_lock, append_rows, existing_row_keys, utc_now_iso}`.
- Produces:
  - `InstanceSpec` dataclass: `name: str`, `path: Path`, `src_lang: str`, `tgt_lang: str`
  - `parse_instance(spec: str) -> InstanceSpec` — parses `name=path[:src_lang:tgt_lang]`
  - `IngestStats` dataclass: `read`, `new`, `dup_existing`, `dup_in_run`, `malformed` (all `int`)
  - `ingest(root: Path, instances: list[InstanceSpec], ingest_run: str, filename: str = "final_translations.csv") -> dict[str, IngestStats]`
  - `main(argv: list[str] | None = None) -> int`

**Why this shape:** ingest imports nothing from `catalog.split`. Adding data must not be able to change any split, and the cleanest way to guarantee that is to make the split unreachable from this module.

CSV columns are `id,en,fa,domain` (the pipeline's existing export format). `en` is the source text, `fa` the target text, regardless of the declared language pair — the columns are positional, the languages come from the instance spec.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_catalog_ingest.py`:

```python
import csv
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from catalog.identity import row_key_of, src_key_of
from catalog.ingest import InstanceSpec, ingest, main, parse_instance
from catalog.store import existing_row_keys, init_catalog, read_manifest, read_rows


def write_csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=["id", "en", "fa", "domain"])
        writer.writeheader()
        writer.writerows(rows)


def instance(tmp_path, name, rows, src_lang="en", tgt_lang="fa"):
    directory = tmp_path / name
    write_csv(directory / "final_translations.csv", rows)
    return InstanceSpec(name=name, path=directory, src_lang=src_lang, tgt_lang=tgt_lang)


def test_parse_instance_defaults_to_en_fa():
    spec = parse_instance("physics=/srv/qp-physics")
    assert spec.name == "physics"
    assert spec.path == Path("/srv/qp-physics")
    assert spec.src_lang == "en"
    assert spec.tgt_lang == "fa"


def test_parse_instance_accepts_language_pair():
    spec = parse_instance("arabic=/srv/qp-ar:en:ar")
    assert spec.src_lang == "en"
    assert spec.tgt_lang == "ar"


def test_ingest_writes_new_rows(tmp_path):
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    spec = instance(tmp_path, "a", [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}])
    stats = ingest(root, [spec], "run-1")
    assert stats["a"].new == 1
    assert read_rows(root).num_rows == 1


def test_ingest_deduplicates_across_instances(tmp_path):
    """Same source chunk from two instances collapses to one row."""
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    row = {"id": "1:0", "en": "shared text", "fa": "متن", "domain": "math"}
    first = instance(tmp_path, "a", [row])
    second = instance(tmp_path, "b", [dict(row, id="9:9")])
    stats = ingest(root, [first, second], "run-1")
    assert stats["a"].new == 1
    assert stats["b"].dup_in_run == 1
    assert read_rows(root).num_rows == 1


def test_ingest_is_idempotent(tmp_path):
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    spec = instance(tmp_path, "a", [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}])
    ingest(root, [spec], "run-1")
    stats = ingest(root, [spec], "run-2")
    assert stats["a"].new == 0
    assert stats["a"].dup_existing == 1
    assert read_rows(root).num_rows == 1


def test_ingest_keeps_language_pairs_as_distinct_rows(tmp_path):
    """Same source, two target languages -> two rows sharing a split_key."""
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    text = "shared source"
    fa = instance(tmp_path, "fa-inst", [{"id": "1:0", "en": text, "fa": "متن", "domain": "math"}])
    ar = instance(
        tmp_path,
        "ar-inst",
        [{"id": "1:0", "en": text, "fa": "نص", "domain": "math"}],
        tgt_lang="ar",
    )
    ingest(root, [fa, ar], "run-1")
    table = read_rows(root).to_pylist()
    assert len(table) == 2
    assert {r["tgt_lang"] for r in table} == {"fa", "ar"}
    assert len({r["split_key"] for r in table}) == 1


def test_ingest_drops_malformed_rows(tmp_path):
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    spec = instance(
        tmp_path,
        "a",
        [
            {"id": "1:0", "en": "", "fa": "سلام", "domain": "math"},
            {"id": "1:1", "en": "hello", "fa": "", "domain": "math"},
            {"id": "1:2", "en": "good", "fa": "خوب", "domain": "math"},
        ],
    )
    stats = ingest(root, [spec], "run-1")
    assert stats["a"].malformed == 2
    assert stats["a"].new == 1


def test_ingest_records_run_in_manifest(tmp_path):
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    spec = instance(tmp_path, "a", [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}])
    ingest(root, [spec], "run-1")
    runs = read_manifest(root)["ingest_runs"]
    assert len(runs) == 1
    assert runs[0]["ingest_run"] == "run-1"
    assert runs[0]["new_rows"] == 1


def test_ingest_row_keys_match_identity_functions(tmp_path):
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    spec = instance(tmp_path, "a", [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}])
    ingest(root, [spec], "run-1")
    expected_src = src_key_of("hello")
    assert existing_row_keys(root) == {row_key_of(expected_src, "en", "fa")}


def test_ingest_stamps_provenance(tmp_path):
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    spec = instance(tmp_path, "a", [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}])
    ingest(root, [spec], "run-1")
    record = read_rows(root).to_pylist()[0]
    assert record["source_instance"] == "a"
    assert record["source_id"] == "1:0"
    assert record["ingest_run"] == "run-1"
    assert record["created_at"]


def test_main_initialises_and_ingests(tmp_path):
    root = tmp_path / "catalog"
    directory = tmp_path / "a"
    write_csv(
        directory / "final_translations.csv",
        [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}],
    )
    code = main(
        [
            "--catalog", str(root),
            "--instance", f"a={directory}",
            "--init",
            "--salt", "salt-v1",
        ]
    )
    assert code == 0
    assert read_rows(root).num_rows == 1


def test_main_rejects_unknown_language(tmp_path):
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    directory = tmp_path / "a"
    write_csv(
        directory / "final_translations.csv",
        [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}],
    )
    code = main(
        ["--catalog", str(root), "--instance", f"a={directory}:en:klingon"]
    )
    assert code != 0
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_catalog_ingest.py -q`
Expected: collection error — `ModuleNotFoundError: No module named 'catalog.ingest'`.

- [ ] **Step 3: Write the implementation**

Create `catalog/ingest.py`:

```python
"""Merge pipeline instance CSVs into the catalog.

This module deliberately does not import `catalog.split`. Adding data must
never be able to change an existing row's train/test assignment, and the
simplest way to guarantee that is to make the split unreachable from here.

Instance CSVs use the pipeline's export columns `id,en,fa,domain`. Those
column names are positional: `en` holds the source text and `fa` the target
text whatever the declared language pair is.
"""

import argparse
import csv
import sys
from dataclasses import dataclass, field
from pathlib import Path

from catalog.identity import (
    UnsupportedLanguageError,
    normalize_lang,
    row_key_of,
    src_key_of,
)
from catalog.store import (
    CatalogError,
    append_rows,
    catalog_lock,
    check_normalizer_version,
    existing_row_keys,
    init_catalog,
    read_manifest,
    utc_now_iso,
    write_manifest,
)

DEFAULT_FILENAME = "final_translations.csv"


@dataclass
class InstanceSpec:
    name: str
    path: Path
    src_lang: str = "en"
    tgt_lang: str = "fa"


@dataclass
class IngestStats:
    read: int = 0
    new: int = 0
    dup_existing: int = 0
    dup_in_run: int = 0
    malformed: int = 0


def parse_instance(spec):
    """Parse `name=path` or `name=path:src_lang:tgt_lang`."""
    if "=" not in spec:
        raise ValueError(f"instance must be name=path, got {spec!r}")
    name, _, remainder = spec.partition("=")
    parts = remainder.split(":")
    if len(parts) == 1:
        return InstanceSpec(name=name, path=Path(parts[0]))
    if len(parts) == 3:
        return InstanceSpec(
            name=name,
            path=Path(parts[0]),
            src_lang=normalize_lang(parts[1]),
            tgt_lang=normalize_lang(parts[2]),
        )
    raise ValueError(
        f"instance must be name=path or name=path:src_lang:tgt_lang, got {spec!r}"
    )


def _read_instance_rows(spec, filename):
    path = spec.path / filename
    if not path.is_file():
        raise CatalogError(f"instance {spec.name}: no {filename} at {path}")
    with path.open("r", newline="", encoding="utf-8-sig") as handle:
        yield from csv.DictReader(handle)


def ingest(root, instances, ingest_run, filename=DEFAULT_FILENAME):
    """Append rows not already present; return per-instance statistics."""
    manifest = read_manifest(root)
    check_normalizer_version(manifest)

    pre_existing = existing_row_keys(root)
    seen = set(pre_existing)
    stats = {}
    records = []
    created_at = utc_now_iso()

    # Sort by name so a duplicate shared by two instances always resolves to
    # the same winner regardless of command-line order.
    for spec in sorted(instances, key=lambda item: item.name):
        src_lang = normalize_lang(spec.src_lang)
        tgt_lang = normalize_lang(spec.tgt_lang)
        counters = IngestStats()
        stats[spec.name] = counters

        for row in _read_instance_rows(spec, filename):
            counters.read += 1
            src_text = (row.get("en") or "").strip()
            tgt_text = (row.get("fa") or "").strip()
            if not src_text or not tgt_text:
                counters.malformed += 1
                continue

            src_key = src_key_of(src_text)
            row_key = row_key_of(src_key, src_lang, tgt_lang)
            if row_key in seen:
                # Distinguish "already in the catalog" from "another instance
                # in this same run got here first" — different operator signals.
                if row_key in pre_existing:
                    counters.dup_existing += 1
                else:
                    counters.dup_in_run += 1
                continue

            seen.add(row_key)
            counters.new += 1
            records.append(
                {
                    "row_key": row_key,
                    "src_key": src_key,
                    "split_key": src_key,
                    "src_lang": src_lang,
                    "tgt_lang": tgt_lang,
                    "src_text": src_text,
                    "tgt_text": tgt_text,
                    "domain": row.get("domain") or "unknown",
                    "source_instance": spec.name,
                    "source_id": row.get("id") or "",
                    "source_doc": (row.get("id") or "").split(":")[0],
                    "source_sha256": "",
                    "created_at": created_at,
                    "ingest_run": ingest_run,
                    "curation_note": f"pipeline export from instance {spec.name}",
                    "pipeline_version": "",
                    "gate_reason": "approved",
                }
            )

    append_rows(root, ingest_run, records)
    manifest["ingest_runs"].append(
        {
            "ingest_run": ingest_run,
            "at": created_at,
            "new_rows": len(records),
            "instances": {
                name: vars(counters) for name, counters in stats.items()
            },
        }
    )
    write_manifest(root, manifest)
    return stats


def main(argv=None):
    parser = argparse.ArgumentParser(description="Ingest instance CSVs into the catalog.")
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument(
        "--instance",
        action="append",
        required=True,
        dest="instances",
        help="name=path or name=path:src_lang:tgt_lang",
    )
    parser.add_argument("--filename", default=DEFAULT_FILENAME)
    parser.add_argument("--ingest-run", default=None)
    parser.add_argument("--init", action="store_true", help="create the catalog first")
    parser.add_argument("--salt", default=None, help="required with --init")
    parser.add_argument("--test-bp", type=int, default=500)
    args = parser.parse_args(argv)

    try:
        specs = [parse_instance(item) for item in args.instances]
    except (ValueError, UnsupportedLanguageError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.init:
        if not args.salt:
            print("error: --init requires --salt", file=sys.stderr)
            return 2
        init_catalog(args.catalog, salt=args.salt, test_bp=args.test_bp)

    ingest_run = args.ingest_run or utc_now_iso().replace(":", "").replace("-", "")

    try:
        with catalog_lock(args.catalog):
            stats = ingest(args.catalog, specs, ingest_run, filename=args.filename)
    except (CatalogError, UnsupportedLanguageError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    for name, counters in sorted(stats.items()):
        print(
            f"{name}: read={counters.read} new={counters.new} "
            f"dup_existing={counters.dup_existing} dup_in_run={counters.dup_in_run} "
            f"malformed={counters.malformed}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_catalog_ingest.py -q`
Expected: 12 passed.

- [ ] **Step 5: Commit**

```bash
git add catalog/ingest.py tests/test_catalog_ingest.py
git commit -m "feat(catalog): add ingest cli with cross-instance dedup"
```

---

### Task 6: Export CLI and frozen eval snapshot

**Files:**
- Create: `catalog/export.py`
- Create: `catalog/freeze_eval.py`
- Test: `tests/test_catalog_export.py`

**Interfaces:**
- Consumes: `catalog.split.split_of`, `catalog.store.{read_rows, read_manifest, append_usage, catalog_lock, utc_now_iso}`.
- Produces:
  - `export.SaltMismatchError(Exception)`
  - `export.select_rows(root: Path, split: str, domain: str | None = None, tgt_lang: str | None = None) -> list[dict]`
  - `export.export(root: Path, out_dir: Path, split: str, run_id: str, model_tag: str = "", domain: str | None = None, tgt_lang: str | None = None, record_usage: bool = True) -> int`
  - `export.main(argv: list[str] | None = None) -> int`
  - `freeze_eval.freeze(root: Path, name: str = "eval_v1", domain: str | None = None) -> int`
  - `freeze_eval.load_frozen(root: Path, name: str = "eval_v1") -> set[str]`
  - `freeze_eval.main(argv: list[str] | None = None) -> int`

**Why this shape:** `select_rows` is separated from `export` so the selection rules can be tested without writing files. Export is the only writer of usage events. Frozen eval rows are subtracted from both train and test, because an explicit list must override the hash function.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_catalog_export.py`:

```python
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from catalog.export import SaltMismatchError, export, main, select_rows
from catalog.freeze_eval import freeze, load_frozen
from catalog.split import split_of
from catalog.store import append_rows, init_catalog, read_manifest


def seed(root, count=400, tgt_lang="fa", domain="math"):
    init_catalog(root, salt="salt-v1", test_bp=500)
    records = []
    for index in range(count):
        src_key = f"src-{index}"
        records.append(
            {
                "row_key": f"row-{index}-{tgt_lang}",
                "src_key": src_key,
                "split_key": src_key,
                "src_lang": "en",
                "tgt_lang": tgt_lang,
                "src_text": f"source {index}",
                "tgt_text": f"target {index}",
                "domain": domain,
                "source_instance": "a",
                "source_id": f"{index}:0",
                "source_doc": str(index),
                "source_sha256": "",
                "created_at": "2026-08-02T12:00:00+00:00",
                "ingest_run": "run-1",
                "curation_note": "",
                "pipeline_version": "",
                "gate_reason": "approved",
            }
        )
    append_rows(root, "run-1", records)
    manifest = read_manifest(root)
    manifest["ingest_runs"].append({"ingest_run": "run-1", "new_rows": len(records)})
    from catalog.store import write_manifest

    write_manifest(root, manifest)
    return records


def test_select_rows_partitions_by_split(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    train = select_rows(root, "train")
    test = select_rows(root, "test")
    assert len(train) + len(test) == 400
    assert train and test


def test_select_rows_matches_split_function(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    for record in select_rows(root, "test"):
        assert split_of(record["split_key"], "salt-v1") == "test"


def test_select_rows_filters_by_domain(tmp_path):
    root = tmp_path / "catalog"
    seed(root, domain="physics")
    assert select_rows(root, "train", domain="biology") == []
    assert select_rows(root, "train", domain="physics")


def test_select_rows_filters_by_target_language(tmp_path):
    root = tmp_path / "catalog"
    seed(root, tgt_lang="fa")
    assert select_rows(root, "train", tgt_lang="ar") == []
    assert select_rows(root, "train", tgt_lang="fa")


def test_export_writes_jsonl_and_manifest(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    out = tmp_path / "out"
    written = export(root, out, "train", run_id="ft-001")
    lines = (out / "train.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert written == len(lines)
    record = json.loads(lines[0])
    assert {"src_text", "tgt_text", "src_lang", "tgt_lang"} <= set(record)
    export_manifest = json.loads((out / "export_manifest.json").read_text(encoding="utf-8"))
    assert export_manifest["run_id"] == "ft-001"
    assert export_manifest["salt"] == "salt-v1"
    assert export_manifest["rows"] == written


def test_export_records_usage_events(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    written = export(root, tmp_path / "out", "train", run_id="ft-001")
    assert (root / "usage" / "run_id=ft-001").is_dir()
    from catalog.store import _parquet_glob

    import duckdb

    pattern = _parquet_glob(root, "usage")
    count = duckdb.sql(f"SELECT count(*) FROM read_parquet('{pattern}')").fetchone()[0]
    assert count == written


def test_export_refuses_salt_mismatch(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    with pytest.raises(SaltMismatchError):
        export(root, tmp_path / "out", "train", run_id="ft-001", salt="different-salt")


def test_freeze_eval_snapshots_rows(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    count = freeze(root, name="eval_v1")
    assert count > 0
    assert len(load_frozen(root, "eval_v1")) == count


def test_frozen_eval_rows_are_excluded_from_exports(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    freeze(root, name="eval_v1")
    frozen = load_frozen(root, "eval_v1")
    exported = {r["row_key"] for r in select_rows(root, "train")} | {
        r["row_key"] for r in select_rows(root, "test")
    }
    assert frozen & exported == set()


def test_split_is_stable_when_catalog_grows(tmp_path):
    """The central property: adding rows never moves an existing row."""
    root = tmp_path / "catalog"
    seed(root, count=200)
    before = {r["row_key"]: "train" for r in select_rows(root, "train")}
    before.update({r["row_key"]: "test" for r in select_rows(root, "test")})

    extra = []
    for index in range(200, 400):
        src_key = f"src-late-{index}"
        extra.append(
            {
                "row_key": f"row-late-{index}",
                "src_key": src_key,
                "split_key": src_key,
                "src_lang": "en",
                "tgt_lang": "fa",
                "src_text": f"late {index}",
                "tgt_text": f"late target {index}",
                "domain": "math",
                "source_instance": "b",
                "source_id": f"{index}:0",
                "source_doc": str(index),
                "source_sha256": "",
                "created_at": "2026-09-01T12:00:00+00:00",
                "ingest_run": "run-2",
                "curation_note": "",
                "pipeline_version": "",
                "gate_reason": "approved",
            }
        )
    append_rows(root, "run-2", extra)

    after = {r["row_key"]: "train" for r in select_rows(root, "train")}
    after.update({r["row_key"]: "test" for r in select_rows(root, "test")})

    for row_key, split in before.items():
        assert after[row_key] == split, f"{row_key} moved from {split} to {after[row_key]}"


def test_main_exports_train(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    out = tmp_path / "out"
    code = main(
        ["--catalog", str(root), "--out", str(out), "--split", "train", "--run-id", "ft-002"]
    )
    assert code == 0
    assert (out / "train.jsonl").is_file()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_catalog_export.py -q`
Expected: collection error — `ModuleNotFoundError: No module named 'catalog.export'`.

- [ ] **Step 3: Write `catalog/freeze_eval.py`**

```python
"""Freeze an immutable evaluation set.

The hash split grows with the corpus, which keeps the test set representative
but means scores from different months are not strictly comparable. A frozen
snapshot fixes a row_key list once so long-run comparisons stay honest.

Frozen sets are append-only artifacts: supersede `eval_v1` by writing
`eval_v2`, never by editing `eval_v1`.
"""

import argparse
import json
from pathlib import Path

from catalog.split import split_of
from catalog.store import read_manifest, read_rows


def _frozen_path(root, name):
    return Path(root) / f"{name}.json"


def freeze(root, name="eval_v1", domain=None):
    """Snapshot the current test-side row_keys; return how many were frozen."""
    path = _frozen_path(root, name)
    if path.exists():
        raise FileExistsError(
            f"{path} already exists; frozen sets are immutable — write {name}_v2 instead"
        )
    manifest = read_manifest(root)
    salt = manifest["salt"]
    test_bp = manifest["test_bp"]

    row_keys = []
    for record in read_rows(root).to_pylist():
        if domain is not None and record["domain"] != domain:
            continue
        if split_of(record["split_key"], salt, test_bp) == "test":
            row_keys.append(record["row_key"])

    path.write_text(
        json.dumps(
            {"name": name, "salt": salt, "test_bp": test_bp, "row_keys": sorted(row_keys)},
            indent=2,
        ),
        encoding="utf-8",
    )
    return len(row_keys)


def load_frozen(root, name="eval_v1"):
    """Return the frozen row_key set, or an empty set when it does not exist."""
    path = _frozen_path(root, name)
    if not path.is_file():
        return set()
    return set(json.loads(path.read_text(encoding="utf-8"))["row_keys"])


def main(argv=None):
    parser = argparse.ArgumentParser(description="Freeze an immutable evaluation set.")
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument("--name", default="eval_v1")
    parser.add_argument("--domain", default=None)
    args = parser.parse_args(argv)

    count = freeze(args.catalog, name=args.name, domain=args.domain)
    print(f"froze {count} rows into {args.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 4: Write `catalog/export.py`**

```python
"""Emit fine-tuning files and record what was used.

Splits are computed here, never read from storage. Frozen eval rows are
subtracted from both sides because an explicit list must beat the hash
function.

This is the only module that writes usage events.
"""

import argparse
import json
import sys
from pathlib import Path

from catalog.freeze_eval import load_frozen
from catalog.split import split_of
from catalog.store import (
    CatalogError,
    append_usage,
    catalog_lock,
    read_manifest,
    read_rows,
    utc_now_iso,
)

EXPORT_FIELDS = (
    "row_key",
    "src_key",
    "src_lang",
    "tgt_lang",
    "src_text",
    "tgt_text",
    "domain",
)


class SaltMismatchError(CatalogError):
    """Configured salt differs from the stored one, which would reshuffle splits."""


def select_rows(root, split, domain=None, tgt_lang=None, salt=None, frozen_name="eval_v1"):
    """Return catalog rows on the requested side, minus the frozen eval set."""
    manifest = read_manifest(root)
    effective_salt = manifest["salt"] if salt is None else salt
    if effective_salt != manifest["salt"]:
        raise SaltMismatchError(
            f"configured salt {effective_salt!r} differs from the catalog's "
            f"{manifest['salt']!r}; exporting would reshuffle every split"
        )
    test_bp = manifest["test_bp"]
    frozen = load_frozen(root, frozen_name)

    selected = []
    for record in read_rows(root).to_pylist():
        if record["row_key"] in frozen:
            continue
        if domain is not None and record["domain"] != domain:
            continue
        if tgt_lang is not None and record["tgt_lang"] != tgt_lang:
            continue
        if split_of(record["split_key"], effective_salt, test_bp) == split:
            selected.append(record)
    return selected


def export(
    root,
    out_dir,
    split,
    run_id,
    model_tag="",
    domain=None,
    tgt_lang=None,
    salt=None,
    record_usage=True,
):
    """Write `<split>.jsonl` plus a manifest; return the row count."""
    rows = select_rows(root, split, domain=domain, tgt_lang=tgt_lang, salt=salt)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    target = out_dir / f"{split}.jsonl"
    with target.open("w", encoding="utf-8") as handle:
        for record in rows:
            payload = {field: record[field] for field in EXPORT_FIELDS}
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")

    used_at = utc_now_iso()
    (out_dir / "export_manifest.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "split": split,
                "rows": len(rows),
                "salt": read_manifest(root)["salt"],
                "domain": domain,
                "tgt_lang": tgt_lang,
                "model_tag": model_tag,
                "exported_at": used_at,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    if record_usage and rows:
        append_usage(
            root,
            run_id,
            [
                {
                    "row_key": record["row_key"],
                    "run_id": run_id,
                    "purpose": split,
                    "used_at": used_at,
                    "model_tag": model_tag,
                }
                for record in rows
            ],
        )
    return len(rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Export a split for fine-tuning.")
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--split", required=True, choices=["train", "test"])
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--model-tag", default="")
    parser.add_argument("--domain", default=None)
    parser.add_argument("--tgt-lang", default=None)
    parser.add_argument("--salt", default=None)
    parser.add_argument(
        "--accept-split-regeneration",
        action="store_true",
        help="allow a salt differing from the catalog's (reshuffles every split)",
    )
    args = parser.parse_args(argv)

    try:
        with catalog_lock(args.catalog):
            count = export(
                args.catalog,
                args.out,
                args.split,
                run_id=args.run_id,
                model_tag=args.model_tag,
                domain=args.domain,
                tgt_lang=args.tgt_lang,
                salt=None if args.accept_split_regeneration else args.salt,
            )
    except CatalogError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"exported {count} {args.split} rows to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `uv run pytest tests/test_catalog_export.py -q`
Expected: 12 passed.

- [ ] **Step 6: Commit**

```bash
git add catalog/export.py catalog/freeze_eval.py tests/test_catalog_export.py
git commit -m "feat(catalog): add export cli and frozen eval snapshot"
```

---

### Task 7: Documentation and full-suite verification

**Files:**
- Create: `docs/DATASET_CATALOG.md`
- Modify: `README.md` (append a section; do not restructure existing content)

**Interfaces:**
- Consumes: all prior tasks.
- Produces: no code.

- [ ] **Step 1: Run the complete suite**

Run: `uv run pytest -q`
Expected: exactly one failure, and it is the pre-existing `test_syncer_fans_out_canonical_translation_to_waiting_duplicate` documented under *Known baseline condition*. Passing count is 224 plus every test added by Tasks 2–6 (roughly 285; do not treat a differing total as a defect — parametrized and hypothesis cases shift it). Any *other* failure is a regression from this work and must be fixed before continuing.

Confirm the failure is the expected one:

Run: `uv run pytest -q 2>&1 | tail -3`
Expected: the summary names only `test_syncer_fans_out_canonical_translation_to_waiting_duplicate`.

- [ ] **Step 2: Write the operator guide**

Create `docs/DATASET_CATALOG.md`:

````markdown
# Dataset Catalog

Split-safe, dedup-safe aggregation of fine-tuning data from multiple pipeline
instances. Design: `docs/superpowers/specs/2026-08-02-dataset-catalog-design.md`.

## Why splits never move

The train/test assignment is a pure function of the source text:

```
src_key = en_dedup_hash(source_text)        # == Chunk.source_hash
bucket  = sha256(f"{salt}:{src_key}")[:8] % 10000
split   = "test" if bucket < test_bp else "train"
```

Nothing is stored, so nothing can drift. A row that was train last month is
still train this month. There is no "which rows were train last run" list to
keep, because the answer is recomputable from the row itself.

## Creating a catalog

```bash
uv run python -m catalog.ingest \
  --catalog /srv/catalog \
  --init --salt "$(openssl rand -hex 16)" \
  --instance physics=/srv/qp-physics
```

Record the salt. Changing it reshuffles every split.

## Adding data

```bash
uv run python -m catalog.ingest \
  --catalog /srv/catalog \
  --instance physics=/srv/qp-physics \
  --instance biology=/srv/qp-biology
```

Re-running against unchanged inputs is a no-op. Rows already present are
counted as `dup_existing` and skipped.

## Language pairs

Instances default to `en` → `fa`. Declare others explicitly:

```bash
--instance arabic=/srv/qp-ar:en:ar
```

The same source translated into several languages produces distinct rows that
all land on the same side of the split, so training on the en→fa version can
never leak into an en→ar test set.

## Exporting

```bash
uv run python -m catalog.export \
  --catalog /srv/catalog --out ./ft-004 \
  --split train --run-id ft-004 --model-tag base-v1
```

Writes `train.jsonl` and `export_manifest.json`, and records one usage event
per exported row.

## Frozen evaluation set

```bash
uv run python -m catalog.freeze_eval --catalog /srv/catalog --name eval_v1
```

Frozen rows are excluded from every later train and test export, so scores
stay comparable across months. Frozen sets are immutable: supersede `eval_v1`
by creating `eval_v2`.

## Querying

```bash
uv run python -c "
import duckdb
rows = '/srv/catalog/rows/*/*.parquet'
usage = '/srv/catalog/usage/*/*.parquet'
print(duckdb.sql(f'''
  SELECT r.domain, r.tgt_lang, count(*) AS never_used
  FROM read_parquet(\"{rows}\") r
  LEFT JOIN read_parquet(\"{usage}\") u USING (row_key)
  WHERE u.row_key IS NULL
  GROUP BY 1, 2 ORDER BY 3 DESC
'''))
"
```

`seen` is a join against the usage log, not a column. That is what lets you ask
which run consumed a row, not merely whether something did.

## Integrity check

```bash
uv run python -c "
from pathlib import Path
from catalog.store import verify
problems = verify(Path('/srv/catalog'))
print('\n'.join(problems) if problems else 'healthy')
"
```

## Known limitations

- **Near-duplicate leakage.** Exact duplicates collapse via `src_key`; a clause
  reworded by 5% does not. Chunk-level splitting was chosen deliberately.
  Measure with `scripts/analyze_corpus_duplication.py` before adding
  clustering.
- **Invisible characters.** The shared `normalize_for_hash` does not strip
  ZWSP, BOM, ZWJ, or word-joiner, so two copies of a chunk differing only by a
  stray ZWSP survive as two rows. Conservative: costs redundancy, not split
  stability.
````

- [ ] **Step 3: Append the README section**

Add to the end of `README.md`:

```markdown
## Dataset catalog

Aggregates fine-tuning data from multiple pipeline instances with stable
train/test splits that never move as the corpus grows. See
[docs/DATASET_CATALOG.md](docs/DATASET_CATALOG.md).

```bash
uv run python -m catalog.ingest --catalog /srv/catalog --instance physics=/srv/qp-physics
uv run python -m catalog.export --catalog /srv/catalog --out ./ft-004 --split train --run-id ft-004
```
```

- [ ] **Step 4: Lint**

Run: `uv run ruff check catalog/ tests/test_catalog_*.py`
Expected: no errors. Fix any that appear.

Run: `uv run ruff format catalog/ tests/test_catalog_*.py`
Expected: files reformatted or already formatted.

- [ ] **Step 5: Re-run the suite after formatting**

Run: `uv run pytest -q`
Expected: the same single pre-existing failure, no new ones.

- [ ] **Step 6: Commit**

```bash
git add docs/DATASET_CATALOG.md README.md catalog/ tests/
git commit -m "docs(catalog): add operator guide and readme section"
```

---

## Self-Review

**Spec coverage:**

| Spec section | Task |
|---|---|
| Core principle (split as pure function) | 3 |
| Language pairs (`src_key`/`row_key`/`split_key`) | 2, 5 |
| Architecture — `identity.py` | 2 |
| Architecture — `split.py` | 3 |
| Architecture — `catalog.py` (implemented as `store.py`) | 4 |
| Architecture — `ingest.py` | 5 |
| Architecture — `export.py`, `freeze_eval.py` | 6 |
| `rows` table schema | 4 |
| `usage` event log | 4, 6 |
| `eval_v1` frozen set | 6 |
| `manifest.json` | 4 |
| Ingest flow steps 1–5 | 5 |
| Export flow steps 1–5 | 6 |
| Failure: normalization drift | 2 (pinning test), 4 (`check_normalizer_version`) |
| Failure: interrupted ingest | 4 (`_write_partition` tmp + `os.replace`) |
| Failure: manifest divergence | 4 (`verify`) |
| Failure: concurrent ingest | 4 (`catalog_lock`), 5 and 6 (used by both CLIs) |
| Failure: malformed rows | 5 |
| Failure: salt change | 6 (`SaltMismatchError`, `--accept-split-regeneration`) |
| Testing — all listed properties | 2, 3, 5, 6 |
| Known limitation: near-duplicates | 7 (documented; `split_key` column exists from Task 4) |
| Known limitation: invisible chars | 7 (documented) |

**Deliberately deferred, matching the spec's "Out of scope":** the near-duplicate clustering pass, the backfill of existing `final_translations*.csv` (runs through the Task 5 CLI with each file as an instance, no new code), and `migrate --rehash` (only reachable after a `NORMALIZER_VERSION` bump, which this work does not perform).

**Naming note:** the spec calls the storage module `catalog.py`; this plan names it `store.py` because `catalog/catalog.py` is an awkward import path. Same responsibility.

**Type consistency:** `split_of(split_key, salt, test_bp)` is called with three positional arguments in `freeze_eval.freeze` and `export.select_rows`, and with two in the tests where the default applies. `read_rows` returns a `pyarrow.Table`; every caller invokes `.to_pylist()` before iterating. `existing_row_keys` returns `set[str]`, matched by `ingest`'s `seen`. `load_frozen` returns `set[str]`, used with `in` and `&`. `IngestStats` fields are read as attributes in `main` and via `vars()` for the manifest.
