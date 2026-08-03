# Catalog Split Core (Spec A) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the catalog's train/test split configurable between row-level and document-level, add a validation split, and give documents an identity that is stable across pipeline instances — all without giving up the pure-function property that keeps splits stable as the corpus grows.

**Architecture:** `split_key` stops being a stored column and becomes a read-time function of two stored inputs (`doc_key`, `cluster_key`) plus a manifest setting (`split_level`). The split function gains a validation band. Document identity prefers the PDF content hash so the same book ingested by two instances resolves to one document.

**Tech Stack:** Python 3.11, duckdb, pyarrow, pytest, hypothesis, `uv`.

**Spec:** `docs/superpowers/specs/2026-08-03-catalog-split-core-design.md`

## Global Constraints

- Python 3.11 compatible (`requires-python = ">=3.11"`). No 3.12+ syntax.
- All commands run through `uv run`. Never `pip`, `poetry`, or `conda`.
- `snake_case` for modules/functions/variables; `PascalCase` for classes; `UPPER_SNAKE_CASE` for constants. Private helpers start with `_`.
- Use `pathlib.Path`, not `os.path`.
- Tests live in `tests/` as flat `test_*.py` files.
- Conventional Commits, lowercased subject under 72 chars. Do NOT add Claude as co-author.
- **Never edit `preprocess_translations.normalize_for_hash` or `source_gate.en_dedup_hash`.** They are shared with the live pipeline and their output is persisted as `Chunk.source_hash`. `tests/test_catalog_identity.py::test_en_dedup_hash_is_pinned` guards them with literal digests; if it fails, you changed something you must not change.
- **The split is never persisted.** Any code that writes a computed `train`/`test`/`validation` value into the catalog is a defect.
- `BUCKETS = 10_000`, `DEFAULT_TEST_BP = 500`, new `DEFAULT_VAL_BP = 0`.
- Valid `split_level` values are exactly `"row"` and `"document"`.

## Baseline

`uv run pytest -q` currently reports **299 passed, 0 failed** in the main checkout. Any failure you see is either yours or an environment problem — investigate, do not ignore.

Known pre-existing test-hygiene defect, unrelated to this plan:
`tests/test_pipeline.py::test_syncer_fans_out_canonical_translation_to_waiting_duplicate`
is **not hermetic**. It reads the developer-local chunk cache at
`translate_chunks/doc_*.chunks.jsonl`, which is gitignored, so the test passes
only where that leftover pipeline data happens to exist and fails on any fresh
checkout with `legacy_raw_math_mismatch`. The worktree for this plan already has
those files copied in, so your baseline is a clean 299 passed. Do not "fix" this
test and do not delete those files. Fixing it properly means giving the test its
own fixture, which is out of scope here.

## File Structure

| File | Change |
|---|---|
| `catalog/identity.py` | Add `doc_key_of`. Existing functions unchanged. |
| `catalog/split.py` | Add validation band to `split_of`; add `split_key_of`; add `DEFAULT_VAL_BP`, `SPLIT_LEVELS`. |
| `catalog/store.py` | `ROWS_SCHEMA`: `split_key` → `doc_key` + `cluster_key`. Manifest gains `split_level`, `val_bp`. New `check_split_settings`. |
| `catalog/ingest.py` | Populate `doc_key`/`cluster_key`; read `source_sha256` from the CSV when present. |
| `catalog/export.py` | Honour `split_level`/`val_bp`; accept `validation` as a split; guard settings. |
| `catalog/freeze_eval.py` | Same settings handling; guard. |
| `catalog/migrate.py` | **New.** `--split-level` / `--test-bp` / `--val-bp` with `--confirm` and impact report. |
| `export_translations.py` | Emit a `source_sha256` column. |
| `docs/DATASET_CATALOG.md` | Document split levels, validation, document identity. |

Task order keeps the suite green at every commit: pure additive functions first (1–2), then the schema-and-ingest change that must land atomically (3), then readers (4), then the pipeline column (5), then the migration CLI (6), then docs (7).

---

### Task 1: Document identity

**Files:**
- Modify: `catalog/identity.py`
- Test: `tests/test_catalog_identity.py`

**Interfaces:**
- Consumes: `preprocess_translations.stable_hash(*values) -> str` (existing).
- Produces: `doc_key_of(source_sha256, source_instance, source_doc, src_key) -> str`

**Why this shape:** the resolution order encodes a preference for *content-addressed* identity. `source_sha256` is the PDF's hash and is identical no matter which pipeline instance ingested it, so the same book always resolves to one document. `document_id` is a per-instance Postgres primary key and is not comparable across instances, which is why it is only the fallback.

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_catalog_identity.py`:

```python
from catalog.identity import doc_key_of


def test_doc_key_prefers_source_sha256():
    """The PDF hash is stable across instances; document_id is not."""
    a = doc_key_of("sha-abc", "instance-one", "12", "src-1")
    b = doc_key_of("sha-abc", "instance-two", "99", "src-2")
    assert a == b


def test_doc_key_falls_back_to_instance_and_doc():
    key = doc_key_of("", "instance-one", "12", "src-1")
    assert key == doc_key_of("", "instance-one", "12", "src-other")
    assert key != doc_key_of("", "instance-two", "12", "src-1")
    assert key != doc_key_of("", "instance-one", "13", "src-1")


def test_doc_key_falls_back_to_src_key_when_no_document():
    """A document-less row is its own document."""
    assert doc_key_of("", "", "", "src-1") == "src-1"


def test_doc_key_fallback_tiers_do_not_collide():
    """A sha and an instance pair with the same raw text must not collide."""
    assert doc_key_of("x", "", "", "s") != doc_key_of("", "x", "", "s")


def test_doc_key_is_deterministic():
    assert doc_key_of("sha", "i", "d", "s") == doc_key_of("sha", "i", "d", "s")


