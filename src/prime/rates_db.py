"""Локальная база курсов: SQLite, по умолчанию data/rates.sqlite (закрыт в .gitignore).

Ключ записи — день запроса и валюта. Повторная загрузка того же дня не добавляет
строку, а обновляет существующую: сколько раз ни запусти, записей столько же.
Сбои загрузки пишутся в отдельную таблицу-журнал fx_failures.
"""

import os
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path

from prime.cbr import Rate

SCHEMA = """
create table if not exists fx_rates (
    on_date   text not null,   -- день, о котором спрашивали
    currency  text not null,
    cbr_date  text not null,   -- дата курса из ответа ЦБ (атрибут Date)
    nominal   integer not null,
    value     real not null,   -- рублей за nominal единиц
    rate      real not null,   -- рублей за одну единицу
    loaded_at text not null,
    primary key (on_date, currency)
);
create table if not exists fx_failures (
    failed_at text not null,
    on_date   text not null,
    currency  text not null,
    requests  integer not null,
    reason    text not null
);
"""


def default_path() -> Path:
    return Path(os.environ.get("PRIME_RATES_DB") or "data/rates.sqlite")


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(path) if path else default_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.executescript(SCHEMA)
    return connection


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def known(connection: sqlite3.Connection, currency: str, days: list[date]) -> dict[date, Rate]:
    """Курсы, которые уже есть в базе, по дням запроса."""
    rows = connection.execute(
        f"""
        select on_date, cbr_date, currency, nominal, value, rate from fx_rates
        where currency = ? and on_date in ({",".join("?" * len(days))})
        """,
        [currency, *[d.isoformat() for d in days]],
    ).fetchall()
    return {
        date.fromisoformat(r[0]): Rate(date.fromisoformat(r[0]), date.fromisoformat(r[1]), r[2], r[3], r[4], r[5])
        for r in rows
    }


def save(connection: sqlite3.Connection, rate: Rate) -> None:
    """Записать курс; если день уже есть — обновить (ЦБ мог исправить курс)."""
    with connection:
        connection.execute(
            """
            insert into fx_rates (on_date, currency, cbr_date, nominal, value, rate, loaded_at)
            values (?, ?, ?, ?, ?, ?, ?)
            on conflict (on_date, currency) do update set
                cbr_date = excluded.cbr_date, nominal = excluded.nominal,
                value = excluded.value, rate = excluded.rate, loaded_at = excluded.loaded_at
            """,
            (rate.on_date.isoformat(), rate.currency, rate.cbr_date.isoformat(),
             rate.nominal, rate.value, rate.rate, _now()),
        )


def log_failure(connection: sqlite3.Connection, day: date, currency: str, requests: int, reason: str) -> None:
    with connection:
        connection.execute(
            "insert into fx_failures (failed_at, on_date, currency, requests, reason) values (?, ?, ?, ?, ?)",
            (_now(), day.isoformat(), currency, requests, reason),
        )


def count(connection: sqlite3.Connection) -> int:
    return connection.execute("select count(*) from fx_rates").fetchone()[0]
