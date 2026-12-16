# 2.1.19：可兑换席位口径修正（待接受邀请、官方暂留席位不再计入）

运行镜像：`team-manage-refresh:seat-held-fix-20260916T184103Z`。

## 问题
- 母号前台"高级可兑换"把官方已发出、待接受的邀请，以及官方"暂留(held)"席位
  也算成可分配，导致显示比真实可分配数多 1 个甚至更多。
- 例：Team 11 官方 `paid=13 / 已分配 8 / 暂留 4 / available 1`，其中 available
  那 1 个已被一个待接受邀请占用，但前台仍显示"可兑换 1"，下一个号继续被打进去，
  邀请发不进去、卡住不回传。

## 修复
- 可分配席位的统一口径改为 `paid - occupied - held`（等价于 `available - 待接受邀请数`），
  并始终与官方 `available` / `operational_available` 取最小值：
  - `app/services/team_seat_snapshot.py`：`operational_available` 扣减 `held`；
  - `app/services/team.py`：`_seat_inventory_values` 扣减 `held`（前台/后台显示与分配判定）；
  - `app/register/workspace_allocation.py`：`free_seats` 扣减 `held`。
- 待接受邀请(`pending_invites`)此前已计入 `occupied`；本次同时排除官方 `held`。

## 验证（部署后实测）
- Team 11：13/9/4 → 前台 **可兑换 0（已满）**；
- Team 4：7/4/3 → **0**；Team 5：4/3/1 → **0**；Team 2：22/16/0 → **6（可用）**。

## 兼容性
- 只收紧"可分配"口径，不改卡密、订单与质保绑定历史语义。
