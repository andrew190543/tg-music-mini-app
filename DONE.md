# ✅ DONE — Выполненные работы

---

## Аудит проекта по Elephant-Goldfish Model (EGM) — ✅ выполнен
- [x] Проведено сканирование проекта, составлен `design_doc.md` и пройдено независимое ревью тремя изолированными Goldfish-аудиторами (Backend/Audio, Frontend, API/Security/Tests).

## Этап A — Гигиена репозитория и базовые тесты — ✅ выполнен
- [x] **A.1** Добавлен `graphify-out/` в `.gitignore` и `.dockerignore`.
- [x] **A.2** `DEFAULT_PORT` в `diagnose.py` приведён к `8080` (в соответствие с `config.py`).
- [x] **A.3** Удалена неиспользуемая зависимость `aiofiles` из `requirements.txt`.
- [x] **A.4** Актуализированы рассинхронизированные тесты (`test_config.py`, `test_db.py`, `test_phase1_db_api.py`, `test_api.py`, `test_audio_service.py`), добавлен `pythonpath = .` в `pytest.ini`.
- [x] **A.5** Добавлены интеграционные тесты в `tests/test_api.py`: `/api/thumb` (валидация, 200, 302 fallback), `GET /api/stream?track_id=...` (Range 206), query-варианты `DELETE` и rate limiter (`429`).

## Этап B — Исправление «Моей волны» — ✅ выполнен
- [x] **B.1** Диверсифицированы все 4 пула `WAVE_MOOD_QUERIES` (`calm`, `energetic`, `aggressive`, `sad`) в `backend/audio_service.py`: убраны повторы артистов внутри пулов, каждый режим сбалансирован по 5 подходящим жанрам.
- [x] **B.2** Убраны повторы песен с разными названиями/каналами (`_song_title_key` + `_is_duplicate_title`, учёт реального артиста в `WAVE_MAX_TRACKS_PER_ARTIST`, прокидывание `seen_titles` между раундами добора, исправление сплита `r"\s+[-–—]\s+"` в `_parse_favorite_item`).
- [x] **B.3** Починена персональная волна «По моим трекам» (`/api/wave/personalized`): fallback на плейлисты и историю поиска при пустых лайках, добор по `detected_vibe` / миксу пулов волны.

## Этап C — Баги, мёртвый код и дубли бэкенда — ✅ выполнен
- [x] **C.1** Все 5 синхронных вызовов `httpx.Client` переведены на единый хелпер `_sync_http_client()` с поддержкой прокси; в `_detect_proxy_url()` добавлено авто-подставление `http://`, если прокси задан без схемы (например, `127.0.0.1:10809`).
- [x] **C.2** Исправлен `ThreadPoolExecutor` в `_get_trending_from_search_sync` (`shutdown(wait=False, cancel_futures=True)` в `finally`) и добавлен `asyncio.wait_for`.
- [x] **C.3** `_audio_cache_key` переведён на `sha256`, `_audio_cache_locks` — на `WeakValueDictionary`, уточнено определение расширения, запись чанков в `_download_audio_to_cache` вынесена через `asyncio.to_thread`.
- [x] **C.4** Уточнён `TITLE_EXCLUDE_RE` (убрано широкое `\blive\b`).
- [x] **C.6** `VIBE_STYLE_QUERIES` подключён к `get_wave_personalized` по мажоритарному вайбу лайков.
- [x] **C.7** Убраны повторные вызовы `get_bot_token()` в `_resolve_user_id` и `_resolve_optional_user_id`.
- [x] **C.8** Удалены дублирующие `:path` DELETE-маршруты (`remove_favorite_path`, `remove_playlist_track_path`) из `backend/api.py`, тесты переведены на query-параметры.

## Этап D — Баги и чистка фронтенда (`frontend/app.js`) — ✅ выполнен
- [x] **D.1** Защищена активная очередь волны/плейлиста при переходе на «Поиск» (`onlyIfCatalog: true` в `syncQueueFromCards`).
- [x] **D.2** Исправлена race condition в `appendMoreWaveTracks()` и `nextTrack()` (`waveAppendAbort`, `waveRequestId`, ранний выход при `WAVE_MAX_QUEUE_TRACKS`).
- [x] **D.3** Убрано затирание DOM бегущей строки `#player-title` в `updateTrackUI()`.
- [x] **D.4** В `setWaveButtonsBusy()` текст меняется только у `<span>`, не стирая SVG-иконки.
- [x] **D.5** Объединены дублирующиеся слушатели `MediaSession`, `audio` (`play`/`playing`/`pause`/`timeupdate`) и `visibilitychange`/`pagehide`; `performSearch`, `loadFavorites` и `toggleFavorite` переведены на `authenticatedUrl()`.

## Этап E — Безопасность и уборка корня — ✅ выполнен
- [x] **E.1** Добавлен встроенный `_SlidingWindowLimiter` (`429`) на `/api/search`, `/api/wave/*`, `/api/stream*` и глобальный `_get_ytdlp_semaphore()`.
- [x] **E.2** `forwarded_allow_ips` в `main.py` ограничен через `FORWARDED_ALLOW_IPS` (по умолчанию `"127.0.0.1"`).
- [x] **E.3** Удалены лишние/устаревшие файлы из корня (`design_doc.md`, `FUNCTIONS.md`, `SPEC.md`).
- [x] **E.4** Граф знаний проекта пересобран через `graphify` (`813 nodes, 1800 edges, 52 communities`), временные скрипты `graphify-out/step*.py` удалены.
- [x] **Финальная верификация:** `.venv\Scripts\python.exe -m pytest -q` — **115 passed**; `node --check frontend/app.js` — OK.
