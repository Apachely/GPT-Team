# 部署、运维与上线手册

本文档覆盖本地部署、生产配置、管理员/代理操作、scoped API、SQLite 备份恢复、Docker/containerd 持久化、升级迁移、回滚和灰度发布。生产执行时请同步填写 [生产验收清单](production-checklist.md)。

> 重要：生产部署必须从已审阅的 Git 标签或固定镜像构建，不得在服务器上临时修改 Python、模板、JS、Dockerfile 或 Compose 来掩盖发布问题。SQLite、定时任务和进程内限流仍有单实例边界，不能以测试全绿替代上线验收。

## 1. 部署前原则

1. **单实例**：SQLite 文件写入和 APScheduler 定时任务均按单实例设计。不要直接横向扩容多个应用副本；多副本会产生 SQLite 写冲突和重复定时任务。若要改为多实例，必须先完成数据库、任务锁和共享存储的架构迁移并重新验收。
2. **密钥分离**：`SESSION_SECRET_KEY` 与 `ENCRYPTION_KEY` 必须是两把不同的随机高强度值。前者用于 Session Cookie/验证码摘要，后者用于 Token、敏感字段、充值卡/API Key 等加密或 HMAC。`SECRET_KEY` 只是旧部署兼容回退，不应作为生产唯一密钥。
3. **只从环境注入凭据**：`ADMIN_PASSWORD`、`SUPER_ADMIN_INITIAL_PASSWORD`、密钥、SMTP 加密密码、更新令牌、Webhook/API Key 和 Team Token 只从平台 Secret 或进程环境注入。`.env.example` 中的 `CHANGE_ME_*` 只是占位符，不能被当成实际密码。
4. **HTTPS**：生产反向代理必须终止 HTTPS，并设置 `SESSION_COOKIE_SECURE=True`。如果前端是 HTTPS 而该值为 `False`，Session Cookie 可能被明文传输；本地 HTTP 开发才可暂时关闭。
5. **先灰度、后开放注册**：上线初期关闭公开代理注册或只发放受控管理员邀请码。完成灰度验收、审计和回滚演练后，再逐步扩大代理注册范围。

## 2. 本地部署

### 2.1 安装和配置

```bash
git clone <你的仓库地址>
cd team-manage-refresh

python -m venv .venv
# Windows
.venv\\Scripts\\activate
# Linux/macOS
source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
```

编辑 `.env`：

- 开发环境可使用本地 SQLite 路径，但仍应替换所有 `CHANGE_ME_*` 值。
- `ADMIN_PASSWORD` 使用随机生成的强密码，并只通过环境/Secret 注入；不要写入 README、Shell 历史、镜像层或 Git。
- 统一超级管理员默认身份为 `SUPER_ADMIN_EMAIL=admin@admin.com`、`SUPER_ADMIN_USERNAME=admin`。建议同时设置 `SUPER_ADMIN_INITIAL_PASSWORD`，首次登录后立即修改。
- 生产必须分别设置 `SESSION_SECRET_KEY`、`ENCRYPTION_KEY` 和 `SESSION_COOKIE_SECURE=True`。
- 忘记密码、邮箱验证码和代理注册需要完整 SMTP 配置，见第 4 节。

### 2.2 初始化和启动

```bash
python init_db.py
python -m uvicorn app.main:app --host 0.0.0.0 --port 8008
```

应用启动时会创建数据库目录/表、运行自动迁移、幂等初始化管理员和注册定时任务。启动后检查日志中没有初始化/迁移错误，再访问：

- 用户兑换页：`/`
- 管理员登录页：`/login`
- 管理员控制台：`/admin`
- 代理登录页：`/agent/login`
- 代理门户：`/agent`
- 健康检查：`/health`

`/health` 只表示进程存活，不能替代数据库迁移、SMTP、定时任务和关键页面验收。

## 3. 环境变量

完整示例见 [../.env.example](../.env.example)。关键字段如下：

