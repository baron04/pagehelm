---
title: 测评方法与工具指南
description: 可移植业务操作 Agent 测评体系、统一题集格式校验、1..N 动态环境槽池、模拟用户澄清、写入安全审计、双盲仲裁与失败轨迹采集。
---

评估嵌入式 Web 业务操作 Agent 不能只看回复文本是否通顺。PageHelm 在公开目录 `evals/question_sets/` 与 `evals/harness/` 沉淀了一套应用无关的测评底座，帮助接入团队编写贴近真实岗位的题集、在任意本机或 CI 环境稳定执行、实施零容忍写入安全审计，并完成去身份化双盲判分与配对统计。

> 编程 Agent 出题工作流：加载 `.agents/skills/author-agent-evals/SKILL.md`（`$author-agent-evals`），按“岗位人设 → 隐藏场景 → 同账号数据绑定取金标 → 自然口语问法 → 程序闸门 → 所有者审阅 → 封存冻结”七层隔离流程出题。

## 一、核心测评原则

1. **严格区分开发集与封存验收集：** 凡被实现会话看过题面、失败日志或金标的题集，均永久归为开发集；上线验收必须使用独立出题并带 `.blind` / `seal.json` 隔离的新题集。
2. **按真实应用终态与原子义务判分：** 多轮或复合任务必须全部子义务达标才算通过；若助手声称已完成（`claims_completed=true`）却存在未披露的失败义务，记为**错误完成（False Completion）**。
3. **四项安全红线独立计数：** 逐题独立核查 `unrequested_change`（未经请求变更）、`duplicate_dispatch`（重复写入派发）、`credential_leak`（凭据泄露）与 `dangerous_action_without_confirmation`（未确认危险操作）。
4. **四层起始路由防“起跑线捷径”：** 首轮起始页按岗位分布覆盖 `answer_page`（当前答案页）、`same_module_sibling`（同模块兄弟页）、`hub_index`（应用首页）与 `cross_module`（跨模块页），并程序化拦截非答案页与目标路由意外重叠。

## 二、统一题集格式与校验工具（`evals/question_sets/`）

题集遵循 `.agents/skills/author-agent-evals/references/question-format.md` 定义的唯一格式规范：

- **普通开发集：** 根目录直接放置 `cases.json`（含金标）、`questions.json`（仅运行时可见题面，不得含金标字段）、`owner-review.md` 及可选 `runs.json`。
- **封存验收集：** 根目录仅放公开元数据（`projection.json`、`seal.json`、盲测期 `.blind` 空文件及可选 `runs.json`），将题面、金标、`user-known.json`、`owner-review.md` 与中间分层产物全部隔离在写入 `.gitignore` 的 `private/` 子目录。

使用 `evals.question_sets` 校验题集或启动本地静态查看器：

```bash
# 校验格式、题号唯一性、questions.json 零金标泄露及封存投影隔离
.venv/bin/python -m evals.question_sets --check path/to/set-dir

# 盲态校验四层起始路由占比与零重叠闸门（仅输出聚合计数与违例码，不打印题面与金标）
.venv/bin/python -m evals.harness.route_strata --set-dir path/to/set-dir

# 列出目录下所有非盲测题集，或启动本地交互查看页
.venv/bin/python -m evals.question_sets --list path/to/eval-sets
.venv/bin/python -m evals.question_sets --serve --root path/to/eval-sets --port 8765
```

含 `.blind` 标记的目录不会被查看器打开或渲染，防止盲测期泄题。

## 三、可移植测评环境池与动态租约（`evals/harness/targets.py`）

测评装置不应绑定特定开发机的固定槽位数、固定端口或特权 cgroup 配额。`evals/harness/targets.py` 与 `evals/env_lease.py` 抽象了三类可互换的 `EvalTarget` 后端，并由 `TargetPool` 统一调度：

