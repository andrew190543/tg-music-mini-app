# 📋 TODO — План исправлений и доработок

Все запланированные задачи по итогам аудита и синхронизации выполнены и перенесены в `DONE.md`.

- [x] Удалён неиспользуемый запасной прокси-стек стриминга (`AudioStream`, `start_audio_stream`, `proxy_audio_stream`) из `backend/audio_service.py` и соответствующие устаревшие тесты (API использует `get_cached_audio_file` + `FileResponse`).
