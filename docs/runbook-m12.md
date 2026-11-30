# Runbook M12 de ensayo operativo

Este procedimiento prepara una copia aislada de CDRL, comprueba sus servicios y reproduce los escenarios de carga, fallo y recuperación con datos sintéticos. El ensayo M12 crea tablas propias de eventos y auditoría en DynamoDB Local. Las verificaciones anteriores también requieren un entorno dedicado porque usan sus propias tablas y fixtures de desarrollo.

## Preparación desde cero

Usa Bash, Git, GNU Make, Python 3.14 como en CI, y un motor Docker con `docker compose` disponible. En Windows los comandos se pueden ejecutar en WSL2. Desde un directorio nuevo, clona el repositorio y selecciona la referencia de la entrega registrada en [evidence M12](../evidence/m12-operational-drill.json).

```bash
git clone https://github.com/arlett-ass/opt-cdrl-base.git cdrl-m12-lab
cd cdrl-m12-lab
# Cambia REVISION_M12 por la rama, SHA o tag que vas a verificar.
git switch --detach REVISION_M12
git rev-parse HEAD
docker info --format '{{.ServerVersion}}'
docker compose version
python3 --version
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
test -f .env || cp .env.example .env
```

Edita `.env` en esta copia. Asigna una contraseña exclusiva para PostgreSQL local en `POSTGRES_PASSWORD`, define `DYNAMODB_LOCAL=true` y elige un `COMPOSE_PROJECT_NAME` dedicado, por ejemplo `cdrl_m12_lab`. Si ya hay servicios en los puertos 5432 u 8000, selecciona puertos libres mediante `POSTGRES_PORT` y `DYNAMODB_PORT`. Mantén `.env` fuera de Git y reserva este proyecto para datos sintéticos. Las variables exportadas en la terminal tienen prioridad sobre el archivo, así que revisa que correspondan a este proyecto y que `DB_HOST`, si está definido, apunte al servicio local.

`make setup` necesita `POSTGRES_PASSWORD` para iniciar PostgreSQL y reconstruir la base. Si la variable está vacía, la preparación se detiene hasta que se configure. Usa `docker compose config --quiet` para validar la configuración sin mostrar los valores de `.env`.

## Arranque y comprobación

```bash
docker compose config --quiet
make setup
docker compose ps -a
make verify
```

`make setup` levanta los servicios, aplica las migraciones y carga los datos sintéticos. `make verify` ejecuta M01–M09 y después M12. Espera código 0, las tres suites M12 aprobadas y un artifact nuevo con los siete escenarios. Para ejecutar solo la etapa M12 con los servicios ya listos, usa `bash scripts/verify_m12.sh`.

En otra terminal, abre la misma copia con el mismo proyecto Compose y ejecuta `make run`. Este comando mantiene Compose en primer plano. Para comprobar el arranque, abre `docker compose ps` en otra terminal. Cuando termines, `Ctrl+C` detiene la sesión de Compose. GNU Make puede mostrar `Error 130` de Compose y terminar con código 2. Registra ese cierre como controlado si observaste los servicios activos antes de interrumpirlos. Para dejar servicios en segundo plano después, usa `docker compose up -d --wait`.

## Monitoreo y diagnóstico

```bash
docker compose ps -a
docker compose logs --tail=80 postgres dynamodb dynamodb-init
docker compose port postgres 5432
docker compose port dynamodb 8000
docker compose exec -T postgres sh -c 'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
```

PostgreSQL debe aceptar conexiones y su estado debe aparecer como saludable. `dynamodb-init` es una tarea de preparación que debe terminar con código 0. `dynamodb` debe seguir en ejecución. Los puertos publicados deben coincidir con los de `.env` y con la configuración efectiva de la terminal. Si DynamoDB aparece activo pero el cliente no responde, comprueba el acceso con el mismo cliente usado por el proyecto:

```bash
source .venv/bin/activate
source scripts/load_env.sh
load_env_file .env
export DYNAMODB_LOCAL=true
python - <<'PY'
from src.m05.dynamodb_client import get_dynamodb_client

client = get_dynamodb_client()
assert client.meta.endpoint_url.startswith("http://127.0.0.1:")
response = client.list_tables(Limit=10)
print("DynamoDB Local respondió. Tablas en la primera página:", len(response["TableNames"]))
PY
```

Si hay un conflicto de puertos, selecciona puertos libres y vuelve a ejecutar `make setup` en el mismo proyecto. Ante un error de inicialización o de permisos, revisa primero la salida de `dynamodb-init`. Si persiste un fallo de servicio, conserva la salida revisada de `docker compose ps -a` y `docker compose logs`, y vuelve a ejecutar `make setup` tras corregir la causa. `docker compose stop` y `docker compose up -d --wait` permiten detener y volver a arrancar conservando los volúmenes.

