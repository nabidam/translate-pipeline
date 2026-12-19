# Production Instances: hrms-wsl

Reference document for the `quick_pipeline` instances on the production host
(two Russian pipelines plus the prepared Chinese and French ones). This is the single source of truth for *where each instance
lives and what state it is in*; the root [README](../README.md) describes how
the pipeline itself works.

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
| Access | `ssh -p 2256 hrms@hrms-wsl` |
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
| ru_books_pipeline | `feat/ocr-ingest` @ `0d5cde0` (Nov 25 2026 OCR rollout re-deploy) | `main.py` md5-verified by `deploy.sh` on every deploy; supersedes `c493708` (Nov 15 second pass); adds the OCR fallback + quality gate (`69cb20b`) and the Picture-block client fix (`0d5cde0`) |
| zh_papers_pipeline | `feat/chinese-support` @ `fd29313` (Dec 1 2026) | deployed with `./deploy.sh`; branch is **not on `main` yet** |
| fr_papers_pipeline | `feat/french-support` @ `3237333` (Dec 11 2026; Round-1 fixes, Round-2 PASS) | `main.py` md5-verified by `deploy.sh`; branch is **not on `main` yet** |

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
| Code | branch `feat/chinese-support` @ `fd29313` (deployed Dec 1 2026 with `./deploy.sh --clean --dir .../zh_papers_pipeline`). **Not on `main` yet.** |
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
2. `./deploy.sh --clean --dir .../zh_papers_pipeline` after merging
   `feat/chinese-support` (or keep deploying the branch commit).
3. Start the daemon in the background; the first cycle submits batches
   (cost). A canary (a few documents, then `--poll-only`) is the cheap path.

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
| Code | branch `feat/french-support` (Round-1 fixes + Round-2 PASS; docs and the `normal.extra_body` fix through `9bae0a9`), installed by copying changed files into the instance; **not on `main` yet** |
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

## 6. Cross-Instance Notes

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
- `zh_papers_pipeline` is the only instance running `feat/chinese-support`
  (merged into `main` only after review). Its `preprocess_translations.yaml`
  is deployed from that branch, so redeploying it from an older commit would
  silently drop Chinese support; redeploying either Russian instance from this
  branch is safe (all zh paths key off `source_language`).
- `fr_papers_pipeline` is the only instance running `feat/french-support`
  (same rule: keep deploying the branch until it merges). All `fr` paths key
  off `source_language`, so deploying that branch to the ru/zh instances is
  safe, but no redeploy is needed for them.
- **`zh_books_pipeline`** has no section of its own yet (path
  `/mnt/g/Translator/projects/abaspour_test/zh_books_pipeline`, DB
  `zh_books_db`, `backend: normal`, `workers: 8`, `batch_size: 500`). Its code
  is `main` plus a hand-copied `normal_translator.py`, and it shares the
  33000 gateway with `fr_papers_pipeline`, so the two compete for slots.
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

## 7. Refreshing This Snapshot

Read-only checks (run from this repo):

```bash
# which daemons, if any, are running
ssh -p 2256 hrms@hrms-wsl 'ps -eo pid,rss,etime,args | grep -E "[m]ain.py"'

# per-instance DB funnel (SELECTs only)
ssh -p 2256 hrms@hrms-wsl 'bash -s' <<'REMOTE'
for d in ru_papers_pipeline ru_books_pipeline zh_papers_pipeline fr_papers_pipeline; do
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
