---
title: 写操作声明与类型化写入
description: 声明 OperationSpec 注册表、两阶段 prepare/execute 写入、ConventionWritePort 对称更新与 SubmitPort 表单交接。
---

在 PageHelm 中，写操作声明负责描述作用域、参数契约、口径规则与安全条件，**本身不具备执行或写入权限**。所有实际数据变更都必须绑定到适配器实现的类型化写入接口，并经过 `WritePipeline` 审批与核验（流程细节见 [写入安全与隐私边界](../security/verified-writes.md)）。

## 一、声明式写操作注册（`OperationSpec` / `OperationRegistry`）

适配器通过单一真相来源的 `OperationRegistry`（`src/web_operation_agent/business/operation_spec.py`）统一声明专用与常驻写操作：

- **`OperationSpec`**：不可变写操作声明，包含 `name`、`entity`、`label`、`kind`（如 `"dedicated"`、`"compiled_create"`、`"compiled_update"`、`"compiled_status"`）、`mode`（`"propose_operation"` 或 `"direct"`）、`domain_id`、`entities`/`related_entities`、`required`/`relations`/`defaults`，简明 `preconditions`/`validation_rules`/`side_effects`/`use_when`/`not_for` 规则说明，可选 `dangerous_when` 危险确认谓词（在生成审批提案前由核心 `dangerous_unconfirmed` 门禁统一拦截），以及确定性的 `spec_sha256` 摘要。
- **`OperationExclusionSpec`**：显式登记不提供直接 API 创建/修改的实体及原因（例如复杂主子表或含上传控件的表单，自动引导走预填交接）。
- **按轮选路与按需检索**：回合开始时，核心 `select_operations()`（`src/web_operation_agent/business/operation_selector.py`）根据用户请求和当前上下文实体筛选相关 `OperationSpec`，注入紧凑完整参数签名（`format_contract_line()`）。回合中途切换目标对象时，模型可调用 `find_operations(query)` 按需检索当前操作员可见的写操作声明，并通过 `propose_operation(operation, inputs)` 发起专用写提案（`update_record`、`create_record`、`toggle_record_status` 等常驻编译写保持直调工具）。
- **摘要绑定与防篡改（fail-closed）**：`BusinessToolRuntime` 在 `prepare_mutation` 阶段将 `OperationSpec.spec_sha256` 绑定到 `BusinessMutationProposal.operation_spec_digest`（参与 `content_digest` 计算），并在 `execute_mutation` 派发前重新校验实时注册表中的规格摘要。

## 二、两阶段类型化写入（`prepare_mutation` / `execute_mutation`）

每个类型化写工具都拆分为**准备提案**与**执行变更**两步：

1. **`prepare_mutation(args, context)`**：校验当前登录主体并读取目标实体最新状态；检查新值是否来自用户原话或已提供候选、未误覆盖需追加的内容；返回 `BusinessMutationProposal`（包含结构化差异、目标标识与 `content_digest`）。
2. **审批与并发锁**：由 `WritePipeline` 展示审批卡片、消费单次审批并进入并发互斥锁（见 [写入安全与隐私边界](../security/verified-writes.md)）。
3. **`execute_mutation(proposal, approval, context, claimed=...)`**：调用外部写接口前先回调 `claimed()` 落盘意图；若标记 `claimed` 后发生超时或连接中断，抛出 `BusinessMutationIndeterminate` 且不重试；写接口返回后通过 `ResultPostconditionVerifier` 按同一操作员身份回读核验。

参考实现见 `testapps/contacts/adapter.py`（`TypedWriteSpec`）、`src/web_operation_agent/declarative/declarative_writes.py`、`src/web_operation_agent/business/compiled_writes.py` 与 `src/web_operation_agent/business/write_pipeline.py`（提供 `change_detail`、`create_detail`、`preserved_detail`、`side_effect_detail`、`derived_detail`、`target_rule_detail`、`body_detail` 辅助构造函数）。

## 三、编译型扁平写入与约定更新（`CompiledWrites` / `ConventionWritePort`）

大型管理后台包含数十个简单编辑实体，逐一编写专用写工具维护成本过高。在 `GoalPort.capabilities()` 声明 `"updates"` 后，PageHelm 支持通过 `CompiledWrites`（`src/web_operation_agent/business/compiled_writes.py`）与 `ConventionWritePort`（`src/web_operation_agent/business/convention_writes.py`）自动派生经静态筛选的扁平写操作（`clean_flat`）：

- **静态筛选（`clean_flat`）**：自动剔除含密码/敏感字段/文件上传、伴生删建副作用、复杂非对称嵌套子表或无法同账号回读验证的接口，仅放行读写对称的顶层扁平写入。
- **字段规范（`ConventionFieldSpec`）**：面向 `string`、`integer`、`number`、`boolean`、`id_array` 标量字段，支持定点单位缩放（`unit_scale`，如人民币分 `100`）与时间戳格式（`epoch_ms`、`datetime`、`date`），自动排除 `DEFAULT_SECRET_FIELD_PATTERN` 敏感字段。
- **外键溯源约束**：仅声明 `reference_entity` 的外键允许根据本轮同账号已读记录把显示名绑定为 ID；同名多候选时触发 `need_input` 追问，不擅自猜测。
- **统一安全链路**：自动派生的 `update_record`、扁平新建与两态 `toggle_record_status` 均走 `WritePipeline`（`verify_actor` -> `resolve_target` -> `read_record` -> 审批卡 -> `recheck_bindings` -> 互斥派发 -> 同主体回读）。

## 四、页面表单预填交接与行内状态提交（`SubmitPort`）

当写需求超出已审定的类型化写操作或 `clean_flat` 范围（如复杂主子表表单、含密码/上传表单或删除操作）时，PageHelm 明确区分**页面表单**与**表格行内状态动作**：

1. **页面表单：可撤销预填交接 + 交接后回读（`allow_form_submit=False`）**：页面表单一律不自动提交、不出表单审批卡（对页面表单调用 `request_submit` 会自动降级为预填交接）。助手通过 `fill_fields(then_highlight=...)` 填入已知字段，跳过密码和上传控件（`restricted_fields`）并保留面板“撤销本次自动填写”（`undoFormFill(turnId)`），高亮保存按钮交由用户点击，随后在同一回合内以同账号回读确认保存结果。
2. **经审定的列表行内状态动作（`SubmitPort` / `SubmitConventions`）**：对在 `src/web_operation_agent/execution/submit_contract.py` 声明的表格行内操作（`row_id`），`request_submit` 校验值来源与 `volatile_keys` 后展示可见审批卡，用户批准后复读状态，在一次性 `SubmitPermit` 下点击一次并同账号回读核验。