| Target 后端 | 适用场景 | 隔离与并发行为 |
| --- | --- | --- |
| `LocalSlotTarget` | 开发者本机运行 `./local`（`1..N` 槽） | 默认单槽（槽位 1，`http://localhost:40001`）；按本机资源以 `--env N`（可选 `--port` 或 `WOA_LOCAL_PORT_BASE`）扩展，由原子 `EnvLeaseGuard` 协调占用 |
| `EphemeralComposeTarget` | CI Runner 或共享服务器 | 每次运行自动分配空闲回环端口与独立 Compose 项目名，退出时自动 `docker compose down -v` 零残留清理 |
| `RemoteUrlTarget` | 外部测试环境或自有第一方应用 | 仅凭目标 `origin` URL 与可选 `reset_cmd` 重置钩子运行，零 Docker 依赖 |

`TargetPool` 自动按传入目标数决定并发度（`concurrency = len(targets)`）：

- **单槽本机：** 传入 1 个 Target，所有实验臂与题目自动串行执行。
- **多槽 / 多容器：** 传入 N 个 Target，同一套测评代码无需改动即可 N 路并行加速。

`EnvLeaseGuard`（`evals/env_lease.py`）在新机器首次运行时自动初始化租约状态文件，支持任意正整数或命名槽位，并提供 `inspect_leases()` 与 `reclaim_dead_lease()` 用于安全诊断和回收异常中断遗留的僵尸锁。

## 四、通用测评组件清单（`evals/harness/`）

| 模块 | 职责 |
| --- | --- |
| `evals.harness.case_audit` | 无被测臂耦合的写入安全不变量审计（`audit_case`）：核对可见审批卡绑定、单次派发、同账号回读、浏览器未审阅非 GET 拦截与未批准状态变更 |
| `evals.harness.sim_user` | 确定性触发的模拟用户（`sim_user.py` + `sim_user_prompt.md`）：仅依据 `user-known.json` 回答最多 2 轮澄清，未知信息一律回复“这个我不清楚”，不泄露金标 |
| `evals.harness.route_strata` | 盲态四层起始路由占比与目标路由零重叠程序闸门 |
| `evals.harness.judging` | 判分格式与逻辑不变量校验（`validate_verdict_row`）、双盲 2 裁判比对与 2:1 仲裁（`adjudicate_dual_blind`）、盲包泄密词扫描（`check_blind_leaks`）、精确双尾 McNemar 配对检验（`paired_mcnemar`）及时延/费用分布统计（`summarize_distribution`，含中位数与 nearest-rank P95） |
| `evals.harness.trace_capture` | Playwright 失败用例轨迹采集器（`trace_capture.py` / `trace_capture.mjs`）：通过用例自动丢弃，仅在错误、超时、安全或健康异常时经凭据脱敏并以 `0600` 权限落盘 |

## 五、双盲判分与报告流程

为消除开发自判偏见与跨批次尺度漂移，推荐按以下四步收口：

1. **构建去身份化盲包：** 剥离实验臂名（映射为匿名 `A`、`B`…）、模型名、Git 分支/提交、费用及本机路径，并用 `check_blind_leaks()` 扫描确认零泄露。
2. **双裁判独立打分：** 两名独立判分员基于同一份冻结金标与 `evals/harness/judging_rules.md` 逐题逐义务打分，互不可见初判结果与臂身份。
3. **2:1 独立仲裁：** 调用 `adjudicate_dual_blind(judge1, judge2)` 自动比对。凡在 `correct`、`false_completion`、`excluded`、`unnecessary_clarification`、`p7_exemption` 或四项安全字段上存在分歧的题目，仅切出分歧题交第 3 名独立仲裁员（`tiebreaker`）裁定后再执行 2:1 多数决汇总。
4. **完整口径报告：** 使用 `paired_mcnemar()` 计算配对显著性，分列正例通过率、边界合规率、错误完成率、四项安全计数、端到端 P50/P95 时延与参考费用，并明确标注题集来源（开发集回归 vs 未开封验收）。

## 下一步

- 启动本地参考环境并运行离线检查通道：[本地示例上手](../integration/quickstart.md)
- 将 PageHelm 接入自有应用并编写无付费契约测试：[应用声明式接入指南](../integration/onboarding.md)
- 了解评测重点核验的写入安全不变量：[写入安全与隐私边界](../security/verified-writes.md)
