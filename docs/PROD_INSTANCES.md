# Production Instances: hrms-wsl

Reference document for the `quick_pipeline` instances on the production host
(two Russian pipelines plus the Chinese papers, French papers, Chinese books,
and French books ones). This is the single source of truth for *where each
instance lives and what state it is in*; the root [README](../README.md)
describes how the pipeline itself works.

Each section carries its own verification date. §6 (`zh_books_pipeline`) was
added 2026-12-13 and §7 (`fr_books_pipeline`) 2026-12-21; the earlier state
snapshots are kept as dated records.

**Last verified:** 2026-11-16 ~19:50 (host local time), via read-only SSH
inspection + read-only PostgreSQL queries. Books state reflects the
T1+T2 prod window (Nov 15) plus the first full translation run
(Nov 16 12:00–19:34), documented in
[PROD_TASKS_INVESTIGATION.md](PROD_TASKS_INVESTIGATION.md). Papers state was
re-verified read-only today as well. Both daemons are stopped (books by
operator choice after the Nov 16 run; papers after a brief operator start at
18:54 today).

> [!IMPORTANT]
> The `config.yaml` on each prod instance is a **protected file**: `deploy.sh`
> backs it up and restores it on every deploy, so prod edits survive. The
> repo's committed `config.yaml` is a dev-side copy and does **not** match
> either prod copy. Always read the live file on the box before reasoning
> about prod behavior.

---

## 1. Production Host

| | |
|---|---|
| Hostname | `DESKTOP-8GG6M06` (WSL) |
| Access | `ssh -p 2257 hrms@hrms-wsl` (port `2256` is abandoned; see §5 operational notes) |
| PostgreSQL | single local server, `localhost:5432`, user `pguser` — one database **per instance** |
| Drop dir | `/mnt/g/Translator/projects/abaspour_test/` (scp target, keeps deploy archives) |
| Deploy | `./deploy.sh` from this repo: `git archive HEAD` → scp → `tar -xzf` with `--strip-components=1` into the instance dir → md5-verify `main.py`. `config.yaml` is never clobbered. |

Deploy archives in the drop dir name their commit:
`quick_pipeline-<commit>[_<ns>[_<pid>]].tar.gz`. Archives are removed after
each deploy (`--clean`); last deployed: `quick_pipeline-0d5cde0_*` (Nov 25
2026, `feat/ocr-ingest` OCR rollout + Picture-block fix → books instance;
before that `quick_pipeline-c493708_*`, Nov 15 second pass).

Code revisions pinned by md5-comparing remote files against git blobs:

| Instance | Running code | Verified files |
|---|---|---|
| ru_papers_pipeline | `7d33769` (Nov 13 2026 deploy) | `preprocess_translations.py`, `source_gate.py`, `pdf_ingester.py`, `worker_approver.py`, `translate_batch.py` all match `7d33769` |
| ru_books_pipeline | `feat/ocr-ingest` @ `0d5cde0` (Nov 25 2026 OCR rollout re-deploy) | `main.py` md5-verified by `deploy.sh` on every deploy; supersedes `c493708` (Nov 15 second pass); adds the OCR fallback + quality gate (`69cb20b`) and the Picture-block client fix (`0d5cde0`). **Predates the `<mark>`/`~~` unwrap (`c6543cc`)**: until it is redeployed from `main`, `markup_like` keeps rejecting highlighted prose the backend emitted |
| zh_papers_pipeline | `feat/chinese-support` @ `fd29313` (Dec 1 2026) | deployed with `./deploy.sh`; that commit is merged into `main` (ancestor of `6247d2a`) |
| fr_papers_pipeline | `feat/french-support` @ `3237333` (Dec 11 2026; Round-1 fixes, Round-2 PASS); branch merged into `main` 2026-12-19 (`279d49a`) | `main.py` md5-verified by `deploy.sh` |
| zh_books_pipeline | `feat/zh-books-ingestion` @ `6001a9c` (Dec 15 2026; merged into `main` 2026-12-19 at `279d49a`) | deployed with `./deploy.sh --clean` (main.py md5-verified); adds the opt-in `source.repeated_glyph_cleanup` and the stale-`SUBMITTING` sweep, both now in `main` |
| fr_books_pipeline | `main` @ `cdc9274` (Dec 20 2026, `git archive` tree extracted 16:22) | md5-verified on 2026-12-21 against `cdc9274` for `main.py`, `pdf_ingester.py`, `ocr_risk.py`, `preprocess_translations.py`, `source_gate.py`, `normal_translator.py`, `db_manager.py`; carries the phase-4 cleaners, `source.normalize`, `normal.extra_body`, and the `SUBMITTING` sweep |

---

## 2. Instance 1 — `ru_papers_pipeline` (Russian papers, ru→fa)

| | |
|---|---|
| Path | `/mnt/g/Translator/projects/abaspour_test/ru_papers_pipeline` |
| Database | `ru_papers_db` |
| Corpus | CyberLeninka Russian academic papers |
| Input root | `./pdfs/` (relative dirs mapped in `config.yaml`) |
| Domain dirs | `mathematics`, `physics`, `chemical-sciences`, `earth-and-related-environmental-sciences`, `electrical-electronic-information-engineering` |
| `.env` vars | `POSTGRES_URL`, `OPENAI_API_KEY_1`, `OPENAI_API_KEY_2` |
| Prod-only file | `prod_state.py` — read-only report of domain label state + backup tables |

### Config highlights (live `config.yaml`, edited Nov 13 19:12)

- `source_language: ru`, `target_language: fa`, model `gpt-4o-mini`
- `extractor: plain` + `extraction_fallback` → `pymupdf4llm`
- `min_doc_cyrillic_ratio: 0.15` (document-level language quarantine)
- `api_key_envs: [OPENAI_API_KEY_1, OPENAI_API_KEY_2]`, `disabled_keys: [OPENAI_API_KEY_1]` (KEY_1 polls in-flight only, no new submits)
- `domain_clean_limits`: 100,000 cleaned rows per domain (all 5 domains)
- approval: `llm.enabled: false`, `source_gate.enabled: true`
- `math_protection.enabled: true`
- 54 submitted batch files, 59,295 chunk-cache files

### State snapshot (2026-11-16, re-verified read-only)

```
documents : ACTIVE 42,535 | COMPLETED 10,212 | QUARANTINED 13,395   (total 66,142)
chunks    : PENDING 4,671,357 | DONE 201,268 | FAILED 520          (total 4,873,145)
approved  : true 799,450 (597,662 PENDING — ALL Physics, cap-blocked) |
            false 4,073,695 | NULL 0   (fully evaluated)
batches   : 54 COMPLETED, 0 in flight (last created Nov 3 10:14)
requests  : 475,000 abandoned (orphaned PREPARED from killed runs, startup
            recovery) · 4,206 provider_error (provider_output_invalid) ·
            9 rejected (placeholder_altered 3 · placeholder_missing 4 ·
            target_tex_invented 2)
code      : 7d33769 — re-verified today by md5 (main.py, worker_approver.py match)
```

Vs the Nov 15 snapshot: 323 docs moved ACTIVE→COMPLETED (syncer work done
during a brief operator daemon start today at 18:54 — see below); all other
counts identical, i.e. the DB was frozen Nov 4 → Nov 16 otherwise.

By domain (chunks): Physics 4,664,865 · Mathematics 133,562 ·
Electrical/EE 59,555 · Earth/Env 11,827 · Chemical 3,336.

Quarantine reasons (total 13,395): `no_text_layer` 6,820 (scanned PDFs, no
OCR in this pipeline) · `foreign_language_document (non-Russian)` **6,547**
(result of the Nov 13 remediation run,
`scripts/remediate_english_russian_pipeline.py`) · `extraction_exploded` 23 ·
`duplicate_sha256` 5.

The DB also holds 16 `documents_bak_*` / `chunks_bak_*` tables from the
Nov 1 per-domain case unification (one pair per domain, two naming variants
for chemical/earth/electrical) — see `prod_state.py` to list them.

Metrics (recomputed from the CSVs, verified in sync today): `exported`
201,268 (Physics 150,019 · Mathematics 22,542 · Electrical 22,019 · Earth
4,331 · Chemical 2,357) · `clean` 149,631 (Physics 109,889 · Electrical
17,304 · Mathematics 17,012 · Earth 3,587 · Chemical 1,839). Physics clean
count is **over its 100,000 cap** → approver/extractor skip Physics; the
entire residual work (597,662 approved PENDING chunks) is Physics and
cap-blocked. **Note:** the raw CSV header is 5-column (`source_sha256`), so
`rebuild_dataset_metrics.py` on this instance would fail — deploy
`>=6186bbe` first.

**Output quality (verified 2026-11-16, 400-row sample of the 201,268 DONE):**
prose chunks (source ≥ 300 chars): 0% echo, 1.0% low-Arabic-script, 0.5%
Latin-heavy, 0% too-short; hand-read samples fluent publication-quality
Persian with math/captions preserved. Short-fragment rows (labels, UDC codes,
formula fragments) dominate the flagged rate — much of it is broken source
extraction (word-split PDF text) that the pre-Nov-13 gate approved; the clean
postprocess already dropped 201,268 → 149,631 rows (25.6%). All 520 FAILED
chunks are `provider_output_invalid` with 4 attempts exhausted; not
auto-retried.

Outputs: `final_translations.csv` (201,268 rows) ·
`preprocessed_translations.csv` (149,631 rows), last written Nov 3.

**Daemon history:** last full run Nov 3–4 (54 batches; Nov 4 10:11
interrupted, shutting down). **Today (Nov 16):** operator edited
`config.yaml` at 18:54:23 (caps confirmed unchanged — 100k per domain; no
backup of the pre-edit file exists to diff the rest) and started the daemon
at 18:54:34 (all pipeline modules compiled at 18:54:34–51); it ran briefly —
syncer completed 323 docs, no approvals possible (NULL = 0), no batches
submitted (Physics-only pool, cap-blocked) — and was stopped before ~19:20.
`uv` touched `pyproject.toml`/`uv.lock` at 19:17. A read-only
`scripts/watch_pipeline.py` dashboard (books venv, watching books DB) has
been running since ~16:07 (pid 687018).

---

## 3. Instance 2 — `ru_books_pipeline` (Russian books, ru→fa)

| | |
|---|---|
| Path | `/mnt/g/Translator/projects/abaspour_test/ru_books_pipeline` |
| Database | `ru_books_db` |
| Corpus | Russian books (long-form, 158–567+ pages) |
| Input root | `./books/` — 11 `domains.json` taxonomy dirs after the 2026-11-15 windows (second pass assigned all former `general/` stragglers; `books/general/` now empty, kept in `domain_dirs` for future drops) |
| `.env` vars | `POSTGRES_URL`, `OPENAI_API_KEY_1`, `OPENAI_API_KEY_2` |

### Config highlights (live `config.yaml`, window edit Nov 15 15:10)

Differences vs the papers instance:

- `extractor: **pymupdf4llm**` (primary backend; fallback also `pymupdf4llm`)
- `domain_clean_limits: {}` — no caps
- `poll_workers: 1`, `submit_workers: 1` (papers runs 5/5)
- `backend: batch`; a `codex` section (gpt-6-luna, proxy `127.0.0.1:10808`) is present but unused
- **window additions (2026-11-15)**: `source.domain_dirs` expanded from 1
  entry to 12 (11 taxonomy dirs + `general`); `source.book_catalog:
  docs/book_catalog.json` (143 rel_path → subfield entries after the second
  pass); `translate.include_domain_context: true` (domain/subfield injected
  per translation request — verified end-to-end on the Nov 16 run: 9,633/9,633
  request lines carried the `context` field)
- otherwise same: ru→fa, `gpt-4o-mini`, KEY_1 disabled, source gate on, LLM approval off, math protection on

### State snapshot (2026-11-16, after first full run; daemon stopped)

