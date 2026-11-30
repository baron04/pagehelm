---
name: product-brand-maintenance
description: >-
  维护商城商品品牌（创建或修改品牌）、无损修改商城商品 SPU 顶层标量（product_spu_update，保留 skus/轮播图/配送方式）、
  流转优惠券模板启停、向指定会员发放优惠券（promotion_coupon_send）、关闭秒杀活动或商家回复商品评价
  （product_comment_reply）。不上传图片、不删除活动；与商城分类、ERP 产品区分。
---

# 维护商城品牌、商品 SPU、评价回复与营销优惠券

**适用目标**：建立或修改商城商品品牌档案（`product_brand_create`/`product_brand_update`），无损修改既有商城商品 SPU 顶层标量字段（`product_spu_update`，自动保全既有 `skus`/`sliderPicUrls`/`deliveryTypes`），开启或关闭既有优惠券模板（`promotion_coupon_template_status`），按模板向指定商城会员发放优惠券（`promotion_coupon_send`），关闭进行中的秒杀活动（`promotion_seckill_activity_close`），以及为商城商品评价发送商家回复（`product_comment_reply`）。

**相邻目标**：容易混淆的目标是创建商城分类（见 `product-category-creation`）；ERP 产品维护（进销存物料档案，区分见 references/mall-erp-identity.md）；修改优惠券面额/门槛或删除活动（本包只流转启停/关闭状态，删除未关闭秒杀活动会被后端拒绝）。

**所需用户信息**：创建品牌需名称、既有图片地址、排序和开启状态；修改品牌需目标品牌和修改字段新值；优惠券模板状态变更需模板名称与目标状态（`开启`/`关闭`）；秒杀活动关闭需活动名称（不可逆，需先说明影响并取得确认）；商家回复评价需唯一目标评价（ID 或精确评价信息）与完整回复正文 `replyContent`。

**利用当前事实的流程**：
1. 按当前账号索引定位确切品牌、优惠券模板、秒杀活动或商品评价；同名/多条评价歧义时按 references/disambiguation.md 消歧，由用户选定。已处于目标状态或评价已回复时按实际约束说明，不盲目重发。
2. 品牌图片只接受用户提供的既有地址，不生成、上传或下载；修改或回复保留正文原文与既有字段不变。
3. 完整目标与变化进入新审批，等用户确认。

**完成条件**：批准后只派发一次，用返回编号同账号回读核对状态、品牌字段或 `replyStatus=true` 与 `replyContent` 一致。前值在审批期间变化即停止；超时或未知效果不重发。只问结构或步骤时解释并读取；预填请求交接页面。
