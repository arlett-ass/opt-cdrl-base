"""Pruebas unitarias M12: reloj y operaciones simulados, sin Docker ni AWS."""

import json
import math
from pathlib import Path

import pytest

from src.m12.workload import (
    MAX_SAMPLES,
    WorkloadConfigurationError,
    WorkloadWarmupError,
    load_workload_profiles,
    measure_workload,
    percentile_ms,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "m12_load_cases.json"


def clock_for(durations_ms):
    """Reloj simulado solo para verificar los cálculos de estadística."""
    now = 100.0
    moments = []
    for duration in durations_ms:
        moments.extend((now, now + duration / 1000))
        now += 1
    return iter(moments).__next__


def test_normal_measurement_uses_clock_and_real_percentile_formula():
    calls = []
    def operation():
        calls.append("executed")
        return {"items": [{"synthetic": True}]}
    result = measure_workload(operation, samples=4, warmup=2, clock=clock_for([10, 20, 30, 40]))
    assert len(calls) == 6
    assert (result["samples"], result["success"], result["failures"]) == (4, 4, 0)
    assert (result["p50_ms"], result["p95_ms"]) == (25.0, 38.5)
    assert result["warmup"] == 2
    assert len(result["observations"]) == 4
    assert all(o["status"] == "success" for o in result["observations"])
    assert "warmup_excluded" in result["latency_scope"]
    json.dumps(result)


def test_single_measurement_has_same_p50_and_p95():
    result = measure_workload(lambda: None, 1, clock=clock_for([12.5]))
    assert result["p50_ms"] == result["p95_ms"] == 12.5


def test_empty_query_is_valid_empty_success_without_inventing_items():
    result = measure_workload(
        lambda: {"items": [], "next_cursor": None, "private": "NO_DEBE_APARECER"},
        2, is_empty=lambda response: not response["items"], clock=clock_for([1, 2]),
    )
    assert result["empty_results"] == 2
    assert result["success"] == 2
    assert result["failures"] == 0
    assert "NO_DEBE_APARECER" not in json.dumps(result)


def test_expected_cursor_error_counts_as_failure_not_success():
    class InvalidCursorError(ValueError):
        pass
    def invalid():
        raise InvalidCursorError("token=SECRETO_NO_REGISTRAR")
    result = measure_workload(
        invalid, 2, expected_exceptions=(InvalidCursorError,), clock=clock_for([3, 4]),
    )
    assert result["success"] == 0
    assert result["failures"] == result["expected_failures"] == 2
    assert result["unexpected_failures"] == 0
    assert result["failure_rate_pct"] == 100.0
    assert result["p95_ms"] > 0
    assert result["observations"][0]["error_type"] == "InvalidCursorError"
    assert "SECRETO_NO_REGISTRAR" not in json.dumps(result)


def test_unexpected_error_counts_but_iteration_continues():
    count = 0
    def intermittent():
        nonlocal count
        count += 1
        if count == 2:
            raise RuntimeError("private URI=postgres://secret")
    result = measure_workload(intermittent, 3, clock=clock_for([5, 6, 7]))
    assert (result["success"], result["failures"], result["unexpected_failures"]) == (2, 1, 1)
    assert result["failure_rate_pct"] == 33.33
    assert result["p50_ms"] == 6.0
    assert "secret" not in json.dumps(result)


def test_warmup_failure_aborts_without_metrics_or_secret():
    def failure():
        raise RuntimeError("secret-password")
    with pytest.raises(WorkloadWarmupError) as caught:
        measure_workload(failure, 2, warmup=1)
    assert "secret-password" not in str(caught.value)


@pytest.mark.parametrize("samples,warmup", [
    (0, 0), (-1, 0), (True, 0), (MAX_SAMPLES + 1, 0), (1, -1),
    (1, 101), (1, True), (1, 1.5),
])
def test_invalid_bounds_rejected_before_running_operation(samples, warmup):
    invoked = []
    with pytest.raises(WorkloadConfigurationError):
        measure_workload(lambda: invoked.append(1), samples, warmup)
    assert invoked == []


@pytest.mark.parametrize("errors", [(Exception,), (BaseException,), ("ValueError",), [ValueError]])
def test_expected_exception_must_be_specific_exception_class(errors):
    with pytest.raises(WorkloadConfigurationError):
        measure_workload(lambda: None, 1, expected_exceptions=errors)


def test_non_callable_operation_or_empty_checker_is_rejected():
    with pytest.raises(WorkloadConfigurationError):
        measure_workload(None, 1)
    with pytest.raises(WorkloadConfigurationError):
        measure_workload(lambda: None, 1, is_empty="not callable")


def test_non_monotonic_clock_rejected():
    with pytest.raises(WorkloadConfigurationError, match="retrocedió"):
        measure_workload(lambda: None, 1, clock=iter([10.0, 9.0]).__next__)


@pytest.mark.parametrize("end", [float("nan"), float("inf"), "abc", True])
def test_invalid_clock_values_rejected(end):
    with pytest.raises(WorkloadConfigurationError, match="finito"):
        measure_workload(lambda: None, 1, clock=iter([1.0, end]).__next__)


def test_keyboard_interrupt_is_not_swallowed():
    def interrupted():
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        measure_workload(interrupted, 1)


def test_percentile_validation_prevents_fabricated_statistics():
    with pytest.raises(WorkloadConfigurationError):
        percentile_ms([], 95)
    with pytest.raises(WorkloadConfigurationError):
        percentile_ms([0, float("nan")], 95)
    with pytest.raises(WorkloadConfigurationError):
        percentile_ms([10], 150)
    assert math.isclose(percentile_ms([1, 3, 5, 9], 95), 8.4)


def test_fixture_defines_synthetic_normal_empty_and_invalid_cursor_profiles():
    parsed = load_workload_profiles(FIXTURE_PATH)
    ids = {profile["id"] for profile in parsed["profiles"]}
    assert ids == {"lectura_autorizada", "consulta_vacia", "cursor_invalido"}
    assert parsed["seed"] == 20261129
    assert all(profile["samples"] > 0 for profile in parsed["profiles"])
    assert "InvalidCursorError" == next(p["expected_error"] for p in parsed["profiles"] if p["id"] == "cursor_invalido")


@pytest.mark.parametrize("field,value", [
    ("samples", 0), ("warmup", 101), ("page_size", 1001),
    ("scenario", "unknown"), ("event_type", "invalid secret value"),
    ("end", "not a date"), ("expected_error", "RuntimeError"),
])
def test_fixture_validation_rejects_invalid_profiles(tmp_path, field, value):
    data = load_workload_profiles(FIXTURE_PATH)
    data["profiles"][0][field] = value
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(WorkloadConfigurationError):
        load_workload_profiles(path)


def test_fixture_rejects_duplicate_ids(tmp_path):
    data = load_workload_profiles(FIXTURE_PATH)
    data["profiles"][1]["id"] = data["profiles"][0]["id"]
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(WorkloadConfigurationError, match="duplicados"):
        load_workload_profiles(path)


def test_fixture_rejects_invalid_range(tmp_path):
    data = load_workload_profiles(FIXTURE_PATH)
    data["profiles"][0]["start"] = "2027-01-01T00:00:00Z"
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(WorkloadConfigurationError, match="invertido"):
        load_workload_profiles(path)
