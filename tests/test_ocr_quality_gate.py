"""Tests for ocr_quality_gate: the LLM judge over OCR'd chunks.

The OpenAI client is faked (via monkeypatched _make_client_for_env); verdict
profiles are scripted per call. Covers: keep/drop semantics, the reject log,
unparseable verdicts, transport failures with the circuit breaker, and
concurrent judging.
"""

import json
import os
import sys
import threading
import types

import httpx
import openai
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ocr_quality_gate
from ocr_quality_gate import OcrQualityGate

LLM_CFG = {
    "base_url": "http://127.0.0.1:40002/v1",
    "model": "gemma4",
    "api_key_env": "TEST_KEY",
    "timeout": 5,
    "max_retries": 1,
}


class FakeCompletions:
    """Scripted chat.completions. Each outcome may be an Exception (raise), a
    dict (emit as the verdict), a raw-content dict ``{"raw": str}``, or a
    callable ``(user_content) -> verdict-dict`` so behavior can key off the
    chunk text (thread scheduling makes call order non-deterministic)."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.count = 0
        self._lock = threading.Lock()

    def create(self, **kwargs):
        with self._lock:
            out = self.outcomes[min(self.count, len(self.outcomes) - 1)]
            self.count += 1
        user_content = kwargs["messages"][-1]["content"]
        if callable(out) and not isinstance(out, type):
            out = out(user_content)
        if isinstance(out, BaseException):
            raise out
        if out.get("raw") is not None:
            content = out["raw"]
        else:
            content = json.dumps(
                {
                    "clean": out["clean"],
                    "issues": out.get("issues", []),
                    "summary": out.get("summary", "s"),
                }
            )
        return types.SimpleNamespace(
            choices=[
                types.SimpleNamespace(
                    message=types.SimpleNamespace(content=content)
                )
            ]
        )


def make_gate(monkeypatch, outcomes, tmp_path, workers=1, **llm_over):
    cfg = dict(LLM_CFG)
    cfg.update(llm_over)
    fake = types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=FakeCompletions(outcomes))
    )

    def fake_client_factory(llm_cfg, env):
        return fake

    monkeypatch.setattr(ocr_quality_gate, "_make_client_for_env", fake_client_factory)
    gate = OcrQualityGate(cfg, workers=workers, reject_log=str(tmp_path / "rej.jsonl"))
    return gate, fake


def test_keeps_clean_drops_dirty_and_logs(tmp_path, monkeypatch):
    gate, fake = make_gate(
        monkeypatch,
        [
            {"clean": True},
            {"clean": False, "issues": ["homoglyph x"], "summary": "dirty"},
            {"clean": True},
        ],
        tmp_path,
    )
    kept, rejected, err = gate.judge_chunks("physics/b.pdf", ["a", "b", "c"])
    assert err is None
    assert kept == ["a", "c"]
    assert [r["chunk_idx"] for r in rejected] == [1]
    assert rejected[0]["verdict"]["issues"] == ["homoglyph x"]
    assert fake.chat.completions.count == 3

    log = [json.loads(line) for line in (tmp_path / "rej.jsonl").read_text().splitlines()]
    assert len(log) == 1
    assert log[0]["rel_path"] == "physics/b.pdf"
    assert log[0]["chunk_idx"] == 1
    assert log[0]["chunk_head"] == "b"
    assert log[0]["issues"] == ["homoglyph x"]


def test_all_clean_keeps_everything(tmp_path, monkeypatch):
    gate, _ = make_gate(monkeypatch, [{"clean": True}], tmp_path)
    kept, rejected, err = gate.judge_chunks("x.pdf", ["a", "b"])
    assert err is None
    assert kept == ["a", "b"]
    assert rejected == []


def test_empty_chunk_list_is_noop(tmp_path, monkeypatch):
    gate, fake = make_gate(monkeypatch, [{"clean": True}], tmp_path)
    kept, rejected, err = gate.judge_chunks("x.pdf", [])
    assert (kept, rejected, err) == ([], [], None)
    assert fake.chat.completions.count == 0


def test_unparseable_verdict_rejects_only_that_chunk(tmp_path, monkeypatch):
    """2026-11-29 incident regression: the judge degenerates on one
    pathological chunk (unterminated JSON from a repetition loop). Only that
    chunk must be rejected — the document still ingests the rest — with the
    raw response preview kept in the verdict record."""
    gate, fake = make_gate(
        monkeypatch, [{"raw": "I cannot output JSON"}, {"clean": True}], tmp_path
    )
    kept, rejected, err = gate.judge_chunks("x.pdf", ["a", "b"])
    assert err is None
    assert kept == ["b"]
    assert [r["chunk_idx"] for r in rejected] == [0]
    assert rejected[0]["verdict"]["clean"] is None
    assert "unparseable" in rejected[0]["verdict"]["summary"]
    assert fake.chat.completions.count == 2


def test_missing_required_key_rejects_that_chunk(tmp_path, monkeypatch):
    gate, _ = make_gate(
        monkeypatch,
        [{"raw": json.dumps({"issues": []})}, {"clean": True}],  # no "clean"
        tmp_path,
    )
    kept, rejected, err = gate.judge_chunks("x.pdf", ["a", "b"])
    assert err is None
    assert kept == ["b"]
    assert [r["chunk_idx"] for r in rejected] == [0]


def test_all_unparseable_verdicts_fail_document(tmp_path, monkeypatch):
    """A judge degenerate on EVERY input is effectively down: fail closed at
    document level (the caller quarantines), like a transport failure."""
    gate, fake = make_gate(monkeypatch, [{"raw": "garble"}], tmp_path)
    kept, rejected, err = gate.judge_chunks("x.pdf", ["a", "b", "c"])
    assert kept is None
    assert rejected == []
    assert "unparseable on all 3 chunks" in err
    assert fake.chat.completions.count == 3


# -- malformed-verdict salvage ---------------------------------------------

def test_malformed_verdict_salvages_clean_false(tmp_path, monkeypatch):
    """2026-12-01 rollout pattern: degenerate loop INSIDE the issues array
    after the clean:false judgment was emitted. The judgment is usable —
    the chunk takes the normal dirty path, not judge_unparseable."""
    gate, _ = make_gate(
        monkeypatch,
        [
            {"raw": '{"clean": false, "issues": ["homoglyph \u0435 instead of \u044d' + ", " * 40},
            {"clean": True},
        ],
        tmp_path,
    )
    kept, rejected, err = gate.judge_chunks("x.pdf", ["a", "b"])
    assert err is None
    assert kept == ["b"]
    assert [r["chunk_idx"] for r in rejected] == [0]
    assert rejected[0]["verdict"]["clean"] is False
    assert "salvaged" in rejected[0]["verdict"]["summary"]


def test_malformed_verdict_salvages_clean_true(tmp_path, monkeypatch):
    """Same loop shape after a clean:true judgment (the Architecture:390
    case): the chunk is KEPT on the salvaged judgment instead of being
    dropped."""
    gate, _ = make_gate(
        monkeypatch,
        [
            {"raw": '{"clean": true, "issues": ["minor typo: \u0432\u044b\u0441\u0438\u0442\u044c -> \u0432\u044b\u0441\u0438\u0442\u044c -> \u0432\u044b\u0441\u0438\u0442\u044c -> '},
            {"clean": True},
        ],
        tmp_path,
    )
    kept, rejected, err = gate.judge_chunks("x.pdf", ["a", "b"])
    assert err is None
    assert kept == ["a", "b"]
    assert rejected == []


def test_salvage_requires_clean_flag_in_prefix():
    from ocr_quality_gate import _salvage_verdict

    assert _salvage_verdict("I cannot output JSON", ValueError("bad")) is None
    v = _salvage_verdict('{"clean": true, "issues": ["loop', ValueError("bad"))
    assert v["clean"] is True
    assert v["issues"] == []
    assert "salvaged" in v["summary"]
    v = _salvage_verdict('noise "clean": false more noise', ValueError("bad"))
    assert v["clean"] is False


def test_transport_error_fails_closed_and_trips_circuit(tmp_path, monkeypatch):
    gate, fake = make_gate(
        monkeypatch,
        [
            openai.APIConnectionError(
                request=httpx.Request("POST", "http://127.0.0.1:40002/v1/chat/completions")
            )
        ],
        tmp_path,
    )
    kept, rejected, err = gate.judge_chunks("x.pdf", ["a"])
    assert kept is None
    assert "judge call failed" in err

    # Circuit open: the next document fails fast without another call.
    gate2_calls_before = fake.chat.completions.count
    kept, rejected, err = gate.judge_chunks("y.pdf", ["b"])
    assert kept is None
    assert "circuit open" in err
    assert fake.chat.completions.count == gate2_calls_before


def test_generic_exception_fails_closed_without_retries(tmp_path, monkeypatch):
    """Non-OpenAI exceptions skip the retry ladder (nothing to retry locally)."""
    gate, fake = make_gate(monkeypatch, [RuntimeError("boom")], tmp_path)
    kept, rejected, err = gate.judge_chunks("x.pdf", ["a"])
    assert kept is None
    assert "boom" in err
    assert fake.chat.completions.count == 1


def test_concurrent_judging_keeps_order_and_verdicts(tmp_path, monkeypatch):
    def decider(text):
        # Odd chunks are dirty, keyed on the chunk text (call order across
        # worker threads is non-deterministic).
        if int(text.replace("chunk", "")) % 2 == 1:
            return {"clean": False, "issues": ["x"], "summary": "s"}
        return {"clean": True}

    gate, fake = make_gate(monkeypatch, [decider], tmp_path, workers=4)
    chunks = [f"chunk{i}" for i in range(8)]
    kept, rejected, err = gate.judge_chunks("x.pdf", chunks)
    assert err is None
    assert kept == ["chunk0", "chunk2", "chunk4", "chunk6"]
    assert [r["chunk_idx"] for r in rejected] == [1, 3, 5, 7]
    assert fake.chat.completions.count == 8


# ---------------------------------------------------------------------------
# Output token cap (degenerate repetition-loop guard)
# ---------------------------------------------------------------------------

def test_judge_calls_are_token_capped_and_overridable(tmp_path, monkeypatch):
    """Judge calls carry a max_tokens cap by default so a degenerate
    repetition loop (observed 2026-11-29: 20k+ unterminated-JSON tokens on
    one chunk) is bounded to seconds of generation; config overrides the
    default."""
    gate, fake = make_gate(monkeypatch, [{"clean": True}], tmp_path)
    calls = []
    inner = fake.chat.completions.create

    def create(**kwargs):
        calls.append(kwargs.get("max_tokens"))
        return inner(**kwargs)

    fake.chat.completions.create = create
    kept, rejected, err = gate.judge_chunks("x.pdf", ["a"])
    assert err is None
    assert calls == [ocr_quality_gate._JUDGE_MAX_TOKENS]

    gate2, fake2 = make_gate(monkeypatch, [{"clean": True}], tmp_path, max_tokens=250)
    calls2 = []
    inner2 = fake2.chat.completions.create

    def create2(**kwargs):
        calls2.append(kwargs.get("max_tokens"))
        return inner2(**kwargs)

    fake2.chat.completions.create = create2
    kept, rejected, err = gate2.judge_chunks("y.pdf", ["b"])
    assert err is None
    assert calls2 == [250]


def test_endpoint_max_tokens_defaults_by_role(monkeypatch):
    def fake_client_factory(llm_cfg, env):
        return types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=None))
        )

    monkeypatch.setattr(ocr_quality_gate, "_make_client_for_env", fake_client_factory)
    jmt = ocr_quality_gate._JUDGE_MAX_TOKENS
    # Verdict-producing roles: capped by default (verdicts are <150 tokens,
    # the cap cannot truncate a legitimate one).
    for role in ("judge", "judge2", "verify"):
        assert ocr_quality_gate._Endpoint(LLM_CFG, role).max_tokens == jmt
    # The repairer outputs the full corrected chunk: uncapped by default,
    # capped only when the config says so.
    assert ocr_quality_gate._Endpoint(LLM_CFG, "repair").max_tokens is None
    assert ocr_quality_gate._Endpoint(dict(LLM_CFG, max_tokens=1), "repair").max_tokens == 1


# ---------------------------------------------------------------------------
# Repair mode, second judge, and the per-document store
# ---------------------------------------------------------------------------

DS_CFG = {
    "base_url": "http://127.0.0.1:40004/v1",
    "model": "deepseek",
    "api_key_env": "TEST_KEY",
    "timeout": 5,
    "max_retries": 1,
}
QWEN_CFG = {
    "base_url": "http://127.0.0.1:40000/v1",
    "model": "qwen",
    "api_key_env": "TEST_KEY",
    "timeout": 5,
    "max_retries": 1,
}


def _api_error():
    return openai.APIConnectionError(
        request=httpx.Request("POST", "http://127.0.0.1:40000/v1/chat/completions")
    )


class FakeCompletions2:
    """Handler-based fake: ``handler(model, system_prompt, user_content)``
    returns the raw content string or an Exception to raise. Endpoints are
    told apart by model name and system prompt, so one fake can serve
    judge + judge2 + repair + verify."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self._lock = threading.Lock()

    def create(self, **kwargs):
        system = kwargs["messages"][0]["content"]
        user = kwargs["messages"][-1]["content"]
        with self._lock:
            self.calls.append((kwargs["model"], system, user))
        out = self.handler(kwargs["model"], system, user)
        if isinstance(out, BaseException):
            raise out
        return types.SimpleNamespace(
            choices=[
                types.SimpleNamespace(
                    message=types.SimpleNamespace(content=out)
                )
            ]
        )


