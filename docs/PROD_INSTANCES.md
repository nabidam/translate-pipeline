# Production Instances: hrms-wsl

Reference document for the two `quick_pipeline` instances running on the
production host. This is the single source of truth for *where each instance
lives and what state it is in*; the root [README](../README.md) describes how
the pipeline itself works.

**Last verified:** 2026-11-15 ~10:00 (host local time), via read-only SSH
inspection + read-only PostgreSQL queries. Neither daemon was running at
verification time.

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
`quick_pipeline-<commit>[_<ns>[_<pid>]].tar.gz`. Newest:
`quick_pipeline-7d33769_*.tar.gz` (Nov 13 19:11 → papers instance).

Code revisions were pinned by md5-comparing remote files against git blobs:

| Instance | Running code | Verified files |
|---|---|---|
| ru_papers_pipeline | `7d33769` (Nov 13 2026 deploy) | `preprocess_translations.py`, `source_gate.py`, `pdf_ingester.py`, `worker_approver.py`, `translate_batch.py` all match `7d33769` |
| ru_books_pipeline | `2aa2666` (Nov 5 2026 deploy) | same 5 files match `2aa2666` — **predates** `69370cb` (ru source-language gating) and `7d33769` (remediation script) |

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

### State snapshot (2026-11-15)

```
documents : ACTIVE 42,858 | COMPLETED 9,889 | QUARANTINED 13,395   (total 66,142)
chunks    : PENDING 4,671,357 | DONE 201,268 | FAILED 520          (total 4,873,145)
approved  : true 799,450 | false 4,073,695 | NULL 0                (fully evaluated)
batches   : 54 COMPLETED, 0 in flight
```

By domain (chunks): Physics 4,664,865 (42,858 ACTIVE docs) · Mathematics 133,562 ·
Electrical/EE 59,555 · Earth/Env 11,827 · Chemical 3,336.

Quarantine reasons (total 13,395): `no_text_layer` 6,820 (scanned PDFs, no
OCR in this pipeline) · `foreign_language_document (non-Russian)` **6,547**
(result of the Nov 13 remediation run,
`scripts/remediate_english_russian_pipeline.py`) · `extraction_exploded` 23 ·
`duplicate_sha256` 5.

The DB also holds 16 `documents_bak_*` / `chunks_bak_*` tables from the
Nov 1 per-domain case unification (one pair per domain, two naming variants
for chemical/earth/electrical) — see `prod_state.py` to list them.

Metrics: `exported` 201,268 (Physics 150,019) · `clean` 149,631 (Physics 109,889).
Physics clean count is **over its 100,000 cap** → approver logs
`Approval skipping capped domains: ['Physics']` and stops approving/submitting
Physics rows (matches the Nov 4 shutdown log).

Outputs: `final_translations.csv` 555 MB, `preprocessed_translations.csv` 516 MB
(last written Nov 3). Last daemon activity: **Nov 4 10:11 — interrupted,
shutting down**. Daemon not running as of Nov 15.

---

## 3. Instance 2 — `ru_books_pipeline` (Russian books, ru→fa)

| | |
|---|---|
| Path | `/mnt/g/Translator/projects/abaspour_test/ru_books_pipeline` |
| Database | `ru_books_db` |
| Corpus | Russian books (long-form, 158–567+ pages) |
| Input root | `./books/` — single dir `general` → domain label `"general"` (custom label, **not** a `domains.json` taxonomy key) |
| `.env` vars | `POSTGRES_URL`, `OPENAI_API_KEY_1`, `OPENAI_API_KEY_2` |

### Config highlights (live `config.yaml`, edited Nov 8 14:22)

Differences vs the papers instance:

- `extractor: **pymupdf4llm**` (primary backend; fallback also `pymupdf4llm`)
- `domain_clean_limits: {}` — no caps
- `poll_workers: 1`, `submit_workers: 1` (papers runs 5/5)
- `backend: batch`; a `codex` section (gpt-6-luna, proxy `127.0.0.1:10808`) is present but unused
- otherwise same: ru→fa, `gpt-4o-mini`, KEY_1 disabled, source gate on, LLM approval off, math protection on

### State snapshot (2026-11-15)

```
documents : ACTIVE 88 | COMPLETED 4 | QUARANTINED 57   (total 149)
chunks    : PENDING 542,293 | DONE 3,757               (total 546,050)
approved  : NULL 384,845 (70.5%) | false 150,387 | true 10,818
batches   : 1 COMPLETED (db_batch_20261108134012.jsonl, 24 MB), 0 in flight
```

All 57 quarantined docs are `no_text_layer` (scanned books). All 10,818
approved chunks are PENDING — nothing submitted after the single Nov 8 batch
produced the 3,757 DONE rows.

Metrics: `exported` 3,757 · `clean` 2,559. Outputs: `final_translations.csv`
22 MB, `preprocessed_translations.csv` 20 MB (Nov 8). 92 chunk-cache files, 1
batch file.

Last run: **Nov 8 16:23, `--poll-only` + run-once** — processed the one
in-flight batch, marked 4 fully-terminal documents COMPLETED, skipped
submission, exited. Daemon not running as of Nov 15.

---

## 4. Cross-Instance Notes

- **Same host, same Postgres server, separate databases.** No shared state
  beyond the host. Each instance keeps its own `config.yaml` (protected),
  `.env`, `translate_chunks/` cache, `translate_batches/`, and CSVs.
- **One daemon per database** — enforced by convention only. Never start two
  submitters against one DB (double-submits the same chunks).
- **Books instance runs stale code** (`2aa2666`): it lacks the ru
  source-language gating hardening (`69370cb`) and the English-contamination
  remediation tooling (`7d33769`). Any fix shipped to the papers instance is
  **not** automatically present in the books instance — deploy each
  separately.
- Both instances list the same key env-var names; whether the underlying OpenAI
  accounts are the same is not recorded here (secret material, kept in `.env`
  on the box only).
- The dataset catalog (`docs/DATASET_CATALOG.md`) is the intended way to
  aggregate rows from both instances with stable, dedup-safe splits; document
  identity via `source_sha256` works across instances.

## 5. Refreshing This Snapshot

Read-only checks (run from this repo):

```bash
# which daemons, if any, are running
ssh -p 2256 hrms@hrms-wsl 'ps -eo pid,rss,etime,args | grep -E "[m]ain.py"'

# per-instance DB funnel (SELECTs only)
ssh -p 2256 hrms@hrms-wsl 'bash -s' <<'REMOTE'
for d in ru_papers_pipeline ru_books_pipeline; do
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
