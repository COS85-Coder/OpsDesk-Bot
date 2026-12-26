# OpsDesk-Bot 0.5.2 —— 单容器部署
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai

WORKDIR /app

# tzdata 用于 ZoneInfo("Asia/Shanghai")；slim 镜像默认不带
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install -r requirements.txt

COPY . .

# 非 root 运行；/data 同时放数据库和上传文件，由 compose 挂命名卷
RUN useradd --create-home --uid 10001 opsdesk \
    && mkdir -p /data/uploads \
    && chown -R opsdesk:opsdesk /data /app
USER opsdesk

ENV OPSDESK_DB_PATH=/data/opsdesk.db \
    OPSDESK_UPLOADS_DIR=/data/uploads

EXPOSE 8100

# 健康检查不依赖 curl，slim 镜像里没有
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8100/api/health', timeout=3).status == 200 else 1)"

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8100"]