| 变量 | 生产要求 |
| --- | --- |
| `DATABASE_URL` | SQLite 应指向持久化卷内的 `team_manage.db`；容器示例为 `sqlite+aiosqlite:////app/data/team_manage.db` |
| `SECRET_KEY` | 旧兼容回退；不要只配置此项代替分离密钥 |
| `SESSION_SECRET_KEY` | 随机高强度值；只用于 Session/验证码等会话用途 |
| `ENCRYPTION_KEY` | 与 Session 密钥不同的随机高强度值；用于加密/HMAC 敏感数据 |
| `SESSION_COOKIE_SECURE` | HTTPS 生产必须 `True` |
| `ADMIN_PASSWORD` | 强密码占位符对应的 Secret；只从环境注入，不写入示例文件 |
| `SUPER_ADMIN_EMAIL` | 默认 `admin@admin.com`；可按组织改为受控邮箱 |
| `SUPER_ADMIN_USERNAME` | 默认 `admin` |
| `SUPER_ADMIN_INITIAL_PASSWORD` | 超级管理员首次初始化密码，只从 Secret 注入 |
| `AGENT_REFERRAL_MAX_DEPTH` | 默认 `3`，可调范围 `1–5`；第 3 层允许“下级的下级” |
| `AGENT_MAX_MARKUP_BPS` | 加价上限（基点），`0` 表示不设上限；后台可配置固定金额或百分比加价 |
| `AGENT_REGISTRATION_ENABLED` | 是否开放邀请码注册；开启后仍必须通过有效邀请码和邮箱验证码 |
| `SMTP_HOST`/`SMTP_PORT` | SMTP 服务地址和端口，常用 STARTTLS `587` 或 SMTPS `465` |
| `SMTP_USERNAME` | SMTP 登录用户名；无认证服务可留空，但必须按服务商要求验收 |
| `SMTP_PASSWORD_ENCRYPTED` | 使用 `ENCRYPTION_KEY` 加密后的密码；不填明文密码 |
| `SMTP_FROM` | 发件人地址，未设置时会回退到用户名 |
| `SMTP_TLS` | TLS 连接开关；按服务商协议设置 |
| `SMTP_STARTTLS` | STARTTLS 升级开关；587 通常为 `True`，465 SMTPS 通常为 `False` |
| `DEBUG` | 生产必须 `False` |
| `JWT_VERIFY_SIGNATURE` | 生产按实际 JWT 签发链路验收后设为 `True` |

不要在日志中打印这些变量的值。轮换 `SESSION_SECRET_KEY` 会使旧 Session/验证码失效；轮换 `ENCRYPTION_KEY` 前必须先设计旧数据解密、重加密和回滚方案，否则历史 Token、SMTP 密码、充值卡/API Key HMAC 数据可能无法使用。

## 4. SMTP、管理员和代理认证

### 4.1 SMTP 配置

邮件服务读取以下字段：

```env
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_USERNAME=mailer@example.com
SMTP_PASSWORD_ENCRYPTED=CHANGE_ME_ENCRYPTED_SMTP_PASSWORD
SMTP_FROM=mailer@example.com
SMTP_TLS=True
SMTP_STARTTLS=True
```

- STARTTLS 常见组合：`SMTP_PORT=587`、`SMTP_TLS=True`、`SMTP_STARTTLS=True`。
- SMTPS 常见组合：`SMTP_PORT=465`、`SMTP_TLS=True`、`SMTP_STARTTLS=False`。
- `SMTP_PASSWORD_ENCRYPTED` 必须是用当前 `ENCRYPTION_KEY` 加密后的值。应用不会把明文 SMTP 密码作为兼容回退，也不应将其写进工单或配置截图。
- 上线验收必须实际发送管理员重置、代理重置和代理注册验证码，并验证验证码过期、失败次数、单次消费、发送间隔和每日上限。SMTP 未验收时，不要声称忘记密码已可用。
- 管理后台提供 SMTP 连通性测试；测试通过后仍要完成真实业务邮件验收。验证码固定为 6 位、至少包含一个数字和一个字母，HTML 模板会读取当前 `site_name`，不会写死品牌名。

### 4.2 管理员登录和忘记密码

页面和主要接口：

- `GET /login`：管理员登录页面。
- `POST /auth/login`：使用邮箱/用户名 + 密码；在兼容模式下也接受旧 password-only 请求，但生产应使用统一账号。
- `POST /auth/send-code`：发送登录/重置验证码，`purpose` 为 `login` 或 `reset`。
- `POST /auth/forgot`：请求重置验证码；响应不应泄露账号是否存在。
- `POST /auth/reset`：提交邮箱、验证码、新密码和确认密码。
- `POST /auth/change-password`：已登录管理员修改密码；成功后需重新登录。
- `POST /auth/logout`、`GET /auth/status`：登出和会话状态。

统一管理员的默认身份是 `admin@admin.com` / `admin`，不是默认密码。初始密码只能由 `ADMIN_PASSWORD` 或 `SUPER_ADMIN_INITIAL_PASSWORD` 这类环境 Secret 提供；首次登录后必须改密。管理员登录失败计数当前是进程内保护，不应当被描述为跨实例、持久化的生产限流；发布前必须验证反向代理、单实例和安全验收策略。

