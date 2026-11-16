# Investigation & Task Plan: Books Domains (T2), Code Upgrade (T1), Gate Rejections (T3)

Status: **PHASES 1–2 DONE, PROD WINDOW PENDING.** Phase 1 = read-only
investigation (no prod changes). Phase 2 = local code: domain/subfield
translation-context feature implemented + tested, `deploy.sh` parameterized,
T2 review table generated. Awaiting operator review of
`BOOK_DOMAIN_MAPPING_REVIEW.csv`, then the single prod window (T1 deploy +
T2 migration + config).

Date: 2026-11-15. Instance facts: see [PROD_INSTANCES.md](PROD_INSTANCES.md).

---

## T1 — Code upgrade of `ru_books_pipeline`

**Facts**

- Books runs `2aa2666` (deployed Nov 5); papers runs `7d33769` (Nov 13).
- Both `config.yaml`s are protected files; deploys restore them.
- `deploy.sh` hardcodes `DEPLOY_DIR=.../ru_papers_pipeline` — it cannot target
  the books instance as-is. Options: parameterize `deploy.sh` (code change,
  e.g. `DEPLOY_DIR` env override / `--dir` flag) or one-off scp+tar.
- Delta `2aa2666 → 7d33769` that matters for books:
  - `69370cb` — ru source-language gate hardening (Cyrillic enforcement in
    `source_script_ok`, Russian-only lingua allow-list, doc-level language
    quarantine at ingestion, postprocess `reject_foreign_language`).
  - `7d33769` — `scripts/remediate_english_russian_pipeline.py` (not needed for
    books: its quarantine breakdown shows 0 foreign-language docs, all 57
    quarantines are `no_text_layer`).
- **Behavioral consequence (measured):** under the new gate, ~93% of the
  books chunks the *old* gate approved are rejected — 205/278 sampled were
  CP1251 mojibake, 73/278 single-glyph math fragments (see T3). This is the
  intended fix, but it means after upgrade + re-run, most of the 10,818
  currently-approved books chunks will be un-approved, and the 384,845
  unevaluated chunks will mostly be rejected as math fragments.

**Plan (decided 2026-11-15)**

1. `deploy.sh` now takes `--dir <instance dir>` (papers stays the default).
   DONE in local code.
2. Deploy the **new tip** (7d33769 + the domain-context feature commit, see
   T2 below) to `ru_books_pipeline` — books gets the feature and papers keeps
   the flag off (config-gated, so papers behavior is unchanged even after it
   picks this revision up later).
3. Verify md5 of key files against the git blob (deploy.sh step 4).
4. Do **not** start the daemon until the T2 reorganization is done (one
   stop-the-world window beats interleaving ingest of `general/` with a
   moved tree).
5. Books `.venv` needs no new dependencies (the 2aa2666→tip delta touches no
   third-party imports; lingua remains optional).

---

## T2 — Book domain re-categorization + safe re-run

**Facts**

- Provider Excel: `Russian_Books_Master_162.xlsx` (162 books; columns ID,
  Discipline, Subfield, RU/EN titles, Authors, Year, Edition, Publisher, ISBN,
  Language; one sheet per discipline). `Discipline` values map 1:1 to the
  taxonomy domains: Mathematics 32, Physics 16, Chemistry 10, Materials 9,
  Computer 20, Earth_Environment 16, Mechanical 15, Electrical 16, Aerospace
  11, Energy 9, Interdisciplinary 8. (`Chemistry` maps to the
  `Chemical Sciences` taxonomy domain — a key that exists in `domains.json`
  but has no dir in the papers instance.)
- Prod: 149 PDFs in `books/general/` (+1 stray `check_report.xlsx` that should
  not sit in the input tree), 149 DB documents in `ru_books_db`, all with
  domain `general` (88 ACTIVE / 4 COMPLETED / 57 QUARANTINED).
- Fuzzy title match (local, heuristic — needs human review): see the review
  table below (80 auto / 34 check / 48 book-unmatched / 35 pdf-orphan, all
  with candidate suggestions).