```
documents : ACTIVE 11 | COMPLETED 81 | QUARANTINED 57   (total 149)
chunks    : PENDING 531,940 | DONE 14,080 | FAILED 30   (total 546,050)
approved  : NULL 0 (backlog fully evaluated — Nov 15's 111,595 finished here)
            | true 16 PENDING (residual) + 14,080 DONE + 30 FAILED
            | false 531,924 PENDING (source-gate/LLM rejects — terminal by design)
batches   : 8 COMPLETED (batch 1 Nov 8; batches 2–8 Nov 16 12:00–19:28), 0 in flight
requests  : 12,904 accepted · 1,725 provider_error (provider_output_invalid;
            Nov 8: 1,549 all recovered by retry · Nov 16: 176, incl. the 120
            attempts of the 30 chunks that exhausted retries) ·
            5,000 abandoned (Nov 8 orphaned PREPARED, startup recovery) ·
            4 rejected (placeholder_missing)
code      : c493708 until the Nov 24 OCR-rollout deploy (feat/ocr-ingest);
            re-deployed Nov 25 at 0d5cde0 (Picture-block fix, see §3 OCR
            rollout)
```

Pipeline is effectively **exhausted**: every one of the 546,050 chunks has
been evaluated, and every approvable chunk has been submitted. The 531,924
`approved=false` PENDING rows will never be translated (that is the source
gate working). Residual work if a next run is wanted: the 16 residual
approved PENDING rows, and the 30 FAILED chunks (all
`provider_output_invalid` — math-contract validation failures; not
auto-retried, would need a one-off `status→PENDING` reset in a write window).

All 57 quarantined docs are `no_text_layer` (scanned books). 81 COMPLETED
docs (4 pre-window + 13 terminal-after-re-gate + 64 finished by this run).
All 149 docs carry a `domains.json` domain; 143 docs + all their chunks
carry subfield. Chunks by domain: Physics 272,385 · Mathematics 135,013 ·
Computer Science 47,273 · Mechanical 38,054 · Electrical 18,082 · Earth 7,815
· Energy 7,616 · Aerospace 7,103 · Chemical 6,462 · Materials 3,321 ·
Interdisciplinary 2,926.

**Translation output (Nov 16 run):** 9,453 new DONE from batches 2–8 + 870
dedup-reuse DONE (batch_id NULL) = 10,323 new rows. DONE breakdown by batch:
2: 4,973 · 3: 4,458 · 4: 10 · 5: 7 · 6: 1 · 7: 3 · 8: 1 (batches 4–8 were
retry/stragglers). Quality spot-check (400-row sample of 9,453): echo
1.0% · low-Arabic-script 2.8% · Latin-heavy 0.5% · suspiciously short 1.0%;
12 hand-read samples were fluent publication-quality Persian with math
spans, `_emphasis_` and `<mark>` markup preserved. Domain-context feature
verified end-to-end (9,633/9,633 request lines carry `context`).

