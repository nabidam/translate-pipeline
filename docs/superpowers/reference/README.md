# Reference material

These files are **not part of this project's source**. They are vendored copies of
standalone scripts from a separate project, kept here so the B/C/D handoff is
self-contained and does not depend on a path outside this repository.

| File | Origin | Used by |
|---|---|---|
| `build_test_set.reference.py` | `translategemma/build_test_set.py` (2026-07-21) | Spec D — the script being ported |
| `testset_config.reference.yaml` | `translategemma/testset_config.yaml` | Spec D — config shape to follow |
| `split_dataset.reference.py` | `translategemma/split_dataset.py` | Design context only |

## Do not import these

They are read-only reference. Nothing in `catalog/` should import from this
directory, and these files are excluded from lint and test runs. Port the logic
into `catalog/testset/` as the plan describes.

## Why `split_dataset.reference.py` is here but not being ported

It groups by document and fills split ratios greedily after a seeded shuffle. That
hits exact ratios, but it is **order-dependent**: adding one document changes the
shuffle order and reassigns existing documents — precisely the failure the catalog
exists to prevent.

The catalog gets the same document-level guarantee by hashing on `doc_key` instead,
which is stable under growth. It gives up exact ratio control in exchange, and that
trade is deliberate. The file is kept because it explains where the requirement came
from, not because its approach should be copied.

See `docs/superpowers/specs/2026-08-03-catalog-bcd-design.md`, section
"Selection is not splitting".
