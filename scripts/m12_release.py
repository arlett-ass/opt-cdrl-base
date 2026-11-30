"""Valida los resultados de pytest y del ensayo actual antes de publicar M12."""

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from src.m12.workload import load_workload_profiles, percentile_ms


ARTIFACT = Path("artifacts/m12-operational-drill-results.json")
SCENARIOS = {
    "normal": "test_normal_real_crud_and_p95",
    "boundary1": "test_boundary1_empty_query_and_invalid_cursor",
    "boundary2": "test_boundary2_denied_access_does_not_modify_event",
    "declaredFailure": "test_declared_failure_before_and_after_crud_are_distinguished",
    "recovery": "test_recovery_returns_only_missing_fixture_document",
    "rollback": "test_rollback_checks_v1_after_migration",
    "security": "test_security_audit_is_persisted_without_contents",
}
MINIMUM_TESTS = {
    "tests/test_m12_workload.py": 36,
    "tests/test_m12_drill.py": 15,
    "tests/test_m12_release.py": 15,
}
RELEASE_TESTS = {
    "test_report_rejects_invalid_results", "test_previous_artifact_is_not_evidence",
    "test_pytest_omissions_fail_verification", "test_runbook_covers_the_operational_workflow",
}
SOURCE_PATHS = ("src", "db", "tests", "scripts", "config", "Makefile", "rebuild.py",
                "docker-compose.yml", "requirements.txt", ".env.example", ".github/workflows",
                ".gitattributes", "README.md", "docs/runbook-m12.md")


class VerificationError(RuntimeError):
    """Un resultado falta o contradice el contrato de aceptación."""


def require(condition, message):
    if not condition:
        raise VerificationError(message)


def read_json(path, description):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise VerificationError(f"Falta {description} de esta ejecución o el JSON no es válido.") from None


def fields(obj, keys, label):
    require(isinstance(obj, dict) and set(obj) == set(keys.split()),
            f"Campos incompletos o inesperados en {label}.")
    return obj


def number(value, label):
    try:
        valid = type(value) in (int, float) and math.isfinite(value) and value >= 0
    except OverflowError:
        valid = False
    require(valid, f"{label} requiere un número finito y no negativo.")
    return value


def exact(obj, expected, label):
    require(isinstance(obj, dict) and obj.keys() == expected.keys(),
            f"Campos incompletos o inesperados en {label}.")
    for key, value in expected.items():
        require(type(obj[key]) is type(value) and obj[key] == value,
                f"Valor inconsistente en {label}.{key}.")


def validate_pytest(report):
    require(isinstance(report, dict) and report.get("exitcode") == 0,
            "pytest no terminó correctamente.")
    summary, tests = report.get("summary"), report.get("tests")
    require(isinstance(summary, dict) and isinstance(tests, list) and bool(tests),
            "El reporte de pytest no incluye resultados.")
    require(all(type(summary.get(key)) is int and summary[key] == len(tests)
                for key in ("collected", "total", "passed")),
            "Hay pruebas omitidas, deseleccionadas o fallidas en M12.")
    counts, nodes = Counter(), set()
    for item in tests:
        require(isinstance(item, dict) and isinstance(item.get("nodeid"), str), "Resultado de pytest inválido.")
        node = item.get("nodeid", "")
        suite, separator, case = node.partition("::")
        require(separator and case and suite in MINIMUM_TESTS and node not in nodes,
                "Identificador de prueba duplicado o inesperado en M12.")
        require(item.get("outcome") == "passed" and all(
            item.get(phase, {}).get("outcome") == "passed" for phase in ("setup", "call", "teardown")
        ), "Una prueba M12 no completó todas sus fases.")
        nodes.add(node)
        counts[suite] += 1
    for suite, minimum in MINIMUM_TESTS.items():
        require(counts[suite] >= minimum, f"Faltan pruebas de {suite}.")
    require({f"tests/test_m12_drill.py::{name}" for name in SCENARIOS.values()} <= nodes,
            "Faltan pruebas de escenarios reales del ensayo.")
    release_cases = {node.partition("::")[2].split("[", 1)[0] for node in nodes
                     if node.startswith("tests/test_m12_release.py::")}
    require(RELEASE_TESTS <= release_cases, "Faltan pruebas del contrato de release.")
    return dict(counts)


