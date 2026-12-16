# 2.1.21：恢复被误删的 `_bump_premium_snapshot_after_invite`（严重回归修复）

运行镜像：`team-manage-refresh:restore-bumpfn-20260917T080641Z`。

## 事故
- 2.1.19 部署可兑换席位口径修复时，误用了一份**过期的 `team.py`** 覆盖线上文件，
  导致 `TeamService._bump_premium_snapshot_after_invite` 及
  `consume_premium_reserved_seat` 末尾的调用被整段删除。
- 但 `app/services/seat_inventory.py` 与 `app/services/redeem_flow.py` 仍在调用该方法，
  于是**每次高级席位邀请成功后抛 `AttributeError`**（生产日志已确认），
  邀请看似发出、实际落库与计数更新中断，客户"邀请成功却进不去"。

## 修复
- 还原 `_bump_premium_snapshot_after_invite`（邀请成功后即时上调本地快照的
  `pending_invites` / `occupied` / `operational_available`）。
- 还原 `consume_premium_reserved_seat` 末尾对它的调用。
- 保留 2.1.19 的席位口径修复（`paid - occupied - held`）。

## 验证
- 直接调用该方法：`pending 0→1、occupied 9→10、opavail 0`，不再抛异常。
- 重启后生产日志 `AttributeError` 计数为 0；`ready` HTTP 200。

## 数据修复（已执行）
- 卡 `BBSL-****-****-QQ9S`（客户 `7***@icloud.com`）：
  官方名单确认其从未进入任何 Team，属幽灵邀请误伤；撤销邀请时卡被销毁。
  已恢复为 `unused`、清空使用态、`AgentCodeAllocation` 复位 `allocated`，
  客户可凭原卡重新兑换（详见 `warranty_events` 审计）。

## 教训
- 覆盖线上文件前必须以线上现状为基线，禁止用过期的本地副本直接覆盖。
