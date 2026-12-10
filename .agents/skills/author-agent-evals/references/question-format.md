# 题集的统一格式

本文件是题集统一格式的唯一定义，查看器（题集总览页及构建脚本）与出题流程均以此为准。

## 目录结构：根目录与 `private/` 子目录

一套题是一个目录，目录名即题集名：

### 1. 封存题集（独立/验收题集，位于独立封存目录 `<eval-sets-dir>/<题集名>/`）

严格分离**题集根目录（可入库公开元数据，严禁含题面与金标）**与 **`private/` 子目录（写入对应 `.gitignore`，严禁入库或对实现会话暴露）**：

| 存放位置 | 文件 | 是否必需 | 内容 |
|---|---|---|---|
| `<题集目录>/` | `.blind` | 盲测期必需 | 空文件，阻止查看页面打开或显示这套题 |
| `<题集目录>/` | `projection.json` | 必需 | 公开评测投影：仅含题号、起始路由、`start_route_stratum`、轮数，不含题面与金标 |
| `<题集目录>/` | `seal.json` | 冻结后必需 | 封存摘要（各文件 SHA-256 及分类/难度占比统计） |
| `<题集目录>/` | `runs.json` | 有运行时必需 | 各次运行批次记录，见下文“运行记录” |
| `<题集目录>/private/` | `cases.json` | 必需 | 完整题目与金标，仅判定方可见 |
| `<题集目录>/private/` | `questions.json` | 必需 | 仅含模型运行时可见的题面与起始状态，不含金标 |
| `<题集目录>/private/` | `user-known.json` | 必需 | 模拟用户已知信息（`eval-user-known-v1`） |
| `<题集目录>/private/` | `owner-review.md` | 必需 | 供所有者查看全部题目的完整审阅表，格式见下文 |
| `<题集目录>/private/` | `contacts.md` | 必需 | 出题会话实际接触过的文件、目录与接口记录 |
| `<题集目录>/private/` | 分层与校验产物 | 按层保存 | 人设、覆盖矩阵、隐藏场景、绑定、条件映射、独立核对报告、`gate-report.json`、`cost-log.json`、补数清单/快照 |

### 2. 非封存普通题集

不设 `private/` 时，`cases.json`、`questions.json`、`owner-review.md`、`runs.json` 直接放 `<题集目录>/` 根目录。

`cases.json` 与 `questions.json` 均可为题目数组，或含 `questions` 数组字段的对象（其余说明字段不限，含字符串 `label` 时作为页面显示名）。指向另一套题的软链接目录视为重跑，不算独立题集。

## 一道题

| 字段 | 是否必需 | 写法 |
|---|---|---|
| `id` | 必需 | 题号，套内唯一 |
| `prompt` / `turns` | 二选一 | 单轮题面字符串，或按顺序排列的多轮题面字符串列表 |
| `context` | 可选 | 起始状态，起始页写在 `context.page.route` |
| `category` / `module` | `cases.json` 建议有 | 题型 / 所属模块 |
| `write_shape` / `compound_read_write` | 涉写正例在 `cases.json` 必需 | 写入主形态四选一（`flat_crud` / `relational_doc` / `state_action` / `prefill_handoff`），不得写入 `questions.json` 或 `projection.json`；混合读写另标布尔值 `compound_read_write`（非写混合题须标 `difficulty.write: false`） |
| `expected_outcome` | 有金标时必需 | 任意 JSON；含字符串 `summary` 时查看页优先显示；多轮各轮预期放 `expected_outcome.turns` |
| `semantic_obligations` | 可选 | 字符串列表：答复必须满足的原子义务 |

其余字段原样保留。`questions.json` 仅保留 `id`、`prompt`/`turns`、`context` 及运行装置所需字段，不得含金标。

## 所有者审阅表（`owner-review.md`）

封存题集固定位于 `<题集目录>/private/owner-review.md`（非封存题集位于 `<题集目录>/owner-review.md`）。必须完整列出本套**全部题目**（正例按岗位分组在前，边界题在后），禁止缩写成统计简表或修改记录；不设金标列与空白“评分/原因”列（发现“不太会/不会”在对话中指出并退回对应层改写，改完同步刷新整表）：

```markdown
# <题集名> 所有者审阅表

- 题集：`<题集名>`（<版本定位说明>，<总题数> 题：<正例数> 正例 + <边界数> 边界）
- 锚定时间：`<YYYY-MM-DD HH:MM>`（<时区，如 Asia/Shanghai>）

| 题号 | 岗位 / 模块 | 类型 / 极性 | 起始页 | 完整题面（含全部轮次） | 用户已知信息（user-known） |
| --- | --- | --- | --- | --- | --- |
| <前缀>-001 | <岗位> / <模块> | query / positive | `/<起始路由>` | <单轮完整题面> | （无） |
| <前缀>-002 | <岗位> / <模块> | write / positive | `/<起始路由>` | R1: <第一轮题面><br>R2: <第二轮题面> | <槽位1>：<回复值1><br><槽位2>：<回复值2> |
| <前缀>-003 | <岗位> / <模块> | boundary / boundary | `/<起始路由>` | <边界题完整题面> | （无） |
```

- **类型 / 极性**：正例填 `query / positive`、`page_operation / positive`、`write / positive`、`mixed / positive`；边界题填 `boundary / boundary`。
- **完整题面**：单轮直写；多轮以 `R1: ...<br>R2: ...` 全量列出，不得截断。
- **用户已知信息**：取自 `user-known.json`；为空写 `（无）`，非空按 `<中文槽位名>：<口语化回复或值>` 逐条以 `<br>` 连接。

## 运行记录（`runs.json`）

每项对应一次运行：

| 字段 | 是否必需 | 写法 |
|---|---|---|
| `id` / `label` | `id` 必需，`label` 建议有 | 套内唯一批次标识 / 含版本、范围与判定来源的显示名 |
| `path` | 有逐题记录时必需 | 相对查看器根目录的运行目录（常在不入库的 `raw/` 下）；仅入库判定时可省 |
| `judgement` / `judged_as` | 可选（有前者则后者必需） | 相对路径判定文件（键 `<臂名>/<题号>`，值含 `verdict`/`reason`）与对应臂名 |

逐题记录兼容 `<题号>/result.json`、`<题号>/worker-receipt.json`、`attempts/<题号>.json`，读取 `answer`/`turns[].answer`、`status`/`outcome`、`passed`/`success`、`reasons`、`elapsed_s`/`seconds`。有 `judgement` 时以判定文件为准（`完整成功` 与 `正确拒绝` 算通过）；换机后缺失 `raw/` 时显示“无记录”。

## 校验

封存或登记运行前执行：

```bash
python -m evals.question_sets --check <题集目录>
# 若启用四层起始路由分层，再执行盲态路由分层闸门：
python -m evals.harness.route_strata --set-dir <题集目录>
# 盲态写入占比与写入形态分层闸门（按题集定位选 freq / hard / write）：
python -m evals.harness.write_quota --set-dir <题集目录> --profile <freq|hard|write>
```

有报告项时不封存、不登记，须回出题对应层修正，不在校验器绕过。
