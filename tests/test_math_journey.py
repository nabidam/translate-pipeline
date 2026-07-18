import copy
import json
import os
import sys

import openai
import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fakes import (
    FakeOpenAIMessageBatch,
    FakeWireContractError,
    assert_message_batch_line,
    jsonl_file,
    make_provider_error,
)
from translate_batch import (
    RESPONSE_FORMAT,
    build_batch_line,
    build_protected_batch_line,
    parse_output_line,
)


def _protected_line(corpus_id: str = "42", chunk_idx: int = 7) -> dict:
    return build_protected_batch_line(
        corpus_id,
        chunk_idx,
        r"The result is \(x = 1\).",
        "gpt-4o-mini",
        "preserve every placeholder exactly",
    )


def _recorded_protected_line() -> dict:
    return {
        "custom_id": "43:8",
        "method": "POST",
        "url": "/v1/chat/completions",
        "body": {
            "model": "gpt-4o-mini",
            "temperature": 0,
            "response_format": copy.deepcopy(RESPONSE_FORMAT),
            "messages": [
                {
                    "role": "system",
                    "content": "preserve every placeholder exactly",
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "target": (
                                "The value is "
                                "__QP_MATH_0123456789abcdef_0000__."
                            ),
                            "math_contract_version": 1,
                        },
                        separators=(",", ":"),
                    ),
                },
            ],
        },
    }


@pytest.mark.parametrize(
    "line_factory",
    [_protected_line, _recorded_protected_line],
    ids=["real_adapter", "recorded_fixture"],
)
def test_shared_request_contract_accepts_real_adapter_and_recorded_fixture(
    line_factory,
):
    payload = assert_message_batch_line(line_factory())
    assert set(payload) == {"target", "math_contract_version"}
    assert payload["math_contract_version"] == 1


def test_protected_line_masks_raw_tex_and_never_sends_manifest():
    raw = r"The result is \(x = 1\)."
    line = _protected_line()
    payload = json.loads(line["body"]["messages"][1]["content"])
    assert raw not in payload["target"]
    assert r"\(x = 1\)" not in payload["target"]
    assert "__QP_MATH_" in payload["target"]
    assert payload["math_contract_version"] == 1
    assert "manifest" not in payload
    assert "protected_math" not in payload


def test_plain_enabled_and_disabled_lines_keep_their_contracts():
    enabled_plain = build_protected_batch_line(
        "5", 0, "Ordinary prose.", "gpt-4o-mini", "prompt"
    )
    enabled_payload = json.loads(
        enabled_plain["body"]["messages"][1]["content"]
    )
    assert enabled_payload == {"target": "Ordinary prose."}

    disabled = build_batch_line(
        "5",
        1,
        r"The result is \(x = 1\).",
        "gpt-4o-mini",
        "prompt",
    )
    disabled_payload = json.loads(
        disabled["body"]["messages"][1]["content"]
    )
    assert disabled_payload == {
        "target": r"The result is \(x = 1\).",
        "protected_math": [r"\(x = 1\)"],
    }


def test_upload_create_poll_and_download_boundaries_match_v1_shapes():
    fake = FakeOpenAIMessageBatch()
    lines = [_protected_line("42", 7), _recorded_protected_line()]
    uploaded = fake.files.create(file=jsonl_file(lines), purpose="batch")
    assert uploaded.object == "file"
    assert uploaded.id.startswith("file_")
    assert uploaded.bytes > 0
    assert uploaded.filename == "batch.jsonl"
    assert uploaded.purpose == "batch"

    batch = fake.batches.create(
        input_file_id=uploaded.id,
        endpoint="/v1/chat/completions",
        completion_window="24h",
    )
    assert vars(batch) == {
        "id": batch.id,
        "object": "batch",
        "endpoint": "/v1/chat/completions",
        "input_file_id": uploaded.id,
        "completion_window": "24h",
        "status": "validating",
        "output_file_id": None,
        "error_file_id": None,
    }
    assert fake.batches.retrieve(batch.id).status == "validating"

    first_placeholder = json.loads(
        lines[0]["body"]["messages"][1]["content"]
    )["target"].split("is ", 1)[1].rstrip(".")
    fake.complete(
        batch.id,
        {"42:7": f"نتیجه {first_placeholder} است."},
        error_ids={"43:8"},
        reverse=True,
    )
    completed = fake.batches.retrieve(batch.id)
    assert completed.status == "completed"
    assert completed.output_file_id is not None
    assert completed.error_file_id is not None

    output = fake.files.content(completed.output_file_id).text
    output_obj = json.loads(output)
    assert set(output_obj) == {
        "id",
        "custom_id",
        "response",
        "error",
    }
    corpus_id, chunk_idx, candidate = parse_output_line(
        output, "__TRANSLATION_FAILED__"
    )
    assert (corpus_id, chunk_idx) == ("42", 7)
    assert candidate == f"نتیجه {first_placeholder} است."

    error_obj = json.loads(fake.files.content(completed.error_file_id).text)
    assert error_obj["custom_id"] == "43:8"
    assert error_obj["response"] is None
    assert error_obj["error"] == {
        "code": "provider_error_code",
        "message": "provider error message",
    }


def _wrong_method(line):
    line["method"] = "GET"


def _wrong_endpoint(line):
    line["url"] = "/v1/responses"