def make_gate3(monkeypatch, tmp_path, handler, **gate_kw):
    fake = types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=FakeCompletions2(handler))
    )

    def fake_client_factory(llm_cfg, env):
        return fake

    monkeypatch.setattr(ocr_quality_gate, "_make_client_for_env", fake_client_factory)
    gate = OcrQualityGate(
        LLM_CFG,
        workers=1,
        reject_log=str(tmp_path / "rej.jsonl"),
        store_dir=str(tmp_path / "store"),
        **gate_kw,
    )
    return gate, fake


def _judge_json(clean, issues=None):
    return json.dumps(
        {"clean": clean, "issues": issues or [], "summary": "s"}
    )


def test_repair_mode_keeps_repaired_chunk(tmp_path, monkeypatch):
    def handler(model, system, user):
        if system == ocr_quality_gate.REPAIR_SYSTEM_PROMPT:
            return user.replace("лобых", "любых")
        dirty = "лобых" in user
        return _judge_json(not dirty, ["ю misread as о"] if dirty else [])

    gate, _ = make_gate3(
        monkeypatch, tmp_path, handler,
        mode="repair", repair_cfg=QWEN_CFG, verify_cfg=QWEN_CFG,
    )
    kept, records, err = gate.process_chunks("b.pdf", "sha1", ["лобых фрагмент"])
    assert err is None
    assert kept == ["любых фрагмент"]
    rec = records[0]
    assert rec["status"] == "kept_repaired"
    assert rec["text"] == "лобых фрагмент"
    assert rec["final_text"] == "любых фрагмент"
    assert rec["repaired_text"] == "любых фрагмент"
    assert rec["verify"]["clean"] is True
    assert rec["judges"]["judge"]["clean"] is False

    lines = [
        json.loads(line)
        for line in (tmp_path / "store" / "sha1.jsonl").read_text().splitlines()
    ]
    assert len(lines) == 1
    assert lines[0]["text"] == "лобых фрагмент"
    assert lines[0]["final_text"] == "любых фрагмент"
    assert lines[0]["status"] == "kept_repaired"
    assert not (tmp_path / "rej.jsonl").exists()


