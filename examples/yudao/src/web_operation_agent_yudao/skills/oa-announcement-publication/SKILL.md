---
name: oa-announcement-publication
description: >-
  发布 OA 公告（oa_announcement_create）、发起 OA 办公用品领用/借用申请（oa_supply_apply_create），
  及新建或全量合并更新 OA 日程安排（oa_schedule_create/oa_schedule_update）；与系统通知记录区分。
---

# 发布 OA 公告与管理办公日程/用品申请

**适用目标**：按原生下属规则发布 OA 公告（`oa_announcement_create`），提交 OA 办公用品领用/借用申请（`oa_supply_apply_create`），以及新建或全量合并更新 OA 日程（`oa_schedule_create`/`oa_schedule_update`）。

**相邻目标**：容易混淆的目标是创建系统通知公告（系统管理记录，不建立接收关系，区分见 references/notice-announcement-identity.md）；会议室预约（`oa/meeting-room-booking`）或其他 OA 审批流程请走页面原生表单预填交接；发送站内信不在本目标内。

**所需用户信息**：OA 公告需标题、完整正文、公告类型、优先级和置顶状态；办公用品申请需领用日期（规范毫秒时间戳）、使用类型（领用/借用）、领取方式（如自取）、申请事由与至少一项用品及数量（>=1）；日程管理需标题、日程类型、优先级、开始/结束时间（结束严格晚于开始）、提醒标记，更新需明确目标日程及变更字段。

**利用当前事实的流程**：
1. OA 公告发布受众在执行时按“当前账号负责部门及其子部门全部用户（排除自己）”计算；正文保留全文并展示动态受众规则。
2. 办公用品申请严格绑定用品档案与标准日期时间戳；日程校验起止时间先后，更新时先同账号完整读取原日程并保留未修改的 `participantUserIds`、`description`、`remind` 等全部字段。
3. 审批展示全部字段与关联影响；取得新批准后单次执行。

**完成条件**：由当前操作人回读新建/更新记录及接收关系或保留字段，结果不完整或不确定时不重发；预填请求交接页面表单。
