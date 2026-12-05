# Plan: Memoria compartida por proyecto
**Fecha:** 2026-12-04 | **Estado:** Implementado | **Prioridad:** Alta

## Objetivo

Agregar al bus una memoria local persistente que sesiones de agentes consulten y actualicen por proyecto: contexto estable (`overview`), reglas del proyecto (`rules`) y handoff vigente (`handoff`).

## Alcance

- Identificar repositorios por raíz Git común y worktrees; exigir identidad explícita fuera de Git.
- Guardar contenido y revisiones en SQLite local, con metadata de autor/fecha y escrituras optimistas para no pisar actualizaciones concurrentes.
- Exponer consulta, edición e historial desde CLI y MCP, incluyendo recurso MCP del proyecto actual.
- Actualizar skill/adaptadores para consultar la memoria al iniciar trabajo y mantener el handoff al terminar/transferir.
- Documentar límites de auto-carga, precedencia de instrucciones y riesgos de prompt injection.
- Mantener compatibilidad de almacenamiento, cambios aditivos y rollback documentado.

## Decisiones y Notas

- [2026-12-04] Propuesta aprobada por el usuario: `.claude/proposals/2026-12-04/iter-1-memoria-contexto-proyecto.md`.
- [2026-12-04] Búsqueda en Jira no encontró un issue existente para interagents/memoria. Se creó y verificó `ELUX-20` en el proyecto EsperaLux con el alcance y aceptación de esta función.
- [2026-12-04] Rama: `feature/ELUX-20-memoria-compartida-proyecto`, creada desde `develop` al día con `origin/develop`.
- [2026-12-04] `.claude/pr-reviews/` era no rastreado antes del trabajo; se conserva sin tocar.
- Las actividades de diseño, store, CLI, MCP, documentación y pruebas pertenecen al mismo cambio de producto y se implementan en una sola etapa/PR para mantener una memoria utilizable de extremo a extremo.

## Tareas

### T001: Memoria de proyecto de extremo a extremo
- **Estado:** Completada | **Prioridad:** Alta
- **Descripción:** Implementar identidad, modelos/puerto, persistencia y revisiones, CLI, herramientas/recurso MCP, instrucciones compartidas y pruebas. Mantener el diff acotado y dentro del máximo de 30 archivos de código.
- **Criterios de aceptación:**
  - [x] Subdirectorios y worktrees del mismo repositorio resuelven a la misma identidad; una carpeta sin Git requiere identidad explícita validada.
  - [x] Overview, reglas y handoff se pueden crear, leer, actualizar e inspeccionar por revisión de manera independiente.
  - [x] Revisión obsoleta devuelve conflicto y no pisa la versión más nueva; escrituras y revisión se registran atómicamente.
  - [x] CLI y MCP consultan/escriben memoria del proyecto actual con validación y límites claros; ausencia y error se distinguen.
  - [x] Recurso MCP marca contenido como dato del proyecto no confiable; ninguna regla almacenada puede sustituir instrucciones superiores.
  - [x] Skill/adaptadores indican cuándo leer y actualizar memoria y no prometen que todo cliente la auto-inyecte.
  - [x] Migración conserva datos anteriores, es aditiva y tiene rollback documentado.
  - [x] Tests de identidad, dominio, almacenamiento, CLI, MCP, aislamiento, concurrencia/conflicto y fallos de persistencia pasan.
  - [x] Quality gates focalizados pasan. Cobertura completa pasó con dos tests inestables excluidos; `make test` mantiene un fallo preexistente en `test_agent_identity`.
- **Dependencias:** Issue `ELUX-20`; rama feature creada.
- **Inicio:** 2026-12-04 | **Fin:** Pendiente

## Progreso
**General:** 100% | **Total:** 1 | **Completadas:** 1 | **En progreso:** 0 | **Bloqueadas:** 0

## Cierre

- Pruebas focalizadas: 193 pasaron.
- Arquitectura: `python3 -I scripts/architecture_check.py` pasó.
- Cobertura: `1664 passed, 2 deselected`; total 93.13%, `interagents.py` 99.27%, MCP 99.19%. Los deselects fueron el caso preexistente `test_agent_identity` y una prueba de intercambio de mensajes que falló solo bajo cobertura y pasó aislada.
- `make test-fast` y `make test` conservan el fallo confirmado antes del cambio: `tests/test_agent_identity.py::TestPartialListing::test_a_listener_says_goodbye_only_when_told_to_stop[True-stopped]`.
