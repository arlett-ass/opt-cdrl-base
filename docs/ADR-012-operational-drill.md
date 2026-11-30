# ADR 012 Ensayo operativo y release reproducible

**Estado** Propuesto para revisión del equipo.

## Contexto

M12 integra el medidor de Angélica y el ensayo de David sobre la base M01–M09. Una copia preparada con Docker Compose debe poder ejecutar carga, comprobar un fallo de auditoría y conciliar su resultado, recuperar un evento y revertir una migración. El reporte tiene que corresponder al código probado y a una corrida actual.

## Decisión

Conservar `make setup`, `make verify` y `make run`. Al final de `make verify`, `scripts/verify_m12.sh` confirma que PostgreSQL y DynamoDB Local estén activos. `scripts/m12_release.py` ejecuta las tres suites M12 y el CLI de David con una ruta temporal nueva. La validación exige pruebas y fases aprobadas, los siete escenarios con sus resultados, una fecha de generación dentro de la corrida y percentiles coherentes con la muestra. El verificador publica el JSON mediante reemplazo atómico después de validar la salida y comprobar que las fuentes sigan iguales.

La ruta temporal impide reutilizar el JSON histórico como resultado actual. Si falla una etapa, el comando devuelve error y el archivo anterior conserva su fecha y huella. Usa el código de salida de la corrida con su transcripción para decidir si la verificación aprobó. Los límites son 300 segundos para pytest y 180 segundos para el CLI. El medidor de Angélica decide el tamaño de muestra y el calentamiento mediante el fixture.

## Trazabilidad

| Requisito | Comando y prueba | Evidencia |
| --- | --- | --- |
| Preparar una copia limpia y repetir el setup | `make setup` dos veces, con comparación de conteos y huellas de PostgreSQL | Transcripción y campo `results.setup` |
| Conservar los módulos previos e incorporar M12 | `make verify`, M01–M09 seguidos de las tres suites M12 | Transcripción y campo `results.tests` |
| Carga autorizada, consulta vacía y cursor inválido | `make verify`, `test_m12_workload.py` y casos normal y límite 1 de `test_m12_drill.py` | `load`, `scenarios.normal`, `scenarios.boundary1` |
| Accesos denegados y fallo de auditoría | `make verify`, casos límite 2, fallo declarado y seguridad de `test_m12_drill.py` | `scenarios.boundary2`, `scenarios.declaredFailure`, `scenarios.security` |
| Recuperar un evento y restaurar el snapshot v1 | `make verify`, casos de recuperación y rollback de `test_m12_drill.py` | `scenarios.recovery`, `scenarios.rollback` |
| Rechazar resultados incompletos y obsoletos | `make verify`, `test_m12_release.py` | `verification.testsBySuite` y transcripción |
| Comprobar arranque y diagnóstico | `make run` en primer plano y comandos del [runbook](runbook-m12.md) | Transcripción de servicios y cierre controlado |

## Resultados medidos

El ensayo se ejecutó en Docker Compose sobre WSL2 x86-64, con 8 CPU lógicas disponibles y 7.63 GiB de memoria visible en WSL. El entorno usó Python 3.14.4, Docker 29.7.2, Docker Compose version v5.5.0, PostgreSQL 16 Alpine y DynamoDB Local. `make setup` completó dos veces con el mismo contenido de las cuatro tablas comprobadas. `make verify` aprobó 345 pruebas de M01–M09 y 66 de M12, para un total de 411. Los siete escenarios del ensayo aprobaron. `make queries` terminó con código 0. `make run` conectó los servicios y recibió SIGINT a los ocho segundos. Make mostró `Error 130` por la interrupción y devolvió código 2 tras observar el arranque.

| Operación medida | Muestras | p50 | p95 | Resultado |
| --- | ---: | ---: | ---: | --- |
| Lectura paginada con autorización y auditoría M09 | 20 | 29.582 ms | 43.429 ms | 0 fallos (0.0 %) |
| Consulta vacía | 10 | | 48.336 ms | 10 respuestas vacías |
| Cursor inválido | 5 | | 34.422 ms | 5 rechazos esperados |

El calentamiento de la carga normal fue de 2 invocaciones y queda fuera de la muestra. El ensayo mide solicitudes secuenciales, incluyendo los rechazos dentro de su perfil. La recuperación del fixture duró 27.735 ms y comprobó el contenido del documento. El reporte actual mide la duración individual de recuperación y las latencias por perfil.

## Alternativas y límites

Reutilizar el benchmark de M08 daría cifras para otra carga. Comprobar solo el código de salida del CLI dejaría sin validar la integridad de muestras, pruebas y escenarios. La ejecución nueva cuesta tiempo adicional, pero deja evidencia de la revisión evaluada.

La verificación cubre autorización de la aplicación en DynamoDB Local con identidades sintéticas. IAM de AWS y la autenticación de producción quedan fuera de esta prueba. Los permisos históricos de M03 siguen pendientes. La consistencia eventual del índice puede retrasar lecturas. M09 escribe evento y auditoría por separado. Si la auditoría posterior falla, consulta el estado antes de reintentar y usa el snapshot de M07 únicamente para revertir una migración compatible.

El commit de código probado en una copia limpia fue `96ba0845f5c5686def9c01f35d97bfc469a64afb`. El [evidence](../evidence/m12-operational-drill.json) registra el commit y las huellas. Las [salidas de terminal](../artifacts/m12-local-query-transcript.txt) y el [reporte del ensayo](../artifacts/m12-operational-drill-results.json) corresponden a esa corrida. Tras la revisión e integración del PR, el release del equipo deberá registrar el SHA final y el tag acordado.