def test_doc_key_treats_none_as_absent():
    assert doc_key_of(None, None, None, "src-1") == "src-1"
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_catalog_identity.py -q`
Expected: `ImportError: cannot import name 'doc_key_of'`.

- [ ] **Step 3: Implement**

Append to `catalog/identity.py`:

```python
def doc_key_of(source_sha256, source_instance, source_doc, src_key):
    """Document identity, preferring content-addressed over instance-scoped.

    Resolution order, most stable first:

    1. `source_sha256` — the PDF's content hash. Identical across pipeline
       instances, so one book resolves to one document however many instances
       ingested it.
    2. `(source_instance, source_doc)` — `source_doc` comes from the pipeline's
       `{document_id}:{chunk_idx}` id, and `document_id` is a per-instance
       primary key. Scoping it by instance keeps two instances' id 12 apart,
       but the same book seen by both still counts as two documents.
    3. `src_key` — no document at all (a bare sentence pair from a TSV, say).
       The row becomes its own document, which under document-level splitting
       degenerates to exactly row-level behaviour. That is correct: a document
       of one chunk has no siblings to leak.

    The tier prefixes keep the tiers from colliding: a sha of "x" and an
    instance named "x" must not produce the same document.
    """
    if source_sha256:
        return pp.stable_hash("doc", source_sha256)
    if source_doc:
        return pp.stable_hash("inst", source_instance or "", source_doc)
    return src_key
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/test_catalog_identity.py -q`
Expected: all pass (18 tests).

- [ ] **Step 5: Commit**

```bash
git add catalog/identity.py tests/test_catalog_identity.py
git commit -m "feat(catalog): add cross-instance document identity"
```

---

### Task 2: Three-way split and split-key resolution

**Files:**
- Modify: `catalog/split.py`
- Test: `tests/test_catalog_split.py`

**Interfaces:**
- Consumes: nothing. `catalog/split.py` must remain free of imports from other `catalog` modules and must perform no I/O.
- Produces:
  - `BUCKETS = 10_000`, `DEFAULT_TEST_BP = 500`, `DEFAULT_VAL_BP = 0`
  - `SPLIT_LEVELS = frozenset({"row", "document"})`
  - `split_of(split_key, salt, test_bp=DEFAULT_TEST_BP, val_bp=DEFAULT_VAL_BP) -> "train" | "validation" | "test"`
  - `split_key_of(record, split_level) -> str`
  - `InvalidSplitLevelError(ValueError)`

**Why the bands are ordered test-then-validation:** the test band occupies buckets `[0, test_bp)` exactly as before, so a catalog read with `val_bp=0` produces byte-identical assignments to the pre-change code. Putting validation first would have moved every existing test row.

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_catalog_split.py`:

```python
from catalog.split import (
    DEFAULT_VAL_BP,
    SPLIT_LEVELS,
    InvalidSplitLevelError,
    split_key_of,
)


def test_val_bp_defaults_to_zero_for_backward_compatibility():
    assert DEFAULT_VAL_BP == 0


def test_zero_val_bp_reproduces_two_way_assignments():
    """A catalog with no validation band must split exactly as it did before."""
    for i in range(5_000):
        key = f"key-{i}"
        assert split_of(key, "salt-v1", 500, 0) in {"train", "test"}
        assert split_of(key, "salt-v1", 500, 0) == split_of(key, "salt-v1", 500)


def test_three_way_distribution():
    keys = [f"key-{i}" for i in range(100_000)]
    counts = {"train": 0, "validation": 0, "test": 0}
    for k in keys:
        counts[split_of(k, "salt-v1", 500, 500)] += 1
    assert 0.047 <= counts["test"] / len(keys) <= 0.053
    assert 0.047 <= counts["validation"] / len(keys) <= 0.053
    assert 0.894 <= counts["train"] / len(keys) <= 0.906


def test_validation_band_does_not_overlap_test_band():
    """No key may be reported as both; bands are disjoint by construction."""
    for i in range(20_000):
        result = split_of(f"key-{i}", "s", 500, 500)
        assert result in {"train", "validation", "test"}


def test_adding_validation_band_never_moves_a_test_row():
    """Widening into validation must take rows from train, never from test."""
    for i in range(20_000):
        key = f"key-{i}"
        if split_of(key, "s", 500, 0) == "test":
            assert split_of(key, "s", 500, 500) == "test"


def test_bands_exceeding_buckets_raise():
    with pytest.raises(ValueError):
        split_of("k", "s", 9_000, 2_000)


def test_negative_val_bp_raises():
    with pytest.raises(ValueError):
        split_of("k", "s", 500, -1)


def test_split_levels_are_row_and_document():
    assert SPLIT_LEVELS == frozenset({"row", "document"})


def test_split_key_of_row_level_uses_src_key():
    record = {"src_key": "S", "doc_key": "D", "cluster_key": None}
    assert split_key_of(record, "row") == "S"


def test_split_key_of_document_level_uses_doc_key():
    record = {"src_key": "S", "doc_key": "D", "cluster_key": None}
    assert split_key_of(record, "document") == "D"


def test_cluster_key_overrides_both_levels():
    record = {"src_key": "S", "doc_key": "D", "cluster_key": "C"}
    assert split_key_of(record, "row") == "C"
    assert split_key_of(record, "document") == "C"


def test_empty_cluster_key_is_treated_as_absent():
    record = {"src_key": "S", "doc_key": "D", "cluster_key": ""}
    assert split_key_of(record, "document") == "D"


def test_unknown_split_level_raises():
    record = {"src_key": "S", "doc_key": "D", "cluster_key": None}
    with pytest.raises(InvalidSplitLevelError):
        split_key_of(record, "paragraph")
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_catalog_split.py -q`
Expected: `ImportError: cannot import name 'DEFAULT_VAL_BP'`.

