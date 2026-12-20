# syntax=docker/dockerfile:1
FROM python:3.12-slim

ARG PIP_INDEX_URL
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=${PIP_INDEX_URL}

WORKDIR /app

# 1. 先安装第三方依赖（仅当 pyproject.toml 变更时才重建此层，充分利用构建缓存）
COPY pyproject.toml ./
RUN mkdir -p app && touch app/__init__.py && \
    pip install --upgrade pip && \
    pip install ".[postgres]"

# 2. 再拷贝业务源码（移除空占位包，直接从 /app/app 加载）
COPY app ./app
RUN pip uninstall -y ticketflow-agent

ENV PYTHONPATH=/app

# 3. 生产安全最佳实践：使用非 root 用户运行服务
RUN adduser --disabled-password --gecos "" appuser && \
    chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)" || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
