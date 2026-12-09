FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

# v1.1: root 가 아닌 사용자로 실행. UID 1000 = WSL 기본 사용자와 같아서 ./data 바인드 마운트에 쓸 수 있음
RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin radar \
    && mkdir -p /data && chown radar:radar /data \
    && chmod -R a+rX /ms-playwright

COPY --chown=root:root app ./app
COPY --chown=root:root crawler ./crawler

USER radar
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
