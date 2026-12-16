<div align="center">

# Team 管理与代理运营平台

**ChatGPT Team 账号管理 · 车位分配 · 兑换码与质保 · 代理/经销商运营**

当前版本：`2.1.7` · FastAPI + SQLAlchemy + SQLite + APScheduler + Jinja2 + Vue

[2.1.7 发布说明](docs/release-2.1.7.md)

[部署与生产手册](docs/manual.md) · [生产验收清单](docs/production-checklist.md) · [JSON 卡密交付开发文档](docs/json-delivery-development.md) · [v1.6.2 系统审计报告](docs/system-audit-2026-08-27.md) · [集成对接说明](integration_docs.md)

</div>

---

## 项目边界与功能

### 用户前台

- 兑换码自助激活，自动选择仍有安全余量的 Team。
- 首页以“可兑换车位”展示尚未兑换的实际席位，不与代理端的可售库存混用；下方匿名滚动展示代理卡的占用/兑换状态与到期时间。
- 兑换状态和车位状态通过 SSE 实时更新；质保查询支持按天或按小时配置。
- 顶部公告横向轮播；可选 Cloudflare Turnstile 人机验证。
- 后台可单独配置兑换页卡网链接，前台按需展示获取卡密入口。

### 管理员运营后台

- Team 单个/批量导入、Token 更新、成员与邀请管理、兑换码和质保记录管理。导入以真实 `account_id` 作为空间唯一键，同邮箱的不同空间会分别保留；输入中的 `organization_id` 会先通过官方账号信息解析为真实空间 ID，无法解析时明确拒绝，批量导入同时报告重复跳过数量。JSON 导入遇到数据库中已有相同空间 ID 时会自动覆盖凭据和最新账号信息，并明确报告“新增 / 覆盖更新 / 重复跳过 / 失败”数量；覆盖不会清除席位预留、质保分流或兑换历史。管理员创建兑换码时可选择标准/高级席位，以及“首次兑换后计时”或“创建后计时”；创建兑换码本身不占席位，实际兑换时才按席位类型分配，后者支持 0–10080 分钟缓冲。
- Team 同步会优先保存官方 `seats_entitled` 可使用席位，并识别 5 小时、周、月额度窗口；官方读取失败时保留上次成功值和内部安全兜底，不会中断拉人、兑换或成员管理。
- 操作日志、审计摘要、代理、自动刷新、到期清退、公告、Turnstile、品牌和版本检查设置；按生产手册安装宿主机执行器后，可在后台一键完成备份、更新与失败回滚。
- 代理运营页面覆盖代理审核、等级晋升、卡密商品、固定下级售价、订单退款、充值卡、钱包账本、邀请码和 API Key；金额在界面统一按元展示。卡密商品可配置“兑换时占用”或“下单即锁定”席位，并支持计时缓冲、绝对失效、超期回收及质保/非质保实时库存。
- 管理员可以审核代理申请，也可在申请列表开启“新申请自动通过”；新申请必须填写 QQ 或微信联系方式，自动审核复用人工审核的邀请关系、开户和钱包创建链路，并发送结果邮件。管理员还可创建/停用/启用代理、失效会话、重置代理密码、维护等级/商品/邀请码、查看订单和账本，并执行退款或余额调账。空代理可永久删除；已有历史但余额为零且无直属下级的代理会安全注销，订单与账本继续保留。审核通过或拒绝后会按当前 SMTP 与系统名称发送结果邮件。敏感响应（充值卡、API Key、卡密下载）只在明确动作中一次性返回，并应按生产验收检查不缓存。
- 充值卡由管理员统一发行；管理员可在“系统中心 → 账户与外观 → 购卡渠道”分别配置兑换页与代理端购卡链接，代理端链接同时用于代理充值页和代理商品目录。

### 代理门户

