# HTTPS 反代与登录来源校验

浏览器访问 `https://team.gptshop.xyz`，Nginx 再通过 HTTP 转发到容器的 8008 端口时，容器可能只能看到 `http`。未声明外部站点源时，登录、兑换等 POST 请求会在 CSRF 中间件报 `Origin/Referer 校验失败`。

该域名部署在应用 `.env` 或容器环境中使用：

```dotenv
CSRF_PUBLIC_ORIGIN=https://team.gptshop.xyz
TRUST_PROXY_HEADERS=False
```

修改环境后重新创建或重启应用容器，使 Pydantic Settings 重新加载。不要把任何真实密钥写入这个文档。

Nginx 必须保留浏览器访问的 Host，例如此固定域名的 `proxy_set_header Host $host;`。显式配置只在原始 Host（包括端口）匹配时使用；其他 Host 和 IP:8008 直连仍使用请求自身的协议、主机和端口校验。设置显式源后，CSRF 不从请求的 `X-Forwarded-Host` 或 `X-Forwarded-Proto` 推断来源。外域请求、缺失来源和已登录会话缺失 CSRF Token 仍被拒绝。

外部域名使用非默认端口时，把端口写进 `CSRF_PUBLIC_ORIGIN`，并在 Nginx 使用 `proxy_set_header Host $http_host;` 保留端口。该变量只修正 CSRF 源判断，不是任意域名跨域白名单，也不更改其他代理头处理逻辑。

离线回归：`python -m unittest discover -s tests -p test_csrf_public_origin.py`。