### 4.3 代理注册、登录和忘记密码

- 页面：`GET /agent/register`、`GET /agent/login`、`GET /agent/forgot-password`、`GET /agent/reset-password`、`GET /agent/application-status`。
- 注册接口：`POST /agent/auth/send-code`、`POST /agent/auth/register`。注册需要有效管理员/代理邀请码、邮箱验证码、用户名和两次一致的强密码；申请先进入待审核状态。
- 登录接口：`POST /agent/auth/login`，支持代理邮箱/用户名 + 密码，或邮箱验证码登录。
- 重置接口：`POST /agent/auth/forgot`、`POST /agent/auth/reset`；`POST /agent/auth/password/change` 用于登录后修改密码。
- `POST /agent/auth/logout`、`GET /agent/auth/status`、`GET /agent/auth/application` 用于会话和申请状态。

代理只能得到 `agent` 角色，会话每次从数据库校验账号状态和 `session_version`；停用、重置密码或提升会话版本后，既有会话必须失效。代理注册默认应在灰度阶段关闭或限制邀请码，管理员审核、指标观察和恢复演练完成后再逐步开放。

## 5. 管理员客户与分销页面

管理员 Session 通过 `/admin` 路由访问以下页面/接口；代理不得访问这些资源：

- 申请审核：`/admin/agents/applications`、`/admin/agents/applications/{id}/approve`、`.../reject`。
- 代理列表和详情：`/admin/agents`、`/admin/agents/{id}`；支持创建、停用、重置密码、失效会话。
- 钱包和账本：`/admin/agents/{id}/balance`、`/admin/wallet-ledger`；调账必须使用 `Idempotency-Key`，并核对订单/账本原子性。
- 客户类型：平台客户、直属客户、已授权分销。邀请绑定与分销授权独立；注册不会自动取得分销管理权限，分销只能由管理员授权。
- 会员成长和商品：`/admin/agent-levels`、`/admin/card-products`。会员按消费成长享受折扣；成长等级与客户类型分开，不因为等级提升自动开启分销。
- 定价：管理员维护平台价、会员折扣、分销提货价和平台抽佣比例。授权分销可按上架商品设置固定金额或百分比加价；个人提货优惠不作为下游折扣或佣金。历史绝对售价规则保留为平台基准之上的加价差额，客户自身会员优惠仍有效。
- 充值卡、订单、退款：`/admin/recharge-cards`、`/admin/agent-orders`、`/admin/agent-orders/{id}/refund`。
- 邀请关系：`/admin/agent-invite-codes`；代理邀请链受 `AGENT_REFERRAL_MAX_DEPTH` 限制。
- scoped API Key：`/admin/api-keys` 创建/列出，`/admin/api-keys/{id}/revoke` 撤销；完整 Key 只在创建响应中返回一次。

上线验收必须逐项验证：管理员与代理互相不能越权；列表、详情、订单、钱包、下载和导出均按归属过滤；API 响应、审计和错误消息不泄露密码、Token、完整卡密或完整 API Key；敏感响应使用 `no-store`；余额、退款、邀请码、充值卡和订单写入具有并发幂等证据。

## 6. 客户工作台操作

登录后的客户工作台页面：

- `/agent`：概览和近期订单。
- `/agent/level`：会员成长计划，展示消费成长进度、会员折扣和成长记录。
- `/agent/recharge`：统一卡密兑换和记录，支持平台充值卡、生成 CDK 和导入卡。管理员在“系统中心 → 账户与外观 → 购卡渠道”维护购卡链接。旧 `POST /agent/recharge/cards` 保留兼容，页面只使用统一兑换入口。
- `/agent/products`、`/agent/pricing`：平台价、会员采购价、授权分销提货价与逐商品固定/百分比加价。分销授权和提货价仅由管理员调整；提货价未设置时按平台价的 90% 向上取整到分。会员折扣不叠加到分销提货价，分销加价单独记账。
- `/agent/invites`：平台客户和直属客户也可创建邀请码；页面显示后台配置的邀请返现比例（默认 0.02%）、累计返现和绑定人数。普通邀请返现不分给已授权分销，也不重复计入分销佣金。`/agent/network` 客户关系管理仅对授权分销开放。
- `/agent/orders`、`/agent/orders/{id}`：自己的订单可查看详情并按状态取消、领取；授权分销另外可切换客户订单或全部订单，查看详情和筛选期间统计。客户范围以实时归属树为准，不使用历史邀请记录授予权限。客户订单只读，不显示卡密/交付内容，也不能代取消、下载。`POST /agent/orders` 采购必须带至少 8 字符的 `Idempotency-Key`。
- `/agent/orders/{id}/download?format=txt|csv`：明确下载动作返回订单卡密，响应必须 `no-store`，只允许订单所有者访问；订单退款后交付码作废并禁止再次展示或下载。
- `/agent/ledger`、`/agent/profile`：账本、资料和密码维护；资料更新 `POST /agent/profile`，改密 `POST /agent/profile/password`。

