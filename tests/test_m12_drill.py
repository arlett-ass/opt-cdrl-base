"""Pruebas de la fase de David: configuración y ensayo real con DynamoDB Local.

El fixture y las validaciones puras no requieren servicios; el bloque integrado
exige DYNAMODB_LOCAL=true y utiliza tablas temporales exclusivas.
"""

import json
import os
from pathlib import Path

import pytest

from src.m12.drill import (
    DEFAULT_DRILL_FIXTURE,
    OperationalDrillError,
    REQUIRED_SCENARIOS,
    read_drill_fixture,
    run_operational_drill,
)
from src.m12.workload import load_workload_profiles


@pytest.fixture(scope="module")
def report():
    if os.environ.get("DYNAMODB_LOCAL", "").strip().lower() != "true":
        pytest.skip("El ensayo real M12 necesita DYNAMODB_LOCAL=true y DynamoDB Local.")
    return run_operational_drill()


def test_fixture_is_synthetic_and_has_all_required_scenarios():
    config = read_drill_fixture(DEFAULT_DRILL_FIXTURE)
    assert set(config["scenarios"]) == REQUIRED_SCENARIOS
    assert len(config["devices"]) == len(set(config["devices"])) == 6
    assert config["eventType"] == "telemetry.reading"
    assert len(load_workload_profiles("tests/fixtures/m12_load_cases.json")["profiles"]) == 3


def test_invalid_configuration_never_opens_cloud(monkeypatch):
    monkeypatch.delenv("DYNAMODB_LOCAL", raising=False)
    with pytest.raises(OperationalDrillError, match="DYNAMODB_LOCAL=true"):
        run_operational_drill()


@pytest.mark.parametrize("field,value", [
    ("schemaVersion", 2),
    ("fixtureId", "untrusted"),
    ("eventType", "other"),
    ("start", "2028-01-01T00:00:00.000000Z"),
    ("devices", [1, 1, 2, 3, 4, 5]),
    ("scenarios", ["normal"]),
])
def test_invalid_fixture_is_rejected(tmp_path, field, value):
    config = read_drill_fixture(DEFAULT_DRILL_FIXTURE)
    config[field] = value
    path = tmp_path / "invalid.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(OperationalDrillError):
        read_drill_fixture(path)


def test_normal_real_crud_and_p95(report):
    assert report["assignmentId"] == "m12-operational-drill"
    assert report["verificationStatus"] == "passed"
    assert report["scenarios"]["normal"] == {
        "status": "passed", "created": 4, "readBack": 4, "auditRecords": 16,
    }
    load = report["load"]
    assert load["samples"] == len(load["measurements"]) > 0
    assert all(entry["status"] == "success" for entry in load["measurements"])
    assert 0 <= load["p50Ms"] <= load["p95Ms"]
    assert load["failures"] == load["failureRatePct"] == 0
    assert "warmup_excluded" in load["latencyScope"]


def test_boundary1_empty_query_and_invalid_cursor(report):
    boundary = report["scenarios"]["boundary1"]
    assert boundary["status"] == "passed"
    assert boundary["emptyQueries"] == boundary["emptyResultCount"] > 0
    assert boundary["invalidCursorRejected"] > 0
    assert report["load"]["invalidCursor"]["expectedFailures"] > 0


def test_boundary2_denied_access_does_not_modify_event(report):
    boundary = report["scenarios"]["boundary2"]
    assert boundary == {"status": "passed", "denied": 2, "unchanged": True}


def test_declared_failure_before_and_after_crud_are_distinguished(report):
    failed = report["scenarios"]["declaredFailure"]
    assert failed["status"] == "passed"
    assert failed["errorType"] == "AuditUnavailableError"
    assert failed["beforeCrud"] == {
        "operationMayHaveCompleted": False, "eventWritten": False,
    }
    assert failed["afterCrud"] == {
        "operationMayHaveCompleted": True, "eventFoundAfterReconciliation": True,
    }
    assert failed["automaticRollbackClaimed"] is False


def test_recovery_returns_only_missing_fixture_document(report):
    recovery = report["scenarios"]["recovery"]
    assert recovery["status"] == "passed"
    assert recovery["restored"] == 1
    assert recovery["integrityPassed"] is True
    assert recovery["durationMs"] >= 0


def test_rollback_checks_v1_after_migration(report):
    rollback = report["scenarios"]["rollback"]
    assert rollback == {
        "status": "passed", "fromVersion": 2, "toVersion": 1,
        "restoredExactSnapshot": True,
    }


def test_security_audit_is_persisted_without_contents(report):
    security = report["scenarios"]["security"]
    assert security["status"] == "passed"
    assert security["deniedRecords"] >= 2
    assert security["auditRecords"] > security["deniedRecords"]
    assert security["awsIamVerified"] is False
    serialized = json.dumps(report)
    for secret_pattern in (
        "POSTGRES_PASSWORD", "AWS_SECRET_ACCESS_KEY", "api_key",
        "token=", "postgres://",
    ):
        assert secret_pattern not in serialized
    assert set(report["scenarios"]) == REQUIRED_SCENARIOS
    assert report["environment"]["dynamodbLocal"] is True
    assert report["environment"]["tables"].startswith("temporales")