- [ ] **Step 3: Implement**

Replace the body of `catalog/split.py` below the imports with:

```python
BUCKETS = 10_000
DEFAULT_TEST_BP = 500  # 500/10000 = 5%
DEFAULT_VAL_BP = 0  # zero reproduces the original two-way split exactly

SPLIT_LEVELS = frozenset({"row", "document"})


class InvalidSplitLevelError(ValueError):
    """Raised when a split level is not one of SPLIT_LEVELS."""


def split_of(split_key, salt, test_bp=DEFAULT_TEST_BP, val_bp=DEFAULT_VAL_BP):
    """Return "train", "validation", or "test" for `split_key` under `salt`.

    The test band is buckets [0, test_bp) and validation is
    [test_bp, test_bp + val_bp). Keeping test first means a catalog read with
    val_bp=0 assigns exactly what the original two-way function assigned, and
    widening the validation band later takes rows from train, never from test.
    """
    if test_bp < 0 or val_bp < 0:
        raise ValueError(f"bands must be non-negative, got test_bp={test_bp} val_bp={val_bp}")
    if test_bp + val_bp > BUCKETS:
        raise ValueError(
            f"test_bp + val_bp must not exceed {BUCKETS}, got {test_bp} + {val_bp}"
        )
    digest = hashlib.sha256(f"{salt}:{split_key}".encode("utf-8")).hexdigest()
    bucket = int(digest[:8], 16) % BUCKETS
    if bucket < test_bp:
        return "test"
    if bucket < test_bp + val_bp:
        return "validation"
    return "train"


def split_key_of(record, split_level):
    """Resolve which stored key governs `record`'s split.

    Never stored. Deriving it at read time is what lets a catalog switch
    between row and document level with a manifest edit instead of rewriting
    every row.

    `cluster_key` wins when set: it is the near-duplicate hook, and rows in one
    near-duplicate cluster must not straddle the split whatever the level.
    """
    if split_level not in SPLIT_LEVELS:
        raise InvalidSplitLevelError(
            f"unknown split level {split_level!r}; expected one of {sorted(SPLIT_LEVELS)}"
        )
    cluster_key = record.get("cluster_key")
    if cluster_key:
        return cluster_key
    return record["doc_key"] if split_level == "document" else record["src_key"]
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/test_catalog_split.py -q`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add catalog/split.py tests/test_catalog_split.py
git commit -m "feat(catalog): add validation band and split-key resolution"
```

---

### Task 3: Schema and ingest — store document identity

**Files:**
- Modify: `catalog/store.py`, `catalog/ingest.py`
- Test: `tests/test_catalog_store.py`, `tests/test_catalog_ingest.py`

**Interfaces:**
- Consumes: `catalog.identity.doc_key_of`, `catalog.split.{SPLIT_LEVELS, DEFAULT_TEST_BP, DEFAULT_VAL_BP, BUCKETS}`.
- Produces:
  - `ROWS_SCHEMA` with `doc_key` and `cluster_key` replacing `split_key`
  - `init_catalog(root, salt, test_bp=DEFAULT_TEST_BP, val_bp=DEFAULT_VAL_BP, split_level="document") -> dict`
  - `check_split_settings(manifest, salt=None, test_bp=None, val_bp=None, split_level=None) -> None` raising `SplitSettingsMismatchError`
  - `SplitSettingsMismatchError(CatalogError)`

**Why schema and ingest land in one task:** changing `ROWS_SCHEMA` while ingest still writes `split_key` would leave `doc_key` null on every row and break the suite mid-plan. They must land together.

**Note on `store.py` importing `catalog.split`:** it imports only the constants for defaults and validation. It must NOT call `split_of` or `split_key_of` — storage never computes a split.

- [ ] **Step 1: Write the failing tests**

In `tests/test_catalog_store.py`, update the `make_row` helper to the new schema and add settings tests:

```python
def make_row(row_key, src_key=None, tgt_lang="fa", doc_key=None):
    src = src_key or f"src-{row_key}"
    return {
        "row_key": row_key,
        "src_key": src,
        "doc_key": doc_key or f"doc-{row_key}",
        "cluster_key": None,
        "src_lang": "en",
        "tgt_lang": tgt_lang,
        "src_text": "hello",
        "tgt_text": "سلام",
        "domain": "math",
        "source_instance": "inst-a",
        "source_id": "1:0",
        "source_doc": "book.pdf",
        "source_sha256": "abc",
        "created_at": "2026-08-03T12:00:00+00:00",
        "ingest_run": "run-1",
        "curation_note": "pipeline export",
        "pipeline_version": "deadbeef",
        "gate_reason": "approved",
    }


def test_schema_has_doc_and_cluster_keys_not_split_key():
    from catalog.store import ROWS_SCHEMA

    assert "doc_key" in ROWS_SCHEMA.names
    assert "cluster_key" in ROWS_SCHEMA.names
    assert "split_key" not in ROWS_SCHEMA.names


def test_init_records_split_settings(tmp_path):
    manifest = init_catalog(tmp_path, salt="s", test_bp=500, val_bp=250,
                            split_level="row")
    assert manifest["val_bp"] == 250
    assert manifest["split_level"] == "row"


def test_init_defaults_to_document_level(tmp_path):
    manifest = init_catalog(tmp_path, salt="s", test_bp=500)
    assert manifest["split_level"] == "document"
    assert manifest["val_bp"] == 0


def test_init_rejects_unknown_split_level(tmp_path):
    with pytest.raises(ValueError):
        init_catalog(tmp_path, salt="s", test_bp=500, split_level="paragraph")


def test_init_rejects_bands_exceeding_buckets(tmp_path):
    with pytest.raises(ValueError):
        init_catalog(tmp_path, salt="s", test_bp=9_000, val_bp=2_000)


