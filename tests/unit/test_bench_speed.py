"""The offline speed benchmark runs with fakes only and reports every row."""
from __future__ import annotations

import importlib.util
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ROWS = ("instant", "one_action", "batch_of_three_off", "batch_of_three_on")


def load_script():  # noqa: ANN202
    spec = importlib.util.spec_from_file_location("bench_speed", ROOT / "scripts/bench_speed.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module     # its dataclasses look themselves up
    spec.loader.exec_module(module)
    return module


def test_benchmark_runs_offline_and_reports_all_rows() -> None:
    bench = load_script()
    started = time.perf_counter()
    out = bench.run_benchmark(token_delay_ms=1, tool_delay_ms=1, runs=2)
    assert time.perf_counter() - started < 5
    assert set(out) >= set(ROWS)
    for row in ROWS:
        # every row ran a tool, and the run ended no earlier than its first action
        assert 0 < out[row]["first_action_ms"] <= out[row]["total_ms"]
    assert out["instant"]["first_action_ms"] < out["one_action"]["first_action_ms"]
    assert out["batch_of_three_off"]["total_ms"] > out["instant"]["total_ms"]


def test_every_scenario_runs_all_its_tools() -> None:
    bench = load_script()
    out = bench.run_benchmark(token_delay_ms=0, tool_delay_ms=0, runs=1)
    assert {row: out[row]["actions"] for row in ROWS} == {
        "instant": 1, "one_action": 1, "batch_of_three_off": 3, "batch_of_three_on": 3}


def test_fake_client_streams_its_text_token_by_token() -> None:
    bench = load_script()
    client = bench.FakeStreamingClient(
        [bench.Reply("Opening it now.", (("press_key", {"key": "n"}),))], token_delay_ms=0)
    chunks: list[str] = []
    resp = client.step("system", [], [], on_token=chunks.append)
    assert chunks == ["Opening", " it", " now."]
    assert resp.text == "Opening it now."
    assert [(c["name"], c["input"]) for c in resp.tool_calls] == [("press_key", {"key": "n"})]


def test_cli_prints_a_table(capsys) -> None:  # noqa: ANN001
    bench = load_script()
    assert bench.main(["--runs", "1", "--token-delay-ms", "0", "--tool-delay-ms", "0"]) == 0
    table = capsys.readouterr().out
    assert all(row in table for row in ROWS)
    assert "first action" in table and "total" in table
    assert "router:" not in table     # the agent's own log stays out of the report
