---
name: plan-step
description: Produce, independently review, fingerprint and persist a concrete implementation plan for an existing STEP without changing production code.
---
# plan-step

Используй для `STEP PLAN STEP-NNN`. Планируй just-in-time: обычный следующий шаг — `STEP NEXT` → `STEP RUN STEP-NNN`, а не пакет PLAN для далёких задач. Старый Ready stamp после изменения semantic inputs не является evidence: нужен новый PLAN с актуальными requiredGates. Production code, STEP frontmatter, canonical Markdown, timestamps и fingerprints вручную не меняй и не вычисляй. Human-readable prose пиши на `language.documentation` с fallback на `language.default`.

Используй только dispatcher `context`: `contextContract.required` задаёт минимальные artifacts/sections, `readPaths` не требует чтения файлов целиком. Expansion нужен только с material reason; `.harness/tools/**` в обычный semantic context не входит. Перечисленные CRP leaves и active Project Principles применяй к STEP, каталоги не сканируй. Blocking PRN без approved deviation блокирует Ready, advisory — нет. `contextReuse` — только навигация по source-pinned источникам, не proof; stale summary перепроверь. Active legacy Execution Status после update сначала требует `PROJECT RECONCILE`.

## 1. Проверь owning contract

Запусти `python3 .harness/tools/gate-reuse.py` и `python3 .harness/tools/planning-state.py output-contract STEP-NNN`.

- Goal, Scope, Out of scope и Mutation policy согласованы; Acceptance следует из REQ/ADR; Verification доказывает Acceptance; dependencies, ownership и prerequisites достаточны.
- ADR-STEP заранее объявляет `adr_outputs`. Files плана содержит только изменяемые paths/anchors, чтение входов описывается в Actions. Изменяемые `architecture_refs` требуют заранее объявленных `architecture_outputs`. Поздно найденный undeclared output означает остановку frozen invocation, contract correction и fresh PLAN.
- Проверь bounded current-state claims только в configured architecture/projectOverview и связанных subsystem docs. Если поставка меняет утверждения о готовности или ограничениях, owning STEP должен разрешать точные документационные outputs; просто прочитанный вход не становится output. Accepted REQ/ADR под код не переписывай.
- Contract conflict, missing decision/prerequisite или impossible Acceptance → `BLOCKED`, а не догадка и не скрытая правка frozen STEP.

Выполни Requirements Quality Gate по STEP и owning artifacts. Сначала ищи ответ в REQ/ADR/OQ/architecture/code; не спрашивай то, что уже зафиксировано. Проверь schema-v1 payload:

```bash
python3 .harness/tools/requirements-quality.py --payload-file '<local-json-or->'
```

Blocking `NEEDS_INPUT`/`BLOCKED` останавливает PLAN. Ответ пользователя сохрани в соответствующий REQ/ADR/OQ/STEP и запусти gate повторно; warning-only PASS продолжает работу.

## 2. Evidence и architecture

**Evidence Gate действует уже на стадии PLAN.** Новый failure/security/edge scenario без explicit contract или reproduced project evidence — hypothesis. Проверь необходимые preconditions и, если практично, самый дешёвый опровергающий эксперимент. До confirmation hypothesis порождает только bounded proof/falsification obligation в Verification/plan. Нельзя превращать её в production mutation, regression/security test, hardening, ADR/OQ/prerequisite или blocker. Framework capability не доказывает project reachability. Опровергнутую hypothesis отбрось; подтверждённую учитывай в пределах contract.

При `deterministic.requiredGates.architectReview=true` или cross-module/service, persistence/migration, public API/protocol, security, async/distributed state, plugin или critical compatibility выполни bounded `codebase-grounding` на том же context и привлеки read-only `architect`. Architect ищет missing decision, hidden coupling и incompatible boundary, но не строит plan. Неприменимые architecture dimensions не создают требований. Нерешённое durable decision требует ADR/OQ/prerequisite до Ready.

Запусти:

```bash
python3 .harness/tools/semantic-blast-radius.py STEP-NNN --phase plan --json
```

Если `required=true`, передай validated grounding в `semantic-blast-radius`. Каждый unresolved critical assumption должен стать concrete proof obligation в Verification/plan до Ready; persuasive prose не является proof. При `risk_flags: [none]` capability не запускай.

Опционально проверь `high-rigor.py --mode arena --phase plan --step STEP-NNN --json`. Только при `RUN` используй independent candidates и readonly judge с одним exact contract/rubric. Arena не заменяет обычные gates; `DEGRADED` зафиксируй и не называй high-rigor PASS, при `SKIP` fan-out не создавай.

## 3. Сформируй semantic plan