def test_check_split_settings_accepts_matching(tmp_path):
    from catalog.store import check_split_settings

    init_catalog(tmp_path, salt="s", test_bp=500, val_bp=100, split_level="row")
    check_split_settings(read_manifest(tmp_path), salt="s", split_level="row")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"salt": "other"},
        {"test_bp": 100},
        {"val_bp": 999},
        {"split_level": "document"},
    ],
)
def test_check_split_settings_rejects_each_mismatch(tmp_path, kwargs):
    from catalog.store import SplitSettingsMismatchError, check_split_settings

    init_catalog(tmp_path, salt="s", test_bp=500, val_bp=100, split_level="row")
    with pytest.raises(SplitSettingsMismatchError):
        check_split_settings(read_manifest(tmp_path), **kwargs)
```

In `tests/test_catalog_ingest.py`, add:

```python
def test_ingest_populates_doc_key_from_sha_column(tmp_path):
    """Same PDF from two instances resolves to one document."""
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    header = ["id", "en", "fa", "domain", "source_sha256"]
    for name, doc_id in (("a", "1"), ("b", "77")):
        directory = tmp_path / name
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "final_translations.csv").open(
            "w", newline="", encoding="utf-8-sig"
        ) as handle:
            writer = csv.DictWriter(handle, fieldnames=header)
            writer.writeheader()
            writer.writerow(
                {
                    "id": f"{doc_id}:0",
                    "en": f"text from {name}",
                    "fa": "متن",
                    "domain": "math",
                    "source_sha256": "SHA-SAME",
                }
            )
    specs = [
        InstanceSpec(name="a", path=tmp_path / "a"),
        InstanceSpec(name="b", path=tmp_path / "b"),
    ]
    ingest(root, specs, "run-1")
    rows = read_rows(root).to_pylist()
    assert len(rows) == 2
    assert len({r["doc_key"] for r in rows}) == 1
    assert all(r["source_sha256"] == "SHA-SAME" for r in rows)


def test_ingest_without_sha_column_falls_back_to_instance_scope(tmp_path):
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    spec = instance(tmp_path, "a", [{"id": "5:0", "en": "hello", "fa": "سلام", "domain": "math"}])
    ingest(root, [spec], "run-1")
    record = read_rows(root).to_pylist()[0]
    assert record["source_sha256"] == ""
    assert record["doc_key"]
    assert record["doc_key"] != record["src_key"]


def test_ingest_groups_chunks_of_one_document(tmp_path):
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    rows = [
        {"id": "5:0", "en": "chunk zero", "fa": "صفر", "domain": "math"},
        {"id": "5:1", "en": "chunk one", "fa": "یک", "domain": "math"},
        {"id": "6:0", "en": "other doc", "fa": "دیگر", "domain": "math"},
    ]
    ingest(root, [instance(tmp_path, "a", rows)], "run-1")
    records = read_rows(root).to_pylist()
    by_doc = {}
    for record in records:
        by_doc.setdefault(record["source_doc"], set()).add(record["doc_key"])
    assert by_doc["5"] == by_doc["5"] and len(by_doc["5"]) == 1
    assert by_doc["5"] != by_doc["6"]
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_catalog_store.py tests/test_catalog_ingest.py -q`
Expected: failures — `split_key` still in schema, `init_catalog` rejects `val_bp`.

- [ ] **Step 3: Update the schema and manifest in `catalog/store.py`**

In `ROWS_SCHEMA`, replace the `("split_key", pa.string()),` line with:

```python
        ("doc_key", pa.string()),
        ("cluster_key", pa.string()),
```

Add the import near the other catalog imports:

```python
from catalog.split import BUCKETS, DEFAULT_TEST_BP, DEFAULT_VAL_BP, SPLIT_LEVELS
```

Add the error class beside the existing ones:

```python
class SplitSettingsMismatchError(CatalogError):
    """A setting that determines split assignment differs from the stored one."""
```

Replace `init_catalog`'s signature and manifest construction (keep the existing
`CatalogExistsError` guard and its docstring exactly as they are):

```python
def init_catalog(
    root,
    salt,
    test_bp=DEFAULT_TEST_BP,
    val_bp=DEFAULT_VAL_BP,
    split_level="document",
):
```

and inside, after the `CatalogExistsError` guard, before creating directories:

```python
    if split_level not in SPLIT_LEVELS:
        raise ValueError(
            f"unknown split level {split_level!r}; expected one of {sorted(SPLIT_LEVELS)}"
        )
    if test_bp < 0 or val_bp < 0 or test_bp + val_bp > BUCKETS:
        raise ValueError(
            f"invalid bands: test_bp={test_bp} val_bp={val_bp} (must be "
            f"non-negative and sum to at most {BUCKETS})"
        )
```

and add to the manifest dict:

```python
        "val_bp": val_bp,
        "split_level": split_level,
```

Add the guard function:

```python
def check_split_settings(manifest, salt=None, test_bp=None, val_bp=None, split_level=None):
    """Raise unless every supplied setting matches the stored one.

    `salt`, `test_bp`, `val_bp`, and `split_level` all determine which side a
    row lands on. Reading a catalog under a different value would silently
    reshuffle it, moving rows the model already trained on into the test set.
    Passing None for a setting means "do not assert on it".
    """
    supplied = {
        "salt": salt,
        "test_bp": test_bp,
        "val_bp": val_bp,
        "split_level": split_level,
    }
    for name, value in supplied.items():
        if value is None:
            continue
        stored = manifest.get(name)
        if value != stored:
            raise SplitSettingsMismatchError(
                f"{name}={value!r} differs from the catalog's {stored!r}; "
                "reading under it would reshuffle every split. Use "
                "`python -m catalog.migrate` to change it deliberately."
            )
