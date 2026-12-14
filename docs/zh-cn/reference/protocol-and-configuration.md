---
title: 配置与通信协议
description: .env 配置校验规则、写入策略展开、HTTP/SSE 端点与载荷示例、panel_contract.json v2、presentation.json 与硬性上限。
---

本页汇总 PageHelm 的配置规范、HTTP/SSE 传输协议、`panel_contract.json`（`protocol: 2`）、`presentation.json` 界面常数，以及系统硬性运行上限。

## 一、配置规范（`.env`）

`resolve_pagehelm_environment()` 统一从 `.env`（或进程环境变量）解析模型参数、安全模式与宿主配额，并对数值边界、远程 HTTPS 地址（本机支持 `http://localhost` / `127.0.0.1` / `host.docker.internal`）及冲突开关做强校验。若项目目录或 `--config` 指定了存量 `pagehelm.toml`，系统仍保持兼容校验（TOML 中禁止出现密钥字段）。上述共享生产控制（`WOA_DAILY_ALLOWANCE_CNY`、`WOA_DAILY_TOTAL_CAP_CNY`、`WOA_MONTHLY_TOTAL_CAP_CNY`、`WOA_WRITE_LIMIT_PER_HOUR`、`WOA_WRITE_ACTORS`，以及 `ProviderEgressPolicy`、`ProviderConnectionPool` 与 `SQLiteConversationState`）由核心 `ProductionAssembly`（`src/web_operation_agent/composition/production.py`）统一装配，对声明式接入（`DeclarativeSessionHost`）与参考宿主同样生效。

### `.env` 配置项

| 变量名 | 类型与约束 | 默认值与行为 |
| --- | --- | --- |
| `DEEPSEEK_API_KEY`、`DASHSCOPE_API_KEY` / `QWEN_API_KEY`、`OPENAI_API_KEY`、`OLLAMA_API_KEY` | 字符串密钥 | 只填单个厂商密钥时自动推导 `AGENT_PROVIDER`、官方 `base_url` 与默认 `model` |
| `AGENT_PROVIDER` | `"deepseek"` \| `"qwen"` \| `"openai"` \| `"ollama"` \| `"openai-compatible"` | 显式指定模型预设（连接本机 Ollama 或私有兼容网关时使用） |
| `AGENT_OPENAI_BASE_URL` | `https://...`（或本机 `http://localhost` / `127.0.0.1` / `host.docker.internal`），禁带账号或 query | 覆盖预设 `base_url`（`"openai-compatible"` 须显式指定） |
| `AGENT_OPENAI_MODEL` | 非空字符串（`<= 120` 字符）；非自托管时须登记在 `policies/prices.json` | 覆盖预设 `model`（`"ollama"` 与 `"openai-compatible"` 须显式指定） |
| `AGENT_OPENAI_API_KEY` | 字符串密钥 | 通用 OpenAI 兼容端点密钥（`"ollama"` 与自托管端点可留空） |
| `AGENT_MODEL_SELF_HOSTED` | `"true"` \| `"false"`；托管商业厂商禁止设为 `"true"` | `"ollama"` 默认 `"true"`，其余默认 `"false"`；启用后按零成本参考计价，免登记 `policies/prices.json` |
| `WOA_READ_ONLY` | `"true"` \| `"false"` | 可选熔断开关：默认 `"false"`（表单预填与适配器已注册写操作默认可用）；设为 `"true"` 时关闭全部后台写入 |
| `WOA_LOCAL_PORT_BASE` / `WOA_LOCAL_RESOURCE_MODE` | 端口基址整数 / `"auto"` \| `"cgroup"` | `./local` 本地启动器覆盖项：默认端口 `40000 + 槽位号`，默认资源模式 `"auto"`（免特权通用）；仅严格等配额 cgroup v2 对照时设为 `"cgroup"` |
| `WOA_DAILY_ALLOWANCE_CNY` | 有限正数 `> 0` 且 `<= 1,000,000` | 单用户每日 CNY 上限（线上默认 `5.0`，`./local` 默认 `20.0`） |
| `WOA_DAILY_TOTAL_CAP_CNY` | 有限正数 `> 0` 且 `<= 1,000,000` | 全进程每日原子预留上限（未设不启用） |
| `WOA_MONTHLY_TOTAL_CAP_CNY` | 有限正数 `> 0` 且 `<= 1,000,000` | 全进程每月原子预留上限（未设不启用） |
| `WOA_SPEND_LEDGER` | 文件路径 | 覆盖 `SpendMeter` 默认使用的费用账本文件路径 |
| `WOA_MAX_SESSIONS` | 整数 `1..100,000` | 单宿主默认 `300` 个活跃会话 |
| `WOA_TURN_TIMEOUT_S` | 整数 `1..3,600` | 单回合执行墙钟上限（默认 `120` 秒，不含人工等待审批时间） |
| `WOA_WRITE_LIMIT_PER_HOUR` | 整数 `1..10,000` | 单用户在滚动一小时内可执行的已批准业务写入（API 写入与经审定的页面提交合计）上限，跨该用户的所有会话共享，在展示审批卡之前检查；支持 `SQLiteWriteRateLimit`（WAL 持久化，重启不丢失）与可插拔 `RedisWriteRateLimit`（不设则不限） |
| `WOA_WRITE_ACTORS` | 逗号分隔的 `tenant` 或 `tenant:actor` 条目（最多 1,000 条），取值与适配器身份端口报告的标识一致 | 只向列出的租户或用户开放业务写入（灰度放行）；其他用户照常查询，需要写入时在展示审批卡之前被告知该账号未开放写入（不设则全部开放） |

