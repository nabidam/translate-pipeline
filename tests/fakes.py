import io
import json
import re
from copy import deepcopy
from types import SimpleNamespace

import httpx
import openai

from math_protection import ProtectionMode, mask


_CUSTOM_ID_RE = re.compile(r"[0-9]+:[0-9]+")
_PLACEHOLDER_RE = re.compile(r"__QP_MATH_[0-9a-f]{16}_[0-9]{4}__")
_RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "translation",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {"fa": {"type": "string"}},
            "required": ["fa"],
            "additionalProperties": False,
        },
    },
}
_BATCH_STATUSES = {
    "validating",
    "in_progress",
    "finalizing",
    "completed",
    "failed",
    "expired",
    "cancelled",
}


class FakeWireContractError(ValueError):
    """Raised when a fake client call violates Message Batch v1."""


def assert_message_batch_line(line: object) -> dict:
    if not isinstance(line, dict) or set(line) != {
        "custom_id",
        "method",
        "url",
        "body",
    }:
        raise FakeWireContractError("invalid request-line fields")
    if _CUSTOM_ID_RE.fullmatch(line["custom_id"]) is None:
        raise FakeWireContractError("invalid custom_id")
    if line["method"] != "POST" or line["url"] != "/v1/chat/completions":
        raise FakeWireContractError("invalid method or endpoint")
    body = line["body"]
    if not isinstance(body, dict) or set(body) != {
        "model",
        "temperature",
        "response_format",
        "messages",
    }:
        raise FakeWireContractError("invalid request body fields")
    if (
        not isinstance(body["model"], str)
        or not body["model"]
        or body["temperature"] != 0
        or body["response_format"] != _RESPONSE_FORMAT
    ):
        raise FakeWireContractError("invalid model, temperature, or schema")
    messages = body["messages"]
    if (
        not isinstance(messages, list)
        or len(messages) != 2
        or set(messages[0]) != {"role", "content"}
        or set(messages[1]) != {"role", "content"}
        or messages[0]["role"] != "system"
        or messages[1]["role"] != "user"
        or not isinstance(messages[0]["content"], str)
        or not messages[0]["content"]
        or not isinstance(messages[1]["content"], str)
    ):
        raise FakeWireContractError("invalid messages")
    try:
        payload = json.loads(messages[1]["content"])
    except json.JSONDecodeError as exc:
        raise FakeWireContractError("invalid user JSON") from exc
    if not isinstance(payload, dict) or not isinstance(
        payload.get("target"), str
    ):
        raise FakeWireContractError("invalid target payload")
    if "math_contract_version" in payload:
        if set(payload) != {"target", "math_contract_version"}:
            raise FakeWireContractError("protected payload leaks extra fields")
        if payload["math_contract_version"] != 1:
            raise FakeWireContractError("invalid math contract version")
        if _PLACEHOLDER_RE.search(payload["target"]) is None:
            raise FakeWireContractError("protected target has no placeholder")
        if mask(payload["target"]).mode != ProtectionMode.PLAIN:
            raise FakeWireContractError("protected target contains raw TeX")
    elif not set(payload) <= {"target", "protected_math"}:
        raise FakeWireContractError("invalid plain payload fields")
    return payload


def make_provider_error(
    status_code: int, code: str, message: str
) -> openai.APIError:
    request = httpx.Request("POST", "https://api.openai.com/v1/batches")
    response = httpx.Response(
        status_code,
        request=request,
        json={
            "error": {
                "code": code,
                "message": message,
                "type": "provider_error",
            }
        },
    )
    body = response.json()["error"]
    error_types = {
        400: openai.BadRequestError,
        401: openai.AuthenticationError,
        403: openai.PermissionDeniedError,
        404: openai.NotFoundError,
        429: openai.RateLimitError,
    }
    error_type = error_types.get(status_code, openai.InternalServerError)
    return error_type(message, response=response, body=body)


class _FilesResource:
    def __init__(self, fake):
        self._fake = fake

    def create(self, *, file, purpose):
        self._fake._raise_failure("files.create")
        if purpose != "batch":
            raise FakeWireContractError("upload purpose must be batch")
        filename = getattr(file, "name", "batch.jsonl")
        content = file.read()
        if isinstance(content, str):
            content = content.encode("utf-8")
        if not isinstance(content, bytes):
            raise FakeWireContractError("batch file must contain bytes")
        if len(content) > 200 * 1024 * 1024:
            raise FakeWireContractError("batch file exceeds 200 MB")
        try:
            decoded = content.decode("utf-8")
            lines = [
                json.loads(line)
                for line in decoded.splitlines()
                if line.strip()
            ]
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FakeWireContractError("invalid UTF-8 JSONL") from exc
        if not lines:
            raise FakeWireContractError("batch file is empty")
        custom_ids = []
        for line in lines:
            assert_message_batch_line(line)
            custom_ids.append(line["custom_id"])
        if len(custom_ids) != len(set(custom_ids)):
            raise FakeWireContractError("duplicate custom_id")
        file_id = f"file_{self._fake._next_file_id}"
        self._fake._next_file_id += 1
        self._fake._files[file_id] = {
            "kind": "input",
            "content": content,
            "lines": deepcopy(lines),
            "purpose": purpose,
        }
        return SimpleNamespace(
            id=file_id,
            object="file",
            bytes=len(content),
            filename=str(filename),
            purpose=purpose,
        )

    def content(self, file_id):
        self._fake._raise_failure("files.content")
        record = self._fake._files.get(file_id)
        if record is None or record["kind"] not in {"output", "error"}:
            raise make_provider_error(404, "not_found", "file not found")
        return SimpleNamespace(text=record["content"])


