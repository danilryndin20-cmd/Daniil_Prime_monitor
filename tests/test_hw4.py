"""Тесты ДЗ-4 без сети: ЦБ подменён requests-mock, базы — временные файлы SQLite.

Запуск: uv run pytest -q
"""

import logging
from datetime import date

import pandas as pd
import pytest
import requests

from prime import cbr, rates_db, report, revenue
from prime.fetch import FetchError
from prime.log import HideSecrets

WEEK = report.week_of_variant(24)          # 2025-04-30 – 2025-05-06, JPY
DAY = date(2025, 5, 3)                     # суббота, день подмены


def cbr_xml(cbr_date: date, value: str = "57,1803", nominal: int = 100, vunit: str | None = "0,571803") -> bytes:
    """Ответ ЦБ в его формате: windows-1251, дробная часть через запятую."""
    vunit_tag = f"<VunitRate>{vunit}</VunitRate>" if vunit else ""
    return (
        f'<?xml version="1.0" encoding="windows-1251"?><ValCurs Date="{cbr_date:%d.%m.%Y}" name="Foreign Currency Market">'
        f'<Valute ID="R01235"><NumCode>840</NumCode><CharCode>USD</CharCode><Nominal>1</Nominal>'
        f"<Name>Доллар США</Name><Value>81,5000</Value><VunitRate>81,5</VunitRate></Valute>"
        f'<Valute ID="R01820"><NumCode>392</NumCode><CharCode>JPY</CharCode><Nominal>{nominal}</Nominal>'
        f"<Name>Японских иен</Name><Value>{value}</Value>{vunit_tag}</Valute></ValCurs>"
    ).encode("windows-1251")


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    monkeypatch.setenv("PRIME_RETRY_PAUSE", "0")
    monkeypatch.delenv("CBR_URL", raising=False)


@pytest.fixture
def cbr_ok(requests_mock):
    """Нормальный ЦБ на всю неделю; на выходные — курс прошлого рабочего дня."""
    for day in WEEK.days:
        published = min(day, date(2025, 5, 1)) if day < date(2025, 5, 6) else day
        requests_mock.get(f"{cbr.DEFAULT_URL}?date_req={day:%d/%m/%Y}", content=cbr_xml(published))
    return requests_mock


@pytest.fixture
def revenue_week():
    return pd.DataFrame({"day": WEEK.days, "attempts": [10] * 7, "successful": [9] * 7,
                         "revenue_kopecks": [100_000_00] * 7})


def calls_for(mock, day: date) -> int:
    return sum(1 for r in mock.request_history if r.qs.get("date_req") == [f"{day:%d/%m/%Y}"])


def test_variant_formula():
    assert report.week_of_variant(3) == report.Week(3, date(2025, 4, 9), "JPY")
    assert (WEEK.first, WEEK.last, WEEK.currency) == (date(2025, 4, 30), date(2025, 5, 6), "JPY")
    assert report.week_of_variant(1).currency == "USD" and report.week_of_variant(2).currency == "CNY"


def test_parse_rate_per_unit_and_both_dates():
    rate = cbr.parse(cbr_xml(date(2025, 5, 1)), DAY, "JPY")
    assert (rate.on_date, rate.cbr_date) == (DAY, date(2025, 5, 1))   # суббота с курсом от 1 мая
    assert rate.rate == pytest.approx(0.571803) and rate.nominal == 100
    # Без VunitRate курс за единицу считается как Value / Nominal
    assert cbr.parse(cbr_xml(DAY, vunit=None), DAY, "JPY").rate == pytest.approx(0.571803)


def test_inconsistent_rate_is_not_accepted():
    with pytest.raises(FetchError, match="VunitRate"):
        cbr.parse(cbr_xml(DAY, vunit="0,9"), DAY, "JPY")


def test_scenario_503_then_recovery_then_no_requests(tmp_path, cbr_ok, revenue_week):
    connection = rates_db.connect(tmp_path / "rates.sqlite")
    cbr_ok.get(f"{cbr.DEFAULT_URL}?date_req={DAY:%d/%m/%Y}", status_code=503)

    # 1. 503 за выбранный день: три попытки, один пропуск, рубли за все семь дней
    first = report.ensure_rates(WEEK.days, "JPY", connection)
    table = report.build(revenue_week, WEEK, first)
    assert calls_for(cbr_ok, DAY) == 3
    assert list(first.failures) == [DAY] and rates_db.count(connection) == 6
    assert table["revenue_rub"].notna().all() and table["revenue_currency"].isna().sum() == 1
    assert "503" in table.loc[table["day"] == DAY, "note"].item()

    # 2. ЦБ снова отвечает: запрос только за пропущенный день
    cbr_ok.get(f"{cbr.DEFAULT_URL}?date_req={DAY:%d/%m/%Y}", content=cbr_xml(date(2025, 5, 1)))
    before = len(cbr_ok.request_history)
    second = report.ensure_rates(WEEK.days, "JPY", connection)
    assert len(cbr_ok.request_history) - before == 1 and list(second.requested) == [DAY]
    assert report.build(revenue_week, WEEK, second)["revenue_currency"].notna().all()

    # 3. Ещё раз: ноль запросов, записей столько же, отчёт тот же
    before = len(cbr_ok.request_history)
    third = report.ensure_rates(WEEK.days, "JPY", connection)
    assert len(cbr_ok.request_history) == before and third.requests == 0
    assert rates_db.count(connection) == 7
    pd.testing.assert_frame_equal(report.build(revenue_week, WEEK, second), report.build(revenue_week, WEEK, third))