不要把卡密放入普通列表、日志、Webhook、缓存或分析系统。生产验收要用两个代理账号交叉访问订单、余额、网络和下载接口，确认只能看到自己的数据。

### 6.1 外部 CDK 登记与核销

同时具有分销授权和 CDK 权限的客户在“CDK 管理”导入自己渠道的外部卡密。每行一码，保留大小写，每码 8–128 个字符，每批最多 1000 条。同批重复项去重；与任何已登记卡密冲突时整批不新增。导入请求必须带 `Idempotency-Key`，相同内容重试不会重复导入。平台按登记的兑换规则核销，不向外部售卡网站请求核验。

- **余额码**：每张配置入账额度，兑换成功时扣发行账户相同金额。存在佣金欠款时先抵扣欠款，剩余部分进入兑换者可用余额；回执分别显示两项。不计入累计充值或会员成长。
- **商品码**：每张绑定商品和数量，兑换时按发行账户当时的采购价自动创建订单。采购失败不耗码、不扣款；预约订单创建成功即扣款并核销，交付完成后从兑换记录领取。预约仅接受已支持自动履约的邮箱邀请 CDK 商品，其他预约交付组合会在扣款前拒绝。即时手动库存商品按原人工发货流程交付。
- **外部售价**：可选记录，仅供销售核对，不决定平台扣款，不计入平台销售额。
- **身份与重复请求**：首次成功兑换后绑定本次登录身份。相同用户重复请求返回原结果；其他用户不能读取。兑换不更换邀请关系。导入人不能兑换自己的余额码。
- **停用与保留**：未兑换卡密可停用，因尚未扣款不产生退款。发行者被停权时，未兑换码不再允许核销。已导入或兑换过 CDK 的账号保留审计身份，不能物理删除。订单退款或取消后，交付内容不再展示。

页面入口为 `/agent/cdks/page`（新版控制台 `/agent-v2/cdks`）。用户在“我的资金”兑换，并通过分页兑换记录重新领取预约或手动交付结果。接口均要求登录会话和相应权限；本批没有开放匿名核验或第三方 API Key 兑换权限：

| 接口 | 用途 |
| --- | --- |
| `GET /agent/cdks/imported` | 发行者自己的登记记录，含受保护的复制内容 |
| `POST /agent/cdks/import` | 登记余额码或商品码 |
| `POST /agent/cdks/imported/{id}/disable` | 停用未兑换码 |
| `POST /agent/cdks/redeem` | 自动识别平台充值卡、生成 CDK 和导入卡，按当前登录身份兑换 |
| `GET /agent/cdks/redemptions` | 当前用户的分页兑换记录 |
| `GET /agent/cdks/redemptions/{id}` | 当前用户重新读取一条交付结果 |

用户只需一个兑换入口，后台保留 `imported_cdks`、`agent_cdks`、平台充值卡各自的发行与资金记录。`CDK-` 是平台生成卡保留前缀，新外部导入不使用该前缀；统一入口发现重复登记会拒绝结算。平台充值卡只入平台登录账号的钱包，不接受独立兑换顾客身份或分销专属页。三类卡的本人记录在统一兑换历史查询，重复请求不会重复入账。

兑换支持单张或批量模式。批量一行一卡、最多 20 张，去除空行及完全相同的重复项后顺序兑换，外部卡密保留大小写。普通失败单独显示，不撤销其他已成功卡密；登录失效、限流或网络异常时停止后续请求，保留未确认与未处理项以便重试。每张卡继续使用同一账号与来源限流和单次核销事务，不能通过批量绕过限制；仍遵守本手册的 SQLite 单实例部署约束。

### 6.2 余额生成 CDK

授权分销可在 CDK 管理选择直接生成余额码。新卡不绑定固定接收账号，只关联生成者；领取人实际成功兑换时才记录，且记录账号类型，避免不同账号表的相同数字 ID 混用。历史定向卡保留原限制，不自动放开。

