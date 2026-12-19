import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import preprocess_translations as pp
from source_gate import source_gate_reason, source_pair_allowance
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
        [r"\(x = 1\)"],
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


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ARTIFACT_VALUES = {
    "url": (
        ["https://data.example.org/one", "https://code.example.org/two"],
        "too_many_urls",
    ),
    "doi": (["10.1000/xyz123", "10.1000/abc456"], "too_many_dois"),
    "email": (["first@example.org", "second@example.org"], "too_many_emails"),
}


def _artifact_cfg():
    cfg = pp.load_config(os.path.join(REPO_ROOT, "preprocess_translations.yaml"))
    # This test is about the artifact ceilings; the furniture rule reads a
    # prose line carrying a mail address as furniture and would answer first.
    cfg["filters"]["furniture_dominated"]["enabled"] = False
    return cfg


@pytest.mark.parametrize(
    "pair_limit,allowance",
    [(0, 0), (1, 0), (2, 1), (3, 1), (4, 2)],
)
def test_source_pair_allowance_never_approves_a_doomed_pair(pair_limit, allowance):
    # One kept artifact appears once in each side, so the source may carry at
    # most half the pair ceiling. A ceiling of 1 cannot fit a single pair.
    assert source_pair_allowance(pair_limit) == allowance


@pytest.mark.parametrize("kind", ["url", "doi", "email"])
@pytest.mark.parametrize("kept", [0, 1, 2], ids=["none", "one", "two"])
def test_source_gate_and_artifact_cleaner_agree_on_pair_limits(kind, kept):
    values, rejection = ARTIFACT_VALUES[kind]
    cfg = _artifact_cfg()
    separator = " or " if kind == "email" else ", "
    en = "The dataset and analysis code are available at the following locations."
    fa = "داده‌ها و کد تحلیل در نشانی‌های زیر در دسترس هستند."
    if kept:
        en = f"{en} See {separator.join(values[:kept])}."
        fa = f"{fa} {separator.join(values[:kept])}."
    row = {"id": "s:1:0", "en": en, "fa": fa, "domain": "Physics", "c0_count": 0}

    gate_reason = source_gate_reason(en, cfg)
    cleaner_reason = pp.reject_artifacts(row, cfg)

    if kept < 2:
        assert gate_reason is None
        assert cleaner_reason is None
    else:
        # The source gate must reject before payment whenever the cleaner would
        # reject the duplicated pair after translation.
        assert gate_reason == rejection
        assert cleaner_reason == rejection
