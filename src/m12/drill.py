"""Ensayo operativo M12 sobre DynamoDB Local y tablas sintéticas exclusivas.

Integra el medidor de Angélica con M05–M09: carga, límites, fallo declarado,
recuperación, rollback y controles de seguridad. No modifica tablas compartidas.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import platform
import re
import time
from typing import Any
from uuid import uuid4

from botocore.exceptions import ClientError

from src.m05.dynamodb_client import get_dynamodb_client, get_dynamodb_resource
from src.m05.event_contract import build_event_id, validate_event
from src.m05.table_setup import ensure_table
from src.m06.audit_store import ensure_audit_table
from src.m06.recovery import restore_fixture
from src.m06.schema_evolution import migrate_v1_to_v2
from src.m07.migration import migrate_event
from src.m07.rollback import rollback_event
from src.m08.pagination import InvalidCursorError
from src.m09.authorization import IdentityRegistry
from src.m09.secure_operations import AccessDeniedError, AuditUnavailableError, SecureOperations
from src.m09.security_audit import REQUIRED_FIELDS, SecurityAuditSink
from src.m12.workload import load_workload_profiles, measure_workload

REQUIRED_SCENARIOS = frozenset({
    "normal", "boundary1", "boundary2", "declaredFailure",
    "recovery", "rollback", "security",
})
DEFAULT_DRILL_FIXTURE = Path("tests/fixtures/m12_drill_cases.json")
DEFAULT_LOAD_FIXTURE = Path("tests/fixtures/m12_load_cases.json")


class OperationalDrillError(RuntimeError):
    """Error controlado que invalida un ensayo M12."""


def _require(condition: bool, description: str) -> None:
    if not condition:
        raise OperationalDrillError(description)


def _check_utc(value: object) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z", value
    ):
        raise OperationalDrillError("Se requieren fechas UTC normalizadas.")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise OperationalDrillError("Fecha UTC inválida.") from None


def read_drill_fixture(path: str | Path) -> dict[str, Any]:
    """Valida datos del ensayo sin conectarse a ningún servicio."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise OperationalDrillError("No se pudo leer un fixture M12 válido.") from None
    fields = {"schemaVersion", "fixtureId", "seed", "eventType", "start", "end", "devices", "scenarios"}
    if type(data) is not dict or set(data) != fields:
        raise OperationalDrillError("Campos del fixture M12 inválidos.")
    if type(data["schemaVersion"]) is not int or data["schemaVersion"] != 1:
        raise OperationalDrillError("Versión del fixture no soportada.")
    if data["fixtureId"] != "m12-david-operational-drill-synthetic":
        raise OperationalDrillError("El fixture no corresponde al ensayo sintético M12.")
    if type(data["seed"]) is not int or data["seed"] < 0:
        raise OperationalDrillError("Semilla de fixture inválida.")
    if data["eventType"] != "telemetry.reading":
        raise OperationalDrillError("El ensayo solo acepta eventos sintéticos de telemetría.")
    start, end = _check_utc(data["start"]), _check_utc(data["end"])
    _require(start < end and end - start >= timedelta(minutes=6), "Rango de tiempo insuficiente.")
    devices = data["devices"]
    if type(devices) is not list or len(devices) != 6 or any(
        type(value) is not int or not 1 <= value <= 9223372036854775807
        for value in devices
    ) or len(set(devices)) != 6:
        raise OperationalDrillError("Se requieren seis dispositivos sintéticos distintos.")
    scenarios = data["scenarios"]
    if (type(scenarios) is not list or len(scenarios) != len(REQUIRED_SCENARIOS)
            or any(type(value) is not str for value in scenarios)
            or set(scenarios) != REQUIRED_SCENARIOS):
        raise OperationalDrillError("Faltan escenarios M12.")
    return data


def _synth_event(device_id: int, when: datetime, version: int) -> dict[str, Any]:
    stamp = when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    event = validate_event({
        "eventId": build_event_id(device_id, stamp),
        "type": "telemetry.reading",
        "source": f"device-{device_id}",
        "timestamp": stamp,
        "payload": {
            "readingId": device_id, "deviceId": device_id, "receivedAt": stamp,
            "temperatureC": "23.45", "humidityPct": "51.20", "co2Ppm": "650.00",
        },
        "metadata": {"schemaVersion": 1},
    })
    return migrate_v1_to_v2(event) if version == 2 else event


def _scan_items(table: Any, key: str) -> dict[str, dict]:
    """Inspección de tablas temporales para comprobar integridad (no benchmark)."""
    found: dict[str, dict] = {}
    request: dict[str, Any] = {"ConsistentRead": True}
    for _ in range(100):
        page = table.scan(**request)
        for item in page.get("Items", []):
            found[item[key]] = item
        cursor = page.get("LastEvaluatedKey")
        if not cursor:
            return found
        request["ExclusiveStartKey"] = cursor
    raise OperationalDrillError("La lectura de comprobación excedió 100 páginas.")