def validate_drill(report, *, started, finished, port, fixture):
    fields(report, "assignmentId generatedAtUtc environment load scenarios limitations verificationStatus", "artifact")
    require(report["assignmentId"] == "m12-operational-drill" and report["verificationStatus"] == "passed",
            "El ensayo M12 no terminó aprobado.")
    stamp = report["generatedAtUtc"]
    try:
        require(isinstance(stamp, str) and stamp.endswith("Z"), "generatedAtUtc debe estar en UTC.")
        generated = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        raise VerificationError("generatedAtUtc no es una fecha válida.") from None
    require(started <= generated <= finished, "El artifact es obsoleto o no pertenece al ensayo actual.")

    environment = fields(report["environment"], "mode python platform dynamodbLocal awsIamVerified dynamodbPort tables seed", "environment")
    require(environment["dynamodbLocal"] is True and environment["awsIamVerified"] is False
            and type(environment["dynamodbPort"]) is int and environment["dynamodbPort"] == port
            and type(environment["seed"]) is int and environment["seed"] == fixture["seed"],
            "El entorno del artifact no corresponde al ensayo local.")
    require(all(isinstance(environment[k], str) and environment[k].strip()
                for k in ("mode", "python", "platform", "tables")), "Descripción del entorno incompleta.")
    limitations = report["limitations"]
    require(isinstance(limitations, list) and bool(limitations)
            and all(isinstance(item, str) and item.strip() for item in limitations), "Faltan limitaciones del ensayo.")

    profiles = {profile["id"]: profile for profile in fixture["profiles"]}
    normal, empty, cursor = (profiles[key] for key in ("lectura_autorizada", "consulta_vacia", "cursor_invalido"))
    load = fields(report["load"], "samples warmup p50Ms p95Ms failures failureRatePct latencyScope measurements emptyQueries invalidCursor", "load")
    require(type(load["samples"]) is int and load["samples"] == normal["samples"]
            and type(load["warmup"]) is int and load["warmup"] == normal["warmup"],
            "La muestra o el calentamiento no coincide con el perfil normal.")
    require(type(load["failures"]) is int and load["failures"] == 0
            and number(load["failureRatePct"], "load.failureRatePct") == 0,
            "La carga normal contiene fallos.")
    require(load["latencyScope"] == "all_measured_attempts_including_failures; warmup_excluded",
            "El artifact no identifica el alcance de las latencias.")
    observations = load["measurements"]
    require(isinstance(observations, list) and len(observations) == load["samples"], "Muestra de latencias incompleta.")
    durations = []
    for obs in observations:
        fields(obs, "status duration_ms", "measurement")
        require(obs["status"] == "success", "Un intento de carga normal falló.")
        durations.append(number(obs["duration_ms"], "measurement.duration_ms"))
    for percent in (50, 95):
        metric = f"p{percent}Ms"
        actual = number(load[metric], f"load.{metric}")
        # Las observaciones y los agregados se redondean por separado a 0.001 ms.
        require(abs(actual - percentile_ms(durations, percent)) <= 0.001000001,
                f"{metric} no coincide con las duraciones medidas.")
    require(load["p95Ms"] >= load["p50Ms"], "p95 debe ser mayor o igual a p50.")
    empty_load = fields(load["emptyQueries"], "samples p95Ms", "load.emptyQueries")
    cursor_load = fields(load["invalidCursor"], "samples expectedFailures p95Ms", "load.invalidCursor")
    for value, profile in ((empty_load, empty), (cursor_load, cursor)):
        require(type(value["samples"]) is int and value["samples"] == profile["samples"],
                "Muestra de casos límite incompleta.")
        number(value["p95Ms"], "load.p95Ms de caso límite")
    require(type(cursor_load["expectedFailures"]) is int and cursor_load["expectedFailures"] == cursor["samples"],
            "La carga de cursor inválido no contabiliza todos los rechazos esperados.")

    scenarios = fields(report["scenarios"], " ".join(SCENARIOS), "scenarios")
    exact(scenarios["normal"], {"status": "passed", "created": 4, "readBack": 4, "auditRecords": 16}, "normal")
    exact(scenarios["boundary1"], {"status": "passed", "emptyQueries": empty["samples"],
          "emptyResultCount": empty["samples"], "invalidCursorRejected": cursor["samples"]}, "boundary1")
    exact(scenarios["boundary2"], {"status": "passed", "denied": 2, "unchanged": True}, "boundary2")
    failure = fields(scenarios["declaredFailure"], "status errorType beforeCrud afterCrud automaticRollbackClaimed", "declaredFailure")
    require(failure["status"] == "passed" and failure["errorType"] == "AuditUnavailableError"
            and failure["automaticRollbackClaimed"] is False, "El fallo declarado de auditoría no se comprobó.")
    exact(failure["beforeCrud"], {"operationMayHaveCompleted": False, "eventWritten": False}, "beforeCrud")
    exact(failure["afterCrud"], {"operationMayHaveCompleted": True, "eventFoundAfterReconciliation": True}, "afterCrud")
    recovery = fields(scenarios["recovery"], "status restored durationMs integrityPassed", "recovery")
    exact({k: v for k, v in recovery.items() if k != "durationMs"},
          {"status": "passed", "restored": 1, "integrityPassed": True}, "recovery")
    number(recovery["durationMs"], "recovery.durationMs")
    exact(scenarios["rollback"], {"status": "passed", "fromVersion": 2, "toVersion": 1,
                                "restoredExactSnapshot": True}, "rollback")
    security = fields(scenarios["security"], "status auditRecords deniedRecords applicationAuthorizationVerified awsIamVerified", "security")
    exact({k: v for k, v in security.items() if k != "auditRecords"},
          {"status": "passed", "deniedRecords": 2, "applicationAuthorizationVerified": True,
           "awsIamVerified": False}, "security")
    require(type(security["auditRecords"]) is int and security["auditRecords"] > security["deniedRecords"] + 16,
            "El conteo de auditoría es incompleto.")


