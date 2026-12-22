# ATLAS — Arquitectura v2 (propuesta, 2026-12)

Continúa `OPTIMIZATION_PLAN.md`. Base: lectura del código de `main` (838fe6a) y la misión del 22-dic-2026 que terminó en FAIL.

## Qué falló en esa misión

| Hallazgo | Efecto | Estado |
|---|---|---|
| Claude Code guarda en un archivo los resultados de más de ~50k caracteres y le da al agente una ruta que no puede abrir. ATLAS entregaba hasta 60k. | Una lectura grande de la Suite no llegó al agente. Le pasa igual a cualquier lectura de ese tamaño, como transcripciones y archivos largos. | Etapa 1 |
| `suite_read` cortaba a 60k sin forma de pedir el resto. | Datos perdidos aunque pasaran. | Etapa 1 |
| Solo el navegador avisaba que quedaban pocos turnos, y sin `submit_report` se tiraba lo leído. | Reporte auto-wrapped y FAIL. | Etapa 1 |
| Las llamadas propias a PAGA Suite se marcaban como "agente externo, autoreportado". | AUDITOR juzgaba con un dato falso. | Etapa 1 |
| Todas las misiones pasan por el mismo camino, sea una junta semanal o un estudio de mercado. | Pasos de más en trabajo repetitivo. | Etapas 2 y 3 |

## Diseño propuesto

```
Objetivo
  -> Router (código): ¿coincide con un playbook?
       sí -> Playbook: el código junta los datos -> 1 agente decide -> validación por código -> aprobación -> escritura
       no -> Misión abierta: plan -> tareas en paralelo, cada una auditada al terminar -> consolidación
```

Principio: **el código junta, valida y escribe; el modelo solo juzga.** Leer la Suite, buscar la última minuta o abrir los
dashboards de la semana no necesita un modelo que decida qué abrir.

### 1. Playbooks para lo recurrente

Un archivo por rutina, `playbooks/<id>.yaml`, con: cuándo aplica, qué fuentes cargar, qué agente, qué formato de salida y
qué validaciones. El primero es `junta-todos`:

1. El código carga la minuta más reciente, los to-dos vivos, la semana abierta y los dashboards de esa semana y la anterior.
2. ALFRED recibe todo en un solo mensaje y entrega tres listas: cerrar, actualizar y dar de alta. Cada fila lleva su código
   o responsable y el minuto de la junta.
3. El código revisa que los códigos existan, que no haya duplicados y que cada fila tenga fuente.
4. Tú apruebas en ATLAS y se escribe en la Suite. ATLAS hoy no puede dar de baja un to-do: el cierre se registra como
   reporte `cumplido` de la semana abierta.

### 2. Misiones abiertas más cortas

- Un plan de una sola tarea se salta la revisión del orquestador. AUDITOR ya la cubre.
- Auditoría por tarea al terminar, en paralelo, en lugar de una pasada en serie al final.
- Una revisión corrige el reporte anterior con lo ya leído (`gathered`), en lugar de repetir toda la investigación.
- Esperar una aprobación o un reintento libera el lugar en la cola.

### 3. Menos contexto por llamada

- Cada archivo de contexto declara para qué agentes es.
- Las consultas entre agentes reciben la pregunta y el reporte relevante, no todo el contexto del nodo.
- Cada agente recibe solo las herramientas de su función.

## Etapas

| Etapa | Contenido | Riesgo |
|---|---|---|
| 1 | Arreglos de la tabla de arriba, 30 turnos para ARGOS y ALFRED, y reporte de rescate | Bajo |
| 2 | Router y playbook `junta-todos` | Medio: ruta nueva, la actual queda como respaldo |
| 3 | Auditoría por tarea, revisión incremental y liberar lugares en espera | Medio: cambia el orquestador |
| 4 | Contexto y herramientas por agente | Bajo, pero requiere clasificar los archivos de contexto |

## Cómo medir

`python3 ~/atlas/deploy/linux/run_stats.py --last 20` antes y después de cada etapa: reportes auto-wrapped, veredictos FAIL,
minutos y costo por misión. La línea base de octubre era 27 % de FAIL y 40–48 min por misión de junta.