代理登录后访问 `/agent`，并按权限使用 `/agent/level`、`/agent/recharge`、`/agent/products`、`/agent/pricing`、`/agent/invites`、`/agent/network`、`/agent/orders`、`/agent/ledger` 和 `/agent/profile`。等级页展示当前等级、充值/采购晋升进度与权益；商品页实时显示质保与非质保席位、已占用席位的最近释放时间，采购前会确认卡型、占位和计时规则；门户查询始终按当前代理账号归属过滤。下单占位商品会立即交付并锁定席位，订单详情逐卡显示缓冲期或有效期秒级倒计时、开始计时与席位释放时间。配置的缓冲分钟数只控制何时开始计算使用时长，缓冲期内仍可兑换；到固定释放时间后，无论是否兑换都会结束占位。退款后交付码立即作废，订单页不再展示或允许下载。未兑换卡到达绝对失效时间后显示“超期未兑换 · 已交付”并释放锁定席位；已兑换卡完成使用期后显示“已完成”。

代理定价采用一套明确规则：管理员维护商品标准售价和等级拿货比例，代理默认按“标准售价 × 当前等级比例”采购；代理如需向直属下级报价，只能逐商品设置固定售价，售价不得低于管理员标准售价且不设加价上限。旧百分比加价和商品等级专属价已停用。

### 已知范围与上线验收边界

- 管理员和代理均支持密码登录；邮箱验证码登录、忘记密码和重置密码流程分别使用 `/auth/forgot`、`/auth/reset` 及 `/agent/auth/forgot`、`/agent/auth/reset`。SMTP 未正确配置时，验证码/重置不能作为已验收能力。
- scoped API 提供 `/api/v1/teams/import` 导入、`/api/v1/teams` 查询全部 Team 状态和 `/api/v1/teams/{team_id}/status` 查询单个状态，使用 `X-Admin-API-Key`；导入还需要 `Idempotency-Key`。状态接口只返回脱敏快照（正常/失效、成员与席位、套餐、到期和最后同步时间），不会返回 AT/RT/ST/ID Token。请求体可直接发送 AT 文本、单个 Team JSON、Team JSON 数组或显式 `import_type` 包装。Team 导入任务会先持久化并异步执行；可通过 `GET /api/v1/teams/import/{task_id}` 查询状态。API Key 支持 scope、过期、撤销、轮换、IP/CIDR 白名单和进程内 Key+IP 限流；撤销或过期后不再显示于有效密钥列表。生产环境仍应在网关层配置跨实例限流。
- 代理关系最大深度默认为 3，可由 `AGENT_REFERRAL_MAX_DEPTH` 调整为 1–5；`AGENT_MAX_MARKUP_BPS=0` 仅作为旧配置兼容值，表示固定商品售价不设上限。上线前应验证边界、并发幂等、越权、CSRF/Origin/Referer、验证码单次使用和敏感下载 `no-store`。
- 代理注册应在灰度验收完成后再开放。上线初期可只发管理员邀请码/白名单，观察登录、审核、订单、充值和审计指标后再逐步扩大范围。

---

## 快速开始

```bash
git clone <你的仓库地址>
cd team-manage-refresh

python -m venv .venv
# Windows: .venv\\Scripts\\activate   Linux/macOS: source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env   # 仅作为配置清单；生产密钥/密码应由平台 Secret 注入
# 编辑 .env，至少替换所有 CHANGE_ME_* 占位符

python init_db.py
python -m uvicorn app.main:app --host 0.0.0.0 --port 8008
```

本地访问：

- 用户兑换页：`http://localhost:8008/`
- 管理员登录页：`http://localhost:8008/login`
- 管理员控制台：`http://localhost:8008/admin`
- 代理登录页：`http://localhost:8008/agent/login`
- 代理门户：`http://localhost:8008/agent`

`ADMIN_PASSWORD` 仅作为首次初始化的管理员密码来源，必须使用明确的强密码占位符并只从环境/平台 Secret 注入；不要把实际密码写入 README、`.env.example`、镜像或 Git。统一账号初始化默认使用 `SUPER_ADMIN_EMAIL=admin@admin.com`、`SUPER_ADMIN_USERNAME=admin`，首次登录后应立即改密。若使用统一账号，管理员也可使用邮箱或用户名登录；旧版 password-only 兼容入口仅用于迁移，不应作为生产长期方案。

