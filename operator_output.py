"""Safe, stable operator records for daemon and report output.

The message returned by this module is deliberately plain text.  Console
handlers may add presentation later, but the event key, label, field order,
and meaning must remain identical in a no-colour terminal and in file logs.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Mapping


class EventKey(StrEnum):
    """Append-only event keys exposed to operators and log consumers."""

    MATH_CONTRACT_LOADED = "math.contract.loaded"
    TRANSLATION_RESULT_ACCEPTED = "translation.result.accepted"
    TRANSLATION_RESULT_REJECTED = "translation.result.rejected"
    TRANSLATION_REUSE_ACCEPTED = "translation.reuse.accepted"
    TRANSLATION_REUSE_REJECTED = "translation.reuse.rejected"


class OutcomeLabel(StrEnum):
    """Short textual labels; their meaning never depends on colour."""

    ENABLED = "ENABLED"
    DISABLED = "DISABLED"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    RETRY = "RETRY"
    TERMINAL = "TERMINAL"


_FIELD_ORDER = (
    "enabled",
    "contract_version",
    "batch_id",
    "chunk_id",
    "custom_id",
    "protection_mode",
    "attempt",
    "reason",
    "disposition",
)
_SAFE_FIELDS = frozenset(_FIELD_ORDER)

_REPORT_FIELD_ORDER = (
    "event",
    "mode",
    "chunks_dir",
    "contract_version",
    "guarantees",
    "requested",
    "examined",
    "files_discovered",
    "files_readable",
    "protected_spans",
    "status",
    "reason",
    "total",
    "passed",
    "failed",
    "fixture_id",
    "record_id",
    "stage",
    "expected",
    "observed",
    "exit_status",
)
_SAFE_REPORT_FIELDS = frozenset(_REPORT_FIELD_ORDER)


def startup_record(*, enabled: bool, contract_version: int) -> str:
    """Format the effective protection state without configuration contents."""
    return format_record(
        EventKey.MATH_CONTRACT_LOADED,
        OutcomeLabel.ENABLED if enabled else OutcomeLabel.DISABLED,
        enabled=enabled,
        contract_version=contract_version,
    )


def format_record(
    event: EventKey | str,
    label: OutcomeLabel | str,
    /,
    **fields: bool | int | str,
) -> str:
    """Return one stable, content-free operator record.

    Only the small identifier/disposition allow-list is rendered.  Rejecting
    unknown fields turns accidental source, target, provider, or manifest
    logging into a programming error at the call site rather than a leak.
    """
    unknown = set(fields).difference(_SAFE_FIELDS)
    if unknown:
        raise ValueError("operator record contains unsupported field")
    rendered = [f"event={event}", f"label={label}"]
    for name in _FIELD_ORDER:
        if name in fields:
            rendered.append(f"{name}={_format_value(fields[name])}")
    return " ".join(rendered)


def _format_value(value: bool | int | str) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, str)):
        return str(value)
    raise TypeError("operator record values must be scalar identifiers")


def record_fields(record: str) -> Mapping[str, str]:
    """Parse a formatted record for tests and lightweight report adapters."""
    return dict(part.split("=", 1) for part in record.split(" "))


def format_report_line(kind: str, /, **fields: int | str) -> str:
    """Format one safe, deterministic line in a read-only operator report."""
    if not isinstance(kind, str) or not kind:
        raise ValueError("report kind must be a nonempty string")
    unknown = set(fields).difference(_SAFE_REPORT_FIELDS)
    if unknown:
        raise ValueError("operator report contains unsupported field")
    rendered = [kind]
    for name in _REPORT_FIELD_ORDER:
        if name in fields:
            rendered.append(f"{name}={_format_value(fields[name])}")
    return " ".join(rendered)