- 生成成功即从可用余额转为 CDK 冻结金额；重复生成请求不会再次冻结。首次成功响应及相同请求的重试可取回同一卡密，普通列表保持脱敏。
- 兑换时消耗生成者的冻结款，给实际领取者入账；同一领取者重试返回原回执，其他人不能重复使用或读取回执。
- 未使用卡退款或到期只释放一次冻结金额，退款与兑换竞争只能有一个成功。定时任务回收过期未兑换卡。
- 钱包 `frozen_amount` 为总占用，`cdk_reserved_amount` 为其中的 CDK 预存款，二者之差才是佣金退款欠款。充值只抵欠款，不吞掉 CDK 预存款。
- 迁移按原始账本区分旧预扣款与冻结款；不能对平的账户保留原余额并标记 `funds_review_required`，资金操作暂停，交由管理员核对。
- 用户在“我的资金”统一兑换，并在兑换记录看余额入账、欠款抵扣和详情。生成卡记录 ID 使用 `generated-` 前缀，导入卡记录保持原 ID，两类都按实际兑换身份隔离。

### 6.3 定向公告与专属兑换页

管理员在“系统设置 → 公告”管理平台公告及各分销发布的公告。平台公告可以公开展示，或多选客户类型（含已授权分销）、会员等级和具体用户；条件按“满足任一条件”匹配。定向公告没有选择任何接收对象时不能发布。等级以服务端当前会员成长结果计算，停用、尚未到开始时间或已经结束的公告不展示。

获得分销授权的客户可以在“客户公告”管理自己的公告。定向用户候选仅含自己的关联客户，不能修改其他分销或平台的公告。公开公告可在自己的专属兑换页展示；定向公告只向已登录且符合范围的会员展示。普通兑换顾客身份没有会员等级，不会因为编号相同而收到会员定向公告。公开页面只返回可见公告正文，不返回目标用户名单。

在“个人资料”保存并启用联系方式后，可复制固定地址 `/channel/{客户编号}`。账号须同时保有分销和 CDK 权限。分销可以在自己的域名或建站服务中设置 HTTP 302 跳转到此完整地址；此功能生成目标链接，不自动修改 DNS 或签发证书。关闭资料或撤销授权后该页面不可用。

专属页展示该客户的名称、联系方式和公告。用户登录后自动返回原兑换页，兑换时仅接受该页面所属客户导入或生成的卡密，结果与兑换记录仍仅本人可见。页面参数不改变邀请关系或价格体系。专属页的兑换与记录接口携带 `channel_agent_no`，由服务端核对归属；其他入口保留统一兑换能力。

## 7. Scoped Team API

### 7.1 Key 和权限

管理员在 `/admin/api-keys` 创建 Key，绑定代理/管理员归属、过期时间和一个或多个 scope。支持的 scope 当前为：

- `team.import`：调用 Team 导入。
- `team.read`、`team.status`：读取/查询 Team 状态；`GET /api/v1/teams` 返回列表，`GET /api/v1/teams/{team_id}/status` 返回单个 Team 的状态快照。

请求使用 `X-Admin-API-Key`，而不是浏览器管理员 Session；导入还必须提供 `Idempotency-Key`。完整 API Key 只返回一次，应立即存入调用方 Secret 管理系统；列表只显示前缀、scope、状态、过期和最后使用时间。撤销接口为 `POST /admin/api-keys/{key_id}/revoke`。

### 7.2 Team 导入

当前入口：`POST /api/v1/teams/import`。

```http
X-Admin-API-Key: <从 Secret 注入的 scoped key>
Idempotency-Key: deploy-2026-08-24-unique-001
Content-Type: application/json
```

请求支持 `import_type=single|batch|json`。single 使用 Access/Refresh/Session Token 之一，batch/json 使用批量内容。响应只提供成功标志、Team ID、结果 ID 或汇总，不回显凭据。

读取 Team 状态时使用同一个 `X-Admin-API-Key`，无需浏览器管理员 Session：

```http
GET /api/v1/teams?page=1&per_page=100
X-Admin-API-Key: <具有 team.read 或 team.status 的 scoped key>
```

返回的每个 `item` 包含 `status`、`status_label`、`validity`、`is_valid`、成员/预留/可兑换/可售席位、套餐、到期时间和 `last_sync`。接口只读数据库快照，不返回任何原始凭据，并通过 `Cache-Control: no-store` 禁止缓存。

导入先持久化为 pending 任务并返回 `202 Accepted`，后台异步执行；使用 `GET /api/v1/teams/import/{task_id}` 查询任务状态。API Key 支持 scope、过期、撤销、轮换、IP/CIDR 白名单和进程内 Key+IP 限流，超限返回 `429`/`Retry-After`。请求载荷加密保存并在任务结束后清除。多实例生产环境仍必须在网关配置共享限流，并按生产清单验证来源 IP、备份恢复、审计和错误重试。

