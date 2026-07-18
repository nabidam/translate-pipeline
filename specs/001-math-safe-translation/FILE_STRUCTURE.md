# Predicted File Structure — Cycle 001

The tree below is the expected repository shape when this cycle is complete.
Files marked **new** are introduced by the cycle; existing files without a
listed responsibility remain unchanged.

```text
quick_pipeline/
├── ARCHITECTURE.md
├── CONVENTIONS.md                              # new: living engineering rules
├── DESIGN.md                                   # new: living CLI/log design contract
├── README.md                                   # feature flag, migration, limitation, operation
├── UX.md
├── analyze_translation_csvs.py
├── chunk_cache.py                              # existing read-only chunk-cache access
├── config.yaml                                 # math_protection configuration
├── db_manager.py                               # request persistence/transactions
├── docs/
│   ├── BILLING_LIMIT_HANDLING.md
│   └── superpowers/
│       └── specs/
│           └── 2026-07-17-pdf-translation-pipeline-design.md
├── domain_limits.py
├── domains.json
├── export_translations.py
├── main.py                                     # startup state and composition
├── math_protection.py                          # new: pure domain contract
├── math_protection_dryrun.py                   # new: read-only S2/S3 CLI
├── migrate_source_hash.py
├── migrate_translation_requests.py             # new: idempotent audit-table migration
├── models.py                                   # TranslationRequest mapping
├── operator_output.py                          # new: tokens and structured report formatting
├── pdf_ingester.py
├── preprocess_translations.py
├── preprocess_translations.yaml
├── pyproject.toml                              # Hypothesis development dependency/tooling
├── reapprove_rejected_chunks.py
├── source_gate.py                              # shared protected formula-only policy
├── specs/
│   └── 001-math-safe-translation/
│       ├── FILE_STRUCTURE.md                   # this per-cycle prediction
│       ├── PLAN.md                             # ordered implementation chunks
│       ├── PRD.md
│       └── SPEC.md
├── tests/
│   ├── fakes.py                                # new: exact provider fake/shared seams
│   ├── test_math_dryrun.py                     # new: S2/S3 and read-only constraints
│   ├── test_math_journey.py                    # new: F1–F4 production-composition journeys
│   ├── test_math_protection.py                 # new: examples/properties/invariants
│   ├── test_operator_output.py                 # new: stable safe records and theme fallback
│   ├── test_pipeline.py                        # retained regression suite
│   ├── test_source_math_gate.py                # new: formula-only/equation prose
│   └── test_translation_requests.py            # new: durability/atomicity/migration
├── translate_accounts.py
├── translate_batch.py                          # masked/plain provider wire adapter
├── translate_text.py
├── translation_postprocess.py
├── uv.lock
├── worker_approver.py                          # aligned prompt and deterministic gate
├── worker_extractor.py                         # reuse validation and durable preparation
└── worker_syncer.py                            # correlation/validation/restoration/disposition
```

## Code map

| Area | Source of truth | Direct consumers |
|---|---|---|
| Span and manifest behavior | `math_protection.py` | extractor, syncer, source gate, dry run |
| Request-time durable contract | `models.py`, `db_manager.py` | extractor, syncer, migration |
| Provider wire contract | `translate_batch.py` | extractor, syncer, provider fake |
| Operator semantic tokens | `operator_output.py` | main, workers, dry run |
| S1 composition | `main.py` | operator/systemd |
| S2/S3 composition | `math_protection_dryrun.py` | operator/final verification |
| Production behavior tests | focused `tests/test_*.py` modules | final pytest invocation |

No dashboard, local HTTP service, gate-only entry point, second parser, OCR
module, benchmark corpus, or live-provider canary file belongs in this cycle.