```

- [ ] **Step 4: Update `catalog/ingest.py`**

Add to the identity imports:

```python
from catalog.identity import (
    UnsupportedLanguageError,
    doc_key_of,
    normalize_lang,
    row_key_of,
    src_key_of,
)
```

In the record-building block, replace the `"split_key": src_key,` entry and the
`"source_sha256": ""` entry so the record reads:

```python
            src_key = src_key_of(src_text)
            row_key = row_key_of(src_key, src_lang, tgt_lang)
            source_id = row.get("id") or ""
            source_doc = source_id.split(":")[0]
            source_sha256 = (row.get("source_sha256") or "").strip()
```

and in the appended dict:

```python
                    "src_key": src_key,
                    "doc_key": doc_key_of(
                        source_sha256, spec.name, source_doc, src_key
                    ),
                    "cluster_key": None,
                    ...
                    "source_id": source_id,
                    "source_doc": source_doc,
                    "source_sha256": source_sha256,
```

Leave every other field as it is.

- [ ] **Step 5: Run to verify pass**

Run: `uv run pytest tests/test_catalog_store.py tests/test_catalog_ingest.py -q`
Expected: all pass.

- [ ] **Step 6: Commit**

```bash
git add catalog/store.py catalog/ingest.py tests/test_catalog_store.py tests/test_catalog_ingest.py
git commit -m "feat(catalog): store document identity, drop stored split key"
```

---

### Task 4: Readers honour split level and validation

**Files:**
- Modify: `catalog/export.py`, `catalog/freeze_eval.py`
- Test: `tests/test_catalog_export.py`

**Interfaces:**
- Consumes: `catalog.split.{split_of, split_key_of}`, `catalog.store.check_split_settings`.
- Produces: `select_rows(root, split, ...)` accepting `split` in `{"train", "validation", "test"}`; `export.main` accepting `--split validation`.

**Why `freeze_eval` changes too:** it computes which rows are on the test side in
order to snapshot them, so it must use the same level and bands as export or the
frozen set would be chosen under different rules than it is later applied under.

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_catalog_export.py` (the `seed` helper must be updated to
emit `doc_key`/`cluster_key` instead of `split_key`; give every row a distinct
`doc_key` of `f"doc-{index}"` except where a test says otherwise):

```python
def test_document_level_keeps_chunks_of_one_document_together(tmp_path):
    root = tmp_path / "catalog"
    init_catalog(root, salt="salt-v1", test_bp=500, split_level="document")
    records = []
    for doc in range(50):
        for chunk in range(20):
            records.append(
                {
                    "row_key": f"row-{doc}-{chunk}",
                    "src_key": f"src-{doc}-{chunk}",
                    "doc_key": f"doc-{doc}",
                    "cluster_key": None,
                    "src_lang": "en",
                    "tgt_lang": "fa",
                    "src_text": f"text {doc} {chunk}",
                    "tgt_text": f"متن {doc} {chunk}",
                    "domain": "math",
                    "source_instance": "a",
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

    sides = {}
    for name in ("train", "test"):
        for record in select_rows(root, name):
            sides.setdefault(record["source_doc"], set()).add(name)
    assert all(len(v) == 1 for v in sides.values()), "a document straddled the split"


def test_validation_split_is_exported(tmp_path):
    root = tmp_path / "catalog"
    seed(root, count=400, test_bp=500, val_bp=1_000, split_level="row")
    val = select_rows(root, "validation")
    assert val
    total = len(select_rows(root, "train")) + len(select_rows(root, "test")) + len(val)
    assert total == 400


def test_export_refuses_split_level_mismatch(tmp_path):
    from catalog.store import SplitSettingsMismatchError

    root = tmp_path / "catalog"
    seed(root, split_level="row")
    with pytest.raises(SplitSettingsMismatchError):
        select_rows(root, "train", split_level="document")


def test_main_exports_validation(tmp_path):
    root = tmp_path / "catalog"
    seed(root, count=400, test_bp=500, val_bp=1_000, split_level="row")
    out = tmp_path / "out"
    code = main(
        ["--catalog", str(root), "--out", str(out), "--split", "validation",
         "--run-id", "ft-003"]
    )
    assert code == 0
    assert (out / "validation.jsonl").is_file()
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_catalog_export.py -q`
Expected: failures — `select_rows` has no `split_level` parameter, `--split` rejects `validation`.

- [ ] **Step 3: Update `catalog/export.py`**

Add imports:

```python
from catalog.split import split_key_of, split_of
from catalog.store import check_split_settings
```

In `select_rows`, add a `split_level=None` parameter after `salt`, and replace
the salt-checking block plus the per-record split computation:

```python
    manifest = _manifest if _manifest is not None else read_manifest(root)
    check_split_settings(
        manifest, salt=salt, split_level=split_level
    )
    effective_salt = manifest["salt"]
    test_bp = manifest["test_bp"]
    val_bp = manifest.get("val_bp", 0)
    level = manifest.get("split_level", "row")
    frozen = load_frozen(root, frozen_name)
```

and inside the loop, replace the `split_of(record["split_key"], ...)` call with:

```python
        if split_of(split_key_of(record, level), effective_salt, test_bp, val_bp) == split:
            selected.append(record)
```

Keep `SaltMismatchError` defined and exported for backward compatibility, but
make it a subclass of `SplitSettingsMismatchError` so existing `except` clauses
still catch salt problems:

```python
class SaltMismatchError(SplitSettingsMismatchError):
    """Kept for backward compatibility; salt mismatches now raise the parent."""
```

In `main`, change the `--split` argument to
`choices=["train", "validation", "test"]` and add `--split-level` with
`choices=["row", "document"], default=None`, passing it through to `export`.
Thread `split_level` through `export`'s signature to `select_rows`.

- [ ] **Step 4: Update `catalog/freeze_eval.py`**

Replace the settings block in `freeze` so it uses the same level and bands:

