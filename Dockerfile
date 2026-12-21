# Install dependencies in a separate stage so build tooling and caches stay out
# of the final runtime image.
FROM python:3.13-slim AS build

ENV VIRTUAL_ENV=/opt/venv \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

RUN python -m venv "$VIRTUAL_ENV"
ENV PATH="$VIRTUAL_ENV/bin:$PATH"

WORKDIR /build
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && pip check

FROM python:3.13-slim AS runtime

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8080 \
    DB_PATH=/app/data/music.db

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY --from=build /opt/venv /opt/venv
COPY --chown=10001:10001 backend ./backend
COPY --chown=10001:10001 bot ./bot
COPY --chown=10001:10001 frontend ./frontend
COPY --chown=10001:10001 config.py main.py ./

RUN mkdir -p /app/data /tmp/tg-music-audio-cache \
    && chown -R 10001:10001 /app /tmp/tg-music-audio-cache

USER 10001:10001

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.getenv('PORT', '8080') + '/health', timeout=3).read()"

# One process runs the API, Mini App, and optional Telegram bot polling.
CMD ["python", "main.py"]
