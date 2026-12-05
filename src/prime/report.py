"""Утренний отчёт за неделю: выручка из базы + курс ЦБ на каждый день.

Курсы берутся из локальной базы; из сети догружаются только недостающие дни.
Если курс за день не загрузился, рублёвые показатели всё равно в отчёте,
валютная сумма пустая, а в колонке note — причина.
"""

import logging
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

import pandas as pd

from prime import cbr, rates_db
from prime.fetch import STATS, FetchError

log = logging.getLogger(__name__)

CURRENCIES = ("USD", "CNY", "JPY")
FIRST_VARIANT_DAY = date(2025, 4, 7)


@dataclass(frozen=True)
class Week:
    variant: int | None
    first: date
    currency: str

    @property
    def last(self) -> date:
        return self.first + timedelta(days=6)

    @property
    def days(self) -> list[date]:
        return [self.first + timedelta(days=i) for i in range(7)]


def week_of_variant(variant: int) -> Week:
    """Та же формула, что в запросе задания: вариант 1 — с 7 апреля 2025, USD; дальше сдвиг на день."""
    if variant < 1:
        raise ValueError("номер варианта начинается с 1")
    return Week(variant, FIRST_VARIANT_DAY + timedelta(days=variant - 1), CURRENCIES[(variant - 1) % 3])


def variant_from_db() -> int:
    """Номер варианта по логину из .env — как в запросе задания."""
    from sqlalchemy import text

    from prime.config import get_engine

    engine = get_engine()
    try:
        with engine.connect() as connection:
            return int(connection.execute(
                text("select variant from prime.hw3_variants where login = current_user")).scalar_one())
    finally:
        engine.dispose()


@dataclass
class RatesResult:
    rates: dict[date, cbr.Rate]
    failures: dict[date, str] = field(default_factory=dict)
    requested: dict[date, int] = field(default_factory=dict)   # день -> HTTP-запросов за этот запуск

    @property
    def requests(self) -> int:
        return sum(self.requested.values())


def ensure_rates(days: list[date], currency: str, connection) -> RatesResult:
    """Взять курсы из базы и догрузить только недостающие дни."""
    have = rates_db.known(connection, currency, days)
    result = RatesResult(rates=dict(have))
    missing = [d for d in days if d not in have]
    log.info("курсы %s: в базе %d из %d дней, догружаем: %s",
             currency, len(have), len(days), ", ".join(map(str, missing)) or "ничего")
    for day in missing:
        before = STATS.requests
        try:
            rate = cbr.rate_on(day, currency)
        except FetchError as error:
            result.requested[day] = STATS.requests - before
            result.failures[day] = error.reason
            rates_db.log_failure(connection, day, currency, result.requested[day], error.reason)
            log.error("курс %s на %s не загружен: %s (запросов: %d)",
                      currency, day, error.reason, result.requested[day])
            continue
        result.requested[day] = STATS.requests - before
        rates_db.save(connection, rate)
        result.rates[day] = rate
        log.info("курс %s на %s: %.6f руб. за единицу, курс от %s (запросов: %d)",
                 currency, day, rate.rate, rate.cbr_date, result.requested[day])
    return result


def refresh_day(connection, day: date, currency: str, content: bytes | None = None) -> tuple:
    """Перезагрузить курс за день, даже если он уже есть (ЦБ исправил курс).

    content — готовый ответ ЦБ (тестовая копия XML); без него — запрос в сеть.
    Запись обновляется по ключу (день, валюта): дубля не появляется.
    """
    old = rates_db.known(connection, currency, [day]).get(day)
    new = cbr.parse(content, day, currency) if content is not None else cbr.rate_on(day, currency)
    rates_db.save(connection, new)
    log.info("курс %s на %s обновлён: было %s, стало %.6f (курс от %s); записей в базе: %d",
             currency, day, f"{old.rate:.6f}" if old else "нет", new.rate, new.cbr_date, rates_db.count(connection))
    return old, new


def in_currency(kopecks: int, rate: float) -> float:
    """revenue_kopecks / 100 / курс, до двух знаков (округление половины вверх)."""
    amount = Decimal(kopecks) / 100 / Decimal(str(rate))
    return float(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def build(revenue: pd.DataFrame, week: Week, rates: RatesResult) -> pd.DataFrame:
    """Склеить выручку и курсы. Строка есть всегда — даже без курса."""
    rows = []
    for r in revenue.itertuples(index=False):
        rate = rates.rates.get(r.day)
        rows.append({
            "day": r.day,
            "attempts": r.attempts,
            "successful": r.successful,
            "revenue_kopecks": r.revenue_kopecks,
            "revenue_rub": f"{r.revenue_kopecks / 100:.2f}",
            "currency": week.currency,
            "cbr_date": rate.cbr_date if rate else None,
            "rub_per_unit": rate.rate if rate else None,
            "revenue_currency": in_currency(r.revenue_kopecks, rate.rate) if rate else None,
            "note": "" if rate else f"нет курса: {rates.failures.get(r.day, 'не загружен')}",
        })
    return pd.DataFrame(rows)


def to_markdown(table: pd.DataFrame) -> str:
    """Таблица отчёта в Markdown: пустые значения — прочерк, курс — шесть знаков."""
    header = "| " + " | ".join(table.columns) + " |"
    lines = [header, "|" + "---|" * len(table.columns)]
    for row in table.itertuples(index=False):
        cells = []
        for column, value in zip(table.columns, row):
            if value is None or (isinstance(value, float) and pd.isna(value)) or value == "":
                cells.append("—")
            elif column == "rub_per_unit":
                cells.append(f"{value:.6f}")
            elif column == "revenue_currency":
                cells.append(f"{value:.2f}")
            else:
                cells.append(str(value))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)