```python
    manifest = read_manifest(root)
    salt = manifest["salt"]
    test_bp = manifest["test_bp"]
    val_bp = manifest.get("val_bp", 0)
    level = manifest.get("split_level", "row")
```

and the per-record test:

```python
        if split_of(split_key_of(record, level), salt, test_bp, val_bp) == "test":
```

Add `split_key_of` to the `catalog.split` import line, and record `val_bp` and
`split_level` in the frozen-set JSON alongside `salt` and `test_bp`.

- [ ] **Step 5: Run to verify pass**

Run: `uv run pytest tests/test_catalog_export.py -q`
Expected: all pass.

- [ ] **Step 6: Commit**

```bash
git add catalog/export.py catalog/freeze_eval.py tests/test_catalog_export.py
git commit -m "feat(catalog): honour split level and validation band on read"
```

---

### Task 5: Pipeline exports the document hash

**Files:**
- Modify: `export_translations.py:66,101-103`
- Test: `tests/test_catalog_ingest.py`

**Interfaces:**
- Consumes: `models.Document.sha256` (existing column, `models.py:83`).
- Produces: `final_translations.csv` with header `id,en,fa,domain,source_sha256`.

**Why:** this is the only edit to existing pipeline code in the whole spec. The
exporter already loads the `Document` row to read `domain`, so the hash comes
from an object it already has. Ingest tolerates the column's absence, so old
CSVs keep working.

- [ ] **Step 1: Write the failing test**

Append to `tests/test_catalog_ingest.py`:

```python
def test_export_translations_header_includes_source_sha256():
    """The pipeline exporter must emit the column ingest reads for doc identity."""
    import export_translations

    source = Path(export_translations.__file__).read_text(encoding="utf-8")
    assert '"source_sha256"' in source
    assert '["id", "en", "fa", "domain", "source_sha256"]' in source
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_catalog_ingest.py::test_export_translations_header_includes_source_sha256 -q`
Expected: FAIL on the header assertion.

- [ ] **Step 3: Implement**

In `export_translations.py`, in `export()`, read the hash beside the domain. The
existing lines are:

```python
            doc = session.get(Document, doc_id)
            domain = doc.domain if doc else "unknown"
```

Add immediately after:

```python
            # Content-addressed document identity for the catalog: stable across
            # pipeline instances, unlike the per-instance document_id.
            source_sha256 = doc.sha256 if doc else ""
```

Change the `writer.writerow` call from:

```python
                writer.writerow([f"{doc_id}:{c.chunk_idx}", en_text, fa_text, domain])
```

to:

```python
                writer.writerow(
                    [f"{doc_id}:{c.chunk_idx}", en_text, fa_text, domain, source_sha256]
                )
```

And the header line from:

```python
        writer.writerow(["id", "en", "fa", "domain"])
```

to:

```python
        writer.writerow(["id", "en", "fa", "domain", "source_sha256"])
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/test_catalog_ingest.py -q`
Expected: all pass.

Then confirm nothing else in the suite depended on the four-column header:

Run: `uv run pytest -q`
Expected: no new failures. If `tests/test_aggregate_instance_outputs.py` fails, it is asserting the old header — update its expectation to the five-column form and include it in this commit.

- [ ] **Step 5: Commit**

```bash
git add export_translations.py tests/test_catalog_ingest.py
git commit -m "feat(pipeline): emit source_sha256 in translation export"
```

---

### Task 6: Migration CLI

**Files:**
- Create: `catalog/migrate.py`
- Test: `tests/test_catalog_migrate.py`

**Interfaces:**
- Consumes: `catalog.split.{split_of, split_key_of, SPLIT_LEVELS, BUCKETS}`, `catalog.store.{read_manifest, write_manifest, read_rows, catalog_lock, CatalogError}`.
- Produces:
  - `impact_of(root, split_level=None, test_bp=None, val_bp=None) -> dict` with keys `moved`, `total`, `from_counts`, `to_counts`
  - `migrate(root, split_level=None, test_bp=None, val_bp=None, confirm=False) -> dict`
  - `main(argv=None) -> int`

**Why an impact report:** changing any of these settings reshuffles rows, and the
operator needs to know how many *before* it happens — not least because rows
already used in training may move into test. The dry run is the default; nothing
changes without `--confirm`.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_catalog_migrate.py`:

```python
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from catalog.migrate import impact_of, main, migrate
from catalog.store import append_rows, init_catalog, read_manifest