### `AGENT_PROVIDER` 默认展开表

| `AGENT_PROVIDER` | 默认 `AGENT_OPENAI_BASE_URL` | 默认 `AGENT_OPENAI_MODEL` | `.env` 密钥查找顺序 | 密钥 / 自托管默认 |
| --- | --- | --- | --- | --- |
| `deepseek` | `https://api.deepseek.com` | `deepseek-flash` | `DEEPSEEK_API_KEY`、`AGENT_OPENAI_API_KEY` | 必填 / `false` |
| `qwen` | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen3.8-flash` | `DASHSCOPE_API_KEY`、`QWEN_API_KEY`、`AGENT_OPENAI_API_KEY` | 必填 / `false` |
| `openai` | `https://api.openai.com/v1` | `gpt-6.1-sol` | `OPENAI_API_KEY`、`AGENT_OPENAI_API_KEY` | 必填 / `false` |
| `ollama` | `http://localhost:11434/v1` | 无（需设 `AGENT_OPENAI_MODEL`） | `OLLAMA_API_KEY`、`AGENT_OPENAI_API_KEY` | 可选 / `true` |
| `openai-compatible` | 无（需设 `AGENT_OPENAI_BASE_URL`） | 无（需设 `AGENT_OPENAI_MODEL`） | `AGENT_OPENAI_API_KEY` | 可选 / `false` |

可通过 `.venv/bin/python -m web_operation_agent.modeling.preflight --probe` 在不污染正式费用账本的前提下，一次性校验配置解析、计价/自托管标记、`usage` 回传与原生工具调用兼容性。

### 写入策略展开（`expand_write_policy`）

| `WOA_READ_ONLY` | `native_page_admission` | `native_writes` | `native_submit` | `native_edit_prefill` |
| --- | --- | --- | --- | --- |
| `false`（默认） | `read-only-window` | `true` | `true` | `true` |
| `true`（只读熔断） | `read-only-window` | `false` | `false` | `true` |

## 二、网关 HTTP 与 SSE 端点

浏览器通过宿主 `/bootstrap` 获取短期会话能力后，所有通信经网关前缀（默认 `/woa-agent`）传输：

