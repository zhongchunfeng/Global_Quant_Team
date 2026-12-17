FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# 仅安装轻量 postgresql-client (psql) 以直连 Docker 内网 PG16，彻底消除 docker.sock 依赖
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# 创建非 root 运行用户 (UID 1000)
RUN groupadd -g 1000 quantweb \
    && useradd -u 1000 -g 1000 -m -s /usr/sbin/nologin quantweb

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app /app

RUN mkdir -p /data/audit_reports /data/decision_dossiers /data/task_logs /scripts \
    && chown -R 1000:1000 /app /data

USER 1000:1000

EXPOSE 8710

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8710/healthz', timeout=3)" || exit 1

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8710", "--proxy-headers"]
