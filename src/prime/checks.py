"""Четыре проверки загрузки курсов из задания — на настоящем ЦБ с подменой одного дня.

Подмену делает requests-mock: за выбранный день он отвечает 503 или 403, а все
остальные запросы (real_http=True) уходят к настоящему ЦБ. Каждая проверка пишет,
сколько запросов ушло за выбранный день и всего, сколько записей в базе курсов
и что стало с выручкой в отчёте.
"""

import logging
from datetime import date
from pathlib import Path

import pandas as pd
import requests_mock

from prime import cbr, rates_db, report
from prime.fetch import STATS

log = logging.getLogger(__name__)


def _run(week: report.Week, revenue: pd.DataFrame, db_path: Path, day: date, status: int | None) -> dict:
    """Один запуск отчёта: status — что ответит «ЦБ» за день day (None — настоящий ответ)."""
    connection = rates_db.connect(db_path)
    before = STATS.requests
    with requests_mock.Mocker(real_http=True) as api:
        if status is not None:
            stub = api.get(f"{cbr.url()}?date_req={day:%d/%m/%Y}", status_code=status)
        rates = report.ensure_rates(week.days, week.currency, connection)
        day_calls = stub.call_count if status is not None else rates.requested.get(day, 0)
    table = report.build(revenue, week, rates)
    row = table[table["day"] == day].iloc[0]
    result = {
        "запросов за выбранный день": day_calls,
        "запросов к ЦБ всего": STATS.requests - before,
        "записей в базе курсов": rates_db.count(connection),
        "дней с выручкой в рублях": int(table["revenue_rub"].notna().sum()),
        "дней без курса": int(table["revenue_currency"].isna().sum()),
        f"{day}: выручка, руб.": row["revenue_rub"],
        f"{day}: в валюте": None if pd.isna(row["revenue_currency"]) else row["revenue_currency"],
        f"{day}: пометка": row["note"] or "—",
    }
    connection.close()
    return result


def run_all(week: report.Week, revenue: pd.DataFrame, day: date, folder: Path) -> list[tuple[str, dict]]:
    """Четыре проверки по порядку задания. Базы курсов — новые файлы в folder."""
    folder.mkdir(parents=True, exist_ok=True)
    first_db, second_db = folder / "check_503.sqlite", folder / "check_403.sqlite"
    for path in (first_db, second_db):
        path.unlink(missing_ok=True)

    steps = [
        ("1. Пустая база, за выбранный день ЦБ отвечает 503", first_db, 503),
        ("2. ЦБ снова отвечает, та же база", first_db, None),
        ("3. Ещё один запуск, та же база", first_db, None),
        ("4. Новая база, за выбранный день ЦБ отвечает 403", second_db, 403),
    ]
    results = []
    for title, path, status in steps:
        log.info("=== %s", title)
        results.append((title, _run(week, revenue, path, day, status)))
    return results


def to_markdown(results: list[tuple[str, dict]]) -> str:
    keys = list(results[0][1])
    lines = ["| Проверка | " + " | ".join(keys) + " |", "|---|" + "---|" * len(keys)]
    for title, values in results:
        cells = ["—" if v is None else str(v) for v in values.values()]
        lines.append(f"| {title} | " + " | ".join(cells) + " |")
    return "\n".join(lines)