class _BatchesResource:
    def __init__(self, fake):
        self._fake = fake

    def create(self, *, input_file_id, endpoint, completion_window):
        self._fake._raise_failure("batches.create")
        input_file = self._fake._files.get(input_file_id)
        if input_file is None or input_file["kind"] != "input":
            raise FakeWireContractError("unknown input file")
        if endpoint != "/v1/chat/completions":
            raise FakeWireContractError("invalid batch endpoint")
        if completion_window != "24h":
            raise FakeWireContractError("invalid completion window")
        batch_id = f"batch_{self._fake._next_batch_id}"
        self._fake._next_batch_id += 1
        batch = SimpleNamespace(
            id=batch_id,
            object="batch",
            endpoint=endpoint,
            input_file_id=input_file_id,
            completion_window=completion_window,
            status="validating",
            output_file_id=None,
            error_file_id=None,
        )
        self._fake._batches[batch_id] = batch
        return deepcopy(batch)

    def retrieve(self, batch_id):
        self._fake._raise_failure("batches.retrieve")
        batch = self._fake._batches.get(batch_id)
        if batch is None:
            raise make_provider_error(404, "not_found", "batch not found")
        return deepcopy(batch)


class FakeOpenAIMessageBatch:
    """Strict, offline fake of the OpenAI Message Batch v1 boundary."""

    def __init__(self):
        self.files = _FilesResource(self)
        self.batches = _BatchesResource(self)
        self._files = {}
        self._batches = {}
        self._failures = {}
        self._next_file_id = 1
        self._next_batch_id = 1

    def fail_next(self, operation: str, error: Exception) -> None:
        self._failures.setdefault(operation, []).append(error)

    def _raise_failure(self, operation: str) -> None:
        failures = self._failures.get(operation, [])
        if failures:
            raise failures.pop(0)

    def set_status(self, batch_id: str, status: str) -> None:
        if status not in _BATCH_STATUSES:
            raise ValueError(f"unsupported fake batch status: {status}")
        self._batches[batch_id].status = status

    def complete(
        self,
        batch_id: str,
        candidates: dict[str, str],
        *,
        error_ids: set[str] | None = None,
        missing_ids: set[str] | None = None,
        duplicate_ids: set[str] | None = None,
        reverse: bool = False,
        include_malformed: bool = False,
        include_unknown: bool = False,
    ) -> None:
        batch = self._batches[batch_id]
        input_lines = self._files[batch.input_file_id]["lines"]
        known_ids = [line["custom_id"] for line in input_lines]
        errors = error_ids or set()
        missing = missing_ids or set()
        duplicates = duplicate_ids or set()
        output_lines = []
        error_lines = []
        for index, custom_id in enumerate(known_ids, start=1):
            if custom_id in missing:
                continue
            if custom_id in errors:
                error_lines.append(
                    {
                        "id": f"batch_req_error_{index}",
                        "custom_id": custom_id,
                        "response": None,
                        "error": {
                            "code": "provider_error_code",
                            "message": "provider error message",
                        },
                    }
                )
                continue
            candidate = candidates.get(custom_id, "ترجمه")
            output = {
                "id": f"batch_req_{index}",
                "custom_id": custom_id,
                "response": {
                    "status_code": 200,
                    "request_id": f"req_{index}",
                    "body": {
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": json.dumps(
                                        {"fa": candidate},
                                        ensure_ascii=False,
                                        separators=(",", ":"),
                                    ),
                                }
                            }
                        ]
                    },
                },
                "error": None,
            }
            output_lines.append(output)
            if custom_id in duplicates:
                output_lines.append(deepcopy(output))
        if include_unknown:
            output_lines.append(
                {
                    "id": "batch_req_unknown",
                    "custom_id": "999999:999999",
                    "response": {
                        "status_code": 200,
                        "request_id": "req_unknown",
                        "body": {
                            "choices": [
                                {
                                    "message": {
                                        "role": "assistant",
                                        "content": '{"fa":"unknown"}',
                                    }
                                }
                            ]
                        },
                    },
                    "error": None,
                }
            )
        if reverse:
            output_lines.reverse()
            error_lines.reverse()
        output_text = "\n".join(
            json.dumps(line, ensure_ascii=False) for line in output_lines
        )
        if include_malformed:
            output_text = output_text + ("\n" if output_text else "") + "{"
        error_text = "\n".join(
            json.dumps(line, ensure_ascii=False) for line in error_lines
        )
        batch.output_file_id = self._store_result_file("output", output_text)
        batch.error_file_id = (
            self._store_result_file("error", error_text)
            if error_lines
            else None
        )
        batch.status = "completed"

    def _store_result_file(self, kind: str, content: str) -> str:
        file_id = f"file_{self._next_file_id}"
        self._next_file_id += 1
        self._files[file_id] = {"kind": kind, "content": content}
        return file_id


def jsonl_file(lines: list[dict]) -> io.BytesIO:
    content = "\n".join(
        json.dumps(line, ensure_ascii=False) for line in lines
    ).encode("utf-8")
    file = io.BytesIO(content)
    file.name = "batch.jsonl"
    return file
