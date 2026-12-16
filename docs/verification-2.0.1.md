# 2.0.1 测试与安全审查

目标仓库：`heimao666/team-manage-platform`。基线是当前服务器源码，原仓库文件不删除。版本发布不等于线上部署，也不等于通过安全上线验收。

## 本次边界

- 不执行账号注册、OAuth 补授权、接码购买或加入工作区。
- 线上只读核对页面、公开接口、权限拒绝、运行状态和数据库完整性。
- 订单、充值、退款、库存交付和下载确认采用独立 SQLite 数据库及虚构数据，在 Docker `--network none` 环境测试。
- 邮件发送、验证码和上游状态核对使用测试替身，不代表真实服务端到端成功。
- 不删除生产代码、数据库记录或旧构建文件，不重启生产服务。

## 测试入口

后端现有入口：`python scripts/test_offline.py <明确选择的测试节点>`。不要省略节点参数运行所有测试，否则会包含此次明确排除的注册与加入工作区用例。

前端：`pnpm test`、`pnpm exec vue-tsc --noEmit`、`pnpm exec vite build --emptyOutDir false`。

本次修正了旧回归夹具的席位分类、测试订单时间及代理界面模式，并修正对源码空白格式过度敏感的断言。未为通过测试修改生产业务规则。最终范围与逐项结果以本地证据包的 `audit201-test-plan.json`、`audit201-backend-final.xml` 和前端日志为准。

最终后端主回归 282 项通过，补充的工单、额度、订单计时与统计 16 项通过，共 298 项不同主用例通过；另有 61 个子测试通过。前端 45 项通过，类型检查及构建通过，原生 JavaScript 18 个文件语法检查通过。注册、OAuth 和加入工作区执行不在此次测试范围。

## 确认的安全问题

| 优先级 | 问题 | 位置 | 验证方式 |
| --- | --- | --- | --- |
| P1 | 公网 HTTP 和缺少 Secure 的会话 Cookie | 部署配置、`app/config.py` | 线上响应头、监听端口、配置只读检查 |
| P1 | 匿名邮箱质保查询返回完整卡密及历史 | `app/routes/warranty.py`、`app/services/warranty.py` | 虚构订单，未登录，仅提交邮箱，响应含完整原卡密 |
| P1 | 代理登录和质保限流信任任意 X-Forwarded-For | `app/routes/agent_auth.py`、`app/routes/warranty.py` | 同一连接来源只变更头部即可改变限流身份 |
| P1 | 上游 HTTP 会话关闭证书验证 | `app/services/chatgpt.py` 的 `_create_session` | 源码 `verify=False`，已与运行容器核对一致 |

以上问题本次仅审查、验证和记录，未在生产环境修改。不得把功能回归通过理解为这些问题已经修复。

## 建议的开发顺序

1. HTTPS 与后台访问收口；只信任实际网关，源站端口不直接公开；HTTPS 生效后启用 Secure Cookie。
2. 邮箱查询只返回最小化信息。完整订单和卡密必须绑定原卡密、已验证邮箱或订单会话；仅知道邮箱不应取回完整卡密。
3. 统一真实客户端 IP 的解析规则。业务层使用经可信 ASGI 代理层处理后的 `request.client`，不要自行信任 X-Forwarded-For。
4. 恢复上游证书验证，必要时配置受信 CA。无效证书必须失败，不能静默退回不验证。
5. 在解析请求体之前限制大小，按入口设置超时和限流；多进程限流使用共享存储或网关。
6. 收敛匿名 OpenAPI 文档、补 CSP、采用非 root 容器与明确写目录；检查部署密钥及备份恢复流程。

## 未验证事项

未执行真实注册、工作区加入、真实短信购买、真实 OAuth 修复、真实 SMTP 投递、资金外部通道支付、生产压力测试、操作系统完整漏洞扫描、灾难恢复演练或 Docker 冷构建。依赖数据库未命中只表示查询时的已知记录没有匹配，不是零漏洞证明。

安全整改参考：[OWASP TLS](https://cheatsheetseries.owasp.org/cheatsheets/Transport_Layer_Security_Cheat_Sheet.html)、[OWASP 授权控制](https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html)。