def source_revision():
    def git(*args):
        return subprocess.check_output(["git", *args])

    head = git("rev-parse", "HEAD").decode().strip()
    paths = {name for name in git("ls-files", "-z", "--cached", "--others", "--exclude-standard",
                                 "--", *SOURCE_PATHS).decode().split("\0") if name}
    digest = hashlib.sha256()
    for name in sorted(paths):
        path = Path(name)
        digest.update(name.encode("utf-8") + b"\0")
        if path.is_file():
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    dirty = bool(git("status", "--porcelain", "--untracked-files=all", "--", *SOURCE_PATHS))
    return {"headCommitSha": head, "sourceSha256": digest.hexdigest(), "sourceHasLocalChanges": dirty}


def run_checked(args, timeout, label):
    try:
        result = subprocess.run([sys.executable, *args], check=False, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise VerificationError(f"{label} excedió {timeout} segundos.") from None
    require(result.returncode == 0, f"{label} terminó con código {result.returncode}.")


def verify():
    source = source_revision()
    fixture = load_workload_profiles("tests/fixtures/m12_load_cases.json")
    # Una ruta nueva por corrida impide que un reporte histórico sea leído como actual.
    # El archivo de referencia permanece disponible hasta publicar otro validado.
    ARTIFACT.parent.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix=".m12-", dir=ARTIFACT.parent) as directory:
        tmp = Path(directory)
        report_path, drill_path = tmp / "pytest.json", tmp / "drill.json"
        print("M12: ejecutando las tres suites y un ensayo nuevo.", flush=True)
        run_checked(["-m", "pytest", *MINIMUM_TESTS, "-v", "--tb=short",
                     "--json-report", f"--json-report-file={report_path}"], 300, "pytest M12")
        counts = validate_pytest(read_json(report_path, "el reporte pytest"))
        started = datetime.now(timezone.utc)
        run_checked(["scripts/run_m12_drill.py", "--out", str(drill_path)], 180, "el ensayo M12")
        report = read_json(drill_path, "el artifact M12")
        validate_drill(report, started=started, finished=datetime.now(timezone.utc),
                       port=int(os.getenv("DYNAMODB_PORT", "8000")), fixture=fixture)
        require(source == source_revision(), "Las fuentes cambiaron durante la verificación M12.")
        report["verification"] = {**source, "testsBySuite": counts, "testsPassed": sum(counts.values()),
                                   "latencyUnit": "ms"}
        drill_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        os.replace(drill_path, ARTIFACT)

    load = report["load"]
    print(f"M12: {sum(counts.values())} pruebas y {len(SCENARIOS)}/7 escenarios aprobados.")
    print(f"M12: {load['samples']} muestras, p50={load['p50Ms']} ms, p95={load['p95Ms']} ms, fallos={load['failures']}.")
    print(f"M12: artifact actual {ARTIFACT}")


if __name__ == "__main__":
    try:
        verify()
    except (VerificationError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        detail = str(exc) if isinstance(exc, VerificationError) else type(exc).__name__
        print(f"ERROR M12: {detail} No se publicó un resultado de esta ejecución.", file=sys.stderr)
        raise SystemExit(1) from None
