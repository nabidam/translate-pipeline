"""The retry policy is one layer, and its worst case is bounded.

Measured on `fr_papers_pipeline` (2026-12-22): `timeout: 300` plus
`max_retries: 3` reached both the OpenAI SDK and `with_api_retry`, so a single
hung request could occupy 4 × 3 × 300 s ≈ 80 min while the rest of its
500-chunk batch sat finished but uncommitted (the batch commits only after the
last request returns). These tests pin the fix: the SDK keeps no retries of its
own unless an instance asks for them, and the wrapper's attempt count is what
bounds a chunk.
"""

import httpx
import pytest
from openai import APITimeoutError

import translate_accounts
from translate_batch import with_api_retry

BASE_LLM = {"base_url": "http://127.0.0.1:9/v1", "timeout": 300, "max_retries": 3}


def _accounts(monkeypatch, **overrides):
    monkeypatch.setenv("TEST_RETRY_KEY", "sk-test")
    llm_cfg = dict(BASE_LLM, api_key_envs=["TEST_RETRY_KEY"], **overrides)
    return translate_accounts.build_accounts(llm_cfg)


def test_sdk_retries_are_disabled_by_default(monkeypatch):
    accounts = _accounts(monkeypatch)

    assert accounts.clients["TEST_RETRY_KEY"].max_retries == 0


def test_sdk_retries_can_be_opted_back_in(monkeypatch):
    accounts = _accounts(monkeypatch, sdk_max_retries=2)

    assert accounts.clients["TEST_RETRY_KEY"].max_retries == 2


def test_negative_sdk_retries_clamp_to_zero(monkeypatch):
    accounts = _accounts(monkeypatch, sdk_max_retries=-1)

    assert accounts.clients["TEST_RETRY_KEY"].max_retries == 0


def test_wrapper_attempts_are_the_whole_bound():
    """A chunk that always times out costs `max_retries` calls, not 12."""
    calls = []

    def always_times_out():
        calls.append(1)
        raise APITimeoutError(request=httpx.Request("POST", "http://127.0.0.1:9/v1"))

    with pytest.raises(APITimeoutError):
        with_api_retry(always_times_out, "probe", max_retries=3, base_delay=0.0)

    assert len(calls) == 3