| 端点 | 方法 | 鉴权与请求头 | 用途 |
| --- | --- | --- | --- |
| `/healthz`、`/readyz` | `GET` | 免鉴权 | 存活探针与排空感知就绪探针（排空期间 `/readyz` 返回 `503`） |
| `/metrics` | `GET` | 免鉴权 | 零正文 Prometheus 0.0.4 文本格式运行指标（终态、重试、延迟直方图、未决写、活跃会话与熔断状态） |
| `/v1/runtime/assistant.js` | `GET` | 同源静态资源 | 支持 `ETag`、`304` 与 `.gz` 压缩的前端 IIFE 包（未构建返回 `404 runtime_unavailable`） |
| `/v1/sessions/<id>/hello` | `POST` | `Authorization: Bearer`、`Origin` | 校验 `ClientHello` 来源与身份摘要，签发唯一活跃租约 `lease_id` |
| `/v1/sessions/<id>/observations` | `POST` | Bearer、`Origin`、`X-WOA-Lease` | 上报脱敏 `ObservationEnvelope` 与 `PageObservation` |
| `/v1/sessions/<id>/messages` | `POST` | Bearer、`Origin`、`X-WOA-Lease` | 提交幂等用户任务（繁忙返回 `429`） |
| `/v1/sessions/<id>/claims`、`results` | `POST` | Bearer、`Origin`、`X-WOA-Lease` | 认领待执行页面动作并回传 `ActionResultEnvelope` |
| `/v1/sessions/<id>/approvals` | `POST` | Bearer、`Origin`、`X-WOA-Lease` | 上报一次性 `ApprovalDecision`（`approved`、`denied`、`prefill`） |
| `/v1/sessions/<id>/cancellations` | `POST` | Bearer、`Origin`、`X-WOA-Lease` | 取消运行中任务或处理迟到预取消竞态 |
| `/v1/sessions/<id>/reconciliations` | `POST` | Bearer、`Origin`、`X-WOA-Lease` | 对 `INDETERMINATE` 未决写入发起同账号只读对账 |
| `/v1/sessions/<id>/conversation` | `POST` | Bearer、`Origin`、`X-WOA-Lease` | 接收 `{"action": "new"}`，清空对话记忆但不删账本 |
| `/v1/sessions/<id>/events`、`timeline` | `GET` | Bearer、`Origin`、`X-WOA-Lease` | 基于 `Last-Event-ID` 的单向 SSE 推送与 v2 时间线投影 |
| `/v1/sessions/<id>/draft` | `GET` | Bearer、`Origin`、`X-WOA-Lease` | 只读内存草稿流（`?turn_id=...`），不带事件编号、不写 SQLite，也不影响 `/events` 游标 |

所有 `POST` 请求须声明 `Content-Type: application/json` 与合法 `Content-Length`（`<= 1 MiB`），并通过强类型校验（`SCHEMA_VERSIONS = 1`）。载荷包含未脱敏接力参数或密钥时返回 HTTP `400`（`code: "privacy_boundary"`）。全部端点（同时支持默认 `EmbeddedGateway` 与纯 ASGI 3.0 网关 `create_asgi_app`）均接受并回显标准 W3C `traceparent` 请求头，用于跨服务链路串联。

## 三、JSON 线协议示例

### `POST /v1/sessions/<id>/hello`（`ClientHello`）

```json
{
  "schema_version": 1,
  "session_id": "sess_01HZX8R9A2B3C4",
  "client_id": "tab_7d92b41f",
  "runtime_instance_id": "rt_9f18c30a",
  "runtime": "woa-embedded-runtime",
  "capabilities": ["observe", "click", "fill", "select", "scroll", "handoff_form"],
  "page_origin": "https://admin.example.com",
  "application_id": "yudao-admin",
  "principal_digest": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
  "last_event_id": "e00000012"
}
```

### `POST /v1/sessions/<id>/observations`（`ObservationEnvelope`）

```json
{
  "schema_version": 1,
  "session_id": "sess_01HZX8R9A2B3C4",
  "observation_id": "obs_0004",
  "page_epoch": 4,
  "caused_by_action_id": "act_0003",
  "events": [],
  "observation": {
    "schema_version": 1,
    "epoch": 4,
    "url": "https://admin.example.com/crm/clue",
    "title": "CRM Clue Management",
    "landmarks": ["main", "dialog"],
    "elements": [
      {
        "ref": "e1",
        "role": "textbox",
        "name": "线索名称",
        "tag": "input",
        "epoch": 4,
        "attrs": {"type": "text"}
      }
    ],
    "selected_controls": ["有效"],
    "render_state": "ready",
    "truncated": false
  }
}
```

### `POST /v1/sessions/<id>/results`（`ActionResultEnvelope`）

```json
{
  "schema_version": 1,
  "session_id": "sess_01HZX8R9A2B3C4",
  "turn_id": "turn_0002",
  "action_id": "act_0003",
  "based_on_observation_id": "obs_0003",
  "page_epoch": 3,
  "command_digest": "9c56cc51b374c3ba189210d5b6d4bf57790d351c96c47c02190ecf1e430635ab",
  "status": "completed",
  "observation_after": { "...": "page_epoch 4 时的完整 ObservationEnvelope" },
  "receipt": { "...": "ActionReceipt（含 applied_fields, rejected_fields, previous_fields, restricted_fields）" },
  "error_code": "",
  "error_detail": ""
}
```

### `POST /v1/sessions/<id>/approvals`（`ApprovalDecision`）