JSON 导入以真实 `account_id` 作为空间唯一键。若 JSON 中的空间已存在，系统会自动覆盖该 Team 的最新凭据、账号资料、套餐、席位上限、状态和同步时间；不会清除席位预留、质保分流开关或兑换历史。任务结果的 `summary` 会分别返回 `imported_count`（新增）、`overwritten_count`（覆盖更新）、`duplicate_count`（输入内重复跳过）和 `failed_count`，便于调用方明确提示用户。

## 8. Docker 部署和持久化

### 8.1 Docker Compose（现有配置）

```bash
# 先准备 data/ 和由 Secret 管理的 .env
docker compose up -d
docker compose logs -f app
docker compose ps
```

现有 Compose 配置将 `./data` 挂载到容器 `/app/data`，并将 `.env` 挂载到 `/app/.env`；应用数据库应为：

```env
DATABASE_URL=sqlite+aiosqlite:////app/data/team_manage.db
```

不要把实际凭据提交到 `.env` 或镜像。若平台提供 Secret 注入，优先用平台环境变量而不是文件挂载。Compose 是单实例服务；不要在同一 SQLite 文件上运行多个 app 容器。

### 8.2 使用宿主机 `/www` 的 Docker 示例

下面只是部署命令示例，不要求或暗示修改 `docker-compose.yml`。把 `/www/team-manage` 替换为部署主机实际受控目录；不要在文档、日志或截图中记录真实密钥。

```bash
mkdir -p /www/team-manage/data
# 将 .env 通过 Secret 管理或安全方式放到受控位置；权限应仅允许运行用户读取

docker run -d \
  --name team-manage-app \
  --restart always \
  -p 8008:8008 \
  -v /www/team-manage/data:/app/data \
  -v /www/team-manage/.env:/app/.env:ro \
  -e DATABASE_URL=sqlite+aiosqlite:////app/data/team_manage.db \
  ghcr.io/example/team-manage:<固定版本或 digest>
```

`/www/team-manage/data` 是宿主机持久化源，容器内固定为 `/app/data`。升级时固定镜像 tag/digest，禁止使用不可追踪的漂移版本；启动前后都执行备份和健康检查。

### 8.3 containerd `/www` 挂载示例

`ctr` 示例使用与 Docker 相同的容器内路径；镜像、命名空间和端口转发由实际 containerd 发行版/运行时负责。生产中建议使用编排器或 systemd 管理生命周期，并从 Secret 机制注入变量。

```bash
mkdir -p /www/team-manage/data

ctr -n apps run -d \
  --runtime io.containerd.runc.v2 \
  --mount type=bind,src=/www/team-manage/data,dst=/app/data,options=rbind:rw \
  --mount type=bind,src=/www/team-manage/.env,dst=/app/.env,options=rbind:ro \
  --env DATABASE_URL=sqlite+aiosqlite:////app/data/team_manage.db \
  ghcr.io/example/team-manage:<固定版本或 digest> team-manage-app \
  uvicorn app.main:app --host 0.0.0.0 --port 8008
```

containerd 的网络发布、用户权限和 `ctr run` 参数可能因运行时不同而不同；上线前必须确认 `/www/team-manage/data` 实际映射、写权限、重启后文件仍在，并确认没有第二个实例共享该目录。

### 8.4 在线更新已退役

后台不再提供版本检查、一键更新或宿主机自动执行器。旧 `/admin/updates/*`
入口均应返回 404，旧 `.env` 中的 `UPDATE_*` 变量仅被忽略，不产生更新行为。

发布必须由管理员审核源码、测试和迁移清单后，通过独立人工发布流程执行。
历史安装过 `team-manage-update-executor.service` 的主机还需在获准部署时检查并停用该服务，
撤销控制目录挂载。删除仓库文件不会自动停止已安装的旧服务。
本地测试和预览不得触发生产备份、重启、调账或部署。

## 9. SQLite 安全备份、校验与恢复

### 9.1 备份前停写

优先选择以下两种方式之一：

1. **停止应用（推荐）**：先从负载均衡摘除实例，停止唯一应用容器/进程，确认没有写入者，再复制数据库及 SQLite sidecar 文件。
2. **SQLite Online Backup API**：在应用仍需运行时，由经过审批的维护工具使用 SQLite backup API/`sqlite3.Connection.backup()` 生成一致性副本；该工具必须连接正确数据库、记录开始/结束时间和校验值，不要用普通 `cp` 在持续写入时替代 backup API。

