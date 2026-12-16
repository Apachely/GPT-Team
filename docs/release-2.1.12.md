# 2.1.12：分销商 CDK 模块并入 + 代理 CDK 生成 500 修复（生产已部署）

本版本为生产环境当前运行的完整源码汇总。运行镜像：`team-manage-refresh:distributor-cdkfix-20260914T053951Z`。

## 代理 CDK 生成 500 修复
- `create_agent_cdk` 在校验查询（幂等键、`db.get(Account)` 等）后直接 `async with db.begin()`，
  由于校验查询已自动开启隐式事务，导致
  `InvalidRequestError: A transaction is already begun on this Session.` → 每次生成都 500，
  `agent_cdks` 长期为空。
- 修复：在打开显式事务前补 `await db.rollback()`，与同批 CDK 接口一致。
- 验证：直接调用已部署路由成功返回明文卡密，余额正确扣减，验证后已回滚清理。

## 分销商 CDK 模块（并入）
- 本版本并入生产已部署的分销商/内部导入 CDK 模块（`app/services/imported_cdk.py`、
  提货价、分销授权与定价字段、`ManualInventoryItem` 相关投影、代理 CDK/订单列表筛选等）。
- 该模块此前已在生产镜像 `team-manage-refresh:distributor-9f933dc-20260914` 中运行；
  本版本一并入库，确保仓库源码与生产一致。

## 兼容性
- 仅修正事务边界并补充既有模块源码，不改变卡密、订单、质保绑定的历史语义。
