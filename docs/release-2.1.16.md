# 2.1.16：撤回/清退释放质保绑定 + 邀请前官方实时席位硬闸（生产已部署）

运行镜像：`team-manage-refresh:seat-gate-20260914T080926Z`。

## 一、撤回/清退成员后未释放多账号质保绑定（导致"撤回后仍不能绑定"）
- **问题**：管理员在后台撤回邀请、或自动清退非授权成员时，只把 Team 邮箱映射标记为已移除，
  而通过**多账号质保卡**加入的成员其 `WarrantyBinding` / `RedemptionRecord` 仍为有效，
  于是前台仍显示"该邮箱已绑定，无需重复兑换"，无法重新绑定或换绑。
- **修复**：新增 `release_member_warranty_binding(team, email)`，在
  `revoke_team_invite`（后台撤回）与 `kick_unauthorized_team_member`（自动清退）成功后调用，
  释放该成员在本母号下的有效质保绑定并撤销记录（`remote_removed=True`，不回改母号计数）。

## 二、发邀请前缺少官方实时席位硬闸（导致"没位了还能打进来 / 静默扩席扣费"）
- **问题**：邀请前只比对本地 `remote_member_count` / `manual_limit`，而本地容量快照最多滞后约 1 分钟；
  并发换绑会腾出空位、或代理本地占用低于官方已计费席位时，系统会误判"仍有空位"并发邀请，
  被 OpenAI **静默扩席并扣费**（`available=0` 仍发出邀请）。
- **修复**：新增 `TeamGateway.live_seat_available(team, seat_type)`，在**发邀请前直接读取官方
  `/subscriptions` 的当前 `available`** 作为硬闸；`available=0` 则拒绝发送。
  同团换绑（腾出旧席位）与订单预留席位（已付费预留）豁免。实时读取不可用时回退到快照判定。
- **验证**：对多个母号实测，闸门值与官方实时 `available` 完全一致
  （Team 5/4 available=0 → 拦截；Team 2/11 available=1 → 放行）。

## 数据修复（已执行）
- 受影响账号 `w***@icloud.com`（Team 5）、`s***@icloud.com`（Team 11）：
  官方侧确认邀请从未真正生成（`present=False`），已释放其无效质保绑定并**退还各消耗的 1 次**。
- 两账号现可在前台重新发起兑换/换绑。

## 兼容性
- 不改变卡密、订单、质保绑定的历史语义；不新增数据库表。
