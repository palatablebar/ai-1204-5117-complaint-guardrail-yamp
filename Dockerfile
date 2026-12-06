FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    NEWS_AB_HOST=0.0.0.0 \
    NEWS_AB_PORT=8000 \
    NEWS_AB_DB_PATH=/app/runtime/news_ab_sentinel.db \
    NEWS_AB_POLICY_PATH=/app/configs/push_mutex_policy.json

WORKDIR /app

COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

RUN mkdir -p /app/runtime

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"

CMD ["python3", "-m", "news_ab_sentinel.server", "--host", "0.0.0.0", "--port", "8000"]
