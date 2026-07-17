# Billing hard limit handling

Reference for how this pipeline classifies and reacts to OpenAI's
`billing_hard_limit_reached` error, and what a later version should improve.
Applied 2026-07-17.

## The error

When an account's monthly billing hard limit is reached, `files.create` /
`batches.create` fail with **HTTP 400** (`openai.BadRequestError`, *not* a
429):

```json
{
  "error": {
    "code": "billing_hard_limit_reached",
    "message": "Billing hard limit has been reached",
    "type": "invalid_request_error"
  }
}
```

## Behavior before the fix (inherited from s2orc v1)

1. `is_daily_limit_error()` only matched `token_limit_exceeded` / `enqueued` /
   `queue limit`, so the billing 400 was treated as *transient*: retried 3×
   with backoff inside `with_api_retry` — pointless, the limit never clears.
2. The raised error rolled the locked chunks back to PENDING (safe, no data
   loss) — but the account was **never** marked exhausted:
   `AccountPool.mark_exhausted` was never called anywhere in the extractor.
3. `_get_available_account` always returns the first available key, so the
   next cycle picked the *same* billed-out key, rebuilt and re-uploaded the
   full batch file, and failed again — every backoff interval (up to every 10
   minutes), forever. Remaining healthy keys were never rotated to, and the
   daemon's `all_exhausted` → sleep-to-UTC-midnight path could never trigger.

Net effect: no data corruption, but dead key rotation and endless wasted
upload churn.

## The fix

Two changes:

**`translate_batch.py` — classify billing errors as account-exhausting.**
`is_daily_limit_error()` additionally matches (case-insensitive, against the
error's `code` and `message`):

- `billing_hard_limit_reached`
- `billing hard limit`

`with_api_retry` already re-raises immediately for anything this function
matches, so billing errors now fail fast with zero retries.

**`worker_extractor.py` — mark the key exhausted and rotate.**
`run_submission_cycle`'s failure handler now checks the raised error; when it
is an account-exhausting one (`RateLimitError` or matching `BadRequestError`)
it calls `accounts.pool.mark_exhausted(env, today)` before the usual
rollback. Consequences:

- next cycle, `_get_available_account` skips the exhausted key and uses the
  next one in `api_key_envs` order;
- when every key is exhausted and no batches are in flight, the main loop's
  existing `accounts.pool.all_exhausted(today)` check fires and the daemon
  sleeps until UTC midnight;
- in-flight batches on the exhausted key keep being polled (polling costs
  nothing and uses the batch's own `env_key`).

Chunk rollback to PENDING is unchanged: a billing failure never loses work.

## Tests

`tests/test_pipeline.py`:

- `test_billing_hard_limit_is_account_exhausting` — classifier accepts the
  billing 400 and still rejects ordinary 400s.
- `test_extractor_marks_account_exhausted_on_billing_error` — a submission
  failing with the billing error exhausts the key in the pool and rolls the
  locked chunks back.

## Known limitations / guidance for later versions

- **Exhaustion is per-UTC-day, but a billing hard limit is per-month.** The
  pool forgets exhaustion at midnight, so a billed-out key is retried once
  per day (one cheap failed upload per key per day) until its limit resets or
  is raised. Acceptable waste at this scale; a later version should persist a
  distinct `billing_exhausted` state that is only cleared manually or by a
  successful call, instead of daily.
- **Exhaustion state is in-memory.** A daemon restart forgets it and retries
  each key once. Harmless (one failed call re-marks it) but a later version
  keeping account state in the database would make it observable in
  dashboards too.
- **Detection is string/code matching.** If OpenAI renames the code, the
  error degrades to the old retry-then-rollback path (safe, just noisy).
  Keep the match list in `is_daily_limit_error` up to date.
- The v2 architecture doc in the s2orc repo models this properly as a
  `CapacityError` with per-account durable availability — use that shape if
  this pipeline is ever migrated.
