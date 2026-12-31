---
name: review-step
description: Run an independent read-only review of an exact repository revision, compose deterministic specialized reviewers, and persist a validated immutable report.
---
# review-step

Используй для `STEP REVIEW STEP-NNN`. Reviewer независим от автора и read-only: product code, canonical Markdown/frontmatter, revision, timestamps, IDs и fingerprints не создавай и не исправляй вручную. Findings/rationale пиши на `language.documentation` с fallback на `language.default`; protocol keys/enums не локализуй.

Используй только phase `context`: `contextContract.required` задаёт минимальные sections, затем читай exact diff/code/tests. Expansion требует material reason; resolver/gates повторно не вызывай. `repositoryRevision`, specialized gate и `implementationBaseline` бери из handoff. `contextReuse` — навигация, не proof; новые material facts проверяй по repository и Evidence Gate.

## 1. Определи точный review surface

Запусти `python3 .harness/tools/gate-reuse.py`.

- `fixReview.mode=initial` — полный аудит exact revision; `full_explicit` — полный повтор по явному запросу пользователя.
- `fix_delta` — только закрытие прежних fingerprints, соответствующие tests, прямые последствия изменённых строк и необходимый соседний код. Прочитай sourceReport, previousFingerprints, observation и exact patch. Неизменённую реализацию заново не аудируй; проблему вне delta сообщи отдельно, не создавая новый FIX. Новый finding допустим только при подтверждённой причинной связи с FIX. Недостоверный baseline → Core BLOCKED, scope молча не расширяй.
- Все lead/security/tests reviewers получают одинаковые mode, sourceReport, patch, changedPaths и fingerprints. Делегированный fix_delta reviewer не пересчитывает полную Acceptance matrix.

`implementationBaseline` определяет полный `baseline..HEAD + worktree` surface, включая rename/copy. При отсутствии proof действует clean-tree fallback и fail-closed required security+tests. Harness local state и generated REVIEW не меняют surface.

Проверь current-state documentation outputs в изменённых разделах: code/Evidence не должны оставлять ложные claims о готовности или объявлять соседние future features поставленными. Для corrective STEP проверь trusted source PASS, reproduced observation, текущий scope и `invalidatedChecks`, не повторяй аудит всей прежней подсистемы.

Incremental/high-risk Verification не является proof сам по себе. Проверь producer-bound PASS на текущем subject, полноту inputs/shared dependencies, finding-to-check связи, exact critical/external executions и сохранение full/pre-FIX baseline. Недостающий local cache означает full Verification, не переписывание истории.

## 2. Детерминированные prechecks и независимый review

Запусти:

```bash
python3 .harness/tools/completion-gate.py STEP-NNN --json
python3 .harness/tools/semantic-blast-radius.py STEP-NNN --phase review --json
```

`completion-gate` подтверждает Ready prerequisites, Verification evidence/contract basis и real-product observations для `FEATURE-*`. При executionGroups дополнительно прочитай `execution-groups.py STEP-NNN --json` и сверь implementation/evidence с mutation paths и responsibilities.

Если blast-radius `required=true`, используй validated grounding на exact revision. REVIEW PASS запрещён без validator PASS: каждая critical hypothesis должна иметь proven proof через существующие exact Verification commands и fresh generated PASS. Missing/stale executable proof — evidence finding, не safety PASS. Обычные pending manual checks остаются отдельным completion blocker.

Опционально проверь `high-rigor.py --mode interrogate --phase review --step STEP-NNN --json`. Только `RUN` запускает independent readonly reviewers с одним surface/intent/rubric; consensus и disagreements — adversarial input, не proof и не замена mandatory gates. `DEGRADED` раскрой в rationale, при `SKIP` fan-out не выполняй.

Lead reviewer сверяет STEP/REQ/ADR/OQ/architecture/plan и active Project Principles из `sources.principles` с реализацией и tests. Blocking PRN без approved deviation — material finding; advisory сам по себе не блокирует. Модель может добавить reviewer, но не убрать required specialized gates.

