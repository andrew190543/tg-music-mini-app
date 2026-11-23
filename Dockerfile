FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# SQLite live in a mounted volume; audio cache is recreated in /tmp.
RUN mkdir -p /app/data

ENV HOST=0.0.0.0 \
    PORT=8080 \
    DB_PATH=/app/data/music.db

VOLUME ["/app/data"]

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.getenv('PORT', '8080') + '/health', timeout=3).read()"

# main.py starts uvicorn (API + Mini App) and aiogram polling together.
CMD ["python", "main.py"]
