# Documentation index

Start with the root [README](../README.md) for setup, configuration, and the
end-to-end pipeline overview. The documents below cover focused design and
operations topics.

## Operations

- [Production instances: hrms-wsl](PROD_INSTANCES.md): the six prod
  instances (`ru_papers_pipeline`, `ru_books_pipeline`, `zh_papers_pipeline`,
  `fr_papers_pipeline`, `zh_books_pipeline`, `fr_books_pipeline`) — paths,
  databases, running code revisions, config highlights, and state snapshots.
- [French (`fr→fa`) source support](FRENCH_SUPPORT.md): readiness audit, the
  `fr` code changes, the HAL corpus → taxonomy mapping
  ([fr_domain_mapping.json](fr_domain_mapping.json)), and validation.
- [Prod tasks: books domains, code upgrade, gate rejections](PROD_TASKS_INVESTIGATION.md):
  investigation + plan for the three Nov 15 tasks, with the phase log.
  Working review artifact: [BOOK_DOMAIN_MAPPING_REVIEW.csv](BOOK_DOMAIN_MAPPING_REVIEW.csv).
- [OpenAI Codex CLI translation option](CODEX_TRANSLATION_OPTION.md):
  per-chunk translation using Codex CLI, GPT-6 Luna, effort levels, proxy routing,
  and canary runs.
- [Ingestion and monitoring runbook](RUNBOOK_INGESTION_AND_MONITORING.md):
  ingestion failure handling, monitoring commands, and the C0 control-character
  incident.
- [Production approval investigation runbook](PROD_APPROVAL_INVESTIGATION_RUNBOOK.md):
  read-only investigation of approval rates and rejected chunks.
- [Billing limit handling](BILLING_LIMIT_HANDLING.md): handling provider billing
  limits and account availability.
- [Source gate and preprocessing configuration](SOURCE_GATE_AND_PREPROCESS_CONFIG.md):
  source-gate behavior and shared filter configuration.

## Data and ingestion investigations

- [Dataset catalog](DATASET_CATALOG.md): catalog structure and dataset metadata.
- [Russian ingestion investigation](RUSSIAN_INGESTION_INVESTIGATION.md): findings
  from Russian-language PDF ingestion.
- [Russian E2E canary evaluation](RUSSIAN_E2E_CANARY_EVALUATION.md): results and
  interpretation of the Russian end-to-end canary.
- [OCR versus digital extraction, 3 documents (Dec 19, 2026)](EXPERIMENT_OCR_VS_DIGITAL_2026-12-19.md):
  method, the shared cleaner, the judged arm comparison, and the 13-finding
  pass over both arms.
- [OCR versus digital extraction, 30 documents (Dec 19, 2026)](EXPERIMENT_OCR_VS_DIGITAL_30DOCS_2026-12-19.md):
  the larger run that supersedes the 3-document aggregate — OCR wins on raw
  text (28/30) and stops winning after cleaning (18/30, p = 0.36), reversing
  to digital once the reporting-only `too_long_multi_topic` detector is
  excluded.
- [Roadmap, `zh_papers` quality follow-ups (Dec 19, 2026)](ROADMAP_ZH_PAPERS_QUALITY_2026-12-19.md):
  the order for narrowing `source_gate`, normalizing at ingestion, adding an
  OCR risk mode, merging, and rolling cleaners onto instances, with the
  measurement protocol each phase must meet.
- [Ingestion normalization canary (Dec 20, 2026)](CANARY_ZH_PAPERS_NORMALIZE_2026-12-20.md):
  phase 1 measured on ten prod papers — three-arm exposure before and after
  dropping page furniture, the two splitter fixes, idempotency and literal
  invariance on 150 real PDFs, and what the phase leaves to Phase 2.
- [Narrow gate rules, phase 2 (Dec 20, 2026)](GATE_RULES_ZH_PAPERS_2026-12-20.md):
  the six chunk shapes now rejected before translation, each with its own
  config block, commit and judged sample — flags, character share, precision
  with Wilson intervals, the gate pass on the cleaned 30-document arm, why
  exposure does not move, and `reference_list` measured and left alone.
  Tooling: [`scripts/measure_gate_rules.py`](../scripts/measure_gate_rules.py).
