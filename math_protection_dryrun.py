"""Read-only local verification for the math-protection contract.

This module deliberately imports only the pure protection core and report
formatter.  In particular, it has no configuration, persistence, worker,
provider, HTTP, dotenv, or filesystem-write dependency.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from collections import Counter
from dataclasses import dataclass
from typing import Callable, Sequence

from math_protection import (
    ParseStatus,
    ProtectionMode,
    mask,
    restore,
    validate_protected,
)
from operator_output import format_report_line


CONTRACT_VERSION = 1
FAILURE_SAMPLE_LIMIT = 20
SELF_TEST_EVENT = "dryrun.self-test.v1"
CACHE_AUDIT_EVENT = "dryrun.cache-audit.v1"


@dataclass(frozen=True)
class SelfTestFixture:
    """One deterministic source and, optionally, an expected rejection."""

    fixture_id: str
    source: str
    expected_mode: ProtectionMode
    expected_status: ParseStatus
    rejection_reason: str | None = None
    candidate_builder: Callable[[tuple[str, ...]], str] | None = None
    collision_check: bool = False


def _valid_candidate(placeholders: tuple[str, ...]) -> str:
    return "ترجمه " + " ".join(placeholders)


def _fixtures() -> tuple[SelfTestFixture, ...]:
    delimiter_cases = (
        ("single-dollar", "Energy $E=mc^2$ is conserved."),
        ("double-dollar", "Display $$E=mc^2$$ follows."),
        ("paren", r"Inline \(x^2+y^2\) follows."),
        ("bracket", r"Display \[x^2+y^2\] follows."),
        ("equation", r"Before \begin{equation}x=1\end{equation} after."),
        ("equation-star", r"Before \begin{equation*}x=1\end{equation*} after."),
        ("align", r"Before \begin{align}x&=1\end{align} after."),
        ("align-star", r"Before \begin{align*}x&=1\end{align*} after."),
        ("gather", r"Before \begin{gather}x=1\end{gather} after."),
        ("gather-star", r"Before \begin{gather*}x=1\end{gather*} after."),
        ("multline", r"Before \begin{multline}x=1\end{multline} after."),
        ("multline-star", r"Before \begin{multline*}x=1\end{multline*} after."),
    )
    protected = tuple(
        SelfTestFixture(
            fixture_id=fixture_id,
            source=source,
            expected_mode=ProtectionMode.PROTECTED,
            expected_status=ParseStatus.PARSED,
        )
        for fixture_id, source in delimiter_cases
    )
    rejection_source = r"First \(x\), then \(y\)."
    return (
        SelfTestFixture("plain-prose", "No formula appears here.", ProtectionMode.PLAIN, ParseStatus.NONE),
        *protected,
        SelfTestFixture(
            "confident-malformed",
            "Broken $\\frac{a$ remains visible.",
            ProtectionMode.PROTECTED,
            ParseStatus.DELIMITED_UNTRUSTED,
        ),
        SelfTestFixture(
            "repeat-spans",
            r"Repeat \(x\) and \(x\).",
            ProtectionMode.PROTECTED,
            ParseStatus.PARSED,
        ),
        SelfTestFixture(
            "placeholder-collision",
            "$x$",
            ProtectionMode.PROTECTED,
            ParseStatus.PARSED,
            collision_check=True,
        ),
        SelfTestFixture(
            "reject-missing",
            rejection_source,
            ProtectionMode.PROTECTED,
            ParseStatus.PARSED,
            "placeholder_missing",
            lambda placeholders: placeholders[0],
        ),
        SelfTestFixture(
            "reject-duplicate",
            rejection_source,
            ProtectionMode.PROTECTED,
            ParseStatus.PARSED,
            "placeholder_duplicate",
            lambda placeholders: placeholders[0] + placeholders[0] + placeholders[1],
        ),
        SelfTestFixture(
            "reject-reordered",
            rejection_source,
            ProtectionMode.PROTECTED,
            ParseStatus.PARSED,
            "placeholder_reordered",
            lambda placeholders: placeholders[1] + placeholders[0],
        ),
        SelfTestFixture(
            "reject-unknown",
            rejection_source,
            ProtectionMode.PROTECTED,
            ParseStatus.PARSED,
            "placeholder_unknown",
            lambda placeholders: placeholders[0] + "__QP_MATH_0123456789abcdef_0002__" + placeholders[1],
        ),
        SelfTestFixture(
            "reject-altered",
            rejection_source,
            ProtectionMode.PROTECTED,
            ParseStatus.PARSED,
            "placeholder_altered",
            lambda placeholders: placeholders[0][:-2] + "XX__" + placeholders[1],
        ),
        SelfTestFixture(
            "reject-invented-tex",
            rejection_source,
            ProtectionMode.PROTECTED,
            ParseStatus.PARSED,
            "target_tex_invented",
            lambda placeholders: placeholders[0] + r" \(z\) " + placeholders[1],
        ),
    )


def _failure_line(fixture_id: str, stage: str, reason: str, expected: str, observed: str) -> str:
    return format_report_line(
        "failure", fixture_id=fixture_id, stage=stage, reason=reason,
        expected=expected, observed=observed,
    )


def run_self_test(fixtures: Sequence[SelfTestFixture] | None = None) -> tuple[int, tuple[str, ...]]:
    """Run fixtures in memory and return a deterministic report and exit code."""
    selected = tuple(_fixtures() if fixtures is None else fixtures)
    failures: list[str] = []
    mode_counts: Counter[str] = Counter()
    status_counts: Counter[str] = Counter()
    validation_counts: Counter[str] = Counter()
    round_trip_passed = 0
    round_trip_failed = 0

    for fixture in selected:
        try:
            result = mask(fixture.source)
            mode_counts[result.mode.value] += 1
            status = result.manifest.parse_status if result.manifest else ParseStatus.NONE
            status_counts[status.value] += 1
            if result.mode is not fixture.expected_mode or status is not fixture.expected_status:
                failures.append(_failure_line(
                    fixture.fixture_id, "mask", "unexpected_mask_result",
                    f"{fixture.expected_mode.value}:{fixture.expected_status.value}",
                    f"{result.mode.value}:{status.value}",
                ))
                continue
            if result.manifest is None:
                continue

            placeholders = tuple(span.placeholder for span in result.manifest.spans)
            if fixture.collision_check:
                collision_source = f"Literal {placeholders[0]} and $x$."
                collision_result = mask(collision_source)
                collision_namespace = (
                    collision_result.manifest.namespace
                    if collision_result.manifest is not None
                    else "none"
                )
                if (
                    collision_result.manifest is None
                    or collision_result.manifest.namespace == result.manifest.namespace
                ):
                    failures.append(_failure_line(
                        fixture.fixture_id, "mask", "placeholder_collision",
                        "new_namespace", collision_namespace,
                    ))
                continue
            candidate = (
                fixture.candidate_builder(placeholders)
                if fixture.candidate_builder is not None
                else _valid_candidate(placeholders)
            )
            validation = validate_protected(candidate, result.manifest)
            validation_counts[validation.reason or "accepted"] += 1
            if fixture.rejection_reason is not None:
                if validation.accepted or validation.reason != fixture.rejection_reason:
                    failures.append(_failure_line(
                        fixture.fixture_id, "validate", "unexpected_validation_result",
                        fixture.rejection_reason, validation.reason or "accepted",
                    ))
                continue
            if not validation.accepted:
                failures.append(_failure_line(
                    fixture.fixture_id, "validate", validation.reason or "validation_rejected",
                    "accepted", validation.reason or "rejected",
                ))
                continue
            restored = restore(result.masked_text, result.manifest)
            if restored == fixture.source:
                round_trip_passed += 1
            else:
                round_trip_failed += 1
                failures.append(_failure_line(
                    fixture.fixture_id, "restore", "round_trip_mismatch", "byte_identical", "different",
                ))
        except Exception as error:
            failures.append(_failure_line(
                fixture.fixture_id, "internal", "unexpected_exception", "no_exception", type(error).__name__,
            ))

    if not selected:
        failures.append(_failure_line("fixtures", "fixture", "fixtures_empty", "nonempty", "empty"))
    lines = [
        format_report_line(
            "invocation", event=SELF_TEST_EVENT, mode="self-test",
            contract_version=CONTRACT_VERSION, guarantees="no_writes,no_network",
        ),
        format_report_line("fixtures", total=len(selected)),
    ]
    lines.extend(format_report_line("protection", status=status, total=mode_counts[status]) for status in sorted(mode_counts))
    lines.extend(format_report_line("parse", status=status, total=status_counts[status]) for status in sorted(status_counts))
    lines.extend(format_report_line("validation", reason=reason, total=validation_counts[reason]) for reason in sorted(validation_counts))
    lines.append(format_report_line("round_trip", passed=round_trip_passed, failed=round_trip_failed))
    lines.extend(failures[:FAILURE_SAMPLE_LIMIT])
    exit_status = 0 if not failures else 1
    lines.append(format_report_line("result", status="PASS" if exit_status == 0 else "FAIL", exit_status=exit_status))
    return exit_status, tuple(lines)


def _cache_failure(record_id: str, stage: str, reason: str) -> str:
    return format_report_line("failure", record_id=record_id, stage=stage, reason=reason)


def run_cache_audit(chunks_dir: str | Path, limit: int) -> tuple[int, tuple[str, ...]]:
    """Read at most ``limit`` cached chunks and verify exact local round trips.

    The application loader is intentionally permissive. This diagnostic parses
    cache entries itself so malformed required input is visible and fails closed.
    """
    directory = Path(chunks_dir)
    failures: list[str] = []
    mode_counts: Counter[str] = Counter()
    status_counts: Counter[str] = Counter()
    examined = protected_spans = round_trip_passed = round_trip_failed = 0
    files_discovered = files_readable = 0
    cache_files: tuple[Path, ...] = ()

    if limit <= 0:
        failures.append(_cache_failure("arguments", "arguments", "invalid_limit"))
    elif not directory.is_dir():
        failures.append(_cache_failure("directory", "discovery", "inaccessible_path"))
    else:
        cache_files = tuple(sorted(directory.glob("doc_*.chunks.jsonl")))
        files_discovered = len(cache_files)

    for cache_file in cache_files:
        if examined >= limit:
            break
        try:
            with cache_file.open(encoding="utf-8") as cache:
                for line_number, line in enumerate(cache, start=1):
                    if examined >= limit:
                        break
                    try:
                        entry = json.loads(line)
                        corpus_id, chunks = entry["corpus_id"], entry["chunks"]
                        if not isinstance(corpus_id, str) or not isinstance(chunks, list):
                            raise ValueError
                    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                        failures.append(_cache_failure(
                            f"{cache_file.name}:{line_number}", "parse", "malformed_cache_record",
                        ))
                        continue
                    for chunk_index, source in enumerate(chunks):
                        if examined >= limit:
                            break
                        record_id = f"{corpus_id}:{chunk_index}"
                        if not isinstance(source, str):
                            failures.append(_cache_failure(record_id, "parse", "malformed_chunk_text"))
                            continue
                        examined += 1
                        try:
                            result = mask(source)
                            mode_counts[result.mode.value] += 1
                            status = result.manifest.parse_status if result.manifest else ParseStatus.NONE
                            status_counts[status.value] += 1
                            if result.manifest is None:
                                restored = result.masked_text
                            else:
                                protected_spans += len(result.manifest.spans)
                                restored = restore(result.masked_text, result.manifest)
                            if restored == source:
                                round_trip_passed += 1
                            else:
                                round_trip_failed += 1
                                failures.append(_cache_failure(record_id, "restore", "round_trip_mismatch"))
                        except Exception as error:
                            round_trip_failed += 1
                            failures.append(_cache_failure(record_id, "internal", type(error).__name__))
        except OSError:
            failures.append(_cache_failure(cache_file.name, "read", "unreadable_file"))
            continue
        files_readable += 1

    if examined == 0 and not any("reason=inaccessible_path" in item for item in failures):
        failures.append(_cache_failure("cache", "discovery", "no_records"))
    lines = [
        format_report_line(
            "invocation", event=CACHE_AUDIT_EVENT, mode="cache-audit",
            chunks_dir=str(directory.resolve()), requested=limit,
            contract_version=CONTRACT_VERSION, guarantees="no_writes,no_network",
        ),
        format_report_line(
            "discovery", files_discovered=files_discovered, files_readable=files_readable,
            requested=limit, examined=examined,
        ),
    ]
    lines.extend(format_report_line("protection", status=status, total=mode_counts[status]) for status in sorted(mode_counts))
    lines.extend(format_report_line("parse", status=status, total=status_counts[status]) for status in sorted(status_counts))
    lines.append(format_report_line("protected_spans", total=protected_spans))
    lines.append(format_report_line("round_trip", passed=round_trip_passed, failed=round_trip_failed))
    lines.extend(failures[:FAILURE_SAMPLE_LIMIT])
    exit_status = 0 if not failures and examined > 0 else 1
    lines.append(format_report_line("result", status="PASS" if exit_status == 0 else "FAIL", exit_status=exit_status))
    return exit_status, tuple(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read-only math-protection diagnostics")
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--self-test", action="store_true", help="run built-in contract fixtures")
    modes.add_argument("--chunks-dir", metavar="PATH", help="audit cached chunks (available in the cache-audit mode)")
    parser.add_argument("--limit", type=int, help="positive cache-audit record limit")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.self_test:
        if args.limit is not None:
            parser.error("--limit requires --chunks-dir")
        exit_status, lines = run_self_test()
        print("\n".join(lines))
        return exit_status
    if args.limit is None:
        parser.error("--chunks-dir requires --limit")
    exit_status, lines = run_cache_audit(args.chunks_dir, args.limit)
    print("\n".join(lines))
    return exit_status


if __name__ == "__main__":
    raise SystemExit(main())
