# 📋 TODO — План исправлений и доработок

Все запланированные задачи по итогам EGM-аудита и рефакторинга выполнены и перенесены в `DONE.md`.

---

## Бэклог на будущее (опционально)
- [ ] Решить судьбу запасного прокси-стека стриминга (`AudioStream`, `start_audio_stream`, `proxy_audio_stream`) в `backend/audio_service.py` (сейчас покрыт юнит-тестами, но API использует `get_cached_audio_file` + `FileResponse`).