- **The trap:** document identity is `rel_path`. Moving a PDF from
  `general/x.pdf` to `physics/x.pdf` makes the ingester see a *new* document:
  re-extraction, new chunks, re-translation of the 3,757 already-paid rows —
  i.e. data duplication and wasted spend. Moving files without migrating the
  DB is exactly what must not happen.

**New feature (implemented locally, part of this task):** when
`translate.include_domain_context: true`, every translation request carries a
`"context"` field with the document's domain and, when known, its subfield
(e.g. `Domain: Physics. Subfield: Quantum mechanics.`). Design:

- The field is **per-request payload data**, not part of the shared system
  prompt body — so the OpenAI Batch backend (one system prompt per 5000-line
  batch file spanning many documents) works unchanged; the Codex backend
  receives it the same way. The system prompt gains one opt-in sentence
  declaring the field data-not-instructions.
- `documents.subfield` / `chunks.subfield` (nullable) are new columns;
  `scripts/add_subfield_columns.py` adds them idempotently.
- New PDFs get their subfield from an optional `source.book_catalog` JSON
  file (rel_path → subfield); existing documents get theirs from the T2
  backfill below. Missing/invalid catalog fails startup loudly.
- Off by default in the repo config; the books prod config enables it.
  In-flight batch files are unaffected (field added per line at build time).
- Tests: `tests/test_domain_context.py` (24 tests); full suite 466 green.

**Review table (generated, needs operator sign-off):**
`BOOK_DOMAIN_MAPPING_REVIEW.csv` — one row per Excel book plus one row per
orphan PDF. Columns: Excel ID, discipline, subfield, titles, authors, year,
ISBN, target dir, matched PDF, score, DB doc id/status/quarantine,
`top_candidates` for the unresolved rows. Current state: 80 auto-matched
(≥0.85), 34 CHECK-MATCH (0.55–0.85), 48 books with no confident PDF (top
candidates listed), 35 PDFs with no confident Excel book (top candidates
listed). Known families to eyeball: Zorich Mathematical Analysis (two
editions + one numbered copy), Bakatin Ecology (two copies), Lectures on
Mathematical Logic (3 Excel parts vs 4 PDFs incl. `0021_`), `Control-Journal
No-14` (article, not a book?), `Pharmaceutical-Marketing` (no Excel book),
`Python-and-Machine-Learning` vs `Machine Learning` (CS-011).

**Operator review completed 2026-11-15.** All proposed matches accepted as
listed; 8 previously-empty orphan rows annotated: `0021_Lectures-on-
Mathematical-Logic...` = RU-MATH-006 part 2 (moves with the book, subfield
Logic and Foundations); 7 standalone books without an Excel row, each with
an operator-assigned discipline (`NO_MATCH <Discipline>`; `Biochemistry-
Laboratory-Manual` also carries subfield Biochemistry). The
`NO_MATCH Chemistry Biochemistry` → domain `Chemical Sciences` + subfield
`Biochemistry` interpretation was explicitly confirmed by the operator
2026-11-15 (shipped as-is in the window). Final machine-
readable mapping: `book_domain_mapping_final.json` — 122 moves (114 book
matches + part 2 + 7 standalone), 27 PDFs staying in `general/` (no
operator decision; candidate hints kept in the JSON). `book_catalog.json`
holds the 116 new rel_path → subfield entries for future ingests. The
review CSV's `quarantine_reason` column was corrected in the same pass
(the original generation had an off-by-one and carried the domain value).

**Final plan (all prod writes only after sign-off, one controlled window,
daemon stopped)**

1. **Mapping review**: operator edits the CSV (fix CHECK-MATCH / NO-PDF /
   orphan rows; decide each). Final mapping becomes the input JSON for the
   migration script.
2. **Deploy** (T1): `./deploy.sh --clean --dir
   /mnt/g/Translator/projects/abaspour_test/ru_books_pipeline` (new tip).
   Daemon still off.