`implementationPlan` — непустой массив шагов; каждый шаг обязан содержать непустой `title` и понятные actions, а когда полезно — files/tests/risks. Каждое production action и новый test должен следовать из explicit contract, reproduced defect или confirmed scenario. Files не расширяют mutation scope.

Минимальные обязательные ключи envelope:

```json
{"implementationPlan":[{"title":"...","actions":["..."]}],"verification":[{"kind":"command|manual|product","value":"..."}],"mutationPaths":["src/feature","tests/feature"]}
```

Автоматизируемую verification оформляй `command` без shell control operators: `|`, `||`, `&&`, `;`, `<`, `>`, `>>`, `2>`, `2>>`, `&`. Сложную проверку выноси в repository script. `manual` предназначен только для semantic/visual проверки. `product` принимает `FEATURE-*` при qualified project Verification Driver, feature map и exact Acceptance link.

- Incremental `impactMap` допустим только при доказанном покрытии Acceptance, команд, inputs и shared dependencies; неизвестное покрытие означает full Verification. Project policy меняется только в разрешённом scope.
- `highRiskFix` требует полного producer-bound baseline, finding-to-check связей, exact critical/external executions и сохранения risk flags. `manualContinuation` требует точных local/repeat commands и external-state obligations; без достаточного proof действует full rerun.
- Corrective STEP после late defect проверяет trusted source PASS, observation и `invalidatedChecks`; исторические reports не редактируй.
- Performance Acceptance требует `benchmark-methodology`: metric/unit/direction/scope, material threshold, exact commands/environment, repeated samples, correctness/work proof и end-to-end relevance. `INCONCLUSIVE` не доказывает Acceptance.

Если current-state claims меняются, добавь точечное documentation action после реализации и semantic Verification новых facts; соседние неизменённые claims не переписывай.

Optional `executionGroups` добавляй только при полезной декомпозиции и явной conflict boundary. Обязательный `mutationPaths` задаёт полный machine scope STEP; каждый group path обязан быть его подмножеством. Groups покрывают steps ровно один раз, задают dependencies, conservative non-empty mutation paths и verification responsibilities. `parallel=true` допустим только при семантически и детерминированно непересекающихся surfaces; это не разрешение запускать agents. Writer проверяет DAG и coverage.

Передай только JSON через stdin или `.harness/local/**`:

```bash
python3 .harness/tools/semantic-writer.py plan-draft STEP-NNN --payload-file '<local-json-or->'
```

Для light укажи в `files` точные пути из STEP. Явный strict/High-Rigor требует `rigor: strict` в контракте до PLAN. Writer проверяет payload и возвращает fingerprints и `requiredGates`. При `planStatus=ready` и `completionResult=SUCCESS` заверши PLAN через dispatcher. Для draft выполни раздел 4.

## 4. Независимый planning review

Передай persisted draft отдельному reviewer, отличному от planner и architect. При required blast-radius передай validated result. Reviewer проверяет material architecture impacts, compatibility/recovery, ownership, Verification↔Acceptance, incremental coverage, documentation outputs, proof obligations и Evidence Gate. Для executionGroups читай `execution-groups.py STEP-NNN --json` и проверь semantic независимость, достаточность mutation paths и responsibilities. Для ADR-STEP проверяй процесс принятия решения и prerequisites, а не проводи бесплатный editorial audit; authored ADR не входит во входной fingerprint.

Finding материален только если меняет допустимость/observable implementation behaviour, нарушает REQ/ADR/STEP или оставляет обязательный acceptance/verification/prerequisite без owner/path. Style notes оставь в rationale. Новая reviewer hypothesis проходит тот же Evidence Gate: Неподтверждённая hypothesis сама по себе не может BLOCK-ировать PLAN.

Subagent brief: читать только выданный repository context, не читать чужие transcripts/temp outputs, не polling-ить других reviewers и вернуть собственный результат. Ответ:

```json
{"verdict":"pass|blocked","findings":[],"rationale":"..."}
```

Передай его writer-у:

```bash
python3 .harness/tools/semantic-writer.py planning-review STEP-NNN --payload-file '<local-json-or->'
```

Writer сам вычисляет current basis/content hash, создаёт immutable review и при PASS ставит Ready. Не создавай report или fingerprints вручную. При `PLAN_REVIEW_LIMIT_REACHED` не начинай бесконечный auto-fix/re-PLAN: передай оставшиеся findings пользователю.

Заверши dispatcher только `completionResult` writer-а: PASS review → `SUCCESS`, blocker → `BLOCKED`. Любой deterministic `BLOCKED` останавливает segment; verdict не переинтерпретируй. Позднейшее изменение semantic inputs делает Ready stale через Core fingerprints.