现有应用没有对外暴露的专用 backup HTTP API，因此不要虚构一个 `/backup` 接口。停写后的复制示例：

```bash
# DB_FILE 指向持久化卷中的 team_manage.db；示例不包含任何本机路径或密钥
DB_FILE=/www/team-manage/data/team_manage.db
BACKUP_DIR=/backup/team-manage/$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p "$BACKUP_DIR"

# 停止唯一 app 后执行；保留 WAL/SHM（若存在）或先由 sqlite3 checkpoint 再复制
sqlite3 "$DB_FILE" 'PRAGMA wal_checkpoint(TRUNCATE); PRAGMA integrity_check;'
cp --preserve=mode,timestamps "$DB_FILE" "$BACKUP_DIR/team_manage.db"
[ ! -e "${DB_FILE}-wal" ] || cp --preserve=mode,timestamps "${DB_FILE}-wal" "$BACKUP_DIR/team_manage.db-wal"
[ ! -e "${DB_FILE}-shm" ] || cp --preserve=mode,timestamps "${DB_FILE}-shm" "$BACKUP_DIR/team_manage.db-shm"
sha256sum "$BACKUP_DIR"/team_manage.db* | tee "$BACKUP_DIR/SHA256SUMS"
```

如果使用 Docker：

```bash
docker compose stop app
# 复制挂载源 data/ 到受控、加密的备份存储，然后校验
sha256sum data/team_manage.db > /backup/team_manage.db.sha256
docker compose start app
```

备份介质必须限制访问并按组织策略加密；备份文件中可能包含邮箱、订单、审计、加密字段和业务数据。不要把备份上传到公开仓库，也不要把密钥与备份放在同一无保护位置。

### 9.2 备份校验

每次备份至少记录：数据库文件大小、UTC 时间、SHA-256、应用版本/镜像 digest、schema/迁移日志摘要、是否包含 WAL/SHM，以及 `PRAGMA integrity_check` 输出。恢复演练时必须在隔离目录/临时单实例使用副本启动，并再次执行：

```bash
sqlite3 restored/team_manage.db 'PRAGMA integrity_check;'
```

输出必须为 `ok`；还要验证管理员登录页、代理门户、最近订单/账本、兑换码和审计记录。不要只验证文件存在。

### 9.3 恢复步骤

1. 停止唯一应用并从流量中摘除；先保存当前故障数据库，避免覆盖证据。
2. 校验备份 `SHA256SUMS`，确认备份来源、时间点、版本和是否需要同时恢复 WAL/SHM。
3. 将经过校验的 `team_manage.db` 恢复到持久化目录；若采用 checkpoint 后的主库，清理同名旧 `-wal`/`-shm`，避免混用不匹配的 sidecar。
4. 设置正确文件所有者/权限，执行 `PRAGMA integrity_check`，然后用原版本镜像启动单实例。
5. 检查启动日志、自动迁移、`/health`、管理员登录、代理登录、订单/钱包/审计和定时任务；确认无误后再恢复流量。
6. 记录恢复点目标（RPO）、恢复耗时（RTO）、丢失/重放的业务写入，必要时暂停代理注册和资金操作，直到账本核对完成。

至少定期做一次完整恢复演练，并在每次重大升级前后演练。恢复演练失败时，不得把生产 SQLite 备份方案标记为通过。

## 10. 升级、迁移、灰度与回滚

### 10.1 升级前

1. 锁定目标镜像 tag/digest 和 Git 版本，阅读变更说明，确认上一版本仍可启动。
2. 停止写入：关闭代理注册、暂停充值/采购/退款等高风险动作，摘除流量并停止应用。
3. 完成一次 SQLite 一致性备份，保存 SHA-256、版本、迁移前表/索引摘要和恢复方式。
4. 确认只有一个迁移进程/应用实例；不要并行启动两个会自动迁移的容器。

### 10.2 启动迁移和重复执行检查

应用启动会自动初始化表并执行迁移。升级后：

1. 启动目标版本，完整检查日志中的迁移开始/完成/错误信息。
2. 检查旧数据数量、关键订单/账本/兑换码、管理员/代理账号和索引/约束。
3. 停止并再次启动**同一版本**，确认迁移可重复执行，不重复插入、不覆盖数据、不新增异常重复索引。
4. 在隔离副本上重复一次启动检查；记录迁移前后 schema 摘要、行数和校验结果。
5. 只有迁移和关键业务验收通过后，才进入灰度；不要用“容器能启动”代替迁移验收。

### 10.3 灰度顺序

