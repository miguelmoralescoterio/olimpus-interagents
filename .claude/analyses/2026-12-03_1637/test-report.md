# OLIMPUSSW-1637 — evidencia local

## Cambio

pytest-timeout 2.4.0 requerido por pytest; 120 s globales, incluidos setup/teardown,
método signal; excepción de 300 s para broadcast rate limit. El límite interrumpe
una espera, no demuestra por sí solo una mutación muerta ni una regresión funcional.
El margen mitiga contención; no garantiza ausencia de falsos positivos con carga arbitraria.

## Entornos y medición

- Base: develop `4f5b78d`.
- Python 3.13.13 / SQLite 3.51.0: `.venv` de este worktree, instalado con
  `env -u VIRTUAL_ENV POETRY_VIRTUALENVS_IN_PROJECT=true poetry install`.
- Python 3.11.12 / SQLite 3.47.1: `/tmp/luffy-codex-1637/venv347`, creado con
  el intérprete de `~/.local/share/uv/python/cpython-3.11.12-macos-x86_64-none`,
  dependencias instaladas desde este lock con `VIRTUAL_ENV=... poetry install`.
- Baseline aislado 3.51.0: `pytest -q --durations=20`, exit 0,
  1245 passed en 133.57 s; máximo ordinario 3.50 s, outlier 28.44 s.
- Primera medición 3.47.1: 1245 passed en 132.94 s, outlier 28.35 s,
  máximo ordinario 3.06 s. Advertencia de procedencia: Poetry heredó VIRTUAL_ENV
  y sincronizó el venv principal durante esa corrida; por eso el presupuesto usa
  la medición aislada 3.51.0. El manager fue informado; el venv runtime del bus
  quedó intacto. No usar esa primera medición como gate del cambio.

## Resultados

Logs y exit codes completos: `/tmp/luffy-codex-1637/` (archivos `.log`/`.exit`).
Los comandos se redirigieron a archivo; se guardó `$?` antes de leer el log.

| Comando | Resultado |
| --- | --- |
| `poetry check` | exit 0, All set |
| `make architecture-check` | exit 0, architecture OK; incluye symlinks del bundle |
| `make test-fast` (3.51.0) | exit 0, 1222 passed / 28 deselected, 85.83 s |
| `make test` (3.51.0) | exit 0, 1250 passed, 146.59 s |
| `/tmp/luffy-codex-1637/venv347/bin/pytest -q` (3.47.1, sin cobertura) | exit 0, 1250 passed, 162.83 s |
| `pytest -q tests/test_timeout_policy.py` (3.51.0, versión final) | exit 0, 5 passed, 11.91 s |
| `pytest -q --cov --cov-report=xml:... --cov-report=term` (3.47.1) | exit 2: 1 failed / 432 passed; interrupción explícita tras observar fallo |

La prueba positiva cubre espera async, espera sync, fixture bloqueada, test que
termina con plugin/límite activos y rechazo con exit 4 si el plugin está deshabilitado.
Las esperas sembradas usan 0.2 s para no sumar dos minutos a cada suite normal.

## Mutación con el límite global real

Repositorio temporal limpio: `/tmp/luffy-codex-1637/mutation-probe`.
Una función async devuelve True; el control afirma que su resultado es True.
La mutación reemplaza el retorno por `await asyncio.Event().wait()`.
Se copia el pytest.ini final, SIN override del límite de 120 s.

```text
python3 ../manager/agents/bin/mutate-gate.py \
  --spec /tmp/luffy-codex-1637/mutations.json \
  --repo /tmp/luffy-codex-1637/mutation-probe \
  --pytest <worktree>/.venv/bin/pytest --tests test_probe.py
control limpio: OK
HUNG/ERROR AC4 async hang is not a kill: Timeout (pytest-timeout) (en la corrida completa)
0/1 muertas por asercion
exit 1
```

`mutation-gate-final.log` corresponde a 120 s (el runner ejecuta dos veces la mutación).
Además, procesos pytest reales que lanzan TimeoutError y CancelledError dieron exit 1
con kill=False; una AssertionError dio kill=True. Salidas en `probe-*.log` y
`classification.json`. El runner antes aceptaba `Failed: Timeout` como kill:
milk corrigió su clasificador en el repo manager; este PR no lo modifica.

## Hallazgos y gate pendiente

- Cobertura 3.47.1: `test_two_clients_exchange_messages` llama a
  `_read_until_nonempty(..., timeout=5.0)`, pero su `proc.stdout.readline()`
  (tests/test_client.py:64) bloquea. pytest lo cortó con
  `Failed: Timeout (>120.0s) from pytest-timeout`. Luego se interrumpió la
  corrida para obtener el diagnóstico, mientras estaba en tests/test_helpers.py:78.
  Carga observada: 37.94. No prueba que la carga sea la causa; no es un gate verde.
- SQLite 3.51.0 reporta warning asyncio preexistente en el baseline:
  `_SelectorTransport.__del__` → `_wakeup`: TypeError, NoneType no iterable.
- El test rate limit conserva sus esperas reales; solo se agrega marker, sin refactor.
- Cobertura/diff-cover y gate independiente quedan a cargo de milk por coordinación;
  no se afirma que cumplan el umbral. No se publican resultados en co-expert.

## Dependencia y arquitectura

pytest-timeout es solo de desarrollo, mantenida por pytest-dev. La versión 2.4.0
requiere únicamente pytest>=7; el lock incorpora sus hashes y no actualiza paquetes
ajenos. La API de [PyPI 2.4.0](https://pypi.org/pypi/pytest-timeout/2.4.0/json)
no reportó vulnerabilidades al consultar (no equivale a garantía de seguridad).
Capas tocadas: configuración/pruebas; runtime, puertos, adapters, contratos y roster
sin cambios. Reversión: revertir este commit y reinstalar dependencias desde el lock.
