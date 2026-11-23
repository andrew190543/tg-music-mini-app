# TG Music — Telegram Mini App

Музыкальный плеер внутри Telegram: FastAPI + aiogram + yt-dlp и ванильный
frontend без сборщика.

## Что умеет

- искать музыку на YouTube через `yt-dlp` и отсеивать live-стримы, Shorts и
  слишком длинные видео;
- стримить аудио через backend-прокси с поддержкой перемотки (`Range`);
- кэшировать скачанные треки и обложки на диске/в памяти, чтобы повторные
  включения не качались заново;
- ходить на YouTube через настраиваемый или автоматически определяемый
  локальный прокси (переменная `YTDLP_PROXY`);
- хранить избранное пользователя в SQLite и показывать его во вкладке
  «Моя музыка»;
- работать как Telegram Mini App с авторизацией по `initDataUnsafe.user.id`;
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
uvicorn main:app --host 0.0.0.0 --port 8080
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
python -m compileall backend bot tests main.py config.py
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

`/health` доступен сразу, `/api/health` проверяет SQLite. База лежит в
`DB_PATH=/app/data/music.db`, поэтому каталог `/app/data` смонтирован как volume.
Аудио-кэш живёт в `/tmp/tg-music-audio-cache` и сбрасывается при рестарте
контейнера — это нормально.

## Полная автоматизация: GitHub Actions + Watchtower

`.github/workflows/docker.yml` при каждом push в `main` (и вручную через
`workflow_dispatch`) собирает образ и пушит две метки:

- `ghcr.io/andrew190543/tg-music-mini-app:latest`
- `ghcr.io/andrew190543/tg-music-mini-app:<sha>`

`GITHUB_TOKEN` выдаётся Actions автоматически — дополнительный secret для pushes
не нужен. Если пакет приватный, откройте доступ публично в настройках пакета
(`Settings → Packages`) или создайте PAT с правом `read:packages`.

На сервере:

```powershell
# если пакет приватный, сначала логин (PAT с read:packages):
echo $env:GHCR_PAT | docker login ghcr.io -u andrew190543 --password-stdin

copy .env.example .env   # заполните BOT_TOKEN и WEBAPP_URL
docker compose up -d
```

`docker-compose.yml` поднимает само приложение и Watchtower. Watchtower раз в
60 секунд проверяет `ghcr.io/andrew190543/tg-music-mini-app:latest` и
перезапускает только контейнер с меткой
`com.centurylinklabs.watchtower.enable=true`. При обновлении используется тот же
именованный volume `tg-music-data`, поэтому избранное и плейлисты сохраняются.

Для приватного GHCR-пакета Watchtower тоже нужен доступ к registry. Создайте
отдельный конфиг (он уже в `.gitignore` / `.dockerignore`):

```powershell
$pair = "andrew190543:$env:GHCR_PAT"
$auth = [Convert]::ToBase64String([Text.Encoding]::ASCII.GetBytes($pair))
New-Item -ItemType Directory -Force watchtower-docker | Out-Null
'{ "auths": { "ghcr.io": { "auth": "' + $auth + '" } } }' |
  Set-Content watchtower-docker\config.json -NoNewline
```

Затем раскомментируйте в `docker-compose.yml` строку монтирования
`./watchtower-docker/config.json:/config.json:ro` и `DOCKER_CONFIG: /config.json`
в блоке `watchtower`.

Не забудьте: `WEBAPP_URL` должен быть публичным `https://`-адресом без `/app`
(бот добавит путь сам). Для локального теста подойдёт туннель из раздела выше.