```json
{
  "schema_version": 1,
  "session_id": "sess_01HZX8R9A2B3C4",
  "approval_id": "apr_92c17f08",
  "decision": "approved",
  "principal_digest": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
  "turn_id": "turn_0002",
  "operation_id": "op_update_clue_81"
}
```

`decision` 取值为 `"approved"`、`"denied"` 或 `"prefill"`。

## 四、`panel_contract.json` 与 `presentation.json`

服务端与 Shadow DOM 面板共用 `src/web_operation_agent/web_runtime/panel_contract.json`（`protocol: 2`）校验所有投影：

- **默认文案键（`label_keys`）**：`product: "PageHelm"`、`emptyIntro: "你好，我是 PageHelm"`；DOM 类名与样式前缀维持 `woa-*`。
- **状态枚举**：非终态为 `waiting_for_runtime`、`session_recovered`、`message_accepted`、`new_conversation`、`agent_started`、`step`、`approval_recorded`、`cancelling`；终态为 `needs_input`（中性色调，收到新澄清请求时输入框自动聚焦）、`finished`（成功色调）、`declined`（中性非故障说明，可附带 `handoff` 与 `answer_targets`）、`cancelled`（中性色调）、`refused`（错误色调）、`indeterminate`（警告色调）、`failed`（错误色调）、`task_failed`（错误色调）。未登记状态直接拒绝。
- **原因类别（`reason_categories`）**：随 `_panel_configuration()` 下发给前端，包含 `policy`、`problem`、`not_found`、`permission`（中性色调）与 `fault`（错误色调），并在终态时间线条目中通过 `reason_category` 投影。
- **失活码与终态映射**：
  - `lapse_codes`：`principal_expired`、`session_expired`、`browser_inactive`、`host_stopped`、`server_stopped`、`bootstrap_replaced`、`native_bootstrap_replaced`、`unknown_session`、`not_found`。
  - `terminal_panel_state_by_code`：`session_closed` / `unknown_session` / `not_found` / `principal_expired` / `session_expired` -> `"ended"`；`runtime_replaced` -> `"replaced"`；`unauthorized` / `invalid_lease` / `principal_mismatch` / `origin_refused` -> `"error"`。
- **v2 结构化载荷**：`table`（`StructuredTable` -> `<DataTable>`）、`input_options`（2–4 个 `ClarificationOption`）、`handoff`（已填/待补/受限字段与 `can_undo`），以及本地开发用的 `debug_trace`（含 `first_route_kind`、`stop_reason`、`stage_timings`、`tool_timings`、`checks`）。

前端安全交互与悬浮层几何常数定义在 `frontend/src/presentation.json`：

| 常数 | 数值 | 作用 |
| --- | --- | --- |
| `overlay_z_index` | `2147483646` | 保证 Shadow DOM 面板位于后台抽屉与弹窗之上 |
| `launcher_inset` | `20` | 悬浮球边缘留白（px） |
| `launcher_size` | `48` | 悬浮启动器宽高（px） |
| `approval_visibility.min_visible_ratio` | `0.9` | 批准点击前卡片在裁剪区内的最低可见比例 |
| `approval_visibility.min_visible_ms` | `400` | 审批卡片连续稳定露出最短时间（ms） |
| `start.final_statuses` | `[401, 403]` | 表示宿主登录态失效、停止重试的终端 HTTP 状态码 |

## 五、系统硬性上限

| 边界项 | 硬上限 | 来源模块 |
| --- | --- | --- |
| 单次输入字符数 | `2000` 字符 | `panel_contract.json` / 网关校验 |
| 单次 POST 请求体（`MAX_BODY_BYTES`） | `1 MiB`（`1,048,576` 字节） | `transport/gateway.py`、`transport/asgi_gateway.py` |
| 单帧事件上限（`_MAX_EVENT_BYTES`） | `256 KiB` | `transport/protocol.py` |
| 单页 DOM 观测控件数 | `200`（`max_elements`） | `browser_contract.json` |
| 单轮临时 `TurnTables` SQLite | `36` 张表、`5000` 行/表、`128` 列、`1.5s` 查询超时 | `execution/turn_tables.py` |
| `<DataTable>` 导出上限 | `24` 列、`2000` 行、`300` 字符/单元格 | `execution/turn_tables.py` / `panel_view.py` |
| 单轮模型步数上限 | `24`（核心默认）/ `33`（`YudaoTurnExecutor`） | `panel_contract.json` / `page_prompts.py` |