## 3. Evidence Gate и material findings

Перед новым finding установи reachability и попытайся опровергнуть hypothesis:

- прямое нарушение REQ/ADR/STEP/PRN — `kind=contract`; воспроизведённый defect — `reproduced`; новый reviewer scenario — `inferred`;
- для inferred перечисли preconditions и проверь их в реальном repository/runtime; если практично, выполни минимальный HTTP/config/function/test falsification check;
- framework capability не доказывает project reachability; security finding требует путь от entry point/trust boundary до asset/effect;
- invalidated или неподтверждённая hypothesis не является finding, не запускает FIX и не требует regression test. Подтверждённый defect не расширяй на экзотические adjacent cases без отдельного evidence.

Material finding меняет observable behaviour, нарушает Accepted contract, создаёт correctness/security/regression risk или оставляет обязательный acceptance/prerequisite без доказуемого owner/path. Wording/style без такого эффекта оставь в rationale.

Categories: `implementation` — код/test не соответствует непротиворечивому contract; `evidence` — Acceptance недостаточно доказан; `contract` — противоречие или missing decision/prerequisite. Routing: `pass` без material findings; `fail` для implementation/evidence внутри scope; `blocked` для contract defect, missing prerequisite или blocking evidence. Contract defect не маршрутизируй в FAIL→FIX.

Performance claim или performance finding проверь через `benchmark-methodology`: exact commands/environment/revision, repeated samples, correctness/work proof, variation, sanity и end-to-end relevance. `INCONCLUSIVE` не доказывает regression/improvement и не позволяет PASS зависимого performance Acceptance.

## 4. Semantic payload

Используй Review Contract v3. Обязательные верхнеуровневые ключи envelope:

```json
{"verdict":"pass|fail|blocked","findings":[],"verificationObservations":"...","rationale":"..."}
```

Каждый finding содержит title, severity, category, location, scenario, expected, observed, impact, repair direction/alternatives, constraints, непустой evidence и `evidenceBasis {kind, source, preconditions, verification {method, result, outcome}}`. Writer принимает только `outcome=confirmed`; для inferred нужны реально проверенные preconditions. Адресные field errors writer-а исправляй в payload, не создавай canonical report вручную.

Для новых fix_delta findings добавь `fixDeltaCausality`: конкретная проверенная связь каждого нового `F-NNN` с изменением FIX. Совпадения filename недостаточно; прежние fingerprints повторного causality не требуют.

`specializedReviews.security/tests` заполняй только для реально выполненных reviews с status+evidence. PASS нельзя получить, игнорируя specialized FAIL/BLOCKED.

При PASS корневой агент собирает `completion` из deterministic precheck и scoped observations: disposition, полный coverage всех Acceptance criteria и assertions для requirement obligations, planned scope и specialized obligations. Делегированный fix_delta reviewer эту матрицу не пересчитывает. `disposition=fix` только для missing work внутри scope; contract/prerequisite gap → blocked.

В fix_delta для нетронутого критерия root может сослаться на прежний полный initial/full_explicit REVIEW и current `verificationFreshness.subjectContentHash`. Для исправленного finding обязательно прямое post-FIX evidence. Writer проверяет canonical review chain, pre-FIX snapshot и fresh Verification; при недостаточном proof сообщи BLOCKED или запроси full_explicit. Прежний FAIL не становится ретроактивным PASS.

Передай JSON:

```bash
python3 .harness/tools/semantic-writer.py step-review STEP-NNN --payload-file '<local-json-or->'
```

Writer повторно проверяет exact revision/gate, mandatory reviewers и completion, присваивает finding IDs/fingerprints, создаёт immutable human+machine report и валидирует его. После semantic PASS он сам закрывает STEP и обновляет projections при достаточном completion proof; иначе report остаётся evidence, а результат BLOCKED.

Заверши dispatcher только `completionResult` writer-а (`PASS|FAIL|BLOCKED`), не вычисляй verdict повторно. Product code не исправляй. Crash recovery доверяет только schema-valid writer report для той же exact revision.
