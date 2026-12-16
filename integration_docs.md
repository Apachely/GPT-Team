# 集成对接说明

本文档说明库存预警 Webhook 和 scoped Team API 的最小安全约定。它不替代 [部署手册](docs/manual.md) 或生产验收清单。

## 1. 低库存 Webhook

管理员在 `/admin/settings` 的库存预警设置中配置：

- Webhook URL：必须是受控的 HTTPS 端点；不要把真实 URL 写入 Git、截图或日志。
- 低库存阈值：当系统总可用车位小于等于阈值时触发。
- 可选 API Key：通过请求头 `X-API-Key` 传递；只从 Secret 注入并按接收方策略轮换。

当前通知服务发送 `POST` JSON，示例结构如下：

```json
{
  "event": "low_stock",
  "current_seats": 3,
  "threshold": 10,
  "message": "库存不足预警：系统总可用车位仅剩 3"
}
```

接收方应：

1. 仅允许来自已知出口或网关的 HTTPS 请求，并校验认证头；
2. 对事件做幂等处理（可按事件类型、时间窗口和当前库存值去重）；
3. 快速返回 2xx，将耗时工作放入接收方队列；
4. 不在响应、日志或工单中回显 Token、邮箱、卡密或 Webhook Secret；
5. 对 URL、API Key 和接收日志执行最小权限、轮换和访问审计。

当前应用侧没有在配置示例中暴露独立 `WEBHOOK_URL`/`WEBHOOK_API_KEY` 环境变量；设置页面会将其存入应用设置。平台如需以 Secret 注入，应通过受控部署/管理流程写入配置，不要把明文放进仓库或镜像。Webhook 发送失败会记录安全的错误摘要并返回失败状态，不应据此认定补货已完成。

## 2. Scoped Team API

管理员在 `/admin/api-keys` 创建 scoped Key。完整 Key 只在创建响应中返回一次，随后只保留前缀、scope、状态、过期时间和最后使用时间。当前允许的 scope：

- `team.import`
- `team.read`
- `team.status`

调用示例（凭据均为占位符；生产域名为 `team.gptshop.xyz`）：

```bash
curl -X POST "https://team.gptshop.xyz/api/v1/teams/import" \
  -H "X-Admin-API-Key: <SCOPED_API_KEY_FROM_SECRET_MANAGER>" \
  -H "Idempotency-Key: import-2026-08-24-0001" \
  -H "Content-Type: application/json" \
  -d '{"import_type":"single","access_token":"<TOKEN_FROM_SECRET_MANAGER>"}'
```

也可以将 AT 作为 `text/plain` 请求体直接提交，或将单个 Team JSON/JSON 数组原样作为 `application/json` 请求体提交。显式包装时，single 导入需要 Access/Refresh/Session Token 之一，batch/json 导入需要批量内容。服务只返回 Team ID、结果 ID 或统计汇总，不应回显 Token。

读取 Team 状态：

```bash
# 全部 Team（支持 ?status=expired、?pool_type=normal、分页参数）
curl "https://team.gptshop.xyz/api/v1/teams?page=1&per_page=100" \
  -H "X-Admin-API-Key: <SCOPED_API_KEY_WITH_TEAM_READ_OR_STATUS>"

# 单个 Team
curl "https://team.gptshop.xyz/api/v1/teams/15/status" \
  -H "X-Admin-API-Key: <SCOPED_API_KEY_WITH_TEAM_READ_OR_STATUS>"
```

响应中的 `status`/`status_label` 可直接显示正常、已满、过期、封禁或异常；`is_valid` 为 `true` 表示凭据状态正常（包括已满但仍有效的 Team），`false` 表示已失效，`null` 表示暂时无法判定。接口只返回数据库状态快照，不返回任何 AT/RT/ST/ID Token。

JSON 导入按真实 `account_id` 识别空间；如果空间已存在，会自动覆盖凭据和最新账号资料，不会清除席位预留、质保分流或兑换历史。任务状态的 `result.summary` 会提供 `imported_count`、`overwritten_count`、`duplicate_count`、`failed_count`，以及 `team_refs`（本地 `team_id`、真实 `account_id`、Team 名称和 `outcome`），调用方可据此明确展示新增、覆盖更新、输入内重复跳过和失败数量。后台操作日志也会记录同一份安全摘要，不包含任何 Token。

### 当前能力边界

- `POST /api/v1/teams/import` 会先创建 pending 任务并返回 `202 Accepted`，后台使用独立数据库会话执行导入。
- `GET /api/v1/teams/import/{task_id}` 返回 `pending/running/completed/failed` 状态，并按 agent 隔离任务。
- Key 校验支持 scope、状态、过期、撤销、轮换和 IP/CIDR 白名单；进程内按 Key+IP 滑动窗口限流，超限返回 `429` 与 `Retry-After`。多实例生产环境仍应在网关配置共享限流。
- 任务请求载荷使用应用加密密钥保存，任务完成后清除；结果、日志和审计不包含 Token。
- `Idempotency-Key` 是导入调用的必填请求头；调用方应对网络重试复用同一个 Key，不要为同一业务重试随机生成新 Key。相同 Key 不同请求体返回 `409`。

上线前仍要验证 scope 隔离、Key 撤销/过期、IP 白名单来源、网关限流、Origin/Referer/CSRF（浏览器入口）、脱敏、审计、备份恢复和错误重试策略。

## 3. 代理等级、定价与充值卡约定

- 新代理默认进入 L0 新手等级，不享受折扣。自动等级按累计充值或累计采购任一门槛达标晋升；管理员手动等级优先于自动计算。
- 代理系统采购价由“商品标准售价 × 当前等级拿货比例”计算。旧 `product_level_prices` 和百分比转售加价已经停用，升级迁移会清理这些旧规则。
- 代理只能为直属下级逐商品设置固定售价；固定售价不得低于管理员标准售价，不设上限。未设置时，下级按自己的等级采购价结算。
- 默认邀请/结算深度为 3，可在管理员定价规则中调整到 1–5。第 3 层用于支持“下级的下级”，超过上限的邀请注册会被拒绝。
- 充值卡由管理员统一发行，充值后余额可采购全部商品。统一购卡链接保存在 `card_purchase_url`，用户兑换页和代理充值页共用；代理侧没有发行充值卡接口。
- 退款只允许管理员按现有未兑换规则执行。全额退款后分配码会作废，代理订单页显示“已退款”，下载接口返回冲突错误。

## 4. 联系与验收信息

对接方应提交：调用方名称、所需 scope、来源网段（仅作为网关策略输入）、幂等键生成/重试规则、Webhook 接收地址、告警联系人和回滚联系人。不要提交明文密码、密钥、Token 或完整 API Key；使用组织批准的 Secret 交换渠道。