def test_repair_touched_math_is_rejected_without_verify(tmp_path, monkeypatch):
    chunk = "прежде $$x = 1$$ после"

    def handler(model, system, user):
        if system == ocr_quality_gate.REPAIR_SYSTEM_PROMPT:
            return user.replace("x = 1", "x = 2")
        return _judge_json(False, ["garbled"])

    gate, fake = make_gate3(
        monkeypatch, tmp_path, handler,
        mode="repair", repair_cfg=QWEN_CFG, verify_cfg=QWEN_CFG,
    )
    kept, records, err = gate.process_chunks("b.pdf", "sha2", [chunk])
    assert err is None
    assert kept == []
    rec = records[0]
    assert rec["status"] == "rejected"
    assert rec["reject_reason"] == "repair_touched_math"
    assert rec["repaired_text"] == "прежде $$x = 2$$ после"
    assert rec["final_text"] is None
    assert rec["verify"] is None
    # The math check runs BEFORE verify: the repaired text was never judged.
    assert not [
        c for c in fake.chat.completions.calls
        if c[1] == ocr_quality_gate.JUDGE_SYSTEM_PROMPT and "x = 2" in c[2]
    ]
    log = [json.loads(line) for line in (tmp_path / "rej.jsonl").read_text().splitlines()]
    assert log[0]["reason"] == "repair_touched_math"