3. **Schema**: on the books instance run
   `.venv/bin/python scripts/add_subfield_columns.py --dry-run` then without
   `--dry-run` (idempotent, additive only).
4. **Backup** (prod, in-DB): `CREATE TABLE documents_bak_domains_YYYYMMDD AS
   SELECT * FROM documents;` + same for `chunks` (relabeling touches both —
   precedent: the 16 `*_bak_*` tables from Nov 1).
5. **Move files + migrate DB in one controlled step** (script-driven from the
   verified mapping):
   - `mv` each PDF `books/general/<f>` → `books/<domain_dir>/<f>` (149 files,
     quarantined included — audit trail stays consistent).
   - One DB transaction: `UPDATE documents SET rel_path=..., domain=...,
     subfield=... WHERE id=...`; `UPDATE chunks SET domain=..., subfield=...
     WHERE document_id IN (...)`. Document ids stay stable → chunk cache
     files (`doc_{id}.chunks.jsonl`, keyed by id) remain valid, no
     re-ingestion, no re-translation, approved state preserved.
   - Unmatched/decided-skip PDFs: stay in `general/` (and `general` stays in
     `domain_dirs`) or get a manual domain — per the review decisions.
6. **Re-gate the 10,818 old-approved chunks** (new code, from cache texts):
   the daemon never re-evaluates `approved=true` rows, so without this step
   the T3-measured ~93% junk approvals would be paid for as translations and
   only caught by postprocess. Set `approved=false` (+ reason note in log)
   for chunks the new `source_gate` rejects. Separate transaction, after the
   step-4 backup. Expected outcome per the 300-sample: ~280/300 un-approved.
7. **Config** (protected file, manual edit on box): books `config.yaml` —
   `source.domain_dirs` becomes the 11 taxonomy dirs (papers conventions +
   `chemical_sciences: Chemical Sciences`), keep `general: general` if any
   PDFs remain; add `source.book_catalog: book_catalog.json` (generated from
   the same verified mapping, for future ingestions);
   `translate.include_domain_context: true`; `domain_clean_limits` stays `{}`.
