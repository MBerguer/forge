# `local-forge` — Motor Autónomo Recursivo para Sesiones Locales de 15+ Horas

`local-forge` implementa un pipeline **100% local, cero dependencias externas** sobre Apple Silicon (M3 Max 64 GB + LM Studio) diseñado para competir contra modelos frontier (*one-shot single prompt*) mediante **refinamiento paso a paso de Dijkstra + Divide & Conquer recursivo + Ralph Loop con contexto fresco**.

---

## Cómo funciona la arquitectura

```mermaid
flowchart TD
  IDEA["Tu IDEA.md"] --> PLAN["1. local-forge plan\nArchitect genera SPEC.md + CONTRACT.md + .forge/tasks.json (DAG)"]
  PLAN --> PICK["2. Tomar siguiente nodo listo\n(orden topológico, dependencias cumplidas)"]
  PICK --> WORK["3. Worker con contexto FRESCO (~1.2K–5K tok)\n100% GPU (--parallel 1, 43–47 tok/s)"]
  WORK --> VER{"4. verify_cmd determinístico\n(tests / node --check / tsc / pytest)"}
  VER -->|"PASS (exit 0)"| COMMIT["git commit atómico\n+ log en .forge/progress.md"]
  COMMIT --> MORE{"¿Quedan nodos\no tiempo (--continuous)?"}
  MORE -->|"Quedan nodos"| PICK
  MORE -->|"DAG completo + --continuous"| EXPAND["5. Auditoría de Milestone N+1\nInspecciona repo vs SPEC.md\ny genera nuevas tareas (E2E, polish, edge cases)"]
  EXPAND -->|"Nuevas tareas"| PICK
  EXPAND -->|"complete: true"| END["Fin limpio"]
  VER -->|"FAIL (intento 1)"| WORK
  VER -->|"FAIL (intento 2)"| RB["git rollback limpio\n(descarta código roto)"]
  RB --> SPLIT["Subdivisión recursiva (profundidad ≤ 3)\nRompe el nodo en 2–3 sub-nodos más simples\ny reconecta dependencias del DAG"]
  SPLIT --> PICK
```

### Por qué resiste sesiones desatendidas de 15+ horas
1. **Cero *context rot***: cada nodo arranca con un prompt limpio de `~1,200–5,000` tokens (solo `CONTRACT.md` + la tarea actual + los archivos propios), manteniendo prefill de `<2s` y `43–47 tok/s` constantes desde la hora 1 hasta la hora 15.
2. **Estado persistido en disco + Git**: todo vive en `.forge/tasks.json`, `.forge/progress.md`, `.forge/events.jsonl` y commits atómicos de Git. Si se corta la luz o frenás con `Ctrl+C`, volver a correr `local-forge run` retoma exactamente en el siguiente nodo pendiente.
3. **Rollback antes de subdividir**: cuando un nodo falla 2 veces, `git checkout -- . && git clean -fd -e .forge` elimina el código roto antes de crear los sub-nodos `T3.1`, `T3.2`, `T3.3`, evitando contaminación entre intentos.
4. **Prevención de suspensión en macOS**: `--prevent-sleep` envuelve el proceso en `caffeinate -i` automáticamente.
5. **Reintentos ante hipos de LM Studio**: backoff automático en errores HTTP transitorios.

---

## Preparación antes de lanzar tu sesión de 15 horas

### 1. Levantar LM Studio optimizado (M3 Max 64 GB)
```bash
bash /Users/mberguer/.gemini/antigravity/scratch/local-multiagent-bench/configs/lmstudio-start.sh
```
*(Carga `qwen3.8-35b-a3b-distill` con `-c 65536 --parallel 1 --gpu max`, `20.43 GiB` en Metal, 100% GPU dedicada).*

### 2. Escribir un `IDEA.md` bueno (clave para competir contra Opus 5.5)
Creá una carpeta para tu proyecto nuevo y escribí un `IDEA.md` claro que incluya:
* **Objetivo y usuarios**: qué hace la app y qué problema resuelve.
* **Stack preferido** (ej. Node.js + SQLite / React / FastAPI / etc., idealmente herramientas ya instaladas en tu Mac).
* **Features obligatorias (MVP)** y **Features de polish (Milestones 2+)**: auth, tests E2E, responsive UI, export/import, accesibilidad, performance, manejo de errores.
* **Criterio de éxito verificable**: cómo se levanta y cómo se testea (`npm test`, `pytest`, etc.).

### 3. Generar el Plan y Revisar `SPEC.md` + `CONTRACT.md`
```bash
mkdir -p ~/src/mi-nueva-idea
cd ~/src/mi-nueva-idea

local-forge plan --dir . --idea ./IDEA.md
```
> **Tip pro:** antes de dejarlo correr 15 horas, revisá 2 minutos `.forge/CONTRACT.md` y `.forge/tasks.json`. Si el contrato de rutas/tipos/archivos está claro desde el minuto 0, los 15 horas de ejecución autónoma producen código dramáticamente mejor.

### 4. Lanzar la sesión autónoma de 15 horas
```bash
# Modo recomendado (cero swap de VRAM, máxima estabilidad 15h):
local-forge run --dir . --hours 15 --continuous --prevent-sleep 2>&1 | tee .forge/run.log
```

*(Opcional — **Modo Híbrido** usando `inkling-2-mini-mlx` solo para planificar el DAG inicial:)*
1. Cargá `inkling-2-mini-mlx` (`-c 65536 --parallel 1 --gpu max`) y corré `python3 scripts/inkling_proxy.py` en otra terminal.
2. Corré `local-forge plan --dir . --idea ./IDEA.md --api-url http://127.0.0.1:1235/v1 --model inkling-2-mini-mlx`.
3. Volvé a cargar `qwen3.8-35b-a3b-distill` (`configs/lmstudio-start.sh`) y lanzá `local-forge run --dir . --hours 15 --continuous --prevent-sleep`.

---

## Monitoreo durante las 15 horas

Desde otra terminal:
```bash
# Ver árbol del DAG, nodos completados, splits y bloqueados
local-forge status --dir ~/src/mi-nueva-idea

# Seguir el progreso en vivo
tail -f ~/src/mi-nueva-idea/.forge/progress.md

# Ver los commits atómicos que fue creando
git -C ~/src/mi-nueva-idea log --oneline -n 25
```

---

## Cómo compararlo justo contra un modelo frontier (ej. Opus 5.5 one-shot)

1. Dale **exactamente el mismo `IDEA.md`** a ambos:
   * **Local (`local-forge` 15h)**: `local-forge plan` + `local-forge run --hours 15 --continuous --prevent-sleep`.
   * **Frontier (one-shot)**: pegá el mismo `IDEA.md` en una sesión single-prompt.
2. Evaluá ambos proyectos con la misma rúbrica:
   * **¿Compila y levanta a la primera?** (`npm start` / `pytest` / `node --test`)
   * **Cobertura real de tests** (unitarios + integración + E2E)
   * **Features completas del MVP + edge cases**
   * **Estabilidad del contrato Frontend ↔ Backend**
   * **Historial de commits limpios** y mantenibilidad del código
   * **Costo**: `\$0` local vs costo de tokens API.