1. 先只允许管理员和内部测试代理访问；关闭公开代理注册，或只开放短期、可撤销的管理员邀请码。
2. 验证管理员登录/重置、代理登录/重置、代理申请审核、门户数据隔离、充值/订单/退款/账本幂等、敏感下载和审计。
3. 验证 scoped API 的 Key 撤销/过期/scope 隔离、脱敏、`Idempotency-Key`、异步任务状态、IP/CIDR 白名单和 Key+IP 限流；多实例时另验收网关共享限流。
4. 观察错误率、数据库锁等待/写入错误、邮件发送、订单/钱包对账、后台任务和审计告警一个完整观察窗口。
5. 通过 [生产验收清单](production-checklist.md) 后，分批扩大代理范围，最后再开放公开代理注册。任何关键失败都立即停止扩容。

### 10.4 回滚

- **仅应用回滚**：如果新版本未改变数据库兼容性且没有新版本写入，可停止新版本，启动已固定的上一版本，并重新验证健康、登录和业务。
- **应用与数据一起回滚**：若迁移不可逆、数据结构不兼容或新版本已经写入异常，停止写入并恢复升级前 SQLite 备份，再启动上一版本。恢复前保留故障库和日志；恢复后核对 RPO 内业务写入。
- 回滚后继续关闭代理注册、充值、采购和退款，直到完成账本/订单/审计核对。不要在未确认备份可恢复时执行破坏性降级迁移。
- 回滚结果必须记录目标版本、镜像 digest、数据库备份校验值、恢复耗时和未恢复请求；没有证据就不能宣称回滚成功。

## 11. 管理员日常操作

1. `/admin` 查看 Team、兑换码、记录、设置和操作日志。
2. 导入 Team 前核对 Token、Account ID、邮箱和远端管理权限；不要通过聊天工具传递明文 Token。
3. 在设置页面配置代理、日志、自动刷新、Team 同步、质保、公告、Webhook 和更新源；更新源必须是 HTTPS 且按发布流程人工校验。
4. 代理运营页面按第 5 节操作；资金、充值卡、退款、订单和邀请码写操作必须保留审计记录并执行对账。
5. 定期检查单实例状态、磁盘空间、备份结果、恢复演练和 SMTP 发送；不要只依赖 `/health`。

## 12. 故障排查

### 启动/健康检查失败

- 检查数据库目录存在、挂载路径和写权限。
- 检查 `DATABASE_URL` 是否指向持久化卷，而不是容器临时层。
- 检查 `SESSION_SECRET_KEY`、`ENCRYPTION_KEY` 是否存在且未误填占位符。
- 检查迁移错误后不要反复重启生产；先备份现场并按回滚流程处理。

### 登录或忘记密码失败

- 检查管理员/代理账号状态和 `session_version`。
- 检查 SMTP host/port/from、TLS/STARTTLS 组合和加密密码是否用当前 `ENCRYPTION_KEY` 加密。
- 检查验证码发送间隔、每日限制、过期和单次消费；不要为绕过限制而重复发送。
- 验证 HTTPS 终止和 `SESSION_COOKIE_SECURE`，确认浏览器没有拒收 Cookie。

### 数据丢失或重部署后为空

- 立即停止应用，避免覆盖现场。
- 检查宿主机 `/www`（或平台等价持久化卷）是否仍挂载到容器 `/app/data`。
- 检查 `DATABASE_URL`、镜像启动参数和备份校验值；不要直接删除数据库重建，除非已确认无需保留数据。

### SQLite 锁/并发错误

- 确认只有一个 app 实例和一个迁移进程。
- 暂停批量导入、资金写操作和升级，检查是否有未关闭维护工具。
- 恢复前先获取一致性备份和日志；不要用多个容器共享同一 SQLite 文件。

### Team 导入/API 异常

- 核对 `X-Admin-API-Key`、Key 状态/过期时间/scope 和 `Idempotency-Key`。
- 只把接口返回的脱敏 result ID/汇总用于排查，不要记录原始 Token。
- 查询任务状态接口应返回持久化任务的 pending/running/succeeded/failed 状态；若长期停留在处理中，检查后台恢复任务和加密请求载荷。IP/CIDR 白名单按 API Key 持久化，单实例 Key+IP 限流不替代多实例网关共享限流。

## 13. 相关文档

- [主 README](../README.md)
- [生产验收清单](production-checklist.md)
- [Webhook 与库存预警集成](../integration_docs.md)
- [环境变量示例](../.env.example)
- [Docker Compose 配置](../docker-compose.yml)
- [Dockerfile](../Dockerfile)