8. **Remove the stray `check_report.xlsx` from the input tree** (ingester
   ignores non-PDFs, but it shouldn't sit in `books/`).
9. **Rebuild `dataset_metrics`** with `rebuild_dataset_metrics.py` (domain
   labels changed) and, if desired, rebuild the two CSVs from the DB
   (`export_translations.py`) so the export carries the real domains instead
   of `general`.
10. **Rollback**: restore PDFs to `general/`, restore DB from the backup
   tables, restore the old `config.yaml` (deploy tooling keeps
   `.prod-backup` copies; keep one manually before step 7). Everything
   reversible: no rows deleted, doc ids never change.

**What happens on re-run afterwards** (daemon started, first full loop)

- Ingester: all migrated rel_paths already in DB → no re-ingestion. New PDFs
  ingest normally under their domain, subfield from the catalog.
- Approver: evaluates the 384,845 never-evaluated chunks under the **new**
  gate — expect mass rejection of math fragments (correct, see T3).
- Extractor: the surviving approved PENDING chunks get translated **with**
  domain context (step 6 removed the junk approvals first).
- The 3,757 already-paid translated rows (2,559 clean): **kept, relabeled
  only** (operator decision 2026-11-15) — no re-translation, no re-filter.
  Their CSV domain is fixed by the step-9 rebuild.

---

## T3 — Source-gate rejection investigation

**Question:** are the large rejection ratios logical drops of genuinely
untranslatable chunks, or code abandoning useful chunks?

**Method (all read-only):** sampled rejected + approved chunks from both prod
DBs (papers: 2,500 rejected + 500 approved, stratified 500/100 per domain;
books: 2,000 + 300), pulled chunk texts from the prod chunk cache to this
machine, replayed the deterministic `source_gate` locally with (a) the exact
code revision that was running (papers `f87892d`, books `2aa2666`) and (b)
current code (`7d33769`), using the prod `preprocess_translations.yaml`
(identical to repo for both instances). Samples + per-chunk verdicts kept in
`/tmp/opencode/prod_investigation/` and `/tmp/opencode/gate_replay/`.

**Replay consistency (is the replay trustworthy?)**

| instance | DB-rejected sample | old-gate replay still rejects | new-gate replay still rejects |
|---|---|---|---|
| papers | 2,500 | 2,460 (98.4%) | 2,500 (100%) |
| books | 2,000 | 2,000 (100%) | 2,000 (100%) |

The 40 papers flips (1.6%) are chunks an *older* gate iteration (Oct 31 –
Nov 2 code) rejected that the Nov 3+ gate accepts; eyeballed: English chunks,
reference lists, journal mastheads, symbol noise — consistent with the
intended English-exclusion change, not lost Russian prose.

Approved controls: old-gate replay rejects 3/500 (papers), 0/300 (books) —
the gates that ran were internally consistent.

**Papers — 4,073,695 / 4,873,145 rejected (83.6%). Sampled breakdown:**

| Class | Share of 2,500 | Verdict |
|---|---|---|
| Math/symbol fragments (no prose; equation shards between sentences) | 65.3% | Correct drop — untranslatable by definition |
| `too_many_control_chars` (CMap-mangled byte garbage) | 9.6% | Correct drop |
| `digit_dominated` (UDK codes, ISBNs, tables of numbers) | 9.0% | Correct drop |
| `extraction_exploded` (one glyph per line, incl. chemical-structure figures) | 7.4% | Correct drop (no OCR in pipeline) |
| `reference_like` (bibliographies) | 1.8% | Correct drop |
| English prose (corpus contamination; 6,547 such docs now quarantined) | 1.3% | Correct drop under ru policy |
| CP1251 mojibake | 0.6% | Correct drop *as-is*; repairable (see below) |
| All other rules (emails, tables, markup, DOIs, …) | ~3% | Mostly correct |
| **Genuine Russian prose caught by a structural rule** | **≤2–3%** | See below |

The ≤2–3% prose tail, eyeballed at full text:
- chunks that *mix* real prose with figure-axis/table dumps (`table_like`),
- real prose whose PDF literally embeds HTML `<mark>` tags (`markup_like`;
  HTML-derived PDFs),
- prose immediately following author-bio/underscore blocks
  (`repeated_character_run`),
- `extraction_exploded` Cyrillic: all sampled cases were chemical-structure
  captions, not prose.
No case found of clean Russian prose rejected by the script rule
(`low_english_latin_signal`): 0/2,500.

**Why the ratio is so high (root causes, not a bug):**

1. Corpus: CyberLeninka physics/chemistry papers are equation-heavy; pysbd
   splitting leaves many symbol-only fragments between prose sentences.
   ~2.6M of the 4.07M rejected chunks are such fragments.
2. The corpus carried ~6.5K English-language documents (now quarantined by
   the Nov 13 remediation) whose chunks were correctly rejected by the ru gate.
3. A real extraction-quality fraction: CMap-mangled pages (`no_text_layer`
   6,820 docs at doc level; control-char garbage at chunk level) — no OCR in
   this pipeline, so they can never be recovered.

**Books — 150,387 / 546,050 rejected (27.5%).** Same shape: 85% math
fragments, 7.6% tiny mixed fragments, 3.9% digits, 2% tables, ~1% prose
false-positives. Nothing anomalous.

**The real quality problem is on the APPROVED side (books):** the *old* gate
(2aa2666) accepted Latin-looking text, so it approved CP1251 mojibake and
symbol fragments: 278/300 sampled approved chunks are junk (205 mojibake,
73 symbol fragments). So the books instance's 10,818 approved chunks and
3,757 already-paid translations are mostly junk; the new gate rejects them
correctly. CP1251 mojibake is recoverable in principle via the existing
`scripts/repair_cp1251_mojibake.py` (repairs cache text, requeues) — worth a
dry-run count in a follow-up phase before deciding.

**Verdict**

- The high rejection ratios are **logical, not a code bug**: dominated by
  untranslatable math fragments, extraction garbage, and (for papers) English
  contamination. Measured false-positive rate on genuine Russian prose:
  papers ≤2–3% (structural-rule edge cases), books ~1%.
- Candidate improvements (low yield, defer unless wanted): strip literal
  `<mark>` markup before gating; gate on the prose portion of mixed
  chunks; CP1251 repair pass on books caches before re-approval.
- Books also has 384,845 chunks never evaluated (daemon was last run
  `--poll-only` and exited before the approver drained) — the re-run after
  T1+T2 will evaluate them under the new gate.

**Decision (operator, 2026-11-15): accept + document.** No gate code
changes; the small edge cases (`<mark>` stripping, mixed-chunk gating,
mojibake repair dry-run) are deferred. The books re-run gets the practical
fixes for free: new gate on the never-evaluated chunks + step-6 re-gate of
the old approvals + domain-context prompting.

---

## Shared operational constraints (apply to all three tasks)

- One daemon per database; books and papers must never share a DB or a
  submitter.
- All prod writes: daemon stopped, backup taken, single controlled window,
  rollback plan executed-or-documented.
- No deletion of rows/files in any of this: `documents`/`chunks` keep history,
  chunk cache and batch files are permanent; CSVs are rebuildable from the DB.
- Commit per phase; docs committed before any prod action.

## Phase log

| Phase | Content | State |
|---|---|---|
| 1 | Read-only investigation of all three tasks; samples pulled, gate replays, this doc | done (committed) |
| 2 | Domain/subfield translation-context feature (`translate.include_domain_context`, `source.book_catalog`, `subfield` columns, `scripts/add_subfield_columns.py`, 24 tests, 466-suite green); `deploy.sh --dir`; review table `BOOK_DOMAIN_MAPPING_REVIEW.csv` | done (committed) |
| 3 | Operator review of `BOOK_DOMAIN_MAPPING_REVIEW.csv` (8 orphan PDFs annotated: 1 tied to RU-MATH-006 part 2, 7 standalone with discipline); final mapping `book_domain_mapping_final.json` = 122 moves / 27 stay-in-general + `book_catalog.json` (116 subfields); review CSV's `quarantine_reason` column fixed (earlier off-by-one carried the domain value) | done (committed) |
| 4 | Prod window: T1 deploy (new tip, books) + T2 steps 3–9 (schema, backup, move+migrate, re-gate approvals, config, xlsx removal, metrics rebuild). Executed 2026-11-15 14:59–15:19, see record below | done |
| 5 | Daemon start, first-loop watch, CSV export rebuild, doc updates (PROD_INSTANCES.md state). Daemon up since 15:16, first loop clean (no re-ingestion, gate draining backlog) | done |
| 6 | Second pass: operator confirmed all 27 top-hint candidates → 27 more moves (149/149 categorized, `general/` empty), catalog 143, fresh backups, CSVs + metrics rebuilt (0 `general` rows left). Daemon stopped per operator | done |
| 7 | Read-only review of the first full translation run (2026-11-16, operator-run): 7 new batches all COMPLETED, backlog 100% evaluated, DONE 14,080 / FAILED 30, quality sampled, domain-context verified 9,633/9,633. Docs updated; `dataset_metrics` rebuild + 30-FAILED reset deferred to next write window | done |

## Window execution record (2026-11-15, books instance)

Pre-flight: no daemon running; 149 docs / 546,050 chunks; approved =
7,061 PENDING + 3,757 DONE (the "10,818" in step 6 is that total); books
input tree = `books/general/` with 149 PDFs.

1. **Window tooling committed** (`f364cff`): `migrate_books_domains.py`
   (mapping-driven, dry-run default, refuses on state drift, one DB
   transaction) and `regate_approved_chunks.py` (mirror of
   `reapprove_rejected_chunks.py`; worker-mirroring gate config:
   `source_language` + `math_protection` from the translate config). Both
   verified against sqlite fixtures (22 checks) before any prod write.
2. **Deployed `f364cff`** via `deploy.sh --clean --dir …ru_books_pipeline`
   (md5-verified). Schema: `add_subfield_columns.py` added
   `documents.subfield` + `chunks.subfield` (nullable VARCHAR).
3. **Backups**: `backups/20261115/` on box holds `config.yaml`, both CSVs,
   the stray xlsx; DB tables `documents_bak_domains_20261115` (149) and
   `chunks_bak_domains_20261115` (546,050) — counts verified.
4. **Migrated**: 122 moves into 11 dirs (Mathematics 31, CS 16, Physics 15,
   Electrical 14, Earth 12, Chemistry 10, Aerospace 6, Interdisciplinary 5,
   Mechanical 5, Energy 4, Materials 4) + 27 stayed in `general/`. Post-check
   (independent query): 0 doc/chunk domain mismatches, 116 docs + all their
   chunks carry subfield, file tree counts match the mapping.
5. **Re-gated** the 7,061 old-approved PENDING chunks (DONE rows untouched,
   keep decision): 5,694 rejected — 5,692 `low_english_latin_signal`
   (mojibake/Latin fragments, no Cyrillic signal) + 2 `non_english_language`;
   1,367 genuine Russian prose stay approved. Applied in one transaction.
6. **Config** (targeted comment-preserving edit, anchors asserted):
   `source.domain_dirs` now 12 entries (11 taxonomy + `general`),
   `source.book_catalog: docs/book_catalog.json`,
   `translate.include_domain_context: true`. Stray
   `books/general/check_report.xlsx` moved to `backups/20261115/` (moved,
   not deleted — no-delete constraint).
7. **CSVs + metrics**: raw `final_translations.csv` rebuilt from the DB
   (now 5 domains; Mathematics 2,734 of 3,757), clean CSV re-domained by
   stable-id join (2,559 rows, 0 id misses). `rebuild_dataset_metrics.py`
   initially **failed on a real in-tree bug**: `export_translations.py`
   emits `source_sha256` (since 283cffa) but the metrics script validated
   the old 4-column header — so the metrics rebuild was broken on both
   instances since that commit. Fixed (`6186bbe`, 466 green), redeployed,
   rebuild APPLIED (exported 3,757 / clean 2,559).
8. **Daemon started 15:16** (FULL MODE, `nohup .venv/bin/python main.py >
   daemon_20261115.log`). First loop: book catalog loaded (116 entries),
   12 domain dirs recognized, **0 re-ingestion** (docs still 149), approver
   draining the 384,845 never-evaluated chunks at 5,000/cycle — mostly
   source-gate rejects (cycle 2 approved 19 real chunks), 0 errors. Extractor
   holding at 1,3xx approved (< batch limit) — no spend yet by design.
   12 ACTIVE docs became COMPLETED at startup: their last PENDING chunks were
   all rejected by the re-gate (fully terminal; syncer behavior, expected).
   Doc statuses now 76 ACTIVE / 16 COMPLETED / 57 QUARANTINED.

Rollback (not needed — window clean): restore files to `general/` (reverse
the 122 moves), restore `documents`/`chunks` from the `*_bak_domains_20261115`
tables, restore `backups/20261115/config.yaml`, restore the two CSVs, stop
the daemon. No rows or files were deleted anywhere in the window.

## Second-pass record (2026-11-15, books) — 27 stay-in-general confirmed

Operator confirmed the top candidate for all 27 remaining `general/` PDFs
and stopped the daemon (~15:40, before this pass). Second controlled pass
(15:41–15:59):

1. **Mapping regenerated**: every `stay_in_general` entry became a move to
   its top hint's domain (subfield from the provider Excel `All_Books`
   sheet). `book_domain_mapping_final.json` is now the complete 149-move /
   0-stay record; the incremental input actually applied was
   `book_domain_mapping_pass2.json` (27 moves) — the migrate script
   correctly refused the 149-row file because 122 rows were already at
   their new state (drift guard doing its job). `book_catalog.json` grew
   116 → 143. One tie (doc 138 `Python-and-Machine-Learning`, 0.35
   CS-020/CS-011) resolved to CS-011 Machine Learning — as listed in the
   review table; the raw hint string had CS-020 first.
