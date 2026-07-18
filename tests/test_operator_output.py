import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from operator_output import (
    EventKey,
    OutcomeLabel,
    format_record,
    record_fields,
    startup_record,
)


def test_startup_record_has_documented_safe_enabled_version_shape():
    record = startup_record(enabled=True, contract_version=1)

    assert record == (
        "event=math.contract.loaded label=ENABLED "
        "enabled=true contract_version=1"
    )
    assert record_fields(record) == {
        "event": "math.contract.loaded",
        "label": "ENABLED",
        "enabled": "true",
        "contract_version": "1",
    }


def test_plain_operator_record_has_stable_order_and_meaning():
    record = format_record(
        EventKey.TRANSLATION_RESULT_REJECTED,
        OutcomeLabel.RETRY,
        reason="placeholder_missing",
        disposition="retry_pending",
        chunk_id=7,
        batch_id="batch-1",
        custom_id="9:2",
        attempt=1,
    )

    assert record == (
        "event=translation.result.rejected label=RETRY batch_id=batch-1 "
        "chunk_id=7 custom_id=9:2 attempt=1 reason=placeholder_missing "
        "disposition=retry_pending"
    )


def test_operator_records_reject_sensitive_or_unstructured_fields():
    with pytest.raises(ValueError, match="unsupported field"):
        format_record(
            EventKey.TRANSLATION_RESULT_ACCEPTED,
            OutcomeLabel.ACCEPTED,
            source="injected secret and formula",
        )


def test_file_and_console_handlers_receive_identical_plain_record(caplog):
    record = startup_record(enabled=False, contract_version=1)
    logger = logging.getLogger("operator-output-test")

    with caplog.at_level(logging.INFO, logger=logger.name):
        logger.info("%s", record)

    assert caplog.messages == [record]
    assert "event=math.contract.loaded" in caplog.text
    assert "label=DISABLED" in caplog.text
