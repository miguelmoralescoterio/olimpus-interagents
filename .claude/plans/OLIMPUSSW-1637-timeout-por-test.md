# Plan: timeout por test
**Fecha:** 2026-12-03 | **Estado:** En progreso | **Prioridad:** Media

## Objetivo
Toda la suite tiene un límite de tiempo justificado. Un cuelgue falla por tiempo y no cuenta
como mutación muerta. Rama fix/OLIMPUSSW-1637-timeout-por-test desde 4f5b78d.

## Decisiones y notas
- Alcance aprobado por milk (0bf1e4aa); worktree aislado, sin cambios a roster/list.py.
- Configuración en pytest.ini existente; dependencias sincronizadas en Poetry y requirements.
- Jira confirmado por manager ante connector sin autenticación.

## Tareas
### T001: medir suite y configurar límite
- **Estado:** Completada | **Prioridad:** Alta
- **Inicio:** 2026-12-03
- [x] AC1: medir test más lento y declarar margen para carga alta junto al valor.
- [x] AC2: límite global y dependencia requerida, sin fallar silenciosamente si falta plugin.
### T002: pruebas positivas
- **Estado:** Completada | **Prioridad:** Alta
- [x] AC3: espera asíncrona infinita falla por tiempo; control normal pasa.
- [x] AC4: mutación colgada no cuenta como kill; TimeoutError/CancelledError rechazados.
### T003: validación y entrega
- **Estado:** En progreso | **Prioridad:** Alta
- [x] Poetry, test-fast, suites sin cobertura en ambas SQLite, arquitectura y bundle consistentes.
- [ ] Evidencia con exit real, PR hacia develop, SHA comunicado a milk.
- [ ] Gate del manager y merge confirmados antes de cierre definitivo.

## Progreso
Implementación en curso; gate del manager pendiente.

## Checkpoint
- Global120s/outlier300s acordados con milk; positivos5passed y cuelgue real rechazado por gate.
- Suite3.51.0:1250passed; suite3.47.1 sin cobertura:1250passed/162.83s.
- Coverage3.47.1 expuso readline bloqueante; exit2 tras SIGINT.
- Gate independiente delegado a milk; logs en /tmp/luffy-codex-1637 y análisis versionado.
- La implementación no se marca mergeada; PR/gate pendientes.