CSVs (rebuilt by the daemon at 19:34): `final_translations.csv` 14,080 rows
(Mathematics 4,839 · CS 1,800 · Physics 1,695 · Energy 1,328 · Electrical
1,015 · Chemical 885 · Earth 781 · Aerospace 770 · Mechanical 641 · Materials
241 · Interdisciplinary 85) · `preprocessed_translations.csv` 10,976 rows
(postprocess dropped ~3,104). **`dataset_metrics` table is STALE** (still
Nov 15's 3,757-row numbers) — `rebuild_dataset_metrics.py --apply` needed
in the next write window. Note: `fails_report: translate_fails.jsonl` in
`config.yaml` is a dead key — no code writes that file; failure reasons live
in the `translation_requests` table instead.

Backups: pre-window in `backups/20261115/` (config.yaml + both CSVs + stray
check_report.xlsx) and DB tables `documents_bak_domains_20261115` /
`chunks_bak_domains_20261115`; pre-second-pass in
`documents_bak_domains2_20261115` / `chunks_bak_domains2_20261115`.

**Daemon stopped** (operator, 2026-11-16 after the run completed). Runs:
Nov 15 15:16–15:40 (drained 384,845 → 111,595 NULLs) and Nov 16 ~12:00–19:34
(finished the backlog, 7 batches). The Nov 16 run has **no log file**
(run in a terminal; `daemon_20261115.log` holds only the Nov 15 run, last
line 15:40:30). Restart: `nohup .venv/bin/python main.py >
daemon_<date>.log 2>&1 &` from the instance dir.

### OCR rollout (deployed Nov 24; all fixes deployed Dec 1 @ `702b26d`; daemon running)

The 57 `no_text_layer` quarantines are scanned books. The branch passed
three rounds of code review (2026-11-24; round-3 report ends PASS at
`e044064` — see the review reports in the `docs/` index). Deployed to the
books instance on Nov 24; first run completed overnight Nov 24–25, then the
operator stopped the daemon after most OCR'd books were wrongly quarantined
(root cause and recovery below).

Original deploy procedure (all steps done):

1. Confirm the judge endpoint is reachable from this host:
   `curl -s http://127.0.0.1:40002/v1/models` (Gemma4 vLLM). If it is not
   reachable, every OCR'd document fails closed and quarantines as
   `ocr_quality_gate_unavailable` — OCR'd docs must not be ingested
   ungated.
2. Deploy the branch: `./deploy.sh --clean --dir
   /mnt/g/Translator/projects/abaspour_test/ru_books_pipeline` (run from
   this repo with `feat/ocr-ingest` checked out; `config.yaml` is never
   clobbered).
3. Add the minimal `source.ocr` block to the live `config.yaml`
   (uncomment/adjust the documented block): `enabled: true`,
   `base_url: http://127.0.0.1:50005`. No `quality_gate` block needed.
4. Re-ingest the quarantined scans: dry run
   `python scripts/reingest_no_text_layer.py` (default reason prefix
   `no_text_layer`), then with `--apply`.
5. Start the daemon.

Semantics as of this code: the LLM quality gate is **on by default when
`source.ocr` is enabled** — Gemma4 (`local_gemma`) alone, reject mode — and
an omitted `enabled` follows OCR enablement in both the ingester and the
completion script, so the default cannot diverge. Opt-in:
`quality_gate.mode: repair` (+ `judge2_config: local_deepseek`,
`repair_config`/`verify_config: local_qwen`) for the measured 3-model
split (adds ~3 h judge2 + ~8–12 h repair/verify at the expected chunk
count). Every gated chunk (kept or rejected) is persisted per document
under `translate_chunks/ocr_store/` (full original text + verdicts +
repair attempt); `python scripts/complete_rejected_chunks.py --apply`
re-attempts stored rejects later without re-OCRing (OCR text is cached by
sha256; a persisted repair is reused only with its stored clean verdict
plus a math-invariance re-check, per the round-2/3 review fixes).

Expectation: ~54 documents become ACTIVE (one duplicate-sha256 expected),
~6–7k chunks; at `workers: 8` the OCR pass dominates — ~40–60 min per
500-page scan, ~1–1.5 days total including the gate.

**Picture-block incident (Nov 25 2026) — fixed in `0d5cde0`.** The first
production OCR run quarantined most OCR'd books as
`foreign_language_document (cyrillic_ratio=… < 0.15)` — false positives.
Root cause: dots.ocr returns inline `Picture` layout blocks whose `text`
is a base64 data URL; `include_images=false` only suppresses the
page-level rendered image (`image_base64`), not these blocks (verified
against the service's OpenAPI schema and a raw `/ocr/stream` probe). The
base64 — 71–99% of the cached OCR text, and the base64 alphabet is ~80%
"Latin" — diluted the doc-level Cyrillic ratio before any chunking or
quality-gate run. The OCR itself was fine: cleaned-text ratios 0.65–0.93,
all above the 0.15 gate. Post-run state (Nov 25, daemon stopped):
93 COMPLETED / 25 QUARANTINED — 22 `foreign_language_document` (20
incident false positives + 2 genuinely non-Russian legacy docs),
1 `ocr_quality_gate_unavailable` (transient Gemma4 judge timeout),
2 `duplicate_sha256`.

Fix: `ocr_client._page_text` drops `Picture` blocks and, defensively, any
block whose text is a data URL regardless of category (regression-tested,
including an end-to-end case where an image-heavy Russian scan must pass
the Cyrillic gate). `scripts/strip_ocr_cache_images.py` (dry run by
default, `--apply` to rewrite; atomic per file) strips the blobs from the
already-cached OCR text so no book is re-OCRed — validated on this
instance: 23 of 24 cache files, 71–99% base64.

Recovery procedure (daemon stopped):

1. Re-deploy this branch: `./deploy.sh --clean --dir
   /mnt/g/Translator/projects/abaspour_test/ru_books_pipeline`
   (`feat/ocr-ingest` checked out at or after `0d5cde0`; `config.yaml` is
   never clobbered).
2. Clean the contaminated caches: `python scripts/strip_ocr_cache_images.py`
   (dry run), then with `--apply`.
3. Re-queue the false positives: `python scripts/reingest_no_text_layer.py
   --reason-prefix foreign_language_document --apply` (the 20 OCR'd books;
   the 2 legacy born-digital rows simply re-quarantine) and `python
   scripts/reingest_no_text_layer.py --reason-prefix ocr_quality_gate
   --apply` (the transient judge timeout).
4. Start the daemon. Re-queued books are served from the cleaned OCR cache
   (no re-OCR); the gate re-runs on the cleaned text.

**Judge degeneration incident (Nov 28 – Dec 1 2026) — fixed in `41973ef` +
`8854929`.** After the Picture-block fix, the same chunk indices kept
failing every run (e.g. `Architecture-of-Computers:390`,
`Aircraft-Design:683`): chunks that are clean technical prose with 1–3
subtle char-level OCR garbles (e.g. `высокоимпулданское`, `водки`) drive
Gemma4 (temp 0) into a repetition degeneration loop *inside the verdict's
`issues` string* — 20k+ tokens of never-closing JSON. Strict `json_schema`
decoding permits in-string repetition and does not force-close at length.
With `timeout: 120` the loop read as "Request timed out"; with
`timeout: 12000` (operator change meant for long OCR runs — different
knob: `local_gemma.timeout` bounds one judge HTTP call; OCR is bounded by
`source.ocr.timeout_seconds`, a per-line *gap*, not total time) it
completed and surfaced as "judge verdict unparseable"; either way the whole
document was quarantined and the uncapped generations saturated the vLLM
engine. The circuit breaker masked the true rate: one degenerate chunk
tripped it and every later document failed fast as "circuit open".

Fix (three parts, deployed Dec 1 @ `8854929`):

1. `max_tokens` cap on verdict roles (judge/judge2/verify; code default
   1000, live config 500) — a degenerate loop dies in ~10 s of generation
   instead of 20 min × 12 retries. Verdicts are <150 tokens, so a
   legitimate verdict can never be truncated. The repair role stays
   uncapped (it outputs full chunk text).
2. Chunk-level verdict errors: an unusable verdict no longer quarantines
   the document — only that chunk is rejected (`judge_unparseable`), raw
   preview kept in the store/reject log. Fail-closed quarantine remains
   for transport failures and for no-recoverable-verdict on *every*
   chunk.
3. Verdict salvage: malformed JSON from a degenerate response still
   carries the judgment — the `clean` flag is emitted before the
   `issues` array (strict decoding fixes property order; observed in all
   61 malformed verdicts of the Nov 29 run, within the first 30 chars).
   `clean:false` takes the normal dirty-rejection path, `clean:true`
   keeps the chunk (the model's own pre-loop judgment). Only flagless
   garbage remains `judge_unparseable`.

Live-verified on the pathological chunk against prod Gemma4 (Dec 1):
loop reproduced (`'высить' -> 'высить' -> ...`), capped, salvaged
`clean=true`, chunk kept, 41 s for two chunks — previously this chunk
alone burned the full retry ladder every run.

**Dec 1 run state.** All 15 rollout books ingested (23 ACTIVE including
the 6 earlier gate victims). 61 chunks were rejected as
`judge_unparseable` *before* the salvage fix deployed (13 books; worst:
Ballistics 17, Soil-Science 11, Crystalloptics 9) — full text persisted
in `translate_chunks/ocr_store/` for later completion without re-OCR; the
reject log holds the raw verdict previews.

**Daemon operation (Dec 1 change).** The nohup daemon does not survive
WSL2 auto-shutdowns (the Windows host slept Nov 30 ~12:45 and Dec 1
~00:30, killing the VM and the daemon; no traceback — a clean cut, not a
crash). `revive_daemon.sh` in the instance dir + a cron `@reboot` entry
(sleep 120, pgrep guard, nohup start) restarts it 2 min after every WSL
boot. Manual restart: the same script, or `nohup .venv/bin/python main.py
>> logs/daemon_service.log 2>&1 &` from the instance dir.

**WSL2 DNS black hole (Nov 30; recurred Dec 1 05:41).** The NAT resolver
(10.255.255.254) intermittently times out, so `api.openai.com` becomes
unresolvable and every OpenAI call fails with "Connection error" (locked
chunks / active batches are safe — retries and releases, no data loss).

Dec 1 05:41, the same host-level network event also made xray **drop its
loopback 10808 listener** (the process stayed alive; no log, no OOM — WSL2
network-layer event, Docker bridge recreation visible in the journal
minutes later). The daemon, proxied through 10808, then hard-failed on
batch polling for the rest of the morning. Even the surviving `*:1080`
SOCKS port of the same xray went flaky (2/5 requests, 4–11 s) because
xray's own remote-DNS resolution rides on the same black-holed system
resolver. The daemon user cannot fix any of this at the OS level
(`/etc/resolv.conf`, `/etc/hosts` root-owned; no passwordless sudo; glibc
ignores `RESOLV_CONF`), and xray cannot be restarted without sudo.

Fix (deployed Dec 1 @ `702b26d`, daemon restarted 06:09):

1. `dns_fallback.py` — the daemon installs an in-process `getaddrinfo`
   wrapper at startup: system resolver first, and only on
   EAI_NONAME/AGAIN/FAIL a minimal A-record query goes straight to
   8.8.8.8 / 1.1.1.1 over UDP (2 s timeout). Healthy systems see a plain
   pass-through. WARNING `system DNS unavailable for 'api.openai.com';
   fallback resolver answered ...` in the log is the fallback working,
   not an incident.
2. Prod `config.yaml`: the `proxy:` line for the OpenAI accounts is
   commented out — the daemon connects **direct** (verified 5/5 at
   ~0.5 s while the proxy path was 2/5). The config comment on the line
   says when to re-enable it.

Net effect: the translation path no longer depends on xray or the WSL NAT
resolver. Judge/OCR traffic is localhost-tunneled (unaffected either way).

Permanent restore of the original architecture (needs sudo; optional now):
`sudo sh -c 'printf "nameserver 8.8.8.8\nnameserver 1.1.1.1\nnameserver
10.255.255.254\n" > /etc/resolv.conf' && sudo sh -c 'printf
"\n[network]\ngenerateResolvConf = false\n" | tee -a /etc/wsl.conf'`
(keep the NAT server last as fallback for Windows-local names) and
`sudo systemctl restart xray` (restores the 10808 listener), then
uncomment the `proxy:` line in the instance `config.yaml` and restart the
daemon.

### Corpus exhaustion audit + recovery (Dec 1, 12:45–18:20)

After both rollout batches finished (~10:38), the open question was
whether the instance is "exhausted" (all docs ingested/OCRed/translated).
Audit of all 118 chunk-cache files (555,355 chunks, 147 unique books):

- **Operationally drained, content-wise not.** All 22,272 approved
  chunks were terminal (22,194 DONE + 78 FAILED); 0 active batches; the
  533,083 "pending" rows were all `approved=False` — gate-rejected and
  permanently unsubmittable, not queued work.
- **Three loss classes hidden under COMPLETED documents:**
  1. *Raw-glyph books* (~12, e.g. docs 53/43/52/41/21/12/27/11): the
     font has no Unicode CMap; every extraction backend returns control
     chars / PUA garbage (`\x00\x02\x03…`). Unrecoverable from the text
     layer — OCR only. They slipped past the `extraction_exploded`
     quarantine because the markdown backend emitted plausible-looking
     U+FFFD soup instead of failing the explosion-ratio check, so these
     books completed with ~96% garbage chunks and a full cycle of
     wasted gate rejections.
  2. *cp1251-mojibake book* (doc 51, Oscillations & Waves, 496 p): the
     markdown backend destroyed the reversible form into U+FFFD in the
     cache, but plain `get_text` still yields the reversible
     cp1251-as-Latin-1 form.
  3. *No text layer* (31 scanned books): earlier OCR attempts died on a
     downed OCR server (`Connection refused` against 127.0.0.1:50005).
- Clean books (86): ~14% of chunks translated; the rest are legitimate
  gate rejections (TOC/refs/tables/math-only — normal for technical
  books).

Recovery executed the same day (daemon left running; no restarts):

1. **Doc 51 re-extraction** — new `scripts/reextract_corrupt_doc.py`
   (`5c385c0`): plain `get_text` → `repair_cp1251_text` → the pipeline's
   own splitter at the configured `max_chars` → atomic cache replace
   (old file kept as `.bak_<stamp>`) → single-transaction chunk-row swap
   (fresh PENDING/approved=NULL rows with new `source_hash`s), document
   set back to ACTIVE. Refuses to touch a doc with any non-PENDING chunk
   or translation_requests row (re-chunking would orphan finished work).
   Dry-run gate preview: 4,130 chunks, 1,557 (37.7%) passing. Applied
   17:49; the approver re-evaluated all 4,130 in ~90 s (1,557 approved —
   exactly the preview — 2,573 gate-rejected, 0 errors) and the
   extractor had them in a new active batch by 18:17. Caveat: this PDF's
   text layer breaks words mid-word (`ар\nмониче\nские`), so the LLM
   reads spaced syllables — usable but below clean-scan quality. A
   forced-OCR re-ingest of doc 51 remains an option if the output
   disappoints.
2. **31 no-text-layer books re-queued** — OCR server (127.0.0.1:50005,
   ssh-tunneled) verified up (FastAPI `/docs` → 200);
   `scripts/reingest_no_text_layer.py --apply` deleted the 31 quarantine
   rows (~17:58); the running ingester found all 31 in its 17:58 cycle
   and OCRs them sequentially — 10,478 pages total, ~15–25 h including
   the quality gate. Rejected OCR chunks persist to `ocr_store/` as
   before.

Still pending (user decisions): OCR pass for the ~12 raw-glyph books
(needs a forced-OCR re-ingest path for docs whose text layer exists but
is unusable — small new code); re-judge the 61 stored
`judge_unparseable` chunks; re-queue the 78 FAILED; the ~216 Latin-1
mojibake chunks in PARTIAL books can go through
`scripts/repair_cp1251_mojibake.py --apply` (dry run first).

**Merge note:** `feat/ocr-ingest` was merged fast-forward into `main`
and pushed Dec 1 (102 commits; `main` @ `38e8de2`, then `5c385c0`). New
feature work starts from `main`.

---

## 4. Instance 3 — `zh_papers_pipeline` (Chinese papers, zh→fa)

Prepared Dec 1 2026. **Daemon has never been started**, no OpenAI call has been
made for this instance, and the database is empty (tables only). It exists to
ingest Chinese papers and translate them to Persian.

| | |
|---|---|
| Path | `/mnt/g/Translator/projects/abaspour_test/zh_papers_pipeline` |
| Database | `zh_papers_db` (created Dec 1 2026; `documents`, `chunks`, `api_batches`, `translation_requests`, `dataset_metrics`; all 0 rows) |
| Corpus | `/mnt/c/paper/chinese/downloads` (Chinese + some Japanese journals) in preparation; **currently pointed at `./pdfs` inside the instance for a test/investigation run** (`input_root: ./pdfs`) |
| `.env` vars | `POSTGRES_URL`, `OPENAI_API_KEY_1`, `OPENAI_API_KEY_2` |
| Code | `feat/chinese-support` @ `fd29313` (deployed Dec 1 2026 with `./deploy.sh --clean --dir .../zh_papers_pipeline`). Merged into `main`; later fixes land on `main`. |
| Config backups | `config.yaml.pre-zh.bak` (default, before the zh edits), `config.yaml.pre-testdir.bak` (before `input_root: .`), `config.yaml.pre-pdfs.bak` (before `input_root: ./pdfs`) |

### Config highlights (live `config.yaml`, edited Dec 1 2026)

- `source_language: zh`, `target_language: fa`, model `gpt-4o-mini`
- `input_root: ./pdfs` (test/investigation): documents are copied into
  `pdfs/` inside the instance. Only subdirectories **named in
  `source.domain_dirs`** are walked — `pdfs/Aerospace/`, `pdfs/Energy/`,
  `pdfs/Interdisciplinary/`, the Chinese-named dirs, or the default English
  keys. Any other directory, and loose PDFs directly in `pdfs/`, are skipped
  (a log line for the directory, nothing for the loose files).
  `pdfs/README.md` lists the accepted subdirectory names. Point `input_root`
  back at `/mnt/c/paper/chinese/downloads` for the real corpus. `./deploy.sh`
  never deletes `pdfs/` or the `translate_*` runtime dirs, so a redeploy leaves
  test documents and the chunk cache in place.
- `extractor: plain` + `extraction_fallback` → `pymupdf4llm`
- `max_chars: 2000` — Chinese is dense; 4000 source chars would produce a
  Persian target beyond `filters.length_filter.max_fa_cjk_chars` (16000)
- `min_doc_han_ratio: 0.15`, `max_doc_kana_share: 0.20` (document-level
  Chinese/Japanese quarantine, reason `foreign_language_document (...)` or
  `no_text_layer (…)` when the fallback keeps almost no text)
- `domain_dirs` maps the corpus directory names as-is:
  `Aerospace` → Aerospace Engineering, `Energy` → Energy Engineering,
  `Interdisciplinary` → Interdisciplinary Domains, plus the Chinese-named
  directories kept for future drops (`航空航天`, `能源科学`, `物理学`,
  `电气与电子工程`, `计算机科学` → their taxonomy domains) and the default
  English keys
- `api_key_envs: [OPENAI_API_KEY_1, OPENAI_API_KEY_2]`,
  `disabled_keys: [OPENAI_API_KEY_1]` (inherited default; only KEY_2 submits —
  enable KEY_1 deliberately if twice the throughput is wanted)
- approval: `llm.enabled: false`, `source_gate.enabled: true`
- `math_protection.enabled: true`, `domain_clean_limits` inherited defaults

### Validation performed (Dec 1 2026, no paid calls)

- `./.venv/bin/python main.py --once --poll-only` (zero-cost startup check,
  Dec 1 22:34) with `input_root: ./pdfs`: config loads, ingester sees
  `root=./pdfs, 18 domain dir(s)`, 0 PDFs discovered, 0 chunks pending,
  submission phase skipped, exit 0. Nothing was sent to OpenAI.
- `tests/test_chinese_ingestion.py` (18 tests) passes on the instance venv
  (Python 3.14.5, `pysbd` 0.3.4, `lingua` installed).
- Full-corpus PyMuPDF scan (2048 PDFs at scan time; the corpus kept growing
  afterwards — 977 at first look → 2490 at re-verification, newest source-file
  mtime 08:36, mostly `Interdisciplinary/` 10 → 1047): document-level gate
  would keep 1994, quarantine 53 as kana-heavy Japanese and 1 as non-Han —
  i.e. the Chinese/Japanese split matches the corpus. Re-run the scan before
  trusting the per-document counts; the gate thresholds are what the run
  actually applies.
- **en/ru regression, old vs new code** (differential probe: `main` `0bbef4b`
  vs this branch over 373 ru/en paragraphs + whole documents, plus the full
  postprocess chain over 4000 real en→fa rows): identical word counts, script
  checks, source-gate reasons (zero differences), chunk counts and chunk
  hashes; the shared document-language helper reproduces the old inline
  Russian decision exactly (0 mismatches, including 47 quarantine cases); the
  4000-row postprocess run accepts the same 3982 rows with identical reasons
  and a byte-identical output CSV.
- Ingester smoke test over 17 symlinked corpus PDFs in a throwaway database
  (`zh_ingest_check`, dropped afterwards): 17 documents ingested, 0 errors,
  kana-heavy docs quarantined with `kana_share=0.31–0.43`, one
  glyph-exploded document quarantined `no_text_layer`, duplicate SHAs caught
  across `Interdisciplinary`/`interdisciplinary`, all chunks ≤ `max_chars`,
  and the approval gate rejects the English title/abstract blocks of Chinese
  papers (`low_english_latin_signal`) — the instance translates Chinese only.
  Result: PASS.

### Before the first (paid) run

1. Confirm the two OpenAI keys and whether KEY_1 should be re-enabled.
2. `./deploy.sh --clean --dir .../zh_papers_pipeline` from `main`
   (`fd29313` + any later fixes).
3. Start the daemon in the background; the first cycle submits batches
   (cost). A canary (a few documents, then `--poll-only`) is the cheap path.

### Scratch canary instance — `zh_papers_canary_pipeline` (Dec 20 2026)

A sibling of `zh_papers_pipeline` on the same host, created to measure phase 1
of the quality roadmap (`source.normalize` at ingestion). Not a production
instance: no daemon, no translation calls, its own database.

| Item | Value |
|---|---|
| Path | `/mnt/g/Translator/projects/abaspour_test/zh_papers_canary_pipeline` |
| Database | `zh_papers_canary_db` (dropped and recreated per run) |
| Code | branch `feat/zh-papers-ingest-normalization`, code at `8fcdfe3` (the doc commit follows it), deployed with `./deploy.sh --dir ...` |
| Corpus | `pdfs_canary/`, 10 symlinks into the live `pdfs/` tree |
| Config differences | `source.input_root: ./pdfs_canary`, `source.normalize.enabled: true`, `source.normalize.metrics_log: logs/normalize_metrics.jsonl` |
| Report | [CANARY_ZH_PAPERS_NORMALIZE_2026-12-20.md](CANARY_ZH_PAPERS_NORMALIZE_2026-12-20.md) |

Drop the instance's database or the whole directory when the phase is signed
off; nothing else references it.

---

## 5. Instance 4 — `fr_papers_pipeline` (French papers, fr→fa)

Prepared Dec 11 2026, translated Dec 17–19 2026, **daemon stopped Dec 19
2026 (21:46 +0330)**. It ingests the HAL French corpus and translates it to
Persian. Design record: [FRENCH_SUPPORT.md](FRENCH_SUPPORT.md). Final state:
`chunks` 186,125 `DONE` / 3,755 `FAILED` / 89,442 `PENDING` (56 approved, the
rest approver rejects), `documents` 6,974 `COMPLETED` / 6 `ACTIVE` / 347
`QUARANTINED` — see the run outcome below.

| | |
|---|---|
| Path | `/mnt/g/Translator/projects/abaspour_test/fr_papers_pipeline` |
| Database | `fr_papers_db` (created Dec 11 2026; `api_batches` and `translation_requests` empty by design under `backend: normal`; final `chunks`/`documents`/`dataset_metrics` counts in the run outcome below) |
| Corpus | Copied from `/mnt/c/paper/french` into `pdfs/<Domain>/<Subfield>/` inside the instance (HAL tree: 9 top dirs, 175 level-2 dirs, **7,327 PDFs, 13 GB**); `input_root: ./pdfs` |
| `.env` vars | `POSTGRES_URL`, `OPENAI_API_KEY_1`, `OPENAI_API_KEY_2` |
| Code | branch `feat/french-support` (Round-1 fixes + Round-2 PASS; docs and the `normal.extra_body` fix through `9bae0a9`), installed by copying changed files into the instance; branch merged into `main` 2026-12-19 (`279d49a`) |
| Venv | `./.venv` (Python 3.14.5, created with the shared `uv` at `/mnt/e/wsl/.local/bin/uv`) |
| Config backups | `config.yaml.pre-latin-floor.bak` (before the Round-1 document-gate comment + `min_doc_latin_ratio` sync), `config.yaml.pre-33000.bak` (before the gateway move), `config.yaml.pre-reasoning-off.bak` (before `normal.extra_body`) |

### Config highlights (live `config.yaml`)

- `source_language: fr`, `target_language: fa`
- `backend: normal` — **synchronous per-chunk chat completions**, not the Batch
  API (changed Dec 11 2026). Each daemon cycle submits chunks immediately and
  stores results; there is no batch file/poll step, so `--poll-only` and the
  `max_concurrent_batches` / key-rotation batch logic do not apply.
  `api_batches` and `translation_requests` therefore stay **empty by design**;
  monitor `documents` + `chunks` instead. Results are written only after the
  whole `normal.batch_size` group finishes, so a 500-chunk group appears as
  `SUBMITTING` for the length of the cycle and then flips to `DONE` at once.
  A restart recovers orphaned `SUBMITTING` chunks back to `PENDING`.
- `translate.llm`: local OpenAI-compatible gateway `http://127.0.0.1:33000/v1`,
  `model: deepseek-4.1-flash`, `timeout: 300`, `max_retries: 3`, single account
  `OPENAI_API_KEY_1`, `disabled_keys: []`. Moved from `40004/v1` +
  `/models/deep` on Dec 17 2026 after that gateway started answering `401`.
  The 33000 gateway **validates** `OPENAI_API_KEY_1` (real value in `.env`, not
  the earlier placeholder); a bad key surfaces as `AuthenticationError: 401` and
  empty cycles. `GET /v1/models` there lists exactly `deepseek-4.1-flash`.
  Throughput comes from `translate.normal.workers: 8` (concurrent requests) and
  `normal.batch_size: 500` (chunks locked per cycle).
- `translate.normal.extra_body: {reasoning_effort: none}` (added Dec 17 2026) —
  forwarded to the SDK as `extra_body`, so every request carries
  `reasoning_effort: none`. Required for `deepseek-4.1-flash`: without it each
  chunk spends 600–13,600 hidden reasoning tokens and a 500-chunk cycle takes
  hours instead of minutes (see the reasoning-model note above).
- `input_root: ./pdfs`; `domain_dirs` maps the **generalized** directory names
  back to themselves, so the ingester walks every
  `pdfs/<Domain>/<Subfield>/` tree: Chemical Sciences, Computer Science,
  Mathematics, Physics, Materials Science, Earth and Environmental Sciences,
  Life Sciences, Mechanical Engineering, Electrical and Electronic Engineering,
  Aerospace Engineering, Energy Engineering, Interdisciplinary Domains
  (12 keys). Subfields are not named in `domain_dirs`; `os.walk` recurses and
  the top-level directory decides the domain.
- `include_domain_context: true` (first instance with it on)
- `extractor: plain` + `extraction_fallback` → `pymupdf4llm`
- `max_chars: 4000` (Latin script, same as the Russian instances)
- `source.min_doc_latin_ratio: 0.15` (repository default): the French document
  gate quarantines non-Latin PDFs before lingua, then samples up to three
  windows (4,000 chars start/middle/end, shrunk to a third of a 4,001–7,999-char
  paper) and keeps the document when any window is French
- approval: `llm.enabled: false`, `source_gate.enabled: true`
- `math_protection.enabled: true`
- `domain_clean_limits` inherited from the repo (soft caps on cleaned rows):
  Mathematics 100k, Physics 160k, Materials Science 150k, Computer Science 75k,
  Earth and Environmental Sciences 100k, Mechanical/Electrical 150k each,
  Aerospace 60k, Energy 60k, Interdisciplinary 75k; Chemical Sciences and Life
  Sciences are **absent = unlimited**. Caps are checked against
  `dataset_metrics` (`dataset=clean`) and only stop *new* submissions/approvals
  in a capped domain; existing chunks/rows are untouched. At the measured
  corpus-wide rate (~27 approved chunks per PDF), no inherited cap binds:
  Earth/Env (1,974 PDFs) ≈ 53k rows vs 100k, Mathematics (1,000) ≈ 27k vs 100k,
  Physics (1,026) ≈ 28k vs 160k, Computer Science (1,010) ≈ 27k vs 75k.
  Leave them as-is unless a smaller, balanced dataset is wanted — then add
  explicit caps for Chemical Sciences / Life Sciences too.

### Corpus mapping

`docs/fr_domain_mapping.json` (committed) is the authoritative source →
target map: 175 entries with source dir, HAL code, HAL French label, pipeline
domain, English subfield, `generalized_path`, and PDF count. It is also copied
into the instance as `fr_domain_mapping.json` so the live corpus can be
audited against it. Distribution: Earth and Environmental Sciences 1,974,
Physics 1,026, Mathematics 1,000, Life Sciences 1,000, Computer Science 1,010,
Chemical Sciences 779, Mechanical Engineering 289, Materials Science 82,
Electrical and Electronic Engineering 81, Interdisciplinary Domains 80,
Energy Engineering 6. `documents.subfield` is `NULL` (no `book_catalog`
generated; the mapping JSON carries the subfield).

### Validation performed (Dec 11 2026, no paid calls)

- `tests/test_french_ingestion.py`: **26 passed**. French + language/gate
  subset (zh, ru, source gate, math gate, extraction fallback): **272 passed,
  3 skipped** (no regression).
- Round-1 review had one High (Markdown block packing) and five lower findings;
  all fixed at `3237333` and verified `PASS` in Round 2 (see
  [FRENCH_SUPPORT.md §4–5](FRENCH_SUPPORT.md)).
- Document-gate sample of 120 random corpus PDFs: **116 pass, 4 quarantined**,
  all four with English titles — French papers opening with an English
  abstract page pass.
- Test ingestion over 33 symlinked PDFs (3 per mapped domain),
  `main.py --once --poll-only`: **32 ACTIVE + 1 English quarantine**,
  **1,077 chunks**, max chunk **3,999 chars**, **892 approved / 185
  source-gate rejects**, 0 extraction/split errors. Domain attribution matched
  the mapping for all 11 domains present.
- Copy verification: 175/175 directories match `pdf_count` (7,327 PDFs
  total), 0 mismatches.
- Test state removed: `test_pdfs/`, `translate_chunks/`,
  `translate_batches/` deleted, DB tables truncated (`RESTART IDENTITY`),
  `input_root` restored to `./pdfs`.

### Operational notes (2026-12-17)

- **Host access (updated Dec 17 2026, 22:52 +0330):** `ssh -p 2257
  hrms@hrms-wsl` (Ubuntu-Server) is the only entry point now — port `2256` (and
  the Ubuntu-22.04 distro that hosted the daemon earlier) is abandoned. From
  2257 both halves are visible: the shared `/mnt/g` state (DB, CSVs, logs) and
  the daemon process itself (`pgrep -af "python main.py"`, `ss -tnp`). Other
  instances run on the same host, so confirm ownership before signalling
  anything: `readlink /proc/<pid>/cwd` must point at this instance.
- **Gateway outage (Dec 17 2026, ~05:00–15:38 +0330):** the local gateway
  `http://127.0.0.1:40004/v1` (SSH tunnel to `192.168.100.10:30000`, kept up by
  `autossh`) could not complete requests. Symptom in `daemon_service.log`:
  repeated `Normal translation cycle finished: 0 chunks completed/reused` plus
  ~1.2–1.5k `APIConnectionError` warnings per hour, `done` frozen at 80,991.
  The tunnel child ssh restarted 15:22 and vLLM's `process_start_time_seconds`
  shows a 15:24 start; requests returned 200 again from 15:38. Every failed chunk
  rolled back to `PENDING` (terminal `failed=0`), so nothing was lost — only
  ~10 h of throughput. Check `curl -s -o /dev/null -w '%{http_code}'
  http://127.0.0.1:40004/health` and `vllm:process_start_time_seconds` before
  assuming the daemon is at fault.
- **Endpoint move (Dec 17 2026, 19:51 +0330):** `127.0.0.1:40004` began
  answering `401 Unauthorized` to the stored `OPENAI_API_KEY_1`; cycles logged
  `AuthenticationError: Error code: 401` and stopped producing. The daemon was
  stopped at 20:58 (`done=84,256`, `PENDING=195,066`), `config.yaml` and `.env`
  were backed up to `config.yaml.pre-33000.bak` / `.env.pre-33000.bak`, and
  `translate.llm` plus `OPENAI_API_KEY_1` were pointed at
  `http://127.0.0.1:33000/v1` + `deepseek-4.1-flash`. Verified with the venv
  OpenAI client (`/v1/models` 200, one chat completion 200) before any restart.
  The other instances that still reference `40004` (`zh_papers_pipeline`,
  `zh_books_pipeline`) need the same change before they can translate.
- **Reasoning-model latency and fix (Dec 17 2026, 22:00 – Dec 18 00:00 +0330):**
  after the move to `deepseek-4.1-flash` cycles stopped showing progress:
  `Locked 500 chunks` / `Translating 500 chunk(s) ...` and then 20+ minutes
  with `DONE` frozen at 84,256, no `200 OK` in `quick_pipeline.log`, no error —
  just 8 ESTAB sockets to `127.0.0.1:33000`. A `faulthandler` dump of the live
  daemon (`kill -USR2`, see the tooling bullet below) showed all 8 workers in
  `httpcore ... _receive_response_headers`: waiting on the gateway, which is
  also the normal state *while the model generates*. Cause: the model is a
  reasoning model — the identical request body burned 600–13,600 hidden
  reasoning tokens per chunk (15–170 s, with 300 s client timeouts and retries
  for the big ones), so a 500-chunk cycle took hours and looked dead. Small
  prompts answered in 0.2 s, so "endpoint up" and "small request 200" are not
  health checks for this workload. The gateway accepts `reasoning_effort: none`
  and then reports **0** reasoning tokens. Measured on the same 12 real
  1.5–4k-char chunks with 6 workers (12/12 successful in every mode, ~2.1k
  Persian chars average): default 270 s, `reasoning_effort: low` 139 s,
  `reasoning_effort: none` 28 s. Shipped as `translate.normal.extra_body`
  (`feat/french-support` @ `9bae0a9`); the live config sets
  `normal.extra_body: {reasoning_effort: none}` (backup
  `config.yaml.pre-reasoning-off.bak`). Treat the `httpx2` "HTTP Request ...
  200 OK" lines as unreliable on this instance — after the change chunks
  completed while those lines never appeared; watch `chunks`/`STATS` instead.
- **Getting thread stacks without root:** `py-spy` needs `sudo` here
  (`ptrace_scope=1`, no passwordless sudo). The working trick is a
  `sitecustomize.py` on `PYTHONPATH` that registers
  `faulthandler.register(signal.SIGUSR2, file=<path>, all_threads=True)`, then
  `kill -USR2 <daemon pid>`; the dump lands in that file and the daemon keeps
  running. Do not use `SIGUSR1` — without `faulthandler` it just kills the
  process.

### Run outcome, shutdown and metrics rebuild (2026-12-19 +0330)

- **Run finished.** From the first paid call (Dec 17, 22:24) to the last
  productive cycle the instance translated the whole approved corpus:
  `chunks` **186,125 `DONE`**, **3,755 `FAILED`** (all `attempts=4`, terminal),
  **89,442 `PENDING`** of which only **56 are `approved`** (Mathematics,
  attempts 1–2 — they were in flight when the daemon stopped and will end
  `FAILED` if it is started again). `documents` **6,974 `COMPLETED`**,
  **6 `ACTIVE`**, **347 `QUARANTINED`** (ingestion rejects: 170 `no_text_layer`,
  147 non-French, 30 duplicate SHA).
- **CSV artifacts:** `final_translations.csv` **186,125** rows,
  `preprocessed_translations.csv` **165,138** rows (**88.7 %** accepted by the
  clean pass). Both equal the live counts — the postprocess export never missed
  a chunk.
- **Failure profile:** 3,436 Mathematics, 107 Earth/Env, 68 Computer Science,
  55 Life Sciences, 42 Physics, 16 Materials, 13 Mechanical, 13 Chemical, 4
  Interdisciplinary, 1 Electrical. Mathematics is the only domain with a
  meaningful rate (9.9 %); everything else is <1 %. Reason is overwhelmingly
  `provider_output_invalid` — the model emits the fail marker on formula-dense
  or OCR-mangled chunks. Not a config problem; recovering them needs a different
  extractor or model.
- **Daemons stopped** with `kill -TERM <pid>` after confirming ownership via
  `readlink /proc/<pid>/cwd`: fr pid **3054989** (up 1 d 21 h), `zh_books` pid
  **3127287** (up 1 d 20 h). Both exited cleanly; no `SUBMITTING` orphans were
  left behind, so a future start has nothing to recover.
- **`dataset_metrics` was double counted** before the rebuild: `exported`
  summed to **372,250** and `clean` to **330,276**, exactly 2× the CSV row
  counts (only `exported`/Mathematics 31,261 escaped the doubling). Fixed with
  `./.venv/bin/python rebuild_dataset_metrics.py` (dry run) followed by
  `--apply`; the script validates both CSV headers first, replaces both
  datasets atomically, and writes a `__all__` row per dataset. After the rebuild:

  | dataset | `__all__` row | sum of domain rows | CSV rows |
  |---|---|---|---|
  | `exported` | 186,125 | 186,125 | 186,125 |
  | `clean` | 165,138 | 165,138 | 165,138 |

  12 metric rows per dataset (11 domains + `__all__`). The domain caps are
  computed from `dataset=clean`, so the corrected (smaller) numbers only relax
  them — no domain becomes newly blocked.
- **Restart notes:** a restarted daemon picks up the 56 approved `PENDING`
  chunks and fails them; re-run `rebuild_dataset_metrics.py --apply` after any
  further translation, because normal-mode cycles update the aggregate
  incrementally (that is what produced the doubling above).

### Phase 6 deploy (2026-12-23 16:34)

- Stop was clean: `kill -TERM` on pid 882563 (26.5 h old), no `SUBMITTING`
  chunks and no open `translation_requests`. Two orphan fork-server pairs
  (131793/131823 from 46 h earlier, 299425/299456 from 42 h) had parents that no
  longer existed and were killed — they held no work, but they were why a plain
  `pgrep main.py` looked like three daemons.
- Code: five modules copied from `main` @ `121f9d9` — `math_protection.py`,
  `normal_translator.py`, `translate_accounts.py`, `worker_extractor.py`,
  `worker_syncer.py`. Everything else was already byte-identical
  (`main.py`, `models.py`, `translate_text.py`, `translate_batch.py`, all 34
  modules were diffed), so no schema change and no migration.
- `config.yaml` and `.env` untouched. Backup of all 34 modules + both:
  `backup/pre-phase6-code-2026-12-23.tar.gz`.
- Started with the command the old daemon used (`setsid nohup .venv/bin/python
  main.py >> logs/quick_pipeline.log 2>&1 < /dev/null &`), so stdout keeps going
  to the rotated log. The duplicate lines in that file are the file handler and
  the redirected stdout, not two daemons.
- Result: 27 cycles to 23:12 moved `DONE` 80,982 → 94,841 = **34.8 chunks/min**
  (13,859 in 398 min), median cycle gap 14.5 min, worst 28 min — the first five
  cycles ran at 52/min but that was a burst. Four gaps over 18 min cost ~39 min
  total, versus the 60–80 min freezes before the restart. No errors, and
  `PENDING + DONE` stayed 347,144. `allow_inline_reorder` is **not** enabled
  here; T4 was measured on `fr_books` text.

### Before restarting the daemon

1. Confirm the two OpenAI keys and whether KEY_1 should be re-enabled.
2. The branch is deployed through `9bae0a9` by copying the changed files into the
   instance (code + `config.yaml.pre-*` backups above) — the instance now also
   has the docs commits, but only code/config matter for running. A full
   `./deploy.sh --clean --dir .../fr_papers_pipeline` would overwrite the live
   `config.yaml` — only use it with that in mind.
3. Start the daemon in the background (`setsid nohup ./.venv/bin/python main.py
   >> logs/service.log 2>&1 < /dev/null &` after `cd` into the instance). It
   fails the 56 leftovers, finds no other approved work and idles at
   `Next poll in 600s`.
4. Run `rebuild_dataset_metrics.py --apply` after the new cycle settles — the
   aggregate is updated incrementally by the daemon.

---

## 6. Instance 5 — `zh_books_pipeline` (Chinese books, zh→fa)

Prepared 2026-12-13. The database was initialized and the corpus ingested and
gate-evaluated; the daemon has **never been started** and no translation call
has been made (approval LLM is off, and the translator is the local DeepSeek
gateway, not OpenAI). This is the long-form Chinese counterpart of
`zh_papers_pipeline`.

| | |
|---|---|
| Path | `/mnt/g/Translator/projects/abaspour_test/zh_books_pipeline` |
| Database | `zh_books_db` (created 2026-12-13; `documents`, `chunks`, `api_batches`, `translation_requests`, `dataset_metrics`) |
| Corpus | `books/general/` — **39 Chinese textbooks, 1.7 GB**, 27–708 pages each |
| Input root | `./books`; only directories named in `source.domain_dirs` are walked, so every PDF lives in `books/general/` |
| `.env` vars | `POSTGRES_URL`, `OPENAI_API_KEY_1`, `OPENAI_API_KEY_2`, `LOCAL_DEEPSEEK_API_KEY` (added Dec 17 2026 for the 33000 gateway) |
| Code | `feat/zh-books-ingestion` @ `6001a9c` on top of `main` `6247d2a` (Dec 15 2026), deployed with `./deploy.sh --clean --dir .../zh_books_pipeline`; `main.py` md5-verified, `config.yaml` protected. Merged into `main` 2026-12-19 (`279d49a`). |
| Venv | `./.venv` (Python 3.14.5, created with the shared `uv` at `/mnt/e/wsl/.local/bin/uv`) |
| Config backups | `config.yaml.pre-zh-books.bak` (repo default, before this instance's edits); `config.yaml.pre-33000.bak` / `.env.pre-33000.bak` (2026-12-17 endpoint move) |
| Removed file | `rejected/顧樵_量子力學 I_2014_MP.pdf` — a 55.9 MB PDF that is all zero bytes and fails every extractor with `FileDataError` |

### Config highlights (live `config.yaml`)

- `source_language: zh`, `target_language: fa`
- `backend: normal` with the **local** OpenAI-compatible gateway
  `http://127.0.0.1:33000/v1`, `model: deepseek-4.1-flash`, `timeout: 300`,
  `max_retries: 3`, `api_key_envs: [LOCAL_DEEPSEEK_API_KEY]`, `disabled_keys: []`.
  Moved from `40004/v1` + `/models/deep` on Dec 17 2026 when that gateway began
  answering `401`. The 33000 gateway **validates** the key, so the instance uses
  its own `LOCAL_DEEPSEEK_API_KEY` in `.env` rather than overloading the shared
  `OPENAI_API_KEY_1` (a real OpenAI key also read by `llm_a`). Same translator as
  `zh_papers_pipeline`/`fr_papers_pipeline`.
  `translate.normal.workers: 8`, `normal.batch_size: 500`.
- `input_root: ./books`; `domain_dirs` maps `general` → `general` plus all 12
  `domains.json` taxonomy dirs. `general` is a deliberate legacy/uncapped
  bucket (same as the Russian books instance): it is not a `domains.json`
  domain and has no `domain_clean_limits` entry, so exported rows carry
  domain `general` and nothing caps them.
- `extractor: plain` + `extraction_fallback` → `pymupdf4llm`
  (`max_doc_explosion: 0.5`, quarantine when unresolved)
- `max_chars: 2000` (Chinese density; keeps a full zh→fa chunk inside
  `filters.length_filter.max_fa_cjk_chars`), `split_workers: 8`
- `min_chars_per_page: 100`, `min_doc_han_ratio: 0.15`,
  `max_doc_kana_share: 0.20`
- **`repeated_glyph_cleanup: {enabled: true, min_run: 8}`** — new opt-in
  source option added on this branch (see below)
- approval: `llm.enabled: false`, `source_gate.enabled: true`;
  `math_protection.enabled: true`
- `source.ocr` left **disabled** (the OCR service and its judge are down)

### Corpus state (first ingest + approval pass, 2026-12-13)

```
documents : ACTIVE 15 | QUARANTINED 24 (all no_text_layer)   (39 PDFs)
chunks    : PENDING 18,162
approved  : true 6,913 (38.1%) | false 11,249 | NULL 0
batches   : 0   requests: 0   (nothing translated yet)
```

The 24 quarantined books are scans (10,424 pages total) with no usable text
layer; they stay quarantined until `source.ocr` is enabled and the 50005
service is up. `books/download_report.xlsx` (the download manifest) is ignored
by the ingester — it is not under a domain dir, and only PDFs are discovered.

Active books and gate approval (chunks / approved):

| Book | Pages | Chunks | Approved |
|---|---:|---:|---:|
| `0023_软件工程` | 236 | 785 | 688 (88%) |
| `0032_机械制造技术基础_第2版_` | 323 | 749 | 419 (56%) |
| `0034_电路分析基础` | 233 | 297 | 260 (88%) |
| `0038_自动控制原理_第2版_` | 324 | 6,054 | 150 (2%) |
| `105870-01` | 66 | 628 | 509 (81%) |
| `141498` | 192 | 192 | 180 (94%) |
| `385630520` | 146 | 529 | 484 (92%) |
| `6740294440162` | 515 | 795 | 388 (49%) |
| `AI_funenghuaxueshengwuxue` | 27 | 57 | 33 (58%) |
| `LinearAlgebra` | 312 | 643 | 262 (41%) |
| `[HIT教材]模拟电子技术基础` | 489 | 609 | 480 (79%) |
| `《数据库原理及应用》` | 360 | 4,229 | 1,177 (28%) |
| `人工智能导论(第2版)` | 282 | 950 | 525 (55%) |
| `无机化学 (原书第五版)` | 708 | 826 | 579 (70%) |
| `课程学习笔记第四版` | 391 | 819 | 779 (95%) |

### Investigation: running-header glyph junk (code change on this branch)

Seven of the 15 text-layer books map a running header/footer glyph to one
arbitrary character repeated dozens of times (`櫁櫁櫁…`, long runs of a PUA or
mis-mapped Han character). The paragraph text is otherwise clean, but
`repeated_character_run` rejects **every chunk that carries the header** — one
book (`141498`, 192 pages) approved only 9 of 192 chunks (5%) and would have
translated almost nothing.

`source.repeated_glyph_cleanup` (opt-in, disabled by default) strips runs of one
non-whitespace content character (`min_run`, default 8) at ingest, before
splitting. Punctuation/rule runs (`----`, `……`, `。。`, table rules) are
preserved. On this corpus it cleaned 283–9,189 chars from seven books:

- `141498`: 9 → **180** approved chunks (5% → 94%)
- `0034_电路分析基础`: 248 → 260 (86% → 88%)
- `[HIT教材]模拟电子技术基础`: 480 approved (79%)
- `LinearAlgebra`: 262, `6740294440162`: 388, `《数据库原理及应用》`: 1,177,
  `无机化学`: 579 (smaller gains)

Corpus total after cleanup: 6,913 approved vs 6,668 before (+245 chunks).
`main` without the flag is byte-identical for every existing instance.

Two books remain low-yield for source reasons, not bugs:

- `0038_自动控制原理_第2版_` (6,054 chunks, 150 approved): equation-dense
  control theory. `pymupdf4llm` emits thousands of symbol-only table cells and
  formula fragments; `low_english_latin_signal` rejects them (5,640 chunks).
  There is little running prose to translate, and rejecting the math costs no
  LLM call.
- `0032_机械制造技术基础_第2版_` (56%): 322 rejects are page numbers, running
  heads, and short labels (`low_english_latin_signal`). The approved prose is
  unaffected.

Minor observations: 362 of `0023`'s 688 approved chunks are ≤40 chars
(headings/labels) and will be translated as short fragments; the extractor also
emits Word field junk (`错误！文档中没有指定样式的文字。`). Neither blocks a
run; revisit `filters.short_text_policy` if the output looks noisy.

### Validation performed (2026-12-13, no translation calls)

- `tests/test_chinese_ingestion.py`: **195 passed** (192 existing + 3 new
  cleanup tests), run on the instance venv.
- Related suites (`source_gate`, extraction fallback, extractors, ru/fr
  ingestion): **98 passed, 3 skipped**.
- `./.venv/bin/python main.py --once --poll-only`: exit 0; 39 PDFs discovered,
  15 ACTIVE, 24 `no_text_layer`, 18,162 chunks split, approval fully evaluated
  (`NULL 0`), 0 batches — the zero-cost startup path. Re-run after the deploy:
  `glyph_cleanup=on (min_run=8)`, `root=./books`, 13 domain dirs, same counts.
- The ingest was re-run from a clean DB (`TRUNCATE … RESTART IDENTITY`,
  `translate_chunks/` recreated) with the cleanup enabled, so the state above is
  a fresh single pass, not a patch of the earlier run.

### Translation run (2026-12-14 → 2026-12-15)

The daemon ran `13:36` → `01:04` local and translated the whole approved set:

| | |
|---|---|
| Result | **DONE 6,913 / 6,913 approved** (100%), `FAILED 0`, `SUBMITTING 0` |
| Left behind | `PENDING 11,249` — all rejected by the source gate, never translated by design |
| Documents | 15 `COMPLETED`, 24 `QUARANTINED` (`no_text_layer`), 0 `ACTIVE` |
| Output | `final_translations.csv` 23.4 MB / 294,106 lines; `preprocessed_translations.csv` 22.0 MB / 268,204 lines |
| Wall clock | ~11.5 h for 6,913 chunks (~0.17 chunks/s), shared GPU with `fr_papers_pipeline` |

Two operational facts from that run:

- **Stale `SUBMITTING` leak (fixed in `6001a9c`).** One `normal` cycle logged
  "finished" while 500 approved rows stayed `SUBMITTING`; every later cycle
  settled only its own lock, so those chunks were never translated until they
  were released by hand (`UPDATE chunks SET status='PENDING' …`). The
  per-chunk cycles now sweep leftover `SUBMITTING` rows before and after every
  cycle (ARCHITECTURE §19.11), and startup recovery still covers a killed
  process.
- **`logs/daemon_zh_books.log` is unreliable on `/mnt/g` (drvfs).** Its stdout
  stream shows duplicated and overwritten lines; `logs/quick_pipeline.log`
  (rotating FileHandler) is the authoritative log. One daemon only — verified
  with `pgrep -af main.py` and an `/proc/*/fd` scan of the log file.

### OCR enabled (2026-12-15)

`source.ocr` is now on in the instance config (backup:
`config.yaml.pre-ocr.bak`), so a PDF that fails `min_chars_per_page` is sent to
dots.ocr instead of being quarantined:

```yaml
ocr:
  enabled: true
  base_url: http://127.0.0.1:50005
  timeout_seconds: 600
  quality_gate:
    enabled: true
    mode: reject
    config: local_deepseek     # judge @33000 (deepseek-4.1-flash)
    workers: 8
    min_clean_ratio: 0.2       # quarantine rather than silently gut a doc
    reject_log: ocr_gate_rejects.jsonl
```

`local_deepseek` is the same model the translator uses: `base_url:
http://127.0.0.1:33000/v1`, `model: deepseek-4.1-flash`,
`api_key_env: LOCAL_DEEPSEEK_API_KEY`. Gemma4 @40002 is **not** serving on this
host, so the gate cannot use the `local_gemma` default.

`deepseek-4.1-flash` is a **reasoning** model. The gate's default
`_JUDGE_MAX_TOKENS` of 512 is consumed entirely by reasoning
(`finish_reason=length`, `content=None`), which the gate records as
`judge_unparseable` and rejects: measured on 2026-12-15, `0041_飞行原理.pdf`
scored a 0.02 clean ratio and 210/223 chunks failed to parse. The instance now
sets `local_deepseek.max_tokens: 8192`, which leaves room for reasoning + JSON;
re-judging 23 of those chunks gave 17 kept / 6 rejected, so the verdicts are
sound once the budget is enough. `min_clean_ratio: 0.2` stays deliberate: the
judge prompt in `ocr_quality_gate.py` is word/Cyrillic-tuned (`"scanned Russian
books"`), so a wholesale rejection of a Chinese scan must quarantine visibly
instead of producing a three-chunk document.

Validated on the live services (2026-12-15, no DB writes):

- OCR: 4-page slice of the quarantined `LinearAlgebra.pdf` → 4,638 chars, Han
  ratio 0.76, clean Chinese including tables (as HTML), 10 s.
- Judge: 5 chunks of that text → **3 kept / 2 rejected**, and both rejections
  are real artifacts (garbled `授课量子涨落选讲`, stray `r>` markup, a cut table
  row), ~2.6 s/chunk. So the Russian-tuned prompt still separates clean from
  dirty Chinese; making it language-aware remains a follow-up.
- Gate wiring: `PdfIngesterWorker` builds
  `reject:deepseek-4.1-flash`, `min_clean_ratio=0.2`, cache
  `translate_chunks/ocr_cache`, store `translate_chunks/ocr_store`, reject log
  `ocr_gate_rejects.jsonl`.

### Endpoint move (2026-12-17)

`127.0.0.1:40004` stopped serving this instance's gateway model; the translator
and the OCR judge now point at `http://127.0.0.1:33000/v1` with
`model: deepseek-4.1-flash`. The gateway authenticates, so the instance carries
its own key in `.env` as `LOCAL_DEEPSEEK_API_KEY` and both `translate.llm` and
`local_deepseek` reference it. Backups: `config.yaml.pre-33000.bak`,
`.env.pre-33000.bak`. Verified before any restart: `GET /v1/models` lists
exactly `deepseek-4.1-flash`, one chat completion returns 200, and the gate's
own `_Endpoint` (JSON-schema judge prompt) parses a strict verdict through the
new endpoint with `max_tokens: 8192`. The daemon was **not** running at the time
and remains stopped; the 24 quarantined scans still need the re-queue below.

### Next: re-queue the 24 scans

The quarantined rows must be removed before the ingester retries them
(`discover_pdfs` skips every rel_path already in `documents`):

```bash
cd /mnt/g/Translator/projects/abaspour_test/zh_books_pipeline
./.venv/bin/python scripts/reingest_no_text_layer.py           # dry run: 24 docs
./.venv/bin/python scripts/reingest_no_text_layer.py --apply
setsid nohup ./.venv/bin/python main.py >> logs/daemon_zh_books.log 2>&1 < /dev/null &
```

Scale: **10,424 scanned pages** across those 24 books, at ~5 s/page OCR plus
~2.6 s/chunk judge time — tens of hours of GPU work, all cached by PDF sha256
so a gate quarantine can be retried without re-OCR.

### Deploy notes

- Instance code is `6001a9c`; a redeploy from `main` alone would drop
  `repeated_glyph_cleanup`, the 141498 fix and the `SUBMITTING` sweep. Deploy
  the branch or merge it first.
- Start: `nohup .venv/bin/python main.py >> logs/daemon_zh_books.log 2>&1 &`
  from the instance dir (prefer `setsid` so an SSH drop cannot kill it).

---
---

## 7. Instance 6 — `fr_books_pipeline` (French books, fr→fa)

Prepared 2026-12-21. Code was unpacked on 2026-12-20 16:22 (`main` @
`cdc9274`); the config was written, the database initialized, and the corpus
re-homed on 2026-12-21. The daemon started the same day at 19:12, ingested all
43 books and is translating (state in §"First run" below). It is the long-form
French counterpart of `fr_papers_pipeline`.

| | |
|---|---|
| Path | `/mnt/g/Translator/projects/abaspour_test/fr_books_pipeline` |
| Database | `fr_books_db` (created 2026-12-21 in the `scholarpipe-postgres` container; `documents`, `chunks`, `api_batches`, `translation_requests`, `dataset_metrics`) |
| Corpus | `books/general/` — **43 French textbooks, 705 MB**; moved out of `books/` on 2026-12-21 so every PDF sits in the `general` domain dir. `books/download_report.xlsx` (the download manifest) stays at `books/` root and is ignored by the ingester |
| Input root | `./books`; only directories named in `source.domain_dirs` are walked |
| `.env` vars | `POSTGRES_URL` (= `fr_books_db`), `OPENAI_API_KEY_1`, `OPENAI_API_KEY_2`, `LOCAL_DEEPSEEK_API_KEY` (copied from `zh_books_pipeline`; the 33000 gateway validates it) |
| Code | `main` @ `cdc9274` (Dec 20 2026). md5-verified 2026-12-21 on `main.py`, `pdf_ingester.py`, `ocr_risk.py`, `preprocess_translations.py`, `source_gate.py`, `normal_translator.py`, `db_manager.py` |
| Venv | `./.venv`, Python **3.13.18**, created 2026-12-21 with `uv sync` (`/mnt/e/wsl/.local/bin/uv`). The other instances run 3.14.5 (see the deploy note below) |
| Config backups | `config.yaml.pre-fr-books.bak`, `.env.pre-fr-books.bak` (the untouched `cdc9274` defaults, 2026-12-21), `config.yaml.pre-mdf14.bak` (before the model rename, 2026-12-21 19:05) |

### Config highlights (live `config.yaml`, written 2026-12-21)

- `source_language: fr`, `target_language: fa`
- `input_root: ./books`; `domain_dirs` has **13 keys** — `general: "general"`
  plus the twelve `domains.json` taxonomy dirs (same shape as
  `zh_books_pipeline`). `general` is the deliberate uncapped exception: it is
  not a `domains.json` domain, has no `domain_clean_limits` entry, and exported
  rows carry the literal domain `general` (same as the Russian and Chinese
  books instances). Future drops can be filed under the taxonomy dirs without
  a config change.
- `backend: normal` — synchronous per-chunk chat completions, so
  `api_batches`/`translation_requests` stay empty by design and
  `documents`/`chunks` are the tables to monitor.
- `translate.llm`: local gateway `http://127.0.0.1:33000/v1`,
  `model: mdf-14`, `timeout: 300`, `max_retries: 3`,
  `api_key_envs: [LOCAL_DEEPSEEK_API_KEY]`, `disabled_keys: []`. **The model
  was renamed on this gateway on 2026-12-21**: `/v1/models` now lists
  `mdf-14` only, and the old `deepseek-4.1-flash` name answers
  `404 model_not_found` (the completion body still reports the old string, an
  alias cosmetic). The three older `normal` instances were left untouched that
  day by request, so they fail every cycle until their configs are changed
  too. The `local_deepseek` section (OCR judge, unused while OCR is off) was
  pointed at the same gateway/model with `max_tokens: 8192` so enabling OCR
  later does not hit the reasoning-budget trap (`deepseek-4.1-flash`-class
  models eat the default 512-token verdict budget on reasoning).
- `translate.normal`: `workers: 8`, `batch_size: 500`,
  `extra_body: {reasoning_effort: none}` (required for this model family;
  without it every chunk burns hidden reasoning tokens and a 500-chunk cycle
  takes hours).
- `include_domain_context: false` — every document is domain `general`, so a
  per-request context field would carry no information. Turn it on only if the
  corpus is later split into taxonomy dirs and a `book_catalog` subfield map
  exists.
- `max_chars: 4000` (Latin script, same as the French papers and Russian
  books), `split_workers: 8`
- `source.normalize.enabled: true` + `metrics_log: logs/normalize_metrics.jsonl`
  (roadmap phase 1/4; enabled on a fresh corpus, which is the cheap moment —
  no existing `source_hash`/translation to invalidate)
- `extractor: plain` + `extraction_fallback` → `pymupdf4llm`
  (`max_doc_explosion: 0.5`, quarantine when unresolved)
- `source.min_doc_latin_ratio: 0.15` (repository default; the French document
  gate then samples up to three windows with lingua, exactly as on
  `fr_papers_pipeline`)
- approval: `llm.enabled: false`, `source_gate.enabled: true`;
  `math_protection.enabled: true`
- `source.ocr` **enabled 2026-12-22** (`mode: thin_text`, `base_url:
  http://127.0.0.1:50005`, `timeout_seconds: 6000` per stream-line gap). The
  2026-12-21 decision left it off until the first ingest showed the damage: 3
  of 43 books are pure scans (`no_text_layer`, 0/0/57 chars over 228/395/350
  pages), so the fallback pays for itself over 973 pages. The gate is
  fail-closed and on: `quality_gate: {enabled: true, mode: reject, config:
  local_deepseek, workers: 8, min_clean_ratio: 0.2, reject_log:
  ocr_gate_rejects.jsonl}`. `local_deepseek` already existed in this
  `config.yaml` pointing at the 33000 gateway with `model: mdf-14` and
  `max_tokens: 8192` (a reasoning model needs the 8192 verdict budget; the
  default 512 is eaten by reasoning and every chunk comes back
  `judge_unparseable`). Pre-change config kept as `config.yaml.pre-ocr.bak`;
  DB+corpus backup `backup/2026-12-22T173605Z_pre_ocr_thin_text`.
  Verified by constructing `PdfIngesterWorker` on the instance venv:
  `ocr_enabled=True mode=thin_text gate_enabled=True judge=mdf-14
  workers=8 min_clean_ratio=0.2`.
- `domain_clean_limits` inherited from the repo, but the only domain in use is
  uncapped `general`, so no cap binds.

### Validation performed (2026-12-21, no paid calls)

- `uv sync` in the instance dir: dependencies installed into `./.venv`
  (Python 3.13.18).
- Database initialized through `db_manager.DBManager.init_db()`:
  `documents`, `chunks`, `api_batches`, `translation_requests`,
  `dataset_metrics` created, all 0 rows.
- Gateway probe with the instance's `LOCAL_DEEPSEEK_API_KEY`:
  `GET /v1/models` → 200 (`deepseek-4.1-flash` and `Qwen-3.8-27B` at the time;
  `mdf-14` only after the same-day rename); one chat completion → 200.
- `load_config()` + `build_accounts()` on the instance venv: config parses,
  `input_root=./books`, 13 domain dirs, `normalize` on, `ocr` absent,
  `fr`→`fa`, `backend: normal`, 1 LLM account built. `translate_batches/`
  created. Nothing contacted OpenAI or wrote to the DB.

### First run (2026-12-21, daemon started 19:12)

Daemon: `.venv/bin/python main.py` (pid 196392), started with
`setsid nohup … >> logs/daemon_fr_books.log 2>&1 < /dev/null &` from the
instance dir. Ingest ran inline in the first cycle (normalize is on):
**43 PDFs → 39 ACTIVE + 4 QUARANTINED**, **42,666 chunks**, approval fully
evaluated (27,222 approved / 15,444 source-gate rejects, 0 errors). At
~19:40 the state was `DONE` 498 / `PENDING` 42,168 with only the approved set
left to translate.

First translation cycle: 500 locked, 498 `DONE`, ~11.5 min wall, i.e. ~43
chunks/min at `workers: 8`; the whole 27k approved set is ~12 h of GPU time.
Two operational facts:

- The 4 quarantines are 3 genuine scans (`no_text_layer`: 0, 0 and 57 chars
  over 228/350/395 pages) and 1 `foreign_language_document
  (lingua=english conf=1.000)` on `0033_Mécanique des fluides appliquée.pdf`.
  That file is **not the book**: it is a 3-page English *book review* from
  J. Fluid Mech. 413 (2000) saved under the book's name. The quarantine is
  correct; **rejected 2026-12-23 — no re-download**, the quarantine is the
  terminal state (there is no `REJECTED` in `documentstatus`), so that title
  stays out of the corpus.
- `logs/daemon_fr_books.log` and `logs/quick_pipeline.log` carry the same
  lines on this host (`/mnt/g` drvfs); treat `quick_pipeline.log` as
  authoritative, as on `zh_books_pipeline`.

A 2-hourly health check is scheduled in the operator's OpenCode session
(daemon liveness + DB funnel + log errors + gateway model check); it restarts
the daemon if it is dead and reports, but does not edit config.

Restart / follow-up routine:

1. `pgrep -af main.py` + `readlink /proc/<pid>/cwd` to prove ownership before
   touching anything — the 33000 gateway is shared with `fr_papers_pipeline`,
   `zh_books_pipeline`, and `zh_papers_pipeline`, and all four compete for the
   same GPU slots.
2. Start: `setsid nohup ./.venv/bin/python main.py >> logs/daemon_fr_books.log
   2>&1 < /dev/null &` from the instance dir.
3. After translation, run `./.venv/bin/python rebuild_dataset_metrics.py
   --apply` (normal-mode cycles update the aggregate incrementally, which is
   what produced the doubling on the French papers instance).

### OCR round (2026-12-22, `thin_text` enabled)

Round 1 closed with three pure scans quarantined. They were recovered without
touching the 39 healthy documents:

1. Backup first: `backup/2026-12-22T173605Z_pre_ocr_thin_text` (config, corpus
   CSVs, chunks, batches, DB dump 9.9 MB). Original config kept as
   `config.yaml.pre-ocr.bak`.
2. `scripts/reingest_no_text_layer.py` dry-run, then `--apply`: 3 document rows
   deleted (0 skipped — none carried chunks). The daemon must be *stopped* for
   the restart, and its forkserver children (`pgrep -af forkserver`) die with
   it; a killed parent leaves them polling.
3. Daemon restarted (pid 1131224, 21:11:21). Ingest logs
   `ocr=http://127.0.0.1:50005 mode=thin_text … quality_gate=reject:mdf-14`.

Measured results (2026-12-22, dots.ocr at `127.0.0.1:50005`):

| book | pages | OCR wall | s/page | chars OCR'd | gate | outcome |
|---|---|---|---|---|---|---|
| `0012_Introduction à la relativité restreinte` | 228 | 1,225 s | 5.4 | 547,853 | 36/242 rejected → clean 0.851 | **COMPLETED** 206 chunks: 167 DONE, 25 FAILED, 14 rejected at approval |
| `0027_Éléments de géologie` | 395 | 1,144 s | 2.9 | 684,809 (57 embedded) | 318/395 rejected → clean **0.195** | **QUARANTINED** `ocr_quality_gate` |
| `0047_Modélisation et simulation à base d'agents` | 350 | 2,189 s | 6.3 | 1,102,046 | 165/508 rejected → clean 0.675 | **COMPLETED** 343 chunks: 248 DONE, 6 FAILED, 89 rejected at approval |

Per-page cost runs 2.9–6.3 s because it tracks ink and figure density, not page
count: the three books together took 4,558 s (4.7 s/page, 76 min). Two of the
three scans are back in the corpus (549 pages, 549 chunks, 415 translated); the
third is quarantined for cause. The OCR round ends with the corpus at **43
documents: 41 COMPLETED + 2 QUARANTINED and no approved work left**, so the
instance is work-exhausted again and its 8 workers are off the gateway.

The approval stage is the other half of the OCR cost: **14 of 206 chunks (6.8%)
on book 1 and 89 of 343 (25.9%) on book 3** were rejected as source (the same
`source_gate` rules that reject 36% of the born-digital corpus). Scanned
agent-modelling text is noisier than a typeset textbook, so the recoverable
fraction is lower — but the gate is doing its job, not misfiring: it drops what
the OCR mangled instead of translating it.

**Book 2 is a correct quarantine, not a threshold accident.** `0027`'s OCR text
opens with `Boxoft Image To PDF Demo Purchase from www.Boxoft.com` on every page
plus a Cyrillic stamp `ЭБ "Научное наследие России"` (a Russian library's
"Scientific Heritage" mark) — the file is a **demo-tool export of a
watermarked scan**, so the judge's rejects are real artifacts rather than noise.
Clean ratio 0.195 against a 0.20 floor is not a reason to lower
`min_clean_ratio`: a clean copy of the book has to be downloaded. The cached OCR
text stays usable (`--reason-prefix ocr_quality_gate` retries without re-OCR) if
a repair pass is ever wanted.

**Book 1's translation stage lost 12% of its approved chunks to math
placeholders.** Of the 192 approved chunks: 167 `DONE`, **25 `FAILED`** — every
one reached attempt 4 with `placeholder_reordered` (identical failure on all
four attempts, so no flakiness to retry away). The split is math density: failed
chunks carry a median of **74** `$` delimiters (mean 72, max 114) against 34 for
the chunks that passed. At ~37 protected spans the model regroups the placeholder
sequence and the math-contract check rejects the output. Nothing is corrupted —
the chunk is marked `__TRANSLATION_FAILED__` — but that content is missing from
the corpus. Book 3 shows the same class at a much lower rate: **6 of 254**
approved chunks (2.4%), consistent with its lighter typesetting.

One non-fatal gate error: `OCR quality gate verdict unparseable … :70` — the
mdf-14 judge's reasoning ate the verdict on a single chunk. It does not
quarantine (that needs an *unreachable* judge); the chunk fell to the retry
path. `ocr_gate_rejects.jsonl` carries one line per rejection (chunk head, the
judge's `issues`, its `summary`) and `translate_chunks/ocr_store/<sha>.jsonl`
holds the full original OCR text, so a later `mode: repair` pass needs no
re-OCR. Book 1's first rejections are the copyright page and running heads —
split words (`dans les établis-`) and reading order, exactly what a two-column
scan produces.

**Cost visible on the neighbour.** `fr_papers_pipeline` ran 41.6 chunks/min in
the cycle before OCR began and **31.4/min across 21:12→22:35** (2,581 chunks in
4,937 s), bottoming at **21.6/min** in the cycle that overlapped book 3's
high-resolution OCR. The 8 gate workers plus the page uploads share the same
33000 gateway as that round's translation, so the dip is real but bounded: OCR
finished 23:01 and no further gate work is queued.

### Deploy notes

- `./deploy.sh` protects only `config.yaml`, so the live config and `.env`
  survive a redeploy; `preprocess_translations.yaml` **is** overwritten (the
  instance copy currently matches `main` HEAD, md5 `0d834b50…`).
- The venv is 3.13.18 because `uv` no longer has a 3.14 toolchain installed on
  the host; rebuild with `uv sync --python 3.14` if byte-for-byte parity with
  the other instances matters.

### Phase 6 deploy (2026-12-23 16:40, `allow_inline_reorder` ON)

- First instance to run the T4 rule, and the corpus it was measured on: doc 44
  (`0012`) and doc 46 (`0047`) are both this instance's books.
- Code: the same five modules as `fr_papers_pipeline` plus
  `preprocess_translations.py` (the furniture cap-first fix that is already on
  `main`). Backup `backup/pre-phase6-code-2026-12-23.tar.gz`; config backup
  `backup/config.yaml.pre-inline-reorder.bak`.
- Config: `translate.math_protection.allow_inline_reorder: true`. Verified on the
  instance's own venv, not just by eye:
  `{'enabled': True, 'contract_version': 1, 'dryrun_failure_sample_limit': 20,
  'allow_inline_reorder': True}`.
- Restart changed no corpus state: `DONE` 27,448 · `FAILED` 220 · `PENDING`
  15,547 (all rejected) · approved 27,668, idle at `Next poll in 60s`. The flag
  has no work to exercise until the next ingest or a requeue of the 220 failed
  chunks, so the first real evidence is that round.
- The restart replaced one idle daemon (pid 1131224, 18.7 h) and its fork
  servers with exactly one; `fr_books` never had the duplicate-daemon problem
  `fr_papers` did.

---

## 8. Cross-Instance Notes

- **Retry policy is one layer since 2026-12-23 (`translate_accounts`).** The
  OpenAI SDK no longer gets `llm.max_retries`; it defaults to `max_retries: 0`
  and `with_api_retry` owns the policy, with `llm.sdk_max_retries` as the explicit
  opt-in. Before this, one hung request on `fr_papers` could occupy
  4 SDK attempts × 3 wrapper attempts × `timeout: 300` ≈ 60–80 min while the rest
  of its 500-chunk batch sat finished but uncommitted. Any instance deployed
  before this keeps the double retry; no config change is needed to pick the fix
  up, but a restart is required, so `fr_papers` waits for its round to end.
- **Normal backends commit per result since 2026-12-23 (`worker_extractor`).**
  `translate_many(on_result=…)` writes each chunk as its request completes, so
  a stuck request no longer holds the batch; the served CSVs are still appended
  once per cycle by `_publish_translations`. Same rollout rule: next deploy, no
  config change, `fr_papers` picks it up after its round.
- **Capping protected spans per chunk was measured and rejected (2026-12-23).**
  The round-1 band table (85.7% reject above 40 spans) made a cap look right; a
  paired A/B on the same text moved failures 28 → 28 for +38% requests, and the
  failures just moved between requests (7 whole-chunk failures cured, 21 kept a
  failing child, 2 new ones appeared). Re-sampling the identical request is not the
  lever either: 135 byte-identical pairs disagreed once, and a second sample
  recovers 4 of 28 failures at +26% requests. Nothing shipped for either; use
  `scripts/math_contract_canary.py` to re-test a chunking or retry idea before
  building it into an instance.
- **The math contract accepts inline reorder as an opt-in since 2026-12-23
  (`math_protection`, `normal_translator`, `worker_syncer`).**
  `translate.math_protection.allow_inline_reorder` (default `false`) lets an
  inline `$…$` / `\(…\)` placeholder change places with another inline
  placeholder; display spans (`$$…$$`, `\[…\]`, environments) stay pinned and
  every other rule is unchanged. This is the fix for `placeholder_reordered`,
  which was rejecting *correct* translations: 36 → 6 rejects across 549 chunks of
  two `fr_books` documents, with 30 of 30 reorder failures recovered and 131 of
  131 moved spans inline. Numbers in §7d T4 of the roadmap.
  **Live on `fr_books_pipeline` since 2026-12-23 16:40** (its own two documents
  are the sample); **deployed but off on `fr_papers_pipeline`**, since T4 has
  not been measured on papers text. Do not enable it on an instance by analogy:
  measure with `math_contract_canary.py --dump --dump-raw` plus
  `scripts/score_math_reorder_rule.py` on that corpus first.
- **Same host, same Postgres server, separate databases.** No shared state
  beyond the host. Each instance keeps its own `config.yaml` (protected),
  `.env`, `translate_chunks/` cache, `translate_batches/`, and CSVs.
- **One daemon per database** — enforced by convention only. Never start two
  submitters against one DB (double-submits the same chunks).
- **Papers instance runs older code** (`7d33769`): it predates the
  `rebuild_dataset_metrics.py` header fix (`6186bbe`), so a metrics rebuild
  on that instance would fail on the 5-column export header — deploy
  `>=6186bbe` there before rebuilding metrics. Books runs `main`
  (Dec 1 2026 re-deploy @ `5c385c0`, after the `feat/ocr-ingest` merge)
  with all fixes.
  Any fix shipped to one instance is **not** automatically present in the
  other — deploy each separately.
- Both instances list the same key env-var names; whether the underlying OpenAI
  accounts are the same is not recorded here (secret material, kept in `.env`
  on the box only).
- The dataset catalog (`docs/DATASET_CATALOG.md`) is the intended way to
  aggregate rows from both instances with stable, dedup-safe splits; document
  identity via `source_sha256` works across instances.
- Chinese support (`feat/chinese-support` @ `fd29313`) is merged into `main`, so
  `zh_papers_pipeline`, `zh_books_pipeline`, and `fr_papers_pipeline` all carry
  it. Redeploying `zh_papers_pipeline` from a pre-`fd29313` commit would
  silently drop Chinese support; redeploying either Russian instance from
  `main` is safe (all zh paths key off `source_language`).
- `feat/french-support` is merged into `main` (2026-12-19), so `main` carries
  the French paths plus the `normal.extra_body` passthrough.
  `fr_papers_pipeline` is the only instance running an `fr` source; all `fr`
  paths key off `source_language`, so deploying `main` to the ru/zh instances
  is safe and needs no extra config for them.
- **`zh_books_pipeline`** runs `main`: `feat/zh-books-ingestion` (`6001a9c`)
  is merged, so `main` carries the opt-in `source.repeated_glyph_cleanup` and
  the stale-`SUBMITTING` sweep. A redeploy from `main` now keeps both; before
  the merge it did not. Path
  `/mnt/g/Translator/projects/abaspour_test/zh_books_pipeline`, DB
  `zh_books_db`, `backend: normal`, `workers: 8`, `batch_size: 500`. Before
  the merge its code was `main` plus a hand-copied `normal_translator.py`; that
  copy is now in `main` as the `extra_body` passthrough. It shares the 33000
  gateway with `fr_papers_pipeline`, so the two compete for slots.
  On Dec 18 2026 (01:23) it got the same treatment as the French instance:
  `normal_translator.py` from `feat/french-support` (backup
  `normal_translator.py.pre-extra-body.bak`) and
  `normal.extra_body: {reasoning_effort: none}` (backup
  `config.yaml.pre-reasoning-off.bak`), daemon restarted. State at that moment:
  `DONE` 7,025 · `FAILED` 47 · `PENDING` 11,769 (all rejected by the approver,
  **0 approved pending**, so it idles after the in-flight retries). Check that
  reasoning-off is safe for its math corpus: re-translating 6 already-DONE
  TeX-protected chunks gave 4/6 valid in *both* modes (`placeholder_reordered`
  and `target_tex_invented` for the same two chunks), while `none` took 28.8 s
  and `low` 137.8 s — the rejections come from the chunks, not from the
  setting.

  **Final state (Dec 19 2026, daemon stopped 21:46 +0330, `kill -TERM` on pid
  3127287):** `DONE` **13,253** · `FAILED` **1,317** (all `attempts=4`) ·
  `PENDING` 14,639 with **0 approved** — the run is complete and nothing is
  queued. `documents` **37 `COMPLETED`** · **2 `QUARANTINED`**.
  `final_translations.csv` 13,253 rows, `preprocessed_translations.csv` 12,524
  rows (94.5 %). The 1,317 failures are math-protection rejects
  (`target_tex_invented` 4,266 log lines, `placeholder_reordered` 882, plus
  `placeholder_missing`/`unknown`/`duplicate`); re-running 8 of them with
  reasoning **on** gave **0/8 valid** (all `target_tex_invented`), the same
  outcome as with `none` — corpus/validator rejects, not the setting.
  `dataset_metrics` was rebuilt on the same day with
  `./.venv/bin/python rebuild_dataset_metrics.py --apply` (it carried the same
  doubling bug as the French instance): `exported` `__all__` = 13,253 and
  `clean` `__all__` = 12,524, 1 domain (`general`) + `__all__` per dataset.
  Note the CSV domain column is the literal `general` here, not a real
  classification.
- **`fr_books_pipeline`** (added 2026-12-21) is the sixth prod instance: `main`
  @ `cdc9274`, DB `fr_books_db`, `books/general/` (43 French textbooks, 705 MB),
  `backend: normal` on the 33000 gateway. Its model was switched to `mdf-14` on
  2026-12-21 when that gateway renamed `deepseek-4.1-flash` (old name → 404);
  the other three `normal` instances still name the old model, so they fail
  until updated. It shares the gateway with them, so all four compete for the
  same GPU slots. `include_domain_context` is off (everything is domain
  `general`) and `source.ocr` is off (3 of the 43 books are scans).

## 9. Refreshing This Snapshot

Read-only checks (run from this repo):

```bash
# which daemons, if any, are running
ssh -p 2257 hrms@hrms-wsl 'ps -eo pid,rss,etime,args | grep -E "[m]ain.py"'

# per-instance DB funnel (SELECTs only)
ssh -p 2257 hrms@hrms-wsl 'bash -s' <<'REMOTE'
for d in ru_papers_pipeline ru_books_pipeline zh_papers_pipeline fr_papers_pipeline zh_books_pipeline fr_books_pipeline; do
  echo "== $d =="
  cd /mnt/g/Translator/projects/abaspour_test/$d
  .venv/bin/python - <<'PY'
import urllib.parse as up
from pathlib import Path
env = {}
for line in Path(".env").read_text().splitlines():
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
p = up.urlparse(env["POSTGRES_URL"].replace("postgresql+psycopg://", "postgresql://", 1))
print("db:", p.path.lstrip("/"))
from sqlalchemy import create_engine, text
with create_engine(env["POSTGRES_URL"]).connect() as c:
    for t, s in [
        ("docs", "SELECT status, count(*) FROM documents GROUP BY 1"),
        ("chunks", "SELECT status, count(*) FROM chunks GROUP BY 1"),
        ("approved", "SELECT COALESCE(approved::text,'NULL'), count(*) FROM chunks GROUP BY 1"),
        ("batches", "SELECT status, count(*) FROM api_batches GROUP BY 1"),
    ]:
        print(t)
        for r in c.execute(text(s)):
            print("  ", tuple(r))
PY
done
REMOTE
```

Log tails: `logs/quick_pipeline.log` in each instance dir (rotating, 10 MB × 10).

### Round 1 result and close-out (2026-12-22)

Work-exhausted: **27,033 `DONE` + 189 `FAILED` of 27,222 approved**, 0 pending
approved, daemon (pid 196392) idle on a 600 s poll. The 189 failures all sit at
`attempt = 4` and all store the model's own `__TRANSLATION_FAILED__` marker;
their sources are tiny formula fragments (median 36 chars, 94% under 120), so
they cost almost no served rows.

The round wrote straight to the served names, so the close-out was a whole-file
regeneration rather than a promote: backup
`backup/2026-12-22T162344Z_pre_closeout_baseline/` (DB dump, both CSVs, both
configs, chunk cache, batches), then `dry-run`-equivalent regeneration, then
`rollout_instance.py swap` at `2026-12-22T163533Z`.

| | before | after |
|---|---|---|
| served rows | 23,181 | 22,863 |
| sha256 | `19db2de30a21…` | `3a6312b867be…` |
| exact duplicate `(en, fa)` pairs | 311 | 0 |
| 17-detector sum | 1.2693 | 1.2707 |

The 318-row drop is 311 cross-cycle duplicate pairs plus 8 doc-context rejects;
the audit ratios move by at most 0.0066 and the absolute flagged count falls.
Rollback is one `cp` from the backup. Full report:
[`CLOSEOUT_FR_BOOKS_2026-12-22.md`](CLOSEOUT_FR_BOOKS_2026-12-22.md).

Remaining for this instance: **nothing**. The three `no_text_layer` books were
recovered on 2026-12-22 (2 ingested, 1 correctly quarantined — see "OCR round"
above), and `0033_Mécanique des fluides appliquée.pdf` is **rejected, not
re-downloaded** (decision 2026-12-23). Every document is terminal.