2. **Deployed `c493708`** (mapping + catalog), fresh backups
   (`documents_bak_domains2_20261115` / `chunks_bak_domains2_20261115`,
   state had changed during the first window).
3. **Migrated 27 PDFs** into 9 dirs (Math 5, CS 4, MatSci 4, Mech 4,
   Electrical 3, Earth 3, Aerospace 2, Energy 1, Interdisciplinary 1).
   `books/general/` is now empty; `general: general` stays in
   `domain_dirs` for future drops. Post-check: 0 doc/chunk domain
   mismatches, 143 docs + all their chunks carry subfield.
4. **CSVs + metrics rebuilt**: raw export now 4 domains (Mathematics 2,941
   — absorbed the old 207 general rows; Aerospace 404; Electrical 350;
   Interdisciplinary 62), clean 2,559 rows (0 id misses), metrics APPLIED.
   No row has the `general` domain anywhere anymore.

Daemon left **stopped** (operator control). Rollback for this pass: reverse
the 27 moves, restore from the `*_bak_domains2_20261115` tables.

## First full run review (2026-11-16, books) — read-only

Operator restarted the daemon (~12:00, in a terminal — no log file was
written for this run). It finished the approver backlog, submitted and
completed 7 batches (12:00–19:28), rebuilt the CSVs (19:34); operator
stopped it afterwards. Verified read-only at ~19:40:

**State.** Chunks: PENDING 531,940 / DONE 14,080 / FAILED 30 (546,050
total). `approved=NULL` is **0** — the entire backlog is evaluated.
Approved-true: 16 PENDING residual + 14,080 DONE + 30 FAILED. Docs:
11 ACTIVE / 81 COMPLETED / 57 QUARANTINED. Requests: 12,904 accepted ·
1,725 `provider_error` (`provider_output_invalid`: 1,549 from the Nov 8
batch, all recovered by retry; 176 from Nov 16, incl. the 120 attempts of
the 30 chunks that exhausted their 4 retries) · 5,000 `abandoned` (verified:
created Nov 8 09:33–09:52, no batch — orphaned PREPARED requests from the
killed Nov 8 run, marked abandoned by startup recovery
`reset_submitting_chunks`) · 4 `rejected` (`placeholder_missing`).

**Output.** Batches 2–8 delivered 9,453 new DONE (2: 4,973 · 3: 4,458 ·
4: 10 · 5: 7 · 6: 1 · 7: 3 · 8: 1 — 4–8 were retry/straggler batches) plus
870 dedup-reuse DONE (batch_id NULL). Quality, 400-row random sample of the
9,453: echo 1.0% · low-Arabic-script 2.8% · Latin-heavy 0.5% ·
suspiciously short 1.0%. 12 hand-read samples: fluent publication-quality
Persian, correct terminology, math spans / `_emphasis_` / `<mark>` markup
preserved. **Domain context verified end-to-end**: 9,633/9,633 request
lines in the 7 batch files carry the `context` field, e.g.
`'Domain: Physics. Subfield: Fluid Dynamics.'` (an earlier check that
looked for the field at the body level was a false alarm — it lives inside
the user-message JSON).