- [Phase-4 rollout on three instances (Dec 20–22, 2026)](ROLLOUT_ZH_PAPERS_2026-12-20.md):
  the backup/swap/promote procedure, the three staged backfill rounds with their
  before/after audits, the gateway rename and its quarantine, the measured
  throughput, and the append-dedup bug found mid-rollout.
- [Instance inventory and Phase-4 state (Dec 19, 2026)](INSTANCES_2026-12-19.md):
  the read-only inventory the rollout was planned against, a 2026-12-22
  re-snapshot after the rounds, and the configs a repo change does not reach.
- [`fr_books` round 1 close-out (Dec 22, 2026)](CLOSEOUT_FR_BOOKS_2026-12-22.md):
  the first French-books round (27,222 approved, 189 formula-fragment failures),
  what the 15% export rejection actually is, and the whole-file regeneration that
  removed 311 cross-cycle duplicate rows — with the before/after 17-detector
  audit, deterministic regeneration proof, and rollback.

## Design records

- [Architecture](../ARCHITECTURE.md): system boundaries and technical contracts.
- [Design](../DESIGN.md), [UX](../UX.md), and [Conventions](../CONVENTIONS.md):
  project-level product and implementation guidance.
- [Superpowers reference](superpowers/reference/README.md): design and plan
  records for the catalog work.

## Reviews

Code review and readiness reports are historical snapshots. Their findings may
have been addressed by later changes; check the current source and git history
before treating a finding as still applicable.

- [Data quality review, `zh_papers` cleaned translations (Dec 16, 2026)](QUALITY_REVIEW_ZH_PAPERS_2026-12-16.md):
  the 13 reported dataset defects with per-issue counts over the 26,428-row
  export, their root causes (including `PERSIAN_CHAR_MAP` for the lost Persian
  hamza), why each one survives the gate and approval stages, the measured
  false-positive rate of every detector, and the regenerations of the served
  file that followed (hamza map, paragraph reflow, and the page-furniture,
  caption, thin-source and table-only drops), plus the source-side rules that
  were measured and deliberately not shipped.
  Tooling:
  [`scripts/audit_translation_quality.py`](../scripts/audit_translation_quality.py)
  reproduces the counts and can run an LLM judge over candidate rows;
  [`scripts/measure_detector_precision.py`](../scripts/measure_detector_precision.py)
  samples each detector's flags and reports precision with confidence intervals;
  [`scripts/repair_persian_hamza.py`](../scripts/repair_persian_hamza.py) plans a
  hamza repair for a file whose raw source is gone.
- [French support review, round 2 (Dec 11, 2026)](CODE_REVIEW_FRENCH_SUPPORT_2026-12-11_ROUND_2.md):
  PASS — all Round-1 findings verified fixed, no blocking finding.
- [French support review (Dec 11, 2026)](CODE_REVIEW_FRENCH_SUPPORT_2026-12-11.md):
  Round-1 findings (one High, two Medium, three Low) with resolutions.
- [OCR recovery review, round 3 (Nov 24, 2026)](CODE_REVIEW_OCR_2026-11-24_ROUND_3.md):
  latest P1 fix independently verified; PASS with 550 repository tests passing.
- [OCR recovery review, round 2 (Nov 24, 2026)](CODE_REVIEW_OCR_2026-11-24_ROUND_2.md):
  fix verification and four remaining or newly introduced defects.
- [OCR ingestion and recovery review (Nov 24, 2026)](CODE_REVIEW_OCR_2026-11-24.md):
  four confirmed findings, reproductions, and fix acceptance criteria.
- [Recent changes review (Nov 2, 2026)](CODE_REVIEW_RECENT_CHANGES_2026-11-02.md)
- [Recent changes review, round 2 (Nov 3, 2026)](CODE_REVIEW_RECENT_CHANGES_2026-11-03_ROUND_2.md)
- [Russian multi-language review](CODE_REVIEW_RU_MULTI_LANGUAGE.md)
- [Russian multi-language review, round 2](CODE_REVIEW_RU_MULTI_LANGUAGE_R2.md)
- [Russian readiness review (Oct 24, 2026)](CODE_REVIEW_RU_READINESS_2026-10-24.md)

## Specs and plans

The [Superpowers specs](superpowers/specs/) and [plans](superpowers/plans/)
contain dated design records. Use them as historical context; the current code
and configuration define runtime behavior.