详细部署、SQLite 备份/恢复、Docker/containerd 持久化、升级回滚与灰度步骤见 [docs/manual.md](docs/manual.md)。环境变量完整清单见 [.env.example](.env.example)，Webhook 集成见 [integration_docs.md](integration_docs.md)。

### API Key 调用示例

在“系统中心 → API Key”创建“导入与查询”用途的密钥，并立即保存只显示一次的明文。调用时必须使用 `X-Admin-API-Key`，提交导入还必须携带每次唯一的 `Idempotency-Key`：

```powershell
$env:TEAM_ADMIN_API_KEY = 'tm_创建后显示的完整密钥'
$headers = @{
  'X-Admin-API-Key' = $env:TEAM_ADMIN_API_KEY
  'Idempotency-Key' = [guid]::NewGuid().ToString()
}
# 直接提交 AT
$task = Invoke-RestMethod -Method Post -Uri 'https://team.gptshop.xyz/api/v1/teams/import' -Headers $headers -ContentType 'text/plain' -Body 'YOUR_ACCESS_TOKEN'

# 或提交完整 Team JSON 文件
$headers['Idempotency-Key'] = [guid]::NewGuid().ToString()
$task = Invoke-RestMethod -Method Post -Uri 'https://team.gptshop.xyz/api/v1/teams/import' -Headers $headers -ContentType 'application/json' -Body (Get-Content '.\team.json' -Raw)
Invoke-RestMethod -Method Get -Uri "https://team.gptshop.xyz/api/v1/teams/import/$($task.task_id)" -Headers @{ 'X-Admin-API-Key' = $env:TEAM_ADMIN_API_KEY }

# 查询系统中的 Team 状态（需要 team.read 或 team.status）
$readHeaders = @{ 'X-Admin-API-Key' = $env:TEAM_ADMIN_API_KEY }
Invoke-RestMethod -Method Get -Uri 'https://team.gptshop.xyz/api/v1/teams?page=1&per_page=100' -Headers $readHeaders
Invoke-RestMethod -Method Get -Uri 'https://team.gptshop.xyz/api/v1/teams/15/status' -Headers $readHeaders
```

提交导入需要 `team.import`，查询任务状态或 Team 状态需要 `team.read` 或 `team.status`。密钥明文无法从数据库恢复；遗失后应在后台轮换，并替换调用方保存的旧密钥。

---

## 安全底线

- 生产环境必须使用 HTTPS，并设置 `SESSION_COOKIE_SECURE=True`。
- `SESSION_SECRET_KEY` 仅用于签名 Session/验证码摘要，`ENCRYPTION_KEY` 仅用于加密 Token、API Key HMAC 等敏感数据用途；两者必须是不同的随机高强度值。不要仅依赖兼容用的 `SECRET_KEY` 回退值。
- `ADMIN_PASSWORD`、`SUPER_ADMIN_INITIAL_PASSWORD`、SMTP 加密密码、Token、Webhook/API Key 等只从 Secret 管理系统或运行环境注入；日志、备份清单和截图不得出现明文。
- SQLite 适用于单实例部署。不要在没有明确迁移到服务型数据库和重新设计调度/锁的情况下横向扩容；APScheduler 定时任务也要求单实例。
- 备份必须经过完整性校验和恢复演练；生产升级先备份、再停写/迁移、再灰度，保留可启动的上一版本用于回滚。

## 测试

```bash
python -m pytest -q
```

本版本的回归范围与结果见 [2.1.7 发布说明](docs/release-2.1.7.md)。测试通过不等于生产验收通过；请按 [docs/manual.md](docs/manual.md) 和 [docs/production-checklist.md](docs/production-checklist.md) 逐项留下证据。测试、部署文档和开发记录不会复制进生产运行镜像。

## 目录结构

```
app/              # 应用代码 / 路由 / 模板 / 静态资源
deploy/            # systemd 等生产部署单元
scripts/           # 宿主机更新执行器和维护脚本
tests/             # 回归测试套件
docs/manual.md     # 部署、运维、备份、恢复、灰度和回滚手册
integration_docs.md# Webhook 集成与安全对接说明
init_db.py         # 数据库初始化脚本
```

## 许可

见 [LICENSE](LICENSE)。


