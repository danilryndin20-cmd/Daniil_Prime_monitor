"""Выручка за неделю по дням в PostgreSQL и ClickHouse — один и тот же расчёт.

Дни — по UTC. Границы передаются параметрами SQL: от полуночи первого дня
включительно до полуночи дня после последнего исключительно.
Выручка — в копейках, целым числом: так суммы двух баз сверяются точно, без допуска.
"""

from datetime import date, datetime, time, timedelta, timezone

import pandas as pd

COLUMNS = ["day", "attempts", "successful", "revenue_kopecks"]
METRICS = COLUMNS[1:]

PG_SQL = """
    select (paid_at at time zone 'UTC')::date                                  as day,
           count(*)                                                            as attempts,
           count(*) filter (where status = 'success')                          as successful,
           coalesce(sum(amount) filter (where status = 'success'), 0) * 100    as revenue_kopecks
    from prime.payments
    where paid_at >= :start and paid_at < :end
    group by 1
    order by 1
"""

CH_SQL = """
    SELECT toDate(paid_at, 'UTC')                AS day,
           count()                               AS attempts,
           countIf(status = 'success')           AS successful,
           sumIf(amount, status = 'success') * 100 AS revenue_kopecks
    FROM prime.payments
    WHERE paid_at >= {start:DateTime64(9, 'UTC')} AND paid_at < {end:DateTime64(9, 'UTC')}
    GROUP BY day
    ORDER BY day
"""


def bounds(first: date, last: date) -> tuple[datetime, datetime]:
    """Полуночь первого дня и полночь дня после последнего, UTC."""
    start = datetime.combine(first, time.min, tzinfo=timezone.utc)
    end = datetime.combine(last + timedelta(days=1), time.min, tzinfo=timezone.utc)
    return start, end


def days(first: date, last: date) -> list[date]:
    return [first + timedelta(days=i) for i in range((last - first).days + 1)]


def _tidy(rows: list[tuple], first: date, last: date) -> pd.DataFrame:
    """Строки базы -> таблица по всем дням периода; день без платежей — нули."""
    frame = pd.DataFrame(rows, columns=COLUMNS)
    frame["day"] = [d.date() if isinstance(d, datetime) else d for d in frame["day"]]
    frame = frame.set_index("day").reindex(days(first, last))
    frame = frame.fillna(0)
    for column in METRICS:
        frame[column] = [int(v) for v in frame[column]]   # Decimal копеек -> целое
    frame.index.name = "day"
    return frame.reset_index()


# --- выполнение запросов; соединение передаётся снаружи, чтобы замер считал только SQL ---

def pg_rows(connection, first: date, last: date) -> list[tuple]:
    from sqlalchemy import text

    start, end = bounds(first, last)
    return connection.execute(text(PG_SQL), {"start": start, "end": end}).fetchall()


def ch_rows(client, first: date, last: date) -> list[tuple]:
    start, end = bounds(first, last)
    fmt = "%Y-%m-%d %H:%M:%S"
    result = client.query(CH_SQL, parameters={"start": start.strftime(fmt), "end": end.strftime(fmt)})
    return result.result_rows


def from_postgres(first: date, last: date) -> pd.DataFrame:
    from prime.config import get_engine

    engine = get_engine()
    try:
        with engine.connect() as connection:
            return _tidy(pg_rows(connection, first, last), first, last)
    finally:
        engine.dispose()


def from_clickhouse(first: date, last: date) -> pd.DataFrame:
    from prime.config import get_clickhouse

    client = get_clickhouse()
    try:
        return _tidy(ch_rows(client, first, last), first, last)
    finally:
        client.close()


SOURCES = {"postgres": from_postgres, "clickhouse": from_clickhouse}


class Mismatch(Exception):
    """Базы разошлись: дата и показатель, на котором остановилась сверка."""


def reconcile(pg: pd.DataFrame, ch: pd.DataFrame) -> int:
    """Сверить три показателя по каждой дате. На первом расхождении — Mismatch с датой."""
    if list(pg["day"]) != list(ch["day"]):
        raise Mismatch(f"разные наборы дат: {list(pg['day'])} и {list(ch['day'])}")
    for a, b in zip(pg.itertuples(index=False), ch.itertuples(index=False)):
        for metric in METRICS:
            if getattr(a, metric) != getattr(b, metric):
                raise Mismatch(
                    f"{a.day}: {metric} в PostgreSQL {getattr(a, metric)}, в ClickHouse {getattr(b, metric)}"
                )
    return len(pg)