def _check_audit_records(records: dict[str, dict]) -> None:
    for item in records.values():
        _require(set(item) == set(REQUIRED_FIELDS), "La auditoría contiene campos inesperados.")
        _require(item["result"] in {"attempt", "success", "error", "denied"}, "Resultado de auditoría inválido.")
        _require(item["resource"] in {"cdrl_events", "cdrl_audit_log"}, "Recurso auditado inválido.")
        _require(item["timestamp"].endswith("Z"), "Fecha de auditoría no UTC.")


def _local_only() -> None:
    if os.environ.get("DYNAMODB_LOCAL", "").strip().lower() != "true":
        raise OperationalDrillError("M12 exige DYNAMODB_LOCAL=true; no ejecuta AWS.")
    port = os.environ.get("DYNAMODB_PORT", "8000")
    if not re.fullmatch(r"\d{1,5}", port) or not 1 <= int(port) <= 65535:
        raise OperationalDrillError("Puerto DynamoDB Local inválido.")


def _cleanup_tables(client: Any, names: list[str]) -> None:
    """Elimina únicamente los nombres generados en esta invocación."""
    failures = 0
    for name in reversed(names):
        try:
            client.delete_table(TableName=name)
            client.get_waiter("table_not_exists").wait(
                TableName=name, WaiterConfig={"Delay": 1, "MaxAttempts": 10},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
                failures += 1
        except Exception:
            failures += 1
    if failures:
        raise OperationalDrillError("No se pudieron limpiar las tablas temporales M12.")


def run_operational_drill(
    *,
    drill_fixture: str | Path = DEFAULT_DRILL_FIXTURE,
    load_fixture: str | Path = DEFAULT_LOAD_FIXTURE,
    client: Any = None,
    resource: Any = None,
) -> dict[str, Any]:
    """Ejecuta M12 en DynamoDB Local, comprueba todos los escenarios y limpia.

    Solo devuelve el reporte final si todos los escenarios aprobaron. La
    ejecución real requiere Docker/DynamoDB Local; no se inventan mediciones.
    """
    _local_only()
    config = read_drill_fixture(drill_fixture)
    workload = load_workload_profiles(load_fixture)
    profiles = {item["id"]: item for item in workload["profiles"]}
    _require(set(profiles) == {"lectura_autorizada", "consulta_vacia", "cursor_invalido"}, "Perfiles de carga incompletos.")
    _require(all(p["start"][:10] == config["start"][:10] for p in profiles.values()), "Fechas de fixtures incompatibles.")
    _require(profiles["lectura_autorizada"]["event_type"] == config["eventType"], "Tipo de evento incompatible.")
    _require(profiles["consulta_vacia"]["event_type"] != config["eventType"], "Consulta vacía mal configurada.")

    client = client if client is not None else get_dynamodb_client()
    resource = resource if resource is not None else get_dynamodb_resource()
    unique = uuid4().hex
    event_name = f"cdrl_m12_drill_events_{unique}"
    audit_name = f"cdrl_m12_drill_audit_{unique}"
    created: list[str] = []
    report: dict[str, Any] | None = None
    failure: BaseException | None = None

    try:
        created.append(event_name)
        ensure_table(client=client, table_name=event_name, attempts=100, poll_seconds=0.05)
        created.append(audit_name)
        ensure_audit_table(client=client, table_name=audit_name, attempts=100, poll_seconds=0.05)
        events, audit = resource.Table(event_name), resource.Table(audit_name)
        registry = IdentityRegistry({
            "m12-writer": "cdrl_writer",
            "m12-reader": "cdrl_reader",
            "m12-operator": "cdrl_operator",
        })
        writer = registry.identity_for_verified_subject("m12-writer")
        reader = registry.identity_for_verified_subject("m12-reader")
        sink = SecurityAuditSink(table=audit)
        operations = SecureOperations(registry=registry, audit_sink=sink, table=events)

        start = _check_utc(config["start"])
        samples = [
            _synth_event(device, start + timedelta(minutes=index), 1 if index % 2 == 0 else 2)
            for index, device in enumerate(config["devices"])
        ]
        scenarios: dict[str, Any] = {}

        # Normal: datos persistidos y auditoría durable.
        for item in samples[:4]:
            _require(operations.create_event(writer, item) == item, "Creación sintética incorrecta.")
            _require(operations.get_event(reader, item["eventId"]) == item, "Lectura sintética incorrecta.")
        expected = {item["eventId"]: item for item in samples[:4]}
        _require(_scan_items(events, "eventId") == expected, "El estado inicial no coincide con el fixture.")
        initial_audit = _scan_items(audit, "auditId")
        _check_audit_records(initial_audit)
        _require(len(initial_audit) == 16, "Auditoría de creación y lectura incompleta.")
        scenarios["normal"] = {
            "status": "passed", "created": 4, "readBack": 4, "auditRecords": len(initial_audit),
        }

        # El GSI es eventual: esperar propagación fuera de la muestra de carga.
        deadline = time.monotonic() + 15
        while True:
            page = operations.query_by_type_page(
                reader, config["eventType"], config["start"], config["end"], page_size=10,
            )
            if len(page["items"]) == 4:
                break
            if time.monotonic() >= deadline:
                raise OperationalDrillError("El índice temporal no propagó el fixture.")
            time.sleep(0.05)

        normal = profiles["lectura_autorizada"]
        measured = measure_workload(
            lambda: operations.query_by_type_page(
                reader, config["eventType"], config["start"], config["end"],
                page_size=normal["page_size"],
            ),
            normal["samples"], normal["warmup"],
            is_empty=lambda page: not page["items"],
        )
        _require(measured["success"] == normal["samples"] and measured["failures"] == 0,
                 "La consulta normal presentó fallos.")
        _require(measured["empty_results"] == 0, "La carga normal devolvió datos vacíos.")

        # Límite 1: resultado vacío y cursor incorrecto como fallo declarado.
        empty = profiles["consulta_vacia"]
        empty_result = measure_workload(
            lambda: operations.query_by_type_page(
                reader, empty["event_type"], empty["start"], empty["end"],
                page_size=empty["page_size"],
            ),
            empty["samples"], empty["warmup"],
            is_empty=lambda page: not page["items"],
        )
        _require(empty_result["success"] == empty["samples"]
                 and empty_result["empty_results"] == empty["samples"], "Consulta vacía no válida.")
        bad_cursor = profiles["cursor_invalido"]
        cursor_result = measure_workload(
            lambda: operations.query_by_type_page(
                reader, bad_cursor["event_type"], bad_cursor["start"], bad_cursor["end"],
                page_size=bad_cursor["page_size"], cursor={},
            ),
            bad_cursor["samples"], bad_cursor["warmup"],
            expected_exceptions=(InvalidCursorError,),
        )
        _require(cursor_result["expected_failures"] == bad_cursor["samples"]
                 and cursor_result["unexpected_failures"] == 0, "Cursor inválido no fue rechazado.")
        scenarios["boundary1"] = {
            "status": "passed", "emptyQueries": empty_result["samples"],
            "emptyResultCount": empty_result["empty_results"],
            "invalidCursorRejected": cursor_result["expected_failures"],
        }

        # Límite 2: denegar eliminación y lectura directa de auditoría.
        before_denial = _scan_items(events, "eventId")
        denied = 0
        for forbidden in (
            lambda: operations.delete_event(reader, samples[0]["eventId"]),
            lambda: operations.read_audit(reader, next(iter(initial_audit))),
        ):
            try:
                forbidden()
            except AccessDeniedError:
                denied += 1
        _require(denied == 2, "Accesos prohibidos no bloqueados.")
        _require(_scan_items(events, "eventId") == before_denial, "Denegación alteró documentos.")
        scenarios["boundary2"] = {"status": "passed", "denied": 2, "unchanged": True}

        # Fallo anterior al CRUD: rechazo sin escritura.
        no_audit = SecureOperations(registry=registry, audit_sink=lambda record: False, table=events)
        try:
            no_audit.create_event(writer, samples[4])
        except AuditUnavailableError as exc:
            _require(exc.operation_may_have_completed is False, "Fallo previo mal clasificado.")
        else:
            raise OperationalDrillError("Se ocultó el fallo previo de auditoría.")
        _require(events.get_item(
            Key={"eventId": samples[4]["eventId"]}, ConsistentRead=True,
        ).get("Item") is None, "Hubo escritura con auditoría previa fallida.")

        # Fallo posterior: la escritura puede haber ocurrido; verificar estado.
        audit_calls = 0
        def fail_after(record):
            nonlocal audit_calls
            audit_calls += 1
            return sink(record) if audit_calls == 1 else False
        after = SecureOperations(registry=registry, audit_sink=fail_after, table=events)
        try:
            after.create_event(writer, samples[5])
        except AuditUnavailableError as exc:
            _require(exc.operation_may_have_completed is True, "No se informó incertidumbre posterior.")
        else:
            raise OperationalDrillError("Se ocultó el fallo posterior a la escritura.")
        written = events.get_item(
            Key={"eventId": samples[5]["eventId"]}, ConsistentRead=True,
        ).get("Item")
        _require(written == samples[5], "No se pudo conciliar la escritura posterior.")
        scenarios["declaredFailure"] = {
            "status": "passed", "errorType": "AuditUnavailableError",
            "beforeCrud": {"operationMayHaveCompleted": False, "eventWritten": False},
            "afterCrud": {"operationMayHaveCompleted": True, "eventFoundAfterReconciliation": True},
            "automaticRollbackClaimed": False,
        }

        # Recuperar solo un registro sintético perdido.
        missing = samples[2]
        events.delete_item(Key={"eventId": missing["eventId"]})
        _require(events.get_item(
            Key={"eventId": missing["eventId"]}, ConsistentRead=True,
        ).get("Item") is None, "No pudo simularse pérdida sintética.")
        recovery = restore_fixture([missing], table=events)
        _require(recovery["integrityPassed"] and recovery["restoredCount"] == 1,
                 "La recuperación M06 falló.")
        _require(events.get_item(
            Key={"eventId": missing["eventId"]}, ConsistentRead=True,
        ).get("Item") == missing, "El documento recuperado es distinto.")
        scenarios["recovery"] = {
            "status": "passed", "restored": recovery["restoredCount"],
            "durationMs": recovery["durationMs"], "integrityPassed": True,
        }

        # Migración reversible de v1 a v2 utilizando M07.
        original = samples[0]
        changed = migrate_event(original["eventId"], table=events)
        _require(changed["changed"] and changed["toVersion"] == 2, "Migración M07 incorrecta.")
        reverted = rollback_event(changed["previousEvent"], table=events)
        _require(reverted["changed"] and reverted["toVersion"] == 1, "Rollback M07 incorrecto.")
        _require(events.get_item(
            Key={"eventId": original["eventId"]}, ConsistentRead=True,
        ).get("Item") == original, "Rollback no restauró documento original.")
        scenarios["rollback"] = {
            "status": "passed", "fromVersion": 2, "toVersion": 1,
            "restoredExactSnapshot": True,
        }

        # No exponer contenido de peticiones ni cursores en auditoría.
        final_audit = _scan_items(audit, "auditId")
        _check_audit_records(final_audit)
        denied_records = [record for record in final_audit.values() if record["result"] == "denied"]
        _require(len(denied_records) >= 2, "Faltan registros de denegación.")
        _require(all("payload" not in item and "cursor" not in item for item in final_audit.values()),
                 "Auditoría contiene campos no permitidos.")
        _require(_scan_items(events, "eventId")[original["eventId"]] == original,
                 "El evento protegido se alteró.")
        scenarios["security"] = {
            "status": "passed", "auditRecords": len(final_audit),
            "deniedRecords": len(denied_records),
            "applicationAuthorizationVerified": True, "awsIamVerified": False,
        }

        _require(set(scenarios) == REQUIRED_SCENARIOS, "Ensayo M12 incompleto.")
        report = {
            "assignmentId": "m12-operational-drill",
            "generatedAtUtc": datetime.now(timezone.utc).isoformat(
                timespec="microseconds"
            ).replace("+00:00", "Z"),
            "environment": {
                "mode": "DynamoDB Local mediante Docker Compose (sin AWS IAM)",
                "python": platform.python_version(), "platform": platform.platform(),
                "dynamodbLocal": True, "awsIamVerified": False,
                "dynamodbPort": int(os.environ.get("DYNAMODB_PORT", "8000")),
                "tables": "temporales, aisladas y eliminadas al terminar",
                "seed": config["seed"],
            },
            "load": {
                "samples": measured["samples"], "warmup": measured["warmup"],
                "p50Ms": measured["p50_ms"], "p95Ms": measured["p95_ms"],
                "failures": measured["failures"],
                "failureRatePct": measured["failure_rate_pct"],
                "latencyScope": measured["latency_scope"],
                "measurements": measured["observations"],
                "emptyQueries": {
                    "samples": empty_result["samples"], "p95Ms": empty_result["p95_ms"],
                },
                "invalidCursor": {
                    "samples": cursor_result["samples"],
                    "expectedFailures": cursor_result["expected_failures"],
                    "p95Ms": cursor_result["p95_ms"],
                },
            },
            "scenarios": scenarios,
            "limitations": [
                "Solo DynamoDB Local; AWS IAM y credenciales reales no comprobados.",
                "Identidades sintéticas: sin autenticación real de usuarios.",
                "M03 PostgreSQL mantiene pendientes de mínimo privilegio.",
                "M09 no ofrece transacción atómica entre evento y auditoría.",
                "GSI con consistencia eventual; espera de propagación fuera de la medición.",
                "Los percentiles describen solo solicitudes locales secuenciales.",
                "Recuperación y rollback verificados solo con registros sintéticos temporales.",
            ],
            "verificationStatus": "passed",
        }
    except BaseException as exc:
        failure = exc
    finally:
        try:
            _cleanup_tables(client, created)
        except Exception as exc:
            if failure is None:
                failure = exc
    if failure is not None:
        raise failure
    assert report is not None
    return report
