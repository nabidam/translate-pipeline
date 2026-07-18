# Operator Interface Design Contract

## Direction

**Precise, conservative, auditable.** Reference the dense clarity of pytest
summaries, Ruff diagnostics, and systemd journal records. The deliberate visual
signature is a stable left-to-right record spine:
`time | level | component | event | identifiers | outcome`. Persian/source
content never appears in routine records, so bidi text cannot destabilize the
operator scan path.

This is a terminal and log contract, not a graphical interface. S1 uses the
existing logging composition; S2/S3 use deterministic line-oriented reports.
Color is optional enhancement only. Labels, ordering, reason keys, counts, and
exit status carry all meaning.

## Token table

Until implementation emits `operator_output.py`, this section is the single
source for exact values. After that handoff, exact values and contrast ratios
live only in `operator_output.py`; this document retains token roles and usage
rules by name.

### Semantic color tokens

| Token | Value | Role |
|---|---:|---|
| `color-bg-light` | `#FFFFFF` | Light terminal/report background reference |
| `color-surface-light` | `#F6F8FA` | Light grouped-summary surface |
| `color-fg-light` | `#1F2328` | Light primary text |
| `color-muted-light` | `#59636E` | Light secondary metadata |
| `color-accent-light` | `#0969DA` | Light active phase and focus |
| `color-success-light` | `#116329` | Light accepted/pass |
| `color-warning-light` | `#7D4E00` | Light retry/degraded |
| `color-danger-light` | `#CF222E` | Light rejected/fail |
| `color-bg-dark` | `#0D1117` | Dark terminal/report background reference |
| `color-surface-dark` | `#161B22` | Dark grouped-summary surface |
| `color-fg-dark` | `#F0F6FC` | Dark primary text |
| `color-muted-dark` | `#9198A1` | Dark secondary metadata |
| `color-accent-dark` | `#58A6FF` | Dark active phase and focus |
| `color-success-dark` | `#3FB950` | Dark accepted/pass |
| `color-warning-dark` | `#D29922` | Dark retry/degraded |
| `color-danger-dark` | `#FF7B72` | Dark rejected/fail |

### Text-on-background contrast

| Use | FG | BG | Contrast |
|---|---|---|---:|
| Light primary | `color-fg-light` | `color-bg-light` | 15.80:1 |
| Light secondary | `color-muted-light` | `color-bg-light` | 6.11:1 |
| Light active | `color-accent-light` | `color-bg-light` | 5.19:1 |
| Light pass | `color-success-light` | `color-bg-light` | 7.39:1 |
| Light retry | `color-warning-light` | `color-bg-light` | 7.09:1 |
| Light fail | `color-danger-light` | `color-bg-light` | 5.36:1 |
| Light surface text | `color-fg-light` | `color-surface-light` | 14.84:1 |
| Dark primary | `color-fg-dark` | `color-bg-dark` | 17.39:1 |
| Dark secondary | `color-muted-dark` | `color-bg-dark` | 6.50:1 |
| Dark active | `color-accent-dark` | `color-bg-dark` | 7.49:1 |
| Dark pass | `color-success-dark` | `color-bg-dark` | 7.45:1 |
| Dark retry | `color-warning-dark` | `color-bg-dark` | 7.50:1 |
| Dark fail | `color-danger-dark` | `color-bg-dark` | 7.51:1 |
| Dark surface text | `color-fg-dark` | `color-surface-dark` | 15.89:1 |

### Typography, spacing, shape, and motion tokens

| Token | Value | Role |
|---|---:|---|
| `font-mono` | `ui-monospace, SFMono-Regular, Consolas, Liberation Mono, monospace` | All terminal and log output |
| `type-body` | `14px/20px` | Interactive terminal default when controlled |
| `type-compact` | `12px/16px` | Dense metadata when controlled |
| `type-summary` | `16px/24px` | Report result when controlled |
| `space-1` | `4px` | Inline separation |
| `space-2` | `8px` | Record field separation |
| `space-3` | `12px` | Compact group separation |
| `space-4` | `16px` | Report section separation |
| `space-6` | `24px` | Major report separation |
| `radius-none` | `0px` | Plain terminal/log surface |
| `radius-panel` | `4px` | Optional Rich panel only |
| `shadow-none` | `none` | All terminal/log output |
| `motion-instant` | `0ms` | Logs and report updates |
| `motion-progress` | `120ms linear` | Optional count-only progress refresh |

