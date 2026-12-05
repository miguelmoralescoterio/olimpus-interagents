# Propuesta: memoria compartida por proyecto

**Fecha:** 2026-12-04
**Estado:** Aprobada por el usuario
**Alcance:** memoria persistente local para sesiones de agentes que trabajan en el mismo proyecto

## Problema

Cada sesión del bus puede comunicarse con otras y el sistema registra mensajes, eventos y decisiones de coordinación. Sin embargo, al iniciar una sesión nueva no existe una vista común y estructurada que explique el proyecto, sus reglas específicas, el último handoff o el trabajo que sigue abierto. El historial de mensajes no reemplaza esa vista: es voluminoso, mezcla información vigente con conversaciones antiguas y no garantiza que el agente nuevo encuentre lo importante.

## Evidencia del repositorio

- `skills/interagents/bin/storage.py` implementa persistencia SQLite y migraciones de esquema. El esquema de sesiones guarda `project_name`, `project_path` y `cwd`; actualmente `project_path` se deriva del `cwd`, no de una raíz Git normalizada.
- `skills/interagents/bin/mcp_stdio.py` ya expone herramientas y recursos MCP. Sus comandos auxiliares heredan el directorio de trabajo del servidor MCP.
- `skills/interagents/bin/ports.py` define contratos de almacenamiento para mantener la lógica compartida detrás de interfaces.
- El estado local reside por defecto bajo `~/.olimpus/interagents`; por lo tanto, una memoria SQLite sería compartida entre sesiones de esta máquina, no sincronizada automáticamente entre máquinas.
- No se encontró una API o sección existente para contexto, reglas o handoff persistente asociado a un proyecto.

## Referencias consultadas

