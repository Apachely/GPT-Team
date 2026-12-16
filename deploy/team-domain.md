# team.gptshop.xyz HTTPS 入口

`team.gptshop.xyz.nginx.conf` 将域名的 HTTPS 请求转发到同一服务器的 `127.0.0.1:8008`，HTTP 跳转 HTTPS；支持流式响应和 WebSocket。应用容器继续管理数据库和业务定时任务。

配置安装位置：

- 站点：`/etc/nginx/sites-available/team.gptshop.xyz`，在 `sites-enabled` 建立对应链接。
- Cloudflare 真实 IP 片段：`/etc/nginx/snippets/team-cloudflare-realip.conf`。
- 证书：`/etc/letsencrypt/live/team.gptshop.xyz/fullchain.pem`。
- 私钥：`/etc/letsencrypt/live/team.gptshop.xyz/privkey.pem`。

仅可信 Cloudflare 网段可以提供 `CF-Connecting-IP`；传给应用的客户端 IP 由 Nginx 重写。片段中的网段取自 Cloudflare 官方列表，维护时应核对官方更新。

证书、私钥、ACME 账户和 renewal 配置不随源码分发。本次部署复用了原站已经注册的生产 ACME 账户及该单域名证书 lineage，通过 `certbot` / Nginx 插件接续自动续签。新服务器需启用 `certbot.timer`。旧站只停用该域名的续签配置，其他站点证书仍由原服务管理。

部署前先备份现有站点和证书配置，检查 80/443 端口占用；`nginx -t` 通过后才 reload。上线验收应检查公开域名的 `/ready`、兑换页面、CF 组件和实际证书续签机制。

本次实际验证使用原生产账户完成一次独立目录中的 HTTP 挑战和临时证书签发，未替换线上证书。不能将这次验证称为 Certbot staging dry-run，也不能在未保存原账户的环境直接重复签发。