def test_repair_verify_dirty_is_rejected(tmp_path, monkeypatch):
    def handler(model, system, user):
        if system == ocr_quality_gate.REPAIR_SYSTEM_PROMPT:
            return user.replace("лобых", "любых")
        return _judge_json(False, ["остаточная ошибка"])

    gate, _ = make_gate3(
        monkeypatch, tmp_path, handler,
        mode="repair", repair_cfg=QWEN_CFG, verify_cfg=QWEN_CFG,
    )
    kept, records, err = gate.process_chunks("b.pdf", "sha3", ["лобых текст"])
    assert err is None
    assert kept == []
    rec = records[0]
    assert rec["status"] == "rejected"
    assert rec["reject_reason"] == "repair_verify_dirty"
    assert rec["repaired_text"] == "любых текст"
    assert rec["verify"]["clean"] is False


def test_repair_unavailable_is_chunk_level(tmp_path, monkeypatch):
    def handler(model, system, user):
        if system == ocr_quality_gate.REPAIR_SYSTEM_PROMPT:
            if user == "c1":
                raise _api_error()
            return user
        return _judge_json(user != "c1")

    gate, _ = make_gate3(
        monkeypatch, tmp_path, handler,
        mode="repair", repair_cfg=QWEN_CFG, verify_cfg=QWEN_CFG,
    )
    kept, records, err = gate.process_chunks("b.pdf", "sha4", ["c0", "c1"])
    # One repairer outage drops that chunk only; the document is not
    # quarantined and the clean sibling still ingests.
    assert err is None
    assert kept == ["c0"]
    assert records[1]["status"] == "rejected"
    assert records[1]["reject_reason"] == "repair_unavailable"
    assert records[1]["text"] == "c1"
    log = [json.loads(line) for line in (tmp_path / "rej.jsonl").read_text().splitlines()]
    assert log[0]["reason"] == "repair_unavailable"
    assert log[0]["chunk_idx"] == 1


