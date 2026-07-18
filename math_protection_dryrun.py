"""Read-only local verification for the math-protection contract.

This module deliberately imports only the pure protection core and report
formatter.  In particular, it has no configuration, persistence, worker,
provider, HTTP, dotenv, or filesystem-write dependency.
"""

from __future__ import annotations

import argparse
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
    print(format_report_line("result", status="FAIL", reason="cache_audit_unavailable", exit_status=1))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
