# 2.1.17：撤回/清退释放质保绑定 + 邀请前官方席位硬闸（含换绑）（生产已部署）

运行镜像：`team-manage-refresh:seat-gate-full-20260914T150202Z`。在 2.1.16 基础上补齐两处。

## 一、撤回/清退成员后未释放多账号质保绑定
- **问题**：管理员后台撤回邀请、或自动清退非授权成员时，只把 Team 邮箱映射标记为已移除，
  而通过**多账号质保卡**加入的成员其 `WarrantyBinding` / `RedemptionRecord` 仍有效，
  前台仍显示"该邮箱已绑定"，无法重新绑定/换绑。
- **修复**：新增 `release_member_warranty_binding(team, email)`，在
  `revoke_team_invite`（后台撤回）与 `kick_unauthorized_team_member`（自动清退）成功后调用，
  释放该成员在本母号下的有效质保绑定并撤销记录。

## 二、邀请前官方实时席位硬闸（**换绑同样适用**）
- **问题**：邀请前只比对本地 `remote_member_count` / `manual_limit`（快照最多滞后约 1 分钟）。
  之前"同母号换绑"被豁免了这个闸门——但一旦上游把腾出的席位放进 `held`（托管）而非 `available`，
  新邀请不会复用旧席位，而是让订阅**静默扩席并计费**，且新账号实际进不去。
- **修复**：`TeamGateway.live_seat_available()` 在**发邀请前直接读官方 `/subscriptions` 当前
  `available`**；`available=0` 一律拒绝——**新增、跨团换绑、同团换绑都不例外**，
  只有已付费的订单预留席位豁免。读取失败时回退快照判定，不误放。
- **验证**：Team 4（`prolite available=0`）→ 拦截；Team 11（`available=1`）→ 放行。

## 数据修复（已执行）
- `m***@icloud.com`（Team 4，卡 693）：撤回官方邀请，释放绑定与记录，退还 1 次（3→2）。
- `c***@outlook.com`（Team 11，卡 667）：官方侧无此邀请，释放绑定与记录，退还 1 次（6→5）。
- 两者现可在前台重新发起兑换。

## 兼容性
- 不改变卡密、订单、质保绑定的历史语义；不新增数据库表。