def test_judge2_or_semantics(tmp_path, monkeypatch):
    """Dirty if EITHER judge says dirty (the measured Gemma/DeepSeek split:
    disjoint miss sets)."""

    def handler(model, system, user):
        assert system == ocr_quality_gate.JUDGE_SYSTEM_PROMPT
        if model == "gemma4":
            return _judge_json(True)
        dirty = "Лиучвилля" in user
        return _judge_json(not dirty, ["Лиучвилля → Лиувилля"] if dirty else [])

    gate, _ = make_gate3(
        monkeypatch, tmp_path, handler, mode="reject", judge2_cfg=DS_CFG
    )
    kept, records, err = gate.process_chunks(
        "b.pdf", "sha5", ["чистый", "Римана – Лиучвилля"]
    )
    assert err is None
    assert kept == ["чистый"]
    rec = records[1]
    assert rec["status"] == "rejected"
    assert rec["reject_reason"] == "judge_dirty"
    assert rec["judges"]["judge"]["clean"] is True
    assert rec["judges"]["judge2"]["clean"] is False


def test_judge2_down_degrades_to_primary(tmp_path, monkeypatch):
    def handler(model, system, user):
        if model == "deepseek":
            raise _api_error()
        return _judge_json(False, ["x"])

    gate, _ = make_gate3(
        monkeypatch, tmp_path, handler, mode="reject", judge2_cfg=DS_CFG
    )
    kept, records, err = gate.process_chunks("b.pdf", "sha6", ["a"])
    # judge2 is an enhancement layer: downed, the primary verdict stands.
    assert err is None
    assert kept == []
    assert records[0]["judges"]["judge2"] == "unavailable"
    assert records[0]["reject_reason"] == "judge_dirty"