**CSVs/metrics.** `final_translations.csv` 14,080 rows (Math 4,839 · CS
1,800 · Physics 1,695 · Energy 1,328 · Electrical 1,015 · Chemical 885 ·
Earth 781 · Aerospace 770 · Mechanical 641 · Materials 241 · Interdisciplinary
85) · clean 10,976 rows. `dataset_metrics` table is **stale** (Nov 15
numbers) — rebuild in next write window.

**Findings / follow-ups (none blocking):**
1. 30 FAILED chunks (`provider_output_invalid`, attempts exhausted at 4) —
   not auto-retried; a one-off reset to PENDING in a write window should
   recover most (failures are math-contract validation, largely stochastic).
2. 16 residual approved-true PENDING rows — next run submits them.
3. `fails_report: translate_fails.jsonl` config key is dead — no code writes
   that file; failure reasons are in `translation_requests` (adequate).
4. 5,000 `abandoned` requests from Nov 8 pre-date the current run; harmless
   (verified: created Nov 8 09:33–09:52, no batch — orphans of the killed
   Nov 8 run, abandoned by startup recovery).

## Papers instance review (2026-11-16) — read-only

Same read-only review as books, applied to `ru_papers_pipeline`
(`/mnt/g/Translator/projects/abaspour_test/ru_papers_pipeline`, `ru_papers_db`).
Nothing modified on the box.

