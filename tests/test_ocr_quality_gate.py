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


def test_unparseable_verdict_is_a_gate_error(tmp_path, monkeypatch):
    gate, fake = make_gate(
        monkeypatch, [{"raw": "I cannot output JSON"}, {"clean": True}], tmp_path
    )
    kept, rejected, err = gate.judge_chunks("x.pdf", ["a", "b"])
    assert kept is None
    assert rejected == []
    assert "unparseable" in err
    assert fake.chat.completions.count >= 1


def test_missing_required_key_is_a_gate_error(tmp_path, monkeypatch):
    gate, _ = make_gate(
        monkeypatch, [{"raw": json.dumps({"issues": []})}], tmp_path  # no "clean"
    )
    kept, rejected, err = gate.judge_chunks("x.pdf", ["a"])
    assert kept is None
    assert "unparseable" in err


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