def test_store_upsert_across_runs(tmp_path, monkeypatch):
    state = {"repair_ok": False}

    def handler(model, system, user):
        if system == ocr_quality_gate.REPAIR_SYSTEM_PROMPT:
            if not state["repair_ok"]:
                raise _api_error()
            return user.replace("лобых", "любых")
        return _judge_json("лобых" not in user, ["x"] if "лобых" in user else [])

    gate, _ = make_gate3(
        monkeypatch, tmp_path, handler,
        mode="repair", repair_cfg=QWEN_CFG, verify_cfg=QWEN_CFG,
    )
    # Run 1: repairer down -> chunk 0 rejected, chunk 1 kept.
    _, recs1, err = gate.process_chunks("b.pdf", "sha7", ["лобых один", "чистый два"])
    assert err is None
    assert recs1[0]["status"] == "rejected"
    assert recs1[0]["reject_reason"] == "repair_unavailable"
    assert recs1[1]["status"] == "kept"
    # Run 2: same document re-ingested (a fresh gate, as after a restart —
    # the run-1 circuit breaker must not outlive the gate); repairer is back.
    # The store must upsert chunk 0 and preserve chunk 1.
    state["repair_ok"] = True
    gate2, _ = make_gate3(
        monkeypatch, tmp_path, handler,
        mode="repair", repair_cfg=QWEN_CFG, verify_cfg=QWEN_CFG,
    )
    _, recs2, err = gate2.process_chunks("b.pdf", "sha7", ["лобых один", "чистый два"])
    assert err is None
    assert recs2[0]["status"] == "kept_repaired"

    lines = [
        json.loads(line)
        for line in (tmp_path / "store" / "sha7.jsonl").read_text().splitlines()
    ]
    by_idx = {line["chunk_idx"]: line for line in lines}
    assert sorted(by_idx) == [0, 1]
    assert by_idx[0]["status"] == "kept_repaired"
    assert by_idx[0]["final_text"] == "любых один"
    assert by_idx[1]["status"] == "kept"


def test_judge_chunks_legacy_shape_with_judge2(tmp_path, monkeypatch):
    def handler(model, system, user):
        if model == "gemma4":
            return _judge_json(True)
        dirty = "Лиучвилля" in user
        return _judge_json(not dirty, ["Лиучвилля → Лиувилля"] if dirty else [])

    gate, _ = make_gate3(
        monkeypatch, tmp_path, handler, mode="reject", judge2_cfg=DS_CFG
    )
    kept, rejected, err = gate.judge_chunks(
        "b.pdf", ["чистый", "Римана – Лиучвилля"]
    )
    assert err is None
    assert kept == ["чистый"]
    assert [r["chunk_idx"] for r in rejected] == [1]
    # The legacy verdict is the decisive (judge2) dirty verdict.
    assert rejected[0]["verdict"]["clean"] is False
    assert rejected[0]["verdict"]["issues"] == ["Лиучвилля → Лиувилля"]


def test_invalid_mode_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(ocr_quality_gate, "_make_client_for_env", lambda c, e: None)
    with pytest.raises(ValueError, match="mode"):
        OcrQualityGate(LLM_CFG, mode="fix")