## Fallo declarado y reconciliación

El ensayo inyecta el fallo en el componente de auditoría de M09. Docker y DynamoDB Local siguen funcionando durante el escenario. En un caso el componente devuelve `False` antes de la operación y `AuditUnavailableError` indica `operationMayHaveCompleted: false`. Una lectura consistente confirma que el evento está ausente. En el otro caso la auditoría inicial se guarda, el evento se escribe y falla la auditoría posterior. La excepción indica `operationMayHaveCompleted: true` y el ensayo confirma la escritura con una lectura consistente. Ambos resultados esperados se guardan en `scenarios.declaredFailure`.

El atributo de la excepción en Python es `operation_may_have_completed`. Si vale `True`, comprueba el registro por `eventId` con una lectura consistente y contrástalo con la escritura esperada y el registro de auditoría. Resuelve la discrepancia antes de reintentar. M09 escribe el evento y la auditoría en operaciones independientes, por lo que esa excepción requiere reconciliación del estado.

## Recuperación y rollback de los fixtures

Después de restablecer los servicios, repite la recuperación y el rollback sobre tablas temporales del ensayo. Desde la raíz de la copia preparada:

```bash
source .venv/bin/activate
source scripts/load_env.sh
load_env_file .env
export DYNAMODB_LOCAL=true
python -m pytest -q tests/test_m12_drill.py::test_recovery_returns_only_missing_fixture_document tests/test_m12_drill.py::test_rollback_checks_v1_after_migration
```

Esto ejecuta el fixture integrado de M12 y comprueba los dos resultados. El ensayo simula la ausencia de un evento sintético y llama a `restore_fixture` de M06 con el contenido original. La restauración valida el fixture, inserta solo el evento ausente y usa una lectura consistente para confirmar el documento y su integridad. El resultado esperado incluye un elemento restaurado y `integrityPassed: true`. Si hay un conflicto entre el fixture y un documento existente, detén la restauración y revisa las dos versiones.

Para el rollback, el ensayo conserva `previousEvent` devuelto por `migrate_event`, verifica el cambio a v2 y entrega el snapshot v1 a `rollback_event` de M07. La escritura condicional de M07 comprueba que el documento siga igual al estado leído por la función. Antes de aplicar este procedimiento fuera del ensayo, valida el snapshot v1, confirma que corresponde al mismo `eventId` y comprueba que el v2 vigente coincide con el resultado de la migración de ese snapshot. Detén el procedimiento si falta el snapshot, cambió el documento o hay escrituras simultáneas. La comprobación posterior del ensayo verifica la versión v1 y la igualdad del documento con el snapshot original.

Para revisar el reporte de una reproducción manual del ensayo, usa una ruta distinta a la evidencia oficial:

```bash
python scripts/run_m12_drill.py --out artifacts/m12-manual-check.json
```

El CLI comprueba `normal`, `boundary1`, `boundary2`, `declaredFailure`, `recovery`, `rollback` y `security`. `make verify` vuelve a ejecutar las pruebas y el CLI antes de generar el artifact de entrega vinculado a la revisión probada.

## Resultados y escalamiento

El [artifact M12](../artifacts/m12-operational-drill-results.json) contiene el tamaño de muestra, el calentamiento, p50/p95 en milisegundos y el número y la tasa de fallos. Comunica estos campos junto con el entorno y la revisión. La carga normal mide páginas de lectura autorizada M09 de forma secuencial, con auditoría persistida. Los tiempos incluyen los intentos medidos y excluyen el calentamiento. El cursor inválido se registra como rechazo esperado por separado. Las mediciones locales describen este ensayo; el benchmark M08 usa otras operaciones y otro volumen de datos.

La autorización comprobada es la de la aplicación Python con identidades sintéticas en DynamoDB Local. AWS IAM y la autenticación de producción siguen fuera del alcance del ensayo. Las limitaciones históricas de mínimo privilegio de PostgreSQL de M03 siguen pendientes. La consistencia eventual de los índices puede retrasar la visibilidad de los eventos recién escritos.

Si falla una prueba, la limpieza de tablas, la integridad o la reconciliación, informa al equipo del SHA, el comando y su código de salida, el escenario, el estado de los servicios y el error relevante. Omite credenciales, documentos reales y trazas sensibles. Usa datos sintéticos también al ejecutar `make queries`. Conserva la [transcripción de terminal](../artifacts/m12-local-query-transcript.txt), el [ADR](ADR-012-operational-drill.md), el artifact y el evidence de la misma revisión. Tras la integración, registra el tag acordado para la entrega junto con el SHA exacto al que apunta.