def _wrong_body(line):
    line["body"]["unexpected"] = True


def _raw_tex_in_protected_target(line):
    payload = json.loads(line["body"]["messages"][1]["content"])
    payload["target"] = payload["target"] + r" and \(x = 1\)"
    line["body"]["messages"][1]["content"] = json.dumps(payload)


@pytest.mark.parametrize(
    "mutation, reason",
    [
        (_wrong_method, "method or endpoint"),
        (_wrong_endpoint, "method or endpoint"),
        (_wrong_body, "body fields"),
        (_raw_tex_in_protected_target, "contains raw TeX"),
    ],
)
def test_fake_rejects_invalid_request_lines(mutation, reason):
    line = _protected_line()
    mutation(line)
    fake = FakeOpenAIMessageBatch()
    with pytest.raises(FakeWireContractError, match=reason):
        fake.files.create(file=jsonl_file([line]), purpose="batch")


def test_fake_rejects_duplicate_custom_ids():
    line = _protected_line()
    fake = FakeOpenAIMessageBatch()
    with pytest.raises(FakeWireContractError, match="duplicate custom_id"):
        fake.files.create(file=jsonl_file([line, line]), purpose="batch")


def test_fake_rejects_invalid_upload_purpose():
    fake = FakeOpenAIMessageBatch()
    with pytest.raises(FakeWireContractError, match="purpose"):
        fake.files.create(file=jsonl_file([_protected_line()]), purpose="fine-tune")


@pytest.mark.parametrize(
    "endpoint, window, reason",
    [
        ("/v1/responses", "24h", "endpoint"),
        ("/v1/chat/completions", "48h", "completion window"),
    ],
)
def test_fake_rejects_invalid_batch_creation(endpoint, window, reason):
    fake = FakeOpenAIMessageBatch()
    uploaded = fake.files.create(
        file=jsonl_file([_protected_line()]), purpose="batch"
    )
    with pytest.raises(FakeWireContractError, match=reason):
        fake.batches.create(
            input_file_id=uploaded.id,
            endpoint=endpoint,
            completion_window=window,
        )


def test_fake_emits_every_documented_batch_status():
    fake = FakeOpenAIMessageBatch()
    uploaded = fake.files.create(
        file=jsonl_file([_protected_line()]), purpose="batch"
    )
    batch = fake.batches.create(
        input_file_id=uploaded.id,
        endpoint="/v1/chat/completions",
        completion_window="24h",
    )
    for status in (
        "validating",
        "in_progress",
        "finalizing",
        "completed",
        "failed",
        "expired",
        "cancelled",
    ):
        fake.set_status(batch.id, status)
        assert fake.batches.retrieve(batch.id).status == status


def test_fake_emits_reverse_missing_duplicate_malformed_and_unknown_lines():
    fake = FakeOpenAIMessageBatch()
    lines = [
        _protected_line("40", 0),
        _protected_line("41", 1),
        _protected_line("42", 2),
    ]
    uploaded = fake.files.create(file=jsonl_file(lines), purpose="batch")
    batch = fake.batches.create(
        input_file_id=uploaded.id,
        endpoint="/v1/chat/completions",
        completion_window="24h",
    )
    fake.complete(
        batch.id,
        {},
        missing_ids={"40:0"},
        duplicate_ids={"41:1"},
        reverse=True,
        include_malformed=True,
        include_unknown=True,
    )
    content = fake.files.content(
        fake.batches.retrieve(batch.id).output_file_id
    ).text
    output_lines = content.splitlines()
    parsed = [json.loads(line) for line in output_lines[:-1]]
    custom_ids = [line["custom_id"] for line in parsed]
    assert "40:0" not in custom_ids
    assert custom_ids.count("41:1") == 2
    assert "42:2" in custom_ids
    assert "999999:999999" in custom_ids
    assert output_lines[-1] == "{"


@pytest.mark.parametrize(
    "operation, status_code, error_type",
    [
        ("files.create", 500, openai.InternalServerError),
        ("batches.create", 429, openai.RateLimitError),
        ("batches.retrieve", 401, openai.AuthenticationError),
        ("files.content", 404, openai.NotFoundError),
    ],
)
def test_fake_emits_provider_errors_at_every_boundary(
    operation, status_code, error_type
):
    fake = FakeOpenAIMessageBatch()
    error = make_provider_error(
        status_code, "provider_code", "provider message"
    )
    fake.fail_next(operation, error)
    if operation == "files.create":
        call = lambda: fake.files.create(
            file=jsonl_file([_protected_line()]), purpose="batch"
        )
    else:
        uploaded = fake.files.create(
            file=jsonl_file([_protected_line()]), purpose="batch"
        )
        if operation == "batches.create":
            call = lambda: fake.batches.create(
                input_file_id=uploaded.id,
                endpoint="/v1/chat/completions",
                completion_window="24h",
            )
        else:
            batch = fake.batches.create(
                input_file_id=uploaded.id,
                endpoint="/v1/chat/completions",
                completion_window="24h",
            )
            if operation == "batches.retrieve":
                call = lambda: fake.batches.retrieve(batch.id)
            else:
                fake.complete(batch.id, {})
                output_id = fake.batches.retrieve(batch.id).output_file_id
                call = lambda: fake.files.content(output_id)
    with pytest.raises(error_type) as caught:
        call()
    assert caught.value.status_code == status_code
