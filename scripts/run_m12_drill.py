#!/usr/bin/env python3
"""Ejecuta M12 contra DynamoDB Local y guarda evidencias de la corrida.

Elimina el resultado previo antes de ejecutar: un ensayo fallido nunca
conserva un archivo viejo presentado como aprobado.
"""

import argparse
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.m12.drill import OperationalDrillError, run_operational_drill  # noqa: E402

DEFAULT_OUTPUT = ROOT / "artifacts" / "m12-operational-drill-results.json"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Ejecutar el ensayo M12 con DynamoDB Local")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--drill-fixture", type=Path,
        default=ROOT / "tests/fixtures/m12_drill_cases.json",
    )
    parser.add_argument(
        "--load-fixture", type=Path,
        default=ROOT / "tests/fixtures/m12_load_cases.json",
    )
    args = parser.parse_args(argv)
    output = args.out.resolve()
    temporary = output.with_name(output.name + ".tmp")
    if output.exists():
        output.unlink()
    if temporary.exists():
        temporary.unlink()

    try:
        report = run_operational_drill(
            drill_fixture=args.drill_fixture,
            load_fixture=args.load_fixture,
        )
        if report["verificationStatus"] != "passed":
            raise RuntimeError("El ensayo no finalizó correctamente.")
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, output)
    except Exception as exc:
        temporary.unlink(missing_ok=True)
        # OperationalDrillError solo emplea mensajes controlados por este módulo.
        # No mostrar excepciones externas: podrían incluir rutas o credenciales.
        reason = f": {exc}" if isinstance(exc, OperationalDrillError) else ""
        print(
            f"M12 falló: {type(exc).__name__}{reason}. No existe evidencia de éxito nueva.",
            file=sys.stderr,
        )
        return 1
    print("M12: ensayo aprobado; siete escenarios completados.")
    print(f"Resultados: {output}")
    print("p50/p95 obtenidos del ensayo actual, no del benchmark M08.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
