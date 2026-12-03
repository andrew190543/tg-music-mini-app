# TG Music — Telegram Mini App

Музыкальный плеер внутри Telegram: FastAPI + aiogram + yt-dlp и ванильный
frontend без сборщика.

## Что умеет

- искать музыку на YouTube Music / YouTube / Deezer (через `ytmusicapi`, `yt-dlp` и Deezer API) и отсеивать live-стримы, Shorts и слишком длинные видео;
- стримить аудио через локальный дисковый кэш backend с поддержкой перемотки (`Range`);
- кэшировать скачанные треки и обложки на диске/в памяти, чтобы повторные включения не качались заново;
- ходить на YouTube и Telegram API через настраиваемый или автоматически определяемый локальный прокси (`YTDLP_PROXY`, `BOT_PROXY`);
- хранить избранное, плейлисты и историю поиска пользователя в SQLite;
- работать как Telegram Mini App с HMAC-проверкой `initData` (`AUTH_MODE=auto`) и фоллбэком на `user_id` для локальной разработки;
- запускать API отдельно от бота, если `BOT_TOKEN` не задан.

## Локальный запуск

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# заполните BOT_TOKEN и WEBAPP_URL в .env

python main.py
```

После старта:

- API и Mini App: <http://localhost:8080/app/>
- Проверка состояния: <http://localhost:8080/api/health>
- Лёгкий health-check для аптайм-мониторов: <http://localhost:8080/health>

`/health` возвращает `{"status": "ok"}` без обращения к БД. `/api/health`
дополнительно проверяет SQLite.

### Поиск треков

При открытии приложения сразу показываются реальные YouTube-треки (с
11-символьными ID), а затем список заменяется результатами живого поиска
`GET /api/search?q=top+hits`. Ввод в поле поиска отправляет запрос к
`/api/search` и рендерит настоящие `track_id` из yt-dlp. Фейковые ID вида
`demo-1` не используются.

Если `BOT_TOKEN` не задан, запускается только API — это удобно для разработки
интерфейса в обычном браузере. Тестовый `user_id` в этом режиме — `123456`.
Для прямой проверки на порту 8080 можно также использовать:

```bash
uvicorn main:create_runtime_app --factory --host 0.0.0.0 --port 8080
```

## HTTPS-туннель для Telegram

Telegram открывает Mini Apps только по публичному `https://`. Для локальной
разработки поднимите туннель к `http://localhost:8080`.

### Быстрый старт (два терминала)

1. Терминал 1 — запустить приложение:

   ```bash
   python main.py
   ```

2. Терминал 2 — поднять бесплатный туннель без регистрации:

   ```bash
   cloudflared tunnel --url http://localhost:8080
   ```

   Windows: `winget install --id Cloudflare.cloudflared`.

3. Cloudflare напечатает адрес вида
   `https://random-words.trycloudflare.com`. Скопируйте его в `.env`:

   ```env
   WEBAPP_URL=https://random-words.trycloudflare.com
   ```

4. Перезапустите `python main.py` в первом терминале и отправьте боту `/start`.

### Вариант 2: ngrok

```bash
ngrok http 8080
```

Скопируйте `Forwarding`-адрес вида `https://xxxx.ngrok-free.app`.

### Общие правила

В `WEBAPP_URL` указывается только базовый адрес **без** `/app` — бот сам
добавляет путь. После изменения `.env` перезапустите приложение.

При старте бот устанавливает `MenuButtonWebApp` (кнопка «🎧 Плеер» слева от
поля ввода) и присылает inline-кнопку «🎧 Открыть плеер». Обе ведут на
`{WEBAPP_URL}/app`.

Важно:

- туннель должен быть запущен, пока вы тестируете Mini App;
- бесплатные туннели обычно меняют адрес после перезапуска — обновите
  `WEBAPP_URL` и перезапустите бота;
- приложение раздаётся по пути `/app/`, поэтому не добавляйте `/app` в
  `WEBAPP_URL` вручную: бот добавит его сам.

## Прокси для YouTube

Если YouTube недоступен напрямую (например, нужен обход блокировок), стриминг
и поиск идут через локальный прокси. Порядок определения прокси:

1. Переменная `YTDLP_PROXY` в `.env` (пример: `http://127.0.0.1:10809` или
   `socks5h://127.0.0.1:10808`). Значения `none` / `off` / `direct`
   принудительно отключают прокси.
2. Автоопределение локального Xray/Happ-inbound на `127.0.0.1`:
   `10808` (socks5h), `10809` (http), `1080` (socks5h), `2080` (http).
   Для httpx предпочтителен HTTP-inbound `10809`, так как он не требует
   пакета `socksio`.
3. Если ничего не найдено — прямое соединение.

Прокси используется и для `yt-dlp`, и для проксирования стрим-запросов и
обложек через backend.

## Кэширование

- **Аудио-кэш на диске**: скачанные треки сохраняются в каталог
  `%TEMP%/tg-music-audio-cache` и раздаются как обычные файлы с поддержкой
  перемотки. Лимиты: не более 64 МБ на файл и 256 МБ на каталог; при
  переполнении первыми удаляются самые старые файлы.
- **Кэш обложек в памяти**: LRU-кэш на 256 обложек, проксируемых через
  `/api/thumb`.
- Ответы `/api/stream` помечаются `Cache-Control: private, max-age=3600`,
  обложки — `public, max-age=86400`.

## Проверка

```bash
pytest -q
python -m compileall backend bot tests main.py config.py diagnose.py
```

## Docker

Внутри контейнера запускается `python main.py`: один процесс поднимает FastAPI
(`0.0.0.0:8080`, раздаёт Mini App на `/app/`) и polling Telegram-бота. Отдельного
`bot.py` в этом проекте нет.

Локальная сборка:

```bash
cp .env.example .env   # Windows: copy .env.example .env
# заполните BOT_TOKEN и WEBAPP_URL
docker build -t tg-music .
docker run --rm -p 8080:8080 --env-file .env -v tg-music-data:/app/data tg-music
```

Запуск через Docker Compose (`docker-compose.yml` собирает образ из локального `Dockerfile` и монтирует volume `tg-music-data` в `/app/data`):

```bash
docker compose up -d --build
```

`/health` доступен сразу, `/api/health` проверяет SQLite. База лежит в
`DB_PATH=/app/data/music.db`, поэтому каталог `/app/data` смонтирован как volume.
Аудио-кэш живёт в `/tmp/tg-music-audio-cache` и сбрасывается при рестарте
контейнера — это нормально.

Не забудьте: `WEBAPP_URL` должен быть публичным `https://`-адресом без `/app`
(бот добавит путь сам). Для локального теста подойдёт туннель из раздела выше.
