"""Carga acotada y medición de latencias para el ensayo operativo M12.

Este módulo NO crea tablas, NO escribe artefactos y NO ejecuta operaciones
contra AWS por cuenta propia. David puede inyectar una operación real de CDRL;
las pruebas unitarias usan operaciones y relojes simulados identificables.

Cada intento medido entra en p50/p95, incluso cuando falla. Las invocaciones de
calentamiento se excluyen de las métricas. Las excepciones se clasifican sin
persistir sus mensajes, respuestas, documentos ni credenciales.
"""

from collections.abc import Callable, Sequence
from datetime import datetime
import json
import math
from pathlib import Path
import re
from time import perf_counter
from typing import Any

MAX_SAMPLES = 1000
MAX_WARMUP = 100
MAX_PAGE_SIZE = 1000


class WorkloadConfigurationError(ValueError):
    """Configuración de carga o reloj no válida."""


class WorkloadWarmupError(RuntimeError):
    """El calentamiento falló: no se produjo una muestra válida."""


def _check_count(value: object, name: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise WorkloadConfigurationError(
            f"{name} debe ser un entero entre {minimum} y {maximum}."
        )
    return value


def _check_clock(value: object) -> float:
    if type(value) not in (float, int) or not math.isfinite(value):
        raise WorkloadConfigurationError("El reloj debe devolver un número finito.")
    return float(value)


def percentile_ms(latencies: Sequence[float], percent: float) -> float:
    """Percentil por interpolación lineal sobre tiempos medidos en ms.

    Se aplica a todas las muestras, también a fallos; nunca se agregan ceros
    artificiales. El redondeo se efectúa al construir la salida del reporte.
    """
    if not latencies:
        raise WorkloadConfigurationError("No hay latencias para calcular el percentil.")
    if type(percent) not in (float, int) or not math.isfinite(percent) or not 0 <= percent <= 100:
        raise WorkloadConfigurationError("El percentil debe estar entre 0 y 100.")
    if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in latencies):
        raise WorkloadConfigurationError("Las latencias deben ser finitas y no negativas.")
    ordered = sorted(latencies)
    position = (len(ordered) - 1) * float(percent) / 100
    lower = math.floor(position)
    upper = math.ceil(position)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def measure_workload(
    operation: Callable[[], Any],
    samples: int,
    warmup: int = 0,
    *,
    expected_exceptions: tuple[type[Exception], ...] = (),
    is_empty: Callable[[Any], bool] | None = None,
    clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Ejecuta una operación sin argumentos N veces y mide cada intento.

    - operation la suministra quien orquesta el ensayo (en M12, David).
    - expected_exceptions identifica rechazos previstos que siguen siendo fallos.
    - is_empty permite señalar una respuesta vacía como éxito vacío sin datos.
    - clock es inyectable para pruebas deterministas; en uso real perf_counter.
    - Cada llamada debe tener su propio timeout en el SDK/cliente: el límite
      de muestras no interrumpe por sí mismo una operación bloqueada.
    """
    if not callable(operation):
        raise WorkloadConfigurationError("La operación debe ser invocable.")
    count = _check_count(samples, "samples", 1, MAX_SAMPLES)
    warmup_count = _check_count(warmup, "warmup", 0, MAX_WARMUP)
    if type(expected_exceptions) is not tuple or any(
        not isinstance(t, type) or not issubclass(t, Exception) or t is Exception
        for t in expected_exceptions
    ):
        raise WorkloadConfigurationError("expected_exceptions debe contener excepciones específicas.")
    if is_empty is not None and not callable(is_empty):
        raise WorkloadConfigurationError("is_empty debe ser invocable o None.")
    timer = perf_counter if clock is None else clock
    if not callable(timer):
        raise WorkloadConfigurationError("clock debe ser invocable.")

    # Nunca tratar una ejecución fallida de calentamiento como una muestra.
    for _ in range(warmup_count):
        try:
            operation()
        except Exception:
            raise WorkloadWarmupError("Falló el calentamiento; no hay medición válida.") from None

    observations: list[dict[str, Any]] = []
    raw_durations: list[float] = []
    successes = empties = expected_failures = unexpected_failures = 0
    for _ in range(count):
        start = _check_clock(timer())
        outcome = "success"
        error_type = None
        try:
            result = operation()
            if is_empty is not None and is_empty(result):
                outcome = "empty"
        except Exception as exc:
            outcome = "expected_failure" if isinstance(exc, expected_exceptions) else "error"
            error_type = type(exc).__name__  # Nunca incluir str(exc) o traceback.
        finish = _check_clock(timer())
        if finish < start:
            raise WorkloadConfigurationError("El reloj retrocedió durante una medición.")

        duration_ms = (finish - start) * 1000
        raw_durations.append(duration_ms)
        item: dict[str, Any] = {"status": outcome, "duration_ms": round(duration_ms, 3)}
        if error_type is not None:
            item["error_type"] = error_type
        observations.append(item)
        if outcome == "success":
            successes += 1
        elif outcome == "empty":
            successes += 1
            empties += 1
        elif outcome == "expected_failure":
            expected_failures += 1
        else:
            unexpected_failures += 1

    failures = expected_failures + unexpected_failures
    return {
        "samples": count,
        "warmup": warmup_count,
        "success": successes,
        "empty_results": empties,
        "failures": failures,
        "expected_failures": expected_failures,
        "unexpected_failures": unexpected_failures,
        "failure_rate_pct": round(100 * failures / count, 2),
        "p50_ms": round(percentile_ms(raw_durations, 50), 3),
        "p95_ms": round(percentile_ms(raw_durations, 95), 3),
        "min_ms": round(min(raw_durations), 3),
        "max_ms": round(max(raw_durations), 3),
        "latency_scope": "all_measured_attempts_including_failures; warmup_excluded",
        "observations": observations,
    }


def _utc_timestamp(value: object, field: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise WorkloadConfigurationError(f"{field} requiere fecha UTC terminada en Z.")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise WorkloadConfigurationError(f"{field} no es una fecha UTC válida.") from None
    if parsed.utcoffset() is None or parsed.utcoffset().total_seconds() != 0:
        raise WorkloadConfigurationError(f"{field} no está en UTC.")
    return parsed


def load_workload_profiles(path: str | Path) -> dict[str, Any]:
    """Valida la configuración sintética, sin ejecutar consultas ni producir métricas."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise WorkloadConfigurationError("No se pudo leer un JSON de perfiles válido.") from None
    if not isinstance(data, dict) or set(data) != {"schemaVersion", "seed", "profiles"}:
        raise WorkloadConfigurationError("La raíz del fixture tiene campos incorrectos.")
    if type(data["schemaVersion"]) is not int or data["schemaVersion"] != 1:
        raise WorkloadConfigurationError("Versión del fixture no soportada.")
    if type(data["seed"]) is not int or data["seed"] < 0:
        raise WorkloadConfigurationError("seed debe ser entero no negativo.")
    profiles = data["profiles"]
    if not isinstance(profiles, list) or not 2 <= len(profiles) <= 10:
        raise WorkloadConfigurationError("profiles debe contener de 2 a 10 escenarios.")
    required = {
        "id", "scenario", "operation", "samples", "warmup", "page_size",
        "event_type", "start", "end", "expected_error",
    }
    seen: set[str] = set()
    for profile in profiles:
        if not isinstance(profile, dict) or set(profile) != required:
            raise WorkloadConfigurationError("Un perfil contiene campos inesperados o faltantes.")
        identifier = profile["id"]
        if not isinstance(identifier, str) or not re.fullmatch(r"[a-z][a-z0-9_]{2,50}", identifier):
            raise WorkloadConfigurationError("ID de perfil inválido.")
        if identifier in seen:
            raise WorkloadConfigurationError("El fixture contiene IDs duplicados.")
        seen.add(identifier)
        if profile["scenario"] not in ("normal", "boundary", "declared_failure"):
            raise WorkloadConfigurationError("Escenario de carga desconocido.")
        if profile["operation"] not in ("query_by_type_page", "query_by_type_page_invalid_cursor"):
            raise WorkloadConfigurationError("Operación no soportada por el fixture M12.")
        _check_count(profile["samples"], "samples", 1, MAX_SAMPLES)
        _check_count(profile["warmup"], "warmup", 0, MAX_WARMUP)
        _check_count(profile["page_size"], "page_size", 1, MAX_PAGE_SIZE)
        if not isinstance(profile["event_type"], str) or not re.fullmatch(
            r"[a-z][a-z0-9_.]{2,79}", profile["event_type"]
        ):
            raise WorkloadConfigurationError("event_type sintético inválido.")
        if _utc_timestamp(profile["start"], "start") > _utc_timestamp(profile["end"], "end"):
            raise WorkloadConfigurationError("El rango de tiempo es invertido.")
        expected = profile["expected_error"]
        invalid = profile["operation"] == "query_by_type_page_invalid_cursor"
        if (expected is not None and expected != "InvalidCursorError") or (
            invalid != (expected == "InvalidCursorError")
        ) or (invalid != (profile["scenario"] == "declared_failure")) or (
            invalid and profile["warmup"] != 0
        ):
            raise WorkloadConfigurationError("El error esperado no coincide con el escenario.")
    if {"normal", "boundary", "declared_failure"} - {p["scenario"] for p in profiles}:
        raise WorkloadConfigurationError("Faltan escenarios requeridos para M12.")
    return data
