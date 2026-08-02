# Engineering Conventions

## Scope and automation

Keep the flat Python repository and CPython 3.11 compatibility. Task 0 must put
machine-checkable rules in Ruff/mypy configuration rather than repeating them
here: import order, formatting, unused code, unsafe broad exceptions, and type
errors at new public boundaries. Prose below covers architectural intent that a
linter cannot infer.

## Naming and boundaries

- Modules, functions, variables, event keys, and validation reasons use
  `snake_case`; classes and dataclasses use `PascalCase`; constants use
  `UPPER_SNAKE_CASE`.
- Stable external/internal reason strings are lowercase identifiers and are
  append-only after release.
- `math_protection.py` owns all span, manifest, placeholder, validation,
  restoration, and formula-only logic. Workers orchestrate I/O and disposition;
  they never reproduce domain rules.
- `operator_output.py` owns semantic terminal/report tokens and formatting.
  Domain code returns structured data and never formats operator messages.
- Private helpers start with `_`. Add a new public abstraction only when two
  real callers need the same contract.

## Pipeline stage responsibilities

The pipeline is three stages with fixed ownership. A chunk's identity is frozen
at ingest and everything downstream keys off it, so responsibilities must not
leak across stages:

- **Ingester** (`pdf_ingester.py`) — turns a PDF into chunks: extract text
  (`extractors.py` backend), split/pack into `chunk_idx`-addressed units, write
  the chunk cache and PENDING rows. It decides chunk *boundaries* and nothing
  else. It may consult `source_gate` **only as a packing-boundary hint** (isolate
  a junk unit into its own chunk so it can't taint packed prose) and must **never
  drop or reject** content — every chunk it produces reaches the approver.
  The one thing it does own is **document admission**: whether a PDF becomes a
  document at all (`DocumentStatus.QUARANTINED` + `quarantine_reason`, no chunks
  written) — `no_text_layer`, `extraction_error`, `extraction_exploded`,
  `duplicate_sha256`. That is not chunk filtering: it is a whole-file decision
  that must happen before chunk identity exists, and it stays auditable as a
  documents row. The boundary: **per-chunk keep/reject is the approver's, per-file
  admission is the ingester's.** A rule that inspects chunk text to decide its
  fate belongs in `source_gate`, never here.
- **Approver** (`worker_approver.py`) — the one place that keeps or rejects a
  chunk (`approved` True/False), via `source_gate` (deterministic) plus optional
  LLM. Runs before the syncer, so rejected chunks never translate.
- **Syncer** (`worker_syncer.py`) — batches and translates approved chunks; it
  neither re-chunks nor re-approves.

`translate_text.py` stays free of gate *vocabulary*. Its only gate awareness is
the generic `block_gate` callable it is handed — a predicate it never
interprets. Do not teach the chunker what any individual rule looks for (no
reference-heading regex, no boilerplate markers): a rule expressed there is a
second implementation of the gate in the one stage that must not reject
anything, and it drifts from the real rule silently. Decided 2026-07-29 after an
attempt to split chunks at a `References` heading to stop a bibliography from
being packed together with the prose before it.

Rule for future work: **any rejecting / dropping / cleaning / filtering rule is a
`source_gate` rule enforced by the approver.** Add the rule to `source_gate.py`
(single source of truth) — do not add ad-hoc drops in the ingester or syncer. The
ingester automatically benefits (same gate as a boundary hint); the syncer stays
dumb. `source_gate` reason strings are lowercase and append-only after release.

Every gate rule is **config-driven** for a dynamic, code-free workflow: it reads
its `enabled` flag and thresholds from the gate config file
(`preprocess_translations.yaml`, under `filters.<rule>`) via `pp.is_enabled` /
`pp.cfg_get`, so a rule can be toggled or tuned without a code change. No rule
hardcodes thresholds. (Example: `filters.foreign_language_filter` with `enabled`,
`min_words`, `min_confidence`, `languages`.)

## Folder and dependency rules

- Production modules stay at repository root; tests live in `tests/` and mirror
  module names.
- Pure domain modules may import only the standard library and `pylatexenc`.
- Dry-run code may import the protection core, read-only cache iteration, report
  formatting, argparse/JSON/hashing, and nothing that initializes persistence,
  workers, dotenv, HTTP, or provider clients.
- Migrations are explicit idempotent root scripts matching the current project
  style. Do not introduce a migration framework in this cycle.
- Tests may import shared fakes from `tests/fakes.py`; production modules must
  never import from `tests`.

## Types and data

- Use frozen dataclasses and enums for closed domain results; use `None` only
  where absence is part of the contract.
- Parse persisted/provider data into a closed typed shape at the boundary.
  Reject extra or malformed manifest fields before domain use.
- Preserve raw source as `str`; byte-identical means equality after UTF-8
  encoding. Never normalize protected slices.
- Canonical manifest JSON uses sorted keys and compact separators. Persist the
  request-time value once; never reconstruct or repair it.

## Error handling and observability

- Expected unsafe content returns a structured result with one stable primary
  reason. Programming errors and impossible internal states raise a narrow typed
  exception.
- Catch exceptions only where the caller can add disposition: request,
  transaction, provider line, batch, or process. Preserve sibling-line
  isolation.
- Acceptance/rejection updates the request and chunk in one transaction. Failed
  commits leave retryable durable state, never partial `DONE`.
- Use parameterized logging with stable event/reason keys and identifiers.
  Never log secrets, full source/target text, provider bodies, manifest JSON, or
  raw protected spans.

## Test strategy

| Layer | Verifies | Framework/harness |
|---|---|---|
| `[unit]` | Pure examples, properties, precedence, parsing, formatting, argument validation | `pytest`, Hypothesis |
| `[integration]` | SQLAlchemy state, atomicity, restart, retry, legacy/reuse, disabled compatibility | `pytest`, SQLite `FakeDB`, temporary directories |
| `[contract]` | OpenAI Message Batch v1 shapes and forbidden dry-run dependencies | `pytest`, `FakeOpenAIMessageBatch`, import/write/network sentinels |
| `[e2e@final]` | UX F1–F4 through real workers and production composition seams | `pytest` journey tests using `FakeDB`, retained temp artifacts, `FakeOpenAIMessageBatch` |

Test names describe behavior (`test_invalid_cached_math_is_not_fanned_out`).
One test owns one reason for failure. Prefer real domain functions and adapters;
mock only I/O seams, clocks, and fault injection. Every bug fix begins with a
failing regression. Generated cases use fixed profiles/bounds and must be
reproducible.

Focused tests may run during implementation. The one full completion sequence
is:

```bash
uv run pytest -q
uv run python math_protection_dryrun.py --self-test
uv run python math_protection_dryrun.py --chunks-dir translate_chunks --limit 1000
git diff --check
```

There is no demo gate, manual walkthrough, or live-provider canary.

## Commits and changes

- Use imperative Conventional Commit subjects: `feat:`, `fix:`, `test:`,
  `docs:`, `refactor:`, or `chore:`.
- Keep one coherent plan chunk per commit when practical; never mix unrelated
  cleanup or generated artifacts.
- Preserve backward compatibility behind the feature flag. A changed contract
  requires synchronized updates to SPEC, PRD, UX, ARCHITECTURE, PLAN, tests, and
  operator documentation before implementation continues.
