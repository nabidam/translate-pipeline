import ast
import builtins
import inspect
import json
import os
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import math_protection_dryrun as dryrun
from math_protection import ParseStatus, ProtectionMode


def test_self_test_exercises_delimiters_malformed_repeats_collisions_and_rejections():
    exit_status, lines = dryrun.run_self_test()

    assert exit_status == 0
    assert lines[0] == (
        "invocation event=dryrun.self-test.v1 mode=self-test contract_version=1 "
        "guarantees=no_writes,no_network"
    )
    assert any(line == "parse status=delimited_untrusted total=1" for line in lines)
    assert any(line.startswith("validation reason=placeholder_missing total=1") for line in lines)
    assert any(line.startswith("validation reason=placeholder_duplicate total=1") for line in lines)
    assert any(line.startswith("validation reason=placeholder_reordered total=1") for line in lines)
    assert any(line.startswith("validation reason=placeholder_unknown total=1") for line in lines)
    assert any(line.startswith("validation reason=placeholder_altered total=1") for line in lines)
    assert any(line.startswith("validation reason=target_tex_invented total=1") for line in lines)
    assert any(line.startswith("round_trip passed=") and "failed=0" in line for line in lines)
    assert lines[-1] == "result status=PASS exit_status=0"


def test_empty_or_unexpected_fixture_fails_closed_without_pass():
    empty_status, empty_lines = dryrun.run_self_test(())
    unexpected = dryrun.SelfTestFixture(
        "wrong", "$x$", ProtectionMode.PLAIN, ParseStatus.NONE
    )
    unexpected_status, unexpected_lines = dryrun.run_self_test((unexpected,))

    assert empty_status == 1
    assert empty_lines[-1] == "result status=FAIL exit_status=1"
    assert all("status=PASS" not in line for line in empty_lines)
    assert unexpected_status == 1
    assert any("reason=unexpected_mask_result" in line for line in unexpected_lines)
    assert unexpected_lines[-1] == "result status=FAIL exit_status=1"


def test_parser_rejects_invalid_mode_combination():
    with pytest.raises(SystemExit) as error:
        dryrun.main(["--self-test", "--chunks-dir", "translate_chunks"])

    assert error.value.code == 2
    with pytest.raises(SystemExit) as error:
        dryrun.main(["--self-test", "--limit", "1"])

    assert error.value.code == 2


def test_self_test_parser_boundary_has_deterministic_report_and_exit(capsys):
    assert dryrun.main(["--self-test"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("invocation event=dryrun.self-test.v1 mode=self-test")
    assert any(line.startswith("fixtures total=") for line in lines)
    assert any(line.startswith("protection status=protected total=") for line in lines)
    assert any(line.startswith("round_trip passed=") for line in lines)
    assert lines[-1] == "result status=PASS exit_status=0"


def test_self_test_import_graph_and_execution_use_no_forbidden_adapters_or_writes(monkeypatch):
    forbidden = ("db_manager", "openai", "httpx", "dotenv", "worker_", "translation_postprocess")
    module_tree = ast.parse(inspect.getsource(dryrun))
    imports = {
        alias.name.split(".", 1)[0]
        for node in ast.walk(module_tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    imports.update(
        node.module.split(".", 1)[0]
        for node in ast.walk(module_tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    )
    assert not any(name == "dotenv" or name.startswith(forbidden) for name in imports)

    def blocked_open(*args, **kwargs):
        raise AssertionError("self-test must not open files")

    monkeypatch.setattr(builtins, "open", blocked_open)
    assert dryrun.main(["--self-test"]) == 0


def test_cache_audit_bounds_chunks_and_reports_only_safe_identifiers(tmp_path):
    cache = tmp_path / "chunks"
    cache.mkdir()
    (cache / "doc_7.chunks.jsonl").write_text(
        json.dumps({"corpus_id": "7", "chunks": ["plain prose", r"has \(x=1\)", "ignored"]}) + "\n",
        encoding="utf-8",
    )

    exit_status, lines = dryrun.run_cache_audit(cache, 2)

    assert exit_status == 0
    assert "discovery requested=2 examined=2 files_discovered=1 files_readable=1" in lines
    assert "protected_spans total=1" in lines
    assert "round_trip passed=2 failed=0" in lines
    report = "\n".join(lines)
    assert "plain prose" not in report
    assert r"\(x=1\)" not in report
    assert lines[-1] == "result status=PASS exit_status=0"


def test_cache_audit_fails_closed_for_malformed_input_without_mutating_cache(tmp_path, capsys):
    cache = tmp_path / "chunks"
    cache.mkdir()
    cache_file = cache / "doc_8.chunks.jsonl"
    cache_file.write_text('not json\n{"corpus_id":"8","chunks":["safe"]}\n', encoding="utf-8")
    before = (cache_file.stat().st_mtime_ns, cache_file.read_bytes())

    assert dryrun.main(["--chunks-dir", str(cache), "--limit", "1"]) == 1

    after = (cache_file.stat().st_mtime_ns, cache_file.read_bytes())
    report = capsys.readouterr().out
    assert before == after
    assert "reason=malformed_cache_record" in report
    assert "safe" not in report
    assert report.rstrip().endswith("result status=FAIL exit_status=1")


def test_cache_audit_parser_requires_limit_and_reports_inaccessible_path(capsys, tmp_path):
    with pytest.raises(SystemExit) as missing_limit:
        dryrun.main(["--chunks-dir", str(tmp_path)])
    assert missing_limit.value.code == 2

    assert dryrun.main(["--chunks-dir", str(tmp_path / "missing"), "--limit", "1"]) == 1
    assert "reason=inaccessible_path" in capsys.readouterr().out


def test_cache_audit_initializes_no_forbidden_adapter_or_write_path(tmp_path, monkeypatch):
    cache = tmp_path / "chunks"
    cache.mkdir()
    (cache / "doc_9.chunks.jsonl").write_text(
        '{"corpus_id":"9","chunks":["plain"]}\n', encoding="utf-8",
    )

    module_tree = ast.parse(inspect.getsource(dryrun))
    imports = {
        alias.name.split(".", 1)[0]
        for node in ast.walk(module_tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    imports.update(
        node.module.split(".", 1)[0]
        for node in ast.walk(module_tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    )
    assert not imports.intersection({"db_manager", "openai", "httpx", "dotenv", "translation_postprocess"})

    def blocked_write(*args, **kwargs):
        raise AssertionError("cache audit must not write")

    def blocked_socket(*args, **kwargs):
        raise AssertionError("cache audit must not access the network")

    monkeypatch.setattr(Path, "write_text", blocked_write)
    monkeypatch.setattr(Path, "write_bytes", blocked_write)
    monkeypatch.setattr(socket, "socket", blocked_socket)
    assert dryrun.run_cache_audit(cache, 1)[0] == 0
