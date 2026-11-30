---
name: fms-accounting-maintenance
description: >-
  维护 FMS 财务基础配置与记账凭证：新增或修改常用摘要（fms_digest_create/update）、
  会计科目（fms_subject_create/update，全量合并未提及字段与辅算/币种）及录入借贷平衡的记账凭证（fms_voucher_create）。
---

# 维护 FMS 会计配置与记账凭证

**适用目标**：在指定财务账套下新增或修改常用摘要（`fms_digest_create`/`fms_digest_update`）、新增或全量合并修改会计科目（`fms_subject_create`/`fms_subject_update`），以及录入至少两条分录且借贷平衡的记账凭证（`fms_voucher_create`）。

**相邻目标**：修改既有记账凭证、期末结账或凭证审核不在此包直接修改，请转目标页面原生表单预填交接或核对审核动作；ERP 资金收付款单属于 `erp-warehouse-maintenance`。

**所需用户信息**：所属账套（单账套自动绑定，多账套需用户明确）；常用摘要需摘要内容或修改目标与新内容；会计科目需编码、名称、类别、明细分类与余额方向；记账凭证需凭证字、凭证号（>=1）、凭证日期与至少两条分录（摘要、科目、借/贷方金额）。

**利用当前事实的流程**：
1. 绑定 `accountSetId`，所有读写（含 `/get` 回读与查重）均显式携带 `accountSetId`；存在多账套或同名科目歧义时先追问，不猜。
2. 更新常用摘要或会计科目时，同账号完整读取原记录，将未提及的 `accountSetId`、`auxiliaryTypeIds`、`currencyIds`、`quantityAccounting`、`quantityUnit`、`cash`、`code`、`category`、`balanceDirection` 等完整合并保留。
3. 录入记账凭证前确定性核算总借方等于总贷方且大于 0，分录不平衡直接拒绝；批准后单次执行。

**完成条件**：批准后只派发一次，同账号带 `accountSetId` 回读核对摘要内容、科目属性及未修改保留项，或凭证分录条数与借贷合计金额；结果不确定时不重发。只问流程或查询账簿期间时如实说明并查询，预填请求交接页面表单。
