"""El release debe fallar si faltan mediciones, escenarios o pruebas reales."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

from scripts import m12_release as release
from src.m12.workload import load_workload_profiles


@pytest.fixture
def example():
    # Datos sintéticos del contrato. Las mediciones reales se prueban en test_m12_drill.
    fixture = load_workload_profiles("tests/fixtures/m12_load_cases.json")
    profiles = {p["id"]: p for p in fixture["profiles"]}
    normal = profiles["lectura_autorizada"]
    empty = profiles["consulta_vacia"]["samples"]
    cursor = profiles["cursor_invalido"]["samples"]
    generated = datetime.now(timezone.utc)
    report = {
        "assignmentId": "m12-operational-drill",
        "generatedAtUtc": generated.isoformat().replace("+00:00", "Z"),
        "environment": {"mode": "DynamoDB Local", "python": "3.14", "platform": "test",
                        "dynamodbLocal": True, "awsIamVerified": False, "dynamodbPort": 8000,
                        "tables": "temporales", "seed": fixture["seed"]},
        "load": {"samples": normal["samples"], "warmup": normal["warmup"], "p50Ms": 2, "p95Ms": 2,
                 "failures": 0, "failureRatePct": 0,
                 "latencyScope": "all_measured_attempts_including_failures; warmup_excluded",
                 "measurements": [{"status": "success", "duration_ms": 2} for _ in range(normal["samples"])],
                 "emptyQueries": {"samples": empty, "p95Ms": 1},
                 "invalidCursor": {"samples": cursor, "expectedFailures": cursor, "p95Ms": 1}},
        "scenarios": {
            "normal": {"status": "passed", "created": 4, "readBack": 4, "auditRecords": 16},
            "boundary1": {"status": "passed", "emptyQueries": empty, "emptyResultCount": empty, "invalidCursorRejected": cursor},
            "boundary2": {"status": "passed", "denied": 2, "unchanged": True},
            "declaredFailure": {"status": "passed", "errorType": "AuditUnavailableError",
                                "beforeCrud": {"operationMayHaveCompleted": False, "eventWritten": False},
                                "afterCrud": {"operationMayHaveCompleted": True, "eventFoundAfterReconciliation": True},
                                "automaticRollbackClaimed": False},
            "recovery": {"status": "passed", "restored": 1, "durationMs": 1, "integrityPassed": True},
            "rollback": {"status": "passed", "fromVersion": 2, "toVersion": 1, "restoredExactSnapshot": True},
            "security": {"status": "passed", "auditRecords": 97, "deniedRecords": 2,
                         "applicationAuthorizationVerified": True, "awsIamVerified": False},
        },
        "limitations": ["Ejemplo de prueba unitaria"], "verificationStatus": "passed",
    }
    options = {
        "started": generated - timedelta(seconds=1),
        "finished": generated + timedelta(seconds=1),
        "port": report["environment"]["dynamodbPort"],
        "fixture": fixture,
    }
    return report, options


def test_report_accepts_the_known_complete_shape(example):
    report, options = example
    release.validate_drill(report, **options)


@pytest.mark.parametrize(("damage", "message"), [
    (lambda r: r["scenarios"].pop("rollback"), "scenarios"),
    (lambda r: r["scenarios"]["recovery"].update(integrityPassed=False), "integrityPassed"),
    (lambda r: r["scenarios"]["declaredFailure"]["afterCrud"].update(operationMayHaveCompleted=False), "afterCrud"),
    (lambda r: r["load"]["measurements"].pop(), "incompleta"),
    (lambda r: r["load"].update(p95Ms=r["load"]["p95Ms"] + 100), "p95Ms"),
    (lambda r: r["load"].update(p50Ms=float("nan")), "finito"),
    (lambda r: r["environment"].update(awsIamVerified=True), "ensayo local"),
    (lambda r: r["load"]["invalidCursor"].update(expectedFailures=0), "rechazos esperados"),
])
def test_report_rejects_invalid_results(example, damage, message):
    report, options = example
    damage(report)
    with pytest.raises(release.VerificationError, match=message):
        release.validate_drill(report, **options)


def test_previous_artifact_is_not_evidence(example):
    report, options = example
    now = datetime.now(timezone.utc)
    report["generatedAtUtc"] = (now - timedelta(days=1)).isoformat().replace("+00:00", "Z")
    with pytest.raises(release.VerificationError, match="obsoleto"):
        release.validate_drill(report, **{**options, "started": now, "finished": now + timedelta(seconds=30)})


@pytest.mark.parametrize(("summary", "message"), [
    ({"collected": 2, "total": 1, "passed": 1}, "omitidas"),
    ({"collected": 1, "total": 1, "passed": 0}, "omitidas"),
    ({"collected": 1, "total": 1, "passed": 1}, "Faltan pruebas"),
])
def test_pytest_omissions_fail_verification(summary, message):
    report = {
        "exitcode": 0,
        "summary": summary,
        "tests": [{"nodeid": "tests/test_m12_workload.py::test_single_measurement_has_same_p50_and_p95",
                   "outcome": "passed", **{phase: {"outcome": "passed"} for phase in ("setup", "call", "teardown")}}],
    }
    with pytest.raises(release.VerificationError, match=message):
        release.validate_pytest(report)


def test_zero_exit_without_current_artifact_fails(example, monkeypatch, tmp_path):
    report, _ = example
    fixture = load_workload_profiles("tests/fixtures/m12_load_cases.json")
    artifact = tmp_path / "history.json"
    history = json.dumps(report)
    artifact.write_text(history, encoding="utf-8")
    monkeypatch.setattr(release, "ARTIFACT", artifact)
    monkeypatch.setattr(release, "source_revision", lambda: {"test": True})
    monkeypatch.setattr(release, "load_workload_profiles", lambda path: fixture)
    monkeypatch.setattr(release, "validate_pytest", lambda report: {"test": 1})

    def run_without_drill_output(args, timeout, label):
        if label == "pytest M12":
            Path(args[-1].split("=", 1)[1]).write_text("{}", encoding="utf-8")

    monkeypatch.setattr(release, "run_checked", run_without_drill_output)
    with pytest.raises(release.VerificationError, match="Falta el artifact M12 de esta ejecución"):
        release.verify()
    assert artifact.read_text(encoding="utf-8") == history


def test_runbook_covers_the_operational_workflow():
    runbook = Path("docs/runbook-m12.md").read_text(encoding="utf-8")
    for instruction in (
        "make setup", "make verify", "make run", "docker compose ps", "docker compose logs",
        "run_m12_drill.py", "restore_fixture", "rollback_event", "operation_may_have_completed",
    ):
        assert instruction in runbook, instruction