## Semantic usage

- `color-fg` resolves to the current theme's primary token;
  `color-muted`, `color-accent`, `color-success`, `color-warning`, and
  `color-danger` resolve the same way.
- `color-success` accompanies `PASS`, `accepted`, or `DONE`.
  `color-warning` accompanies retry/degraded outcomes. `color-danger`
  accompanies `FAIL`, rejected, corrupt, or terminal outcomes.
- Never color identifiers, source-derived data, or entire log lines. Color only
  the short semantic label so copying and searching remain stable.
- When terminal theme detection is unavailable, use no color. File logs are
  always plain text.
- The type system is monospace only. Hierarchy comes from ordering, labels,
  whitespace tokens, and concise summaries, not decorative display type.
- S1 uses `space-2` between record fields. S2/S3 use `space-4` between report
  sections and `space-2` inside count rows.
- Motion is absent in file logs and final reports. If S3 emits progress,
  `motion-progress` updates one count-only line and respects reduced-motion by
  falling back to `motion-instant`.

## Component inventory and states

| Component | Default | Hover | Focus-visible | Active | Disabled |
|---|---|---|---|---|---|
| CLI mode/arguments | Parsed command and explicit mode label | Not applicable in a shell | Host shell owns focus; no app override | Active mode appears in invocation summary | Unsupported combinations fail with usage and nonzero exit |
| Daemon log record | Plain structured record | Not applicable | Host terminal owns focus | Current phase uses event key and optional accent token | Suppressed detail stays absent, not dimmed |
| Summary count row | Label, integer, stable order | Not applicable | Host terminal owns focus | Nonzero exceptional counts use semantic label token | Zero remains visible when required by UX |
| Validation/failure record | Reason, identifiers, attempt, disposition | Not applicable | Host terminal owns focus | Retry/fail label uses warning/danger role | Sensitive payload fields are never rendered |
| Final result | `PASS` or `FAIL`, totals, exit status | Not applicable | Host terminal owns focus | Semantic success/danger role | Cannot be omitted; partial execution is `FAIL` |

There are no pointer-driven controls, links, menus, dialogs, or app-managed
focus targets in this cycle. Shell selection, scrolling, and focus remain host
terminal behaviors.

## Data-view states

| View | Loading | Empty | Error |
|---|---|---|---|
| S1 daemon operations | Emit current startup/poll phase and safe identifiers | Zero protected/in-flight counts are normal; existing idle/backoff remains | State stable reason and retry/terminal disposition; startup/config failure exits |
| S2 self-test | Immediate local processing; no spinner | Empty fixture set is `FAIL` | Print bounded fixture ID, stage, stable reason, then `FAIL` |
| S3 cache audit | Optional count-only progress | Zero examined records is `FAIL` | Count malformed/unreadable input, print bounded identifiers, then `FAIL` |

Success is summarized. Failure details are bounded. No state prints secrets,
complete request/response bodies, full source/target text, or raw protected
spans.

## Layout and density

- S1 is one record per line using the stable record spine. Preserve the existing
  timestamp, level, and component widths; append structured event data after
  them.
- S2/S3 follow invocation, discovery/fixture counts, grouped outcomes, bounded
  failures, final result. Do not interleave per-record successes.
- Terminal width is fluid. Keep the stable key and identifiers before optional
  detail so narrow terminals retain the action.
- At narrow widths, allow host wrapping; do not truncate reason keys,
  identifiers, totals, or disposition. At wide widths, do not create columns
  that depend on terminal measurement.
- Failure samples use the configured bound. Detailed evidence remains in
  existing durable storage, not the report.

## Hard rules

- Components use semantic tokens only; no raw color, size, spacing, font,
  radius, shadow, or motion value outside the token source.
- Every text/background pair meets WCAG AA. Information never depends on color.
- App-managed focus, if introduced later, must be visibly distinct through
  `color-accent` plus a non-color marker.
- Use stable words and reason keys. Avoid cards, gradients, badges, decorative
  banners, excessive separators, conversational copy, and animated spinners.
- Preserve copy/paste and machine search: styling must not alter text bytes in
  redirected or file output.