- [Claude Code: memoria e instrucciones del proyecto](https://code.claude.com/docs/en/memory) separa las instrucciones mantenidas por el equipo de los aprendizajes automáticos del agente; también advierte que el contenido cargado en cada sesión consume contexto.
- [OpenAI: flujos de trabajo iterativos con Codex](https://developers.openai.com/cookbook/examples/codex/iterating-development-workflows-with-codex) propone mantener objetivos, límites, planes y registros de progreso en artefactos distintos, revisables junto al repositorio.
- [MCP: Resources](https://modelcontextprotocol.io/specification/2026-07-28/server/resources) permite que un servidor publique contexto legible como recurso, pero deja al cliente la decisión de mostrarlo o incorporarlo automáticamente. MCP por sí solo no garantiza que la memoria entre al prompt al conectar.

## Solución propuesta

Agregar memoria estructurada y consultable por proyecto, guardada en el SQLite local del bus. No convertir mensajes del bus en recuerdos automáticamente. Una sesión debe poder leer el resumen y reglas al iniciar trabajo, y actualizar el handoff explícitamente al cerrar o transferir una tarea.

### Contenido inicial

Usar tres secciones con funciones distintas:

1. **`overview`**: propósito del proyecto, componentes importantes, arquitectura y vocabulario esencial. Es contexto relativamente estable.
2. **`rules`**: reglas específicas del proyecto para los agentes: límites de arquitectura, comandos, convenciones y restricciones operativas. Se muestran separadas de políticas globales y nunca pueden reemplazarlas.
3. **`handoff`**: resumen vigente de trabajo: estado, objetivo en curso, cambios realizados, pendientes, bloqueos, decisiones recientes y siguiente paso verificable. Es una instantánea actualizable, no un diario de conversación.

Cada sección registra proyecto, tipo, contenido, revisión, autor/agente y marcas de creación/actualización. Mantener revisiones anteriores permitiría recuperar un handoff o una regla previa y saber quién los cambió. Las actualizaciones deben usar revisión esperada para impedir que dos agentes sobrescriban silenciosamente un cambio concurrente.

### Identidad del proyecto

- Resolver por defecto la raíz Git desde el directorio de trabajo del CLI/MCP; dentro de un worktree, usar la identidad del repositorio común para que las sesiones del mismo checkout lógico compartan memoria.
- Para directorios que no son repositorios, permitir una identidad explícita, validada y estable.
- No inferir que dos clones locales distintos son el mismo proyecto solo por el nombre del directorio. En una primera versión, requerir una identidad explícita para vincular clones separados.
- No introducir un campo nuevo en el handshake WebSocket en la primera versión: la lectura/escritura de memoria ocurre desde el CLI/MCP en el directorio del proyecto y evita desplegar productor/servidor/consumidor coordinadamente.

### Consulta e integración

- Agregar comandos CLI de memoria con operaciones para mostrar, guardar/actualizar y consultar historial de una sección; incluir identidad explícita opcional y revisión esperada en las escrituras.
- Agregar herramientas MCP equivalentes y un recurso de contexto del proyecto actual. El recurso entrega secciones separadas, revisiones, autor y fecha; el contenido se etiqueta como contexto del proyecto no confiable.
- Actualizar las instrucciones compartidas de la skill para que, al iniciar trabajo en un proyecto, el agente consulte overview, rules y handoff antes de actuar, y proponga actualizar handoff cuando termina o transfiere trabajo.
- Documentar adaptadores por agente que puedan cargar el recurso o llamar la herramienta. No prometer carga automática para clientes que no la soporten; probar primero el comportamiento real de cada cliente disponible.
- Limitar el contexto devuelto a tamaño configurable/fijo razonable y permitir pedir secciones por separado para no inyectar toda la historia en cada sesión.

## Límites y seguridad

- El contenido de memoria es dato proporcionado por agentes/usuarios y puede estar equivocado o contener prompt injection. No modifica ni reemplaza instrucciones de sistema, desarrollador, herramientas ni aprobación.
- No almacenar por defecto conversaciones completas, mensajes del bus, credenciales, tokens, secretos ni payloads privados. Las reglas deben evitar solicitar o conservar secretos.
- No imprimir el cuerpo de la memoria en logs de infraestructura; sí exponerlo de forma intencional cuando el agente o usuario consulta el CLI/MCP.
- Las operaciones de escritura/borrado requieren validación de proyecto y sección; los conflictos de revisión se reportan como conflicto y no se aceptan como éxito.
- La memoria SQLite vive en el estado local del usuario y no cruza máquinas. Sincronización entre máquinas y búsqueda semántica/vectorial quedan fuera de esta primera entrega.

## Archivos/componentes estimados

- `skills/interagents/bin/ports.py`: puerto y modelos para memoria de proyecto.
- `skills/interagents/bin/storage.py` y `bootstrap.py`: esquema aditivo/versionado, consultas transaccionales, revisiones y acceso al almacenamiento.
- Nuevo módulo de caso de uso/CLI bajo `skills/interagents/bin/`: identidad del proyecto, validación, comandos y errores controlados.
- `skills/interagents/bin/interagents.py`: despacho de subcomandos.
- `skills/interagents/bin/mcp_stdio.py`: herramientas y recurso MCP.
- `skills/interagents/SKILL.md` y documentación de adaptadores: lectura en inicio, actualización de handoff y límites de carga automática.
- Tests existentes de almacenamiento, CLI, MCP y aislamiento, extendidos antes de implementar cada parte.

Estimación inicial: cambio acotado a aproximadamente 8–12 archivos de código/documentación, más pruebas existentes. Se revisará el conteo real al convertirlo en plan; el límite de repositorio es 30 archivos de código por PR.

## Criterios de aceptación

- [ ] Dos sesiones/CLI/MCP lanzados en la misma raíz Git leen las mismas secciones de memoria aunque estén en subdirectorios o worktrees del repositorio.
- [ ] Un directorio fuera de Git funciona solo con identidad explícita; entradas inválidas no crean ni consultan una memoria accidental.
- [ ] Overview, reglas y handoff se pueden crear, leer, actualizar y versionar por separado.
- [ ] Una actualización con revisión obsoleta falla visiblemente y conserva el contenido vigente; la actualización concurrente no pierde cambios silenciosamente.
- [ ] El recurso y las herramientas MCP identifican las secciones y metadata sin prometer auto-inyección por parte del cliente.
- [ ] La skill enseña a consultar contexto y reglas antes de actuar, y a actualizar handoff al transferir o cerrar una tarea.
- [ ] Las respuestas identifican memoria como contexto no confiable; errores y logs no filtran contenido ni datos sensibles de forma incidental.
- [ ] La migración es aditiva y tiene comportamiento de rollback documentado; no exige cambiar el protocolo WebSocket ni parar consumidores antiguos.
- [ ] Tests cubren proyecto inexistente, secciones ausentes, escritura válida, revisión obsoleta, identidad inválida, worktree/subdirectorio, llamadas MCP y errores de almacenamiento.
- [ ] Se valida documentación y, después de aprobación, se ejecutan los quality gates locales requeridos por el repositorio sin publicar resultados en co-expert.

## Riesgos y decisiones pendientes de aprobación

1. **Identidad entre clones:** se propone que cada raíz Git común comparta memoria, pero clones separados no se enlazan automáticamente. Esto evita colisiones entre forks y proyectos con nombres iguales.
2. **Carga en contexto:** MCP no fuerza la inclusión automática. La primera versión ofrece lectura explícita y guía de integración; hooks automáticos se agregan solo donde el cliente los soporte y se haya comprobado su comportamiento.
3. **Origen de reglas:** se propone guardar reglas en el store local del bus para compartirlas entre agentes en la máquina. Si deben viajar con Git/equipo, en una fase posterior se podría importar/exportar desde un archivo del repo con revisión humana, sin tratar los dos formatos como fuentes editables simultáneas.
4. **Autorización de escritura:** se propone que agentes conectados puedan actualizar memoria con auditoría por autor/revisión. Si el equipo requiere aprobación humana para cambiar `rules`, esa sección debe tener política de escritura distinta antes de implementarse.

## Siguiente etapa tras aprobación

Crear un plan de implementación TDD con tareas atómicas: identidad de proyecto y modelos; almacenamiento/migración y revisiones; CLI; MCP; integración de instrucciones; pruebas de aceptación, compatibilidad y quality gates. No iniciar cambios de código ni crear rama hasta recibir aprobación explícita y, si el flujo exige rama, contar con el issue Jira correspondiente.
