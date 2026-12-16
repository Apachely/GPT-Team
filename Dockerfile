# 使用轻量级的 Python 基础镜像
FROM python:3.10-slim@sha256:fd76ade0c607f27677bc04be3c60749f400eedc941d9e72967e19a4cedff80c2 AS runtime

# 设置工作目录
WORKDIR /app

# 设置环境变量
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# 安装系统依赖
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libsqlite3-dev \
    libnss3 \
    libasound2t64 \
    libatk1.0-0t64 \
    libatk-bridge2.0-0t64 \
    libcups2t64 \
    libdrm2 \
    libxkbcommon0 \
    libxcomposite1 \
    libxdamage1 \
    libxfixes3 \
    libxrandr2 \
    libgbm1 \
    libgtk-3-0t64 \
    libpango-1.0-0 \
    libcairo2 \
    libx11-xcb1 \
    libdbus-glib-1-2 \
    fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

# 复制依赖文件并安装 Python 依赖
COPY requirements.lock .
RUN pip install --no-cache-dir -r requirements.lock
# 构建时获取浏览器，仓库无需包含宿主机的运行缓存。
RUN python -m camoufox fetch

# 复制项目代码
FROM runtime AS application
COPY app ./app
COPY init_db.py requirements.txt requirements.lock .release.json release-manifest.json ./

# 暴露应用端口
EXPOSE 8008
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8008/ready', timeout=4)"

# 运行应用
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-${APP_PORT:-8008}}"]