def seed(root, count=400):
    init_catalog(root, salt="salt-v1", test_bp=500, split_level="row")
    records = []
    for i in range(count):
        records.append(
            {
                "row_key": f"row-{i}",
                "src_key": f"src-{i}",
                "doc_key": f"doc-{i // 20}",
                "cluster_key": None,
                "src_lang": "en",
                "tgt_lang": "fa",
                "src_text": f"text {i}",
                "tgt_text": f"متن {i}",
                "domain": "math",
                "source_instance": "a",
                "source_id": f"{i}:0",
                "source_doc": str(i // 20),
                "source_sha256": "",
                "created_at": "2026-08-03T12:00:00+00:00",
                "ingest_run": "run-1",
                "curation_note": "",
                "pipeline_version": "",
                "gate_reason": "approved",
            }
        )
    append_rows(root, "run-1", records)


def test_impact_reports_movement_without_changing_anything(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    report = impact_of(root, split_level="document")
    assert report["total"] == 400
    assert report["moved"] > 0
    assert read_manifest(root)["split_level"] == "row"


def test_impact_of_identical_settings_moves_nothing(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    assert impact_of(root, split_level="row")["moved"] == 0


def test_migrate_without_confirm_changes_nothing(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    migrate(root, split_level="document", confirm=False)
    assert read_manifest(root)["split_level"] == "row"


def test_migrate_with_confirm_updates_manifest(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    migrate(root, split_level="document", val_bp=250, confirm=True)
    manifest = read_manifest(root)
    assert manifest["split_level"] == "document"
    assert manifest["val_bp"] == 250


def test_migrate_rejects_unknown_split_level(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    with pytest.raises(ValueError):
        migrate(root, split_level="paragraph", confirm=True)


def test_migrate_rejects_bands_over_buckets(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    with pytest.raises(ValueError):
        migrate(root, test_bp=9_000, val_bp=2_000, confirm=True)


def test_main_dry_run_returns_zero_and_preserves_manifest(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    assert main(["--catalog", str(root), "--split-level", "document"]) == 0
    assert read_manifest(root)["split_level"] == "row"


def test_main_missing_catalog_returns_error_not_traceback(tmp_path):
    assert main(["--catalog", str(tmp_path / "nope"), "--split-level", "row"]) != 0
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_catalog_migrate.py -q`
Expected: `ModuleNotFoundError: No module named 'catalog.migrate'`.

- [ ] **Step 3: Implement**

Create `catalog/migrate.py`:

```python
"""Change a catalog's split-determining settings, deliberately and visibly.

`salt`, `split_level`, `test_bp`, and `val_bp` all decide which side a row lands
on. Changing any of them reshuffles the catalog, which can move rows a model has
already trained on into the test set. So this is its own command, it reports the
damage before doing anything, and it does nothing at all without --confirm.
"""

import argparse
import sys
from pathlib import Path

from catalog.split import BUCKETS, SPLIT_LEVELS, split_key_of, split_of
from catalog.store import (
    CatalogError,
    catalog_lock,
    read_manifest,
    read_rows,
    write_manifest,
)


def _resolved(manifest, split_level, test_bp, val_bp):
    return (
        manifest.get("split_level", "row") if split_level is None else split_level,
        manifest["test_bp"] if test_bp is None else test_bp,
        manifest.get("val_bp", 0) if val_bp is None else val_bp,
    )


def _validate(split_level, test_bp, val_bp):
    if split_level not in SPLIT_LEVELS:
        raise ValueError(
            f"unknown split level {split_level!r}; expected one of {sorted(SPLIT_LEVELS)}"
        )
    if test_bp < 0 or val_bp < 0 or test_bp + val_bp > BUCKETS:
        raise ValueError(
            f"invalid bands: test_bp={test_bp} val_bp={val_bp} (must be "
            f"non-negative and sum to at most {BUCKETS})"
        )


def impact_of(root, split_level=None, test_bp=None, val_bp=None):
    """Report how many rows would change sides. Changes nothing."""
    manifest = read_manifest(root)
    new_level, new_test, new_val = _resolved(manifest, split_level, test_bp, val_bp)
    _validate(new_level, new_test, new_val)

    salt = manifest["salt"]
    old_level = manifest.get("split_level", "row")
    old_test = manifest["test_bp"]
    old_val = manifest.get("val_bp", 0)

    moved = 0
    total = 0
    from_counts = {}
    to_counts = {}
    for record in read_rows(root).to_pylist():
        total += 1
        before = split_of(split_key_of(record, old_level), salt, old_test, old_val)
        after = split_of(split_key_of(record, new_level), salt, new_test, new_val)
        from_counts[before] = from_counts.get(before, 0) + 1
        to_counts[after] = to_counts.get(after, 0) + 1
        if before != after:
            moved += 1
    return {
        "total": total,
        "moved": moved,
        "from_counts": from_counts,
        "to_counts": to_counts,
        "from": {"split_level": old_level, "test_bp": old_test, "val_bp": old_val},
        "to": {"split_level": new_level, "test_bp": new_test, "val_bp": new_val},
    }


def migrate(root, split_level=None, test_bp=None, val_bp=None, confirm=False):
    """Apply new split settings when `confirm`; otherwise report and stop."""
    report = impact_of(root, split_level, test_bp, val_bp)
    if not confirm:
        return report
    with catalog_lock(root):
        manifest = read_manifest(root)
        manifest["split_level"] = report["to"]["split_level"]
        manifest["test_bp"] = report["to"]["test_bp"]
        manifest["val_bp"] = report["to"]["val_bp"]
        write_manifest(root, manifest)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="Change catalog split settings.")
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument("--split-level", choices=sorted(SPLIT_LEVELS), default=None)
    parser.add_argument("--test-bp", type=int, default=None)
    parser.add_argument("--val-bp", type=int, default=None)
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="apply the change; without this the command only reports impact",
    )
    args = parser.parse_args(argv)

    if not args.catalog.is_dir():
        print(f"error: no catalog at {args.catalog}", file=sys.stderr)
        return 1
    try:
        report = migrate(
            args.catalog,
            split_level=args.split_level,
            test_bp=args.test_bp,
            val_bp=args.val_bp,
            confirm=args.confirm,
        )
    except (CatalogError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"from: {report['from']}")
    print(f"to:   {report['to']}")
    print(f"{report['moved']} of {report['total']} rows change sides")
    print(f"before: {report['from_counts']}")
    print(f"after:  {report['to_counts']}")
    if not args.confirm:
        print("dry run — nothing changed. Re-run with --confirm to apply.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/test_catalog_migrate.py -q`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add catalog/migrate.py tests/test_catalog_migrate.py
git commit -m "feat(catalog): add split-settings migration cli"
```

---

### Task 7: Documentation and whole-suite verification

**Files:**
- Modify: `docs/DATASET_CATALOG.md`

**Interfaces:**
- Consumes: everything above. Produces no code.

- [ ] **Step 1: Verify every documented command against the code**

Read the argparse definitions in `catalog/ingest.py`, `catalog/export.py`,
`catalog/freeze_eval.py`, and `catalog/migrate.py`. Every flag you document must
exist with the name and meaning you describe. Correct the doc where it disagrees.

- [ ] **Step 2: Rewrite the split section of `docs/DATASET_CATALOG.md`**

Replace the existing "Why splits never move" section with:

````markdown
## Why splits never move

The split is a pure function of a stored key, recomputed on every read:

```
split_key = cluster_key or (doc_key if split_level == "document" else src_key)
bucket    = sha256(f"{salt}:{split_key}")[:8] % 10000

bucket < test_bp                    -> test
bucket < test_bp + val_bp           -> validation
otherwise                           -> train
```

Nothing is stored, so nothing can drift. A row that was train last month is
still train this month. There is no "which rows were train last run" list to
keep, because the answer is recomputable from the row itself.

## Split levels

`split_level` is fixed at `init` and recorded in the manifest.

| Level | Keys on | Use when |
|---|---|---|
| `document` (default) | `doc_key` | Chunked documents. Every chunk of one PDF lands on one side, so a test chunk's siblings are never in train. |
| `row` | `src_key` | Corpora of independent sentence pairs, where there are no siblings to leak. |

### Document identity

`doc_key` resolves in this order:

1. `source_sha256` — the PDF's content hash. Stable across pipeline instances,
   so one book is one document however many instances ingested it.
2. `(source_instance, source_doc)` — used when the CSV carries no hash.
   `source_doc` comes from the `{document_id}:{chunk_idx}` id, and
   `document_id` is a per-instance key, so the same book seen by two instances
   counts as two documents here.
3. `src_key` — no document at all. The row becomes its own document, which
   under document-level splitting behaves exactly like row-level. This is the
   normal case for a bare TSV of sentence pairs.

A catalog may freely mix all three. There is no per-source configuration.

To get tier 1, export from the pipeline with a current `export_translations.py`,
which emits `source_sha256`. Older CSVs fall through to tier 2 and still work.

## Changing split settings

`salt`, `split_level`, `test_bp`, and `val_bp` all determine assignments. Every
read asserts them, and changing one is its own command:

```bash
# dry run — reports how many rows would move, changes nothing
uv run python -m catalog.migrate --catalog /srv/catalog --split-level document

# apply
uv run python -m catalog.migrate --catalog /srv/catalog --split-level document --confirm
```

Rows that move sides may already have been trained on. Check the usage log
before confirming.
````

- [ ] **Step 3: Update the export section**

In the "Exporting" section, document the three-way split:

````markdown
```bash
uv run python -m catalog.export \
  --catalog /srv/catalog --out ./ft-004 \
  --split train --run-id ft-004 --model-tag base-v1
```

`--split` accepts `train`, `validation`, or `test`. Validation exists only when
the catalog was created with a non-zero `--val-bp`; otherwise the band is empty
and the export writes zero rows.

Write each split to its own directory, or the per-split `export_manifest.json`
of the second export overwrites the first.
````

- [ ] **Step 4: Lint**

Run: `uv run ruff check catalog/ tests/test_catalog_*.py export_translations.py`
Expected: clean. Then `uv run ruff format catalog/ tests/test_catalog_*.py`.

- [ ] **Step 5: Full suite**

Run: `uv run pytest -q`
Expected: no failures (or exactly the `.env`-related `test_syncer_...` failure if you are in a worktree without `.env` — see Baseline).

- [ ] **Step 6: Commit**

```bash
git add docs/DATASET_CATALOG.md catalog/ tests/
git commit -m "docs(catalog): document split levels and document identity"
```

---

## Self-Review

**Spec coverage:**

| Spec section | Task |
|---|---|
| Schema: `split_key` → `doc_key` + `cluster_key` | 3 |
| `doc_key` resolution order (sha → instance+doc → src_key) | 1 |
| Rows with no document split as their own document | 1 (`test_doc_key_falls_back_to_src_key_when_no_document`) |
| Read-time `split_key` derivation | 2 (`split_key_of`) |
| Three-way split function, test band first | 2 |
| `val_bp = 0` reproduces two-way exactly | 2 (`test_zero_val_bp_reproduces_two_way_assignments`) |
| Configurable `split_level`, default `document` | 3 (`test_init_defaults_to_document_level`) |
| Manifest guards on all four settings | 3 (`check_split_settings`), 4 (readers call it) |
| `migrate` with impact report and `--confirm` | 6 |
| `export_translations.py` emits `source_sha256` | 5 |
| Ingest tolerates a missing sha column | 3 (`test_ingest_without_sha_column_falls_back_to_instance_scope`) |
| Cross-instance document identity | 3 (`test_ingest_populates_doc_key_from_sha_column`) |
| Document chunks never straddle | 4 (`test_document_level_keeps_chunks_of_one_document_together`) |
| Docs | 7 |

**Not covered by a task, and why:** the spec's "Growth" test (ingest, record, ingest more, assert nothing moved) already exists as `test_split_is_stable_when_catalog_grows` in `tests/test_catalog_export.py`. Task 4 updates its `seed` helper to the new schema, so it continues to guard the property at whatever `split_level` the seeded catalog uses. No new test needed.

**Type consistency:** `split_of(split_key, salt, test_bp, val_bp)` is called with four positional arguments in `export.select_rows`, `freeze_eval.freeze`, and `migrate.impact_of`. `split_key_of(record, split_level)` takes a dict and a string in all three. `check_split_settings(manifest, ...)` takes keyword-only comparisons and is called from `select_rows`. `init_catalog` gains two keyword parameters with defaults, so every existing call site keeps working. `read_rows` still returns a `pyarrow.Table`; every caller calls `.to_pylist()`.

**Known follow-up not in scope:** `docs/superpowers/specs/2026-08-02-dataset-catalog-design.md` describes the old `split_key` column. Task 7 updates the operator guide, not that spec; the newer spec supersedes it and says so in its header.