def test_scenario_403_one_request(tmp_path, cbr_ok, revenue_week):
    connection = rates_db.connect(tmp_path / "fresh.sqlite")
    cbr_ok.get(f"{cbr.DEFAULT_URL}?date_req={DAY:%d/%m/%Y}", status_code=403)
    result = report.ensure_rates(WEEK.days, "JPY", connection)
    assert calls_for(cbr_ok, DAY) == 1
    assert "403" in result.failures[DAY]
    assert report.build(revenue_week, WEEK, result)["revenue_rub"].notna().all()
    failures = connection.execute("select on_date, requests, reason from fx_failures").fetchall()
    assert failures == [(DAY.isoformat(), 1, result.failures[DAY])]


def test_timeout_is_retried_then_succeeds(cbr_ok):
    cbr_ok.get(f"{cbr.DEFAULT_URL}?date_req={DAY:%d/%m/%Y}",
               [{"exc": requests.ConnectTimeout}, {"content": cbr_xml(date(2025, 5, 1))}])
    assert cbr.rate_on(DAY, "JPY").cbr_date == date(2025, 5, 1)
    assert calls_for(cbr_ok, DAY) == 2


def test_429_respects_limit_of_three_attempts(cbr_ok):
    cbr_ok.get(f"{cbr.DEFAULT_URL}?date_req={DAY:%d/%m/%Y}", status_code=429, headers={"Retry-After": "0"})
    with pytest.raises(FetchError) as error:
        cbr.rate_on(DAY, "JPY")
    assert error.value.attempts == 3 and calls_for(cbr_ok, DAY) == 3


def test_saving_twice_keeps_one_row(tmp_path):
    connection = rates_db.connect(tmp_path / "r.sqlite")
    rate = cbr.parse(cbr_xml(date(2025, 5, 1)), DAY, "JPY")
    rates_db.save(connection, rate)
    rates_db.save(connection, rate)
    assert rates_db.count(connection) == 1


def test_corrected_rate_updates_the_same_row(tmp_path):
    connection = rates_db.connect(tmp_path / "r.sqlite")
    rates_db.save(connection, cbr.parse(cbr_xml(date(2025, 5, 1)), DAY, "JPY"))
    rates_db.save(connection, cbr.parse(cbr_xml(date(2025, 5, 1), "60,0000", 100, "0,6"), DAY, "JPY"))
    assert rates_db.count(connection) == 1
    assert rates_db.known(connection, "JPY", [DAY])[DAY].rate == pytest.approx(0.6)


def test_currency_amount_two_decimals():
    assert report.in_currency(111_055_300, 0.568849) == 1952280.83
    assert report.in_currency(0, 0.5) == 0.0


def test_reconcile_stops_on_first_mismatch_with_date():
    pg = pd.DataFrame({"day": WEEK.days, "attempts": [1] * 7, "successful": [1] * 7, "revenue_kopecks": [100] * 7})
    ch = pg.copy()
    ch.loc[2, "successful"] = 0
    ch.loc[4, "revenue_kopecks"] = 0
    with pytest.raises(revenue.Mismatch, match="2025-05-02: successful"):
        revenue.reconcile(pg, ch)
    assert revenue.reconcile(pg, pg.copy()) == 7


def test_empty_day_gets_zeros():
    rows = [(date(2025, 4, 30), 5, 4, 80000)]
    frame = revenue._tidy(rows, WEEK.first, WEEK.last)
    assert len(frame) == 7 and frame["attempts"].tolist() == [5, 0, 0, 0, 0, 0, 0]


def test_log_hides_password(caplog):
    record = logging.LogRecord("prime", logging.ERROR, __file__, 1,
                               "connection failed: password=%s", ("s3cret-pass",), None)
    HideSecrets(["s3cret-pass"]).filter(record)
    assert "s3cret-pass" not in record.getMessage() and "***" in record.getMessage()