**Status.** Daemon stopped. No daemon log for today (no `.log` file in the
instance dir). Forensics: operator edited `config.yaml` at 18:54:23 and
started the daemon at 18:54:34 (all pipeline modules compiled to
`__pycache__` 18:54:34–51). The run was brief: syncer completed 323 more
docs (ACTIVE 42,858→42,535, COMPLETED 9,889→10,212 vs the Nov 15 snapshot),
no approvals possible (approved NULL already 0), **no batches submitted**
(the only residual approved pool — 597,662 chunks — is 100% Physics, which
is cap-blocked: clean 109,889 > 100,000 cap). Stopped before ~19:20. `uv`
touched `pyproject.toml`/`uv.lock` at 19:17. No backup of the pre-18:54
config exists (deploy archive from Nov 13 was cleaned); caps confirmed
unchanged (100k all 5 domains), the rest of the edit is unknown. A read-only
`scripts/watch_pipeline.py` (books venv → books DB) runs since ~16:07
(pid 687018) — it is purely SELECT-based, not involved in any change.

**Stats.** Chunks: PENDING 4,671,357 · DONE 201,268 · FAILED 520
(4,873,145). Approved: NULL 0 (fully evaluated) · true 799,450
(597,662 PENDING all Physics + 201,268 DONE + 520 FAILED) · false 4,073,695.
Docs: 42,535 ACTIVE / 10,212 COMPLETED / 13,395 QUARANTINED (66,142).
Batches: 54 COMPLETED, last Nov 3 10:14. Requests: 475,000 `abandoned`
(orphaned PREPARED, startup recovery across killed runs) · 4,206
`provider_error` (`provider_output_invalid`) · 9 `rejected`
(`placeholder_altered` 3 · `placeholder_missing` 4 · `target_tex_invented` 2).
Code re-verified by md5: still `7d33769` (`main.py`, `worker_approver.py`
match) — no domain-context feature, no metrics header fix.

**Output.** CSVs (Nov 3, verified in sync with `dataset_metrics`): raw
201,268 rows (Physics 150,019 · Mathematics 22,542 · Electrical 22,019 ·
Earth 4,331 · Chemical 2,357) · clean 149,631 rows (Physics 109,889 ·
Electrical 17,304 · Mathematics 17,012 · Earth 3,587 · Chemical 1,839).
Quality, 400-row sample: prose chunks (source ≥ 300 chars) 0% echo / 1.0%
low-Arabic / 0.5% Latin-heavy / 0% too-short, hand-read samples fluent;
short-fragment rows carry most flags (UDC codes, labels, broken
extraction — pre-Nov-13 gate vintage). 520 FAILED =
`provider_output_invalid`, attempts exhausted, not auto-retried.

**State of play.** Papers is **paused, not exhausted**: every non-Physics
domain is fully translated; the 597,662-chunk Physics backlog sits approved
but cap-blocked. Resuming requires an operator decision: raise/remove the
Physics clean cap (write window), optionally after deploying `>=6186bbe`
(latent metrics-header bug: the on-box raw CSV already has the 5-column
header the old rebuild script rejects) and the domain-context feature.
The 520 FAILED can be reset to PENDING in the same window.
