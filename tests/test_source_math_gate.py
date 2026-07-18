import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from source_gate import source_gate_reason
from translate_batch import build_system_prompt
from worker_approver import ApproverWorker


def _math_gate_config():
    return {
        "filters": {
            "math_policy": {
                "enabled": True,
                "reject_math_only": True,
                "min_prose_words": 3,
            },
            "artifact_filter": {"enabled": False},
            "short_text_policy": {"enabled": False},
            "language_validation": {"enabled": False},
            "repetition_filter": {"enabled": False},
        }
    }


def test_enabled_gate_uses_protection_classifier_for_malformed_tex():
    config = _math_gate_config()
    malformed_formula = r"\(x + \frac{1}{\)"

    assert source_gate_reason(
        malformed_formula, config, math_protection_enabled=True
    ) == "math_only"
    assert source_gate_reason(
        r"For the experiment \(x + \frac{1}{\) is measured repeatedly.",
        config,
        math_protection_enabled=True,
    ) is None


def test_approval_model_cannot_override_enabled_formula_only_gate(monkeypatch):
    worker = ApproverWorker.__new__(ApproverWorker)
    worker.gate_enabled = True
    worker.gate_config = _math_gate_config()
    worker.math_protection_enabled = True
    worker.llm_enabled = True
    called = False

    def unexpected_call(**_kwargs):
        nonlocal called
        called = True
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"approve": true}'))]
        )

    worker.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=unexpected_call))
    )
    worker.model = "test-model"
    monkeypatch.setattr("worker_approver.with_api_retry", lambda fn, _label: fn())

    approved, gated = worker._evaluate_chunk(
        SimpleNamespace(document_id=1, chunk_idx=0),
        {"1": [r"\(x = 1\)"]},
    )

    assert (approved, gated) == (False, True)
    assert not called


def test_protected_prompt_keeps_formulas_opaque_and_disabled_prompt_is_legacy():
    protected = build_system_prompt("__FAIL__", math_contract_version=1)
    disabled = build_system_prompt("__FAIL__")

    assert "__QP_MATH_*__ placeholders" in protected
    assert "hidden formula contents" in protected
    assert "copy every listed span" in disabled
    assert "hidden formula contents" not in disabled
