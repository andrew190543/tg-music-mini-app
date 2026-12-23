"""Read-only comparison of personal wave launches. Run python -m backend.wave_report."""

import sqlite3
from contextlib import closing
from pathlib import Path

from config import load_settings


def read_metrics(path: Path) -> dict[str, sqlite3.Row]:
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wave_recommendations'"
        ).fetchone():
            return {}
        rows = db.execute(
            """
            SELECT variant, COUNT(DISTINCT user_id) AS listeners,
                   COUNT(DISTINCT wave_id) AS waves, COUNT(*) AS starts,
                   SUM(early_skip) AS early, SUM(completed) AS completed, SUM(saved) AS saved
            FROM wave_recommendations
            WHERE play_id IS NOT NULL GROUP BY variant
            """
        )
        return {row["variant"]: row for row in rows}


def wave_report(path: Path) -> str:
    metrics = read_metrics(path)
    if not metrics:
        return "Нет запусков для сравнения. Проверьте WAVE_COMPARE=1 и запустите «По моим трекам»."

    lines = ["Сравнение «По моим трекам» по первым воспроизведениям рекомендаций"]
    for key, label in (("favorites", "Избранное"), ("personal", "Персонализация")):
        row = metrics.get(key)
        if row:
            lines.append(
                f"{label} — слушателей {row['listeners']}, волн {row['waves']}, "
                f"начатых треков {row['starts']}"
            )
        else:
            lines.append(f"{label} — пока нет прослушиваний")

    for field, label in (
        ("early", "Пропуски до 10 с"),
        ("completed", "Дослушано ≥90%"),
        ("saved", "Сохранено"),
    ):
        values = []
        rates = []
        for key in ("favorites", "personal"):
            row = metrics.get(key)
            if row:
                rate = row[field] / row["starts"]
                values.append(f"{row[field]}/{row['starts']} ({rate:.1%})")
                rates.append(rate)
            else:
                values.append("—")
        delta = f" ({(rates[1] - rates[0]) * 100:+.1f} п.п.)" if len(rates) == 2 else ""
        lines.append(f"{label}  {values[0]} → {values[1]}{delta}")

    if len(metrics) < 2:
        lines.append("Для сравнения нужны прослушивания обоих вариантов.")
    else:
        lines.append("Лучше, когда пропусков меньше, а дослушиваний и сохранений больше.")
        lines.append("Учитывайте число независимых запусков. Веса автоматически не меняются.")
    return "\n".join(lines)


if __name__ == "__main__":
    print(wave_report(load_settings().db_path))
