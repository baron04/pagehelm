---
name: erp-warehouse-maintenance
description: >-
  维护 ERP 仓库与结算账户资料，审批/反审批 ERP 业务单据（erp_document_status），
  或新建 ERP 采购订单（erp_purchase_order_create）、销售订单（erp_sale_order_create）与采购入库单（erp_purchase_in_create）。
---

# 维护 ERP 仓库、结算账户与单据流转/新建

**适用目标**：建立或修改 ERP 仓库（`erp_warehouse_create`/`erp_warehouse_update`）与结算账户（`erp_account_create`/`erp_account_update`），审批或反审批 ERP 业务单据（`erp_document_status`），以及新建 ERP 采购订单（`erp_purchase_order_create`）、销售订单（`erp_sale_order_create`）与采购入库单（`erp_purchase_in_create`）。

**相邻目标**：容易混淆的目标是设为默认仓库/默认账户（普通资料修改不支持，但保留既有 `defaultStatus`）；修改既有采销/出入库单据明细或创建其它单据/退货单请转对应页面原生表单预填交接；维护 ERP 产品与客户/供应商见各自维护包。

**所需用户信息**：仓库或结算账户创建需名称、排序和开启状态；单据审批/反审批需单据类型、单号 `no` 和动作（`审批`/`反审批`）；新建采购订单/销售订单需供应商/客户、订单日期与至少一条商品明细（自动推导 `productUnitId`）；新建采购入库单需关联已审核采购订单 `order`、入库日期、目标仓库与入库明细（须绑定结算账户，未指定时使用唯一默认账户，无默认账户须追问）。

**利用当前事实的流程**：
1. 按确切名称或单号定位仓库、账户、供应商、客户、产品、关联订单及仓库，同名时按 references/disambiguation.md 消歧；禁止对未审核采购订单生成采购入库单，禁止越权篡改产品计量单位或超订单数量入库。
2. 仓储费、搬运费与单据金额/单价以元为单位，见 references/erp-units.md。单据若已处于目标状态直接拒绝说明。
3. 资料修改只提交明确新值，保留既有字段与原备注；反审批与新建入库/订单在审批卡展示全部字段、明细行及连带库存/结算效应。
4. 等待新的完整审批；批准后重读前值，变化即停止。

**完成条件**：只派发一次并通过同一账号回读状态、单据表头及全量明细行确认一致。无法核实或结果不确定时保留记录并停止，不自动重试。说明、查询和表单预填请求继续完成。
