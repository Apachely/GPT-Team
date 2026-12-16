# 2.1.10：成员守卫死锁修复（生产已部署）

本版本在 2.1.9 基础上汇总生产环境已完成验证的全部修复，重点是**非授权成员清退被永久卡死**的根因修复。
运行镜像：`team-manage-refresh:guard-reclaim-20260914T032434Z`。

## 成员守卫死锁修复（本版核心）
- **问题**：非授权成员清退定时任务每分钟报 10 次 `删除成员失败`（409 `该账号仍有处理中或待核查的成员操作`），
  `scanned=2 kicked=0 failed=2` 原地循环，两个本应清退的成员永远踢不掉。
- **根因**：`warranty_member_guards` 中的锁行由一次性外部持有者（owner 前缀 `external:`）占用。这类持有者
  没有后台 reconciler 认领，且 `_release_guards` 会跳过 `uncertain` 阶段，导致 `invite_confirmed` /
  `uncertain` 的锁一旦残留就**永久无法释放**；而 `_acquire_member` 只比对 owner、不检查 `lease_until`，
  于是后续每次清退都被 409 挡回。
- **修复**：`_acquire_member` 允许回收「owner 为一次性 `external:` 且租约已过期」的孤儿锁；
  操作持有者（owner == `WarrantyOperation.id`）仍由操作 reconciler 管理，**永远不会被抢占**。
  既恢复清退，又保留对真实在处理中操作的护栏。
- **验证**：重启后清退任务连续多轮 `failed=0`（含 `scanned=3 kicked=3`、`scanned=1 kicked=1`），
  重启后 `删除成员失败` 计数为 0，两个残留成员已转为 `removed_unauthorized`。

## 清退与误踢防护（承 2.1.9）
- 非授权成员清退跳过已删除/失效母号，避免对无法处理的残留身份每轮空跑失败。
- 保留 `RECONCILE_ABANDON_ENABLED = False` 安全开关，不自动批量释放邀请。

## 席位分配与队列自愈（承 2.1.9）
- 高级席位准入以母号官方快照真实可分配席位（`operational_available`）为准，不再只用本地 `manual_limit`。
- 有真实余量的母号之间随机分配；标准席位有界补发核对（`standard_seat_reinvites`，最多 2 次、间隔 1800 秒）。
- 修复 `WarrantyBinding.updated_at` 缺失导致的自动核对崩溃；新增待核对任务自愈（在场补记成功、缺席释放卡密）。
- 邀请码层级/归属按当前父链实时重算。

## 代理、注册与后台（承 2.1.9）
- 注册失败按白名单回显具体原因；邀请码第 5 层统一提示“您没有权限创建邀请码”。
- `purge_empty_agents.py` 只清理 `status='active'` 且无申请记录的正式代理，不再误删待审核账号。
- 母号“可售库存来源”改为“自动读取（按官方已开通席位）/ 手动设置可售上限”。

## 本版同步内容
- 同步生产运行中的完整 `app/`、`scripts/`、`tests/`、`deploy/`、`frontend/` 源码与控制台构建产物。
- 纳入生产已存在的销售/手工库存模块（`sales_delivery_admin`、`manual_inventory`、`sales_statistics`、
  `card_usage`、`list_query` 及前端 `SalesStats`、`codeGeneration`、`listQuery`）。

## 兼容性
- 不修改既有卡密、订单与质保绑定的历史语义；无新增数据库表。
