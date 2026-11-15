# Investigation & Task Plan: Books Domains (T2), Code Upgrade (T1), Gate Rejections (T3)

Status: **INVESTIGATION COMPLETE — NO PROD CHANGES MADE** (all prod access was
read-only: file reads, `md5sum`, `ps`, `SELECT`s). Awaiting operator
confirmation on the open questions before any implementation.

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

**Plan (proposed)**

1. Parameterize `deploy.sh` (no behavior change for papers target).
2. Deploy `7d33769` (or the agreed revision) to `ru_books_pipeline`.
3. Verify md5 of key files against the git blob (same as deploy.sh step 4).
4. Do **not** start the daemon until T2 reorganization is done (one stop of the
   world beats interleaving ingest of `general/` with a moved tree).

**Open question**

- Target revision: `7d33769` (parity with papers) — assumed unless told
  otherwise.

---

## T2 — Book domain re-categorization + safe re-run

**Facts**

- Provider Excel: `Russian_Books_Master_162.xlsx` (162 books; columns ID,
  Discipline, Subfield, RU/EN titles, Authors, Year, Edition, Publisher, ISBN,
  Language; one sheet per domain). `Discipline` values are exactly the 10
  taxonomy domains: Mathematics 32, Physics 16, Chemistry 10, Materials 9,
  Computer 20, Earth_Environment 16, Mechanical 15, Electrical 16, Aerospace
  11, Energy 9, Interdisciplinary 8.
- Prod: 149 PDFs in `books/general/` (+1 stray `check_report.xlsx` that should
  not sit in the input tree), 149 DB documents in `ru_books_db`, all with
  domain `general` (88 ACTIVE / 4 COMPLETED / 57 QUARANTINED).
- Fuzzy title match (word overlap, local, heuristic — needs human review):
  132 plausible matches, ~17 PDFs and ~30 Excel rows unmatched/ambiguous
  (incl. the 2 known `duplicate_sha256` quarantine docs and `Ecology` dup).
  Raw match table: generated locally, to be packaged as a review sheet.
- **The trap:** document identity is `rel_path`. Moving a PDF from
  `general/x.pdf` to `physics/x.pdf` makes the ingester see a *new* document:
  re-extraction, new chunks, re-translation of the 3,757 already-paid rows —
  i.e. data duplication and wasted spend. Moving files without migrating the
  DB is exactly what must not happen.

**Proposed safe design (all prod writes only after sign-off, all in one
controlled window, daemon stopped)**

1. **Review table** (this machine): Excel ID ↔ PDF file ↔ DB doc id ↔ status
   ↔ target domain. Operator verifies every row. Unmatched items decided
   explicitly (skip / manual domain / ask provider).
2. **Backup** (prod, in-DB): `CREATE TABLE documents_bak_domains_YYYYMMDD AS
   SELECT * FROM documents;` (+ chunks if relabeling touches it — precedent:
   the 16 `*_bak_*` tables from Nov 1).
3. **Move files + migrate DB in one controlled step**:
   - `mv` each PDF `books/general/<f>` → `books/<domain_dir>/<f>` (149 files).
   - One DB transaction: `UPDATE documents SET rel_path = 'physics/0018_....pdf'
     WHERE id = ...` for every moved file; `UPDATE documents SET domain =
     'Physics' ...` and `UPDATE chunks SET domain = ... WHERE document_id IN
     (...)`. Document ids stay stable → chunk cache files
     (`doc_{id}.chunks.jsonl`, keyed by id) remain valid, no re-ingestion, no
     re-translation, approved state preserved.
   - Quarantined docs: moved + relabeled too (audit trail stays consistent).
4. **Config**: extend books `config.yaml` `source.domain_dirs` from
   `{general: general}` to the 10 taxonomy dirs (names matching papers
   instance conventions), `domain_clean_limits` stays `{}` unless caps are
   wanted.
5. **Remove the stray `check_report.xlsx` from the input tree** (ingester
   ignores non-PDFs, but it shouldn't sit in `books/`).
6. **Rebuild `dataset_metrics`** with `rebuild_dataset_metrics.py` (domain
   labels changed) and, if desired, rebuild the two CSVs from the DB
   (`export_translations.py`) so the export carries the real domains instead
   of `general`.
7. **Rollback**: restore PDFs to `general/`, restore DB from the backup table,
   restore old `config.yaml` (a `.prod-backup` copy is made by deploy tooling /
   kept manually). Everything reversible because no rows are deleted and doc
   ids never change.

**What happens on re-run afterwards**

- Ingester: all 149 rel_paths already in DB → no re-ingestion. New PDFs (if
  any of the unmatched Excel books arrive) ingest normally under their domain.
- Approver: re-gates the 384,845 unevaluated chunks with the **new** gate
  (T1) — expect mass rejection of math fragments (correct).
- The 10,818 approved chunks: remain approved unless re-gated; most are junk
  (T3). Decision needed: un-approve-and-re-gate them, or let them drain.

**Open questions**

- Confirm migration approach (move + DB migrate, ids stable) vs. relabel-DB-only
  with files staying in `general/` (then `domain_dirs` cannot express 10
  domains in one dir — not viable without code change; not recommended).
- The 3,757 already-translated rows (2,559 clean): keep as-is (they carry
  domain `general` in the CSVs until rebuilt) or re-filter after relabel?
- Unmatched Excel books (~13–30 depending on review): skip for now?
- Domain caps for books: none (current) — keep?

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

**Open questions**

- Confirm focus: the "large ratio" complaint is about the papers instance
  (83.6%) — assumed.
- Accept the verdict as-is (document & move on), or fund the small
  improvements (`<mark>` stripping, mojibake repair dry-run) as part of T2's
  re-run?

---

## Shared operational constraints (apply to all three tasks)

- One daemon per database; books and papers must never share a DB or a
  submitter.
- All prod writes: daemon stopped, backup taken, single controlled window,
  rollback plan executed-or-documented.
- No deletion of rows/files in any of this: `documents`/`chunks` keep history,
  chunk cache and batch files are permanent; CSVs are rebuildable from the DB.
- Commit per phase; docs committed before any prod action.
