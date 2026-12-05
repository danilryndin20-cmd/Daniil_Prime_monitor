"""Командная строка ПРАЙМ: uv run prime <команда>.

  report    — утренний отчёт за неделю: выручка из базы и курс ЦБ на каждый день
  compare   — PostgreSQL против ClickHouse: сверка каждой даты, время и память
  check-cbr — четыре проверки загрузки курсов с подменой ответа ЦБ за один день
  refresh-rate — перезагрузить курс за день (ЦБ исправил курс)

Неделю задаёт --variant (как в задании) или --first и --currency.
"""

import argparse
import json
import logging
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from prime import bench, rates_db, report, revenue
from prime.config import load_settings
from prime.fetch import STATS
from prime.log import setup_logging

log = logging.getLogger("prime")
REPORTS = Path("reports")


def resolve_week(args) -> report.Week:
    if args.first:
        if not args.currency:
            raise SystemExit("с --first нужна и --currency")
        return report.Week(None, args.first, args.currency.upper())
    variant = args.variant or report.variant_from_db()
    week = report.week_of_variant(variant)
    if args.currency:
        week = report.Week(week.variant, week.first, args.currency.upper())
    return week


def _title(week: report.Week) -> str:
    who = f"вариант {week.variant}, " if week.variant else ""
    return f"{who}{week.first} – {week.last}, {week.currency}"


def _save(name: str, text: str) -> Path:
    REPORTS.mkdir(exist_ok=True)
    path = REPORTS / name
    path.write_text(text + "\n", encoding="utf-8")
    return path


def _revenue_or_exit(db: str, week: report.Week):
    """Выручка из базы. Сбой сервера — в журнал с временем и без пароля, выход с кодом 2."""
    try:
        return revenue.SOURCES[db](week.first, week.last)
    except Exception as error:  # noqa: BLE001 — любой сбой драйвера
        log.error("%s недоступна в %s UTC: %s: %s", bench.LABELS[db],
                  datetime.now(timezone.utc).isoformat(timespec="seconds"), type(error).__name__, error)
        raise SystemExit(2) from None


def cmd_report(args) -> None:
    week = resolve_week(args)
    log.info("отчёт: %s, выручка из %s", _title(week), bench.LABELS[args.db])
    pay = _revenue_or_exit(args.db, week)

    connection = rates_db.connect(args.rates_db)
    rates = report.ensure_rates(week.days, week.currency, connection)
    table = report.build(pay, week, rates)
    stored = rates_db.count(connection)
    connection.close()

    text = (f"## Выручка за неделю: {_title(week)}\n\n"
            f"Дни — по UTC. Выручка из {bench.LABELS[args.db]}; курс ЦБ — рублей за одну единицу валюты; "
            f"revenue_currency = revenue_kopecks / 100 / курс.\n\n"
            f"{report.to_markdown(table)}\n\n"
            f"Запросов к ЦБ за этот запуск: {rates.requests}. Записей в базе курсов: {stored}. "
            f"Дней без курса: {len(rates.failures)}.")
    print(text)
    if args.save:
        name = f"report_{week.first}_{week.currency}.md"
        log.info("отчёт сохранён: %s", _save(name, text))


def _reconcile_or_exit(first: date, last: date) -> int:
    """Посчитать в обеих базах и сверить каждую дату. Расхождение — дата в журнал и выход."""
    log.info("сверка PostgreSQL и ClickHouse за %s – %s", first, last)
    frames = {db: revenue.SOURCES[db](first, last) for db in ("postgres", "clickhouse")}
    try:
        checked = revenue.reconcile(frames["postgres"], frames["clickhouse"])
    except revenue.Mismatch as error:
        log.error("расхождение, сверка остановлена: %s", error)
        raise SystemExit(3) from None
    log.info("сверено дат: %d, расхождений нет", checked)
    return checked


def cmd_compare(args) -> None:
    first, last = (args.first, args.last) if args.first and args.last else (lambda w: (w.first, w.last))(resolve_week(args))
    checked = _reconcile_or_exit(first, last)

    results = [bench.run_isolated(db, first, last, args.repeats) for db in ("postgres", "clickhouse")]
    measured_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    text = (f"## PostgreSQL и ClickHouse: {first} – {last}\n\n"
            f"Сверка: {checked} дат, attempts, successful и revenue_kopecks совпали по каждой дате.\n\n"
            f"Прогрев — один запрос, затем повторов: {args.repeats}. Каждая база — в отдельном процессе Python.\n\n"
            f"{bench.table(results)}\n\n"
            f"{bench.ping_line(results)}\n\n"
            f"Замер: {measured_at} UTC.")
    print(text)
    if args.save:
        stem = f"compare_{first}_{last}"
        _save(f"{stem}.json", json.dumps({"measured_at": measured_at, "results": results}, ensure_ascii=False, indent=1))
        log.info("замер сохранён: %s", _save(f"{stem}.md", text))


def cmd_volume(args) -> None:
    """Исследование: один и тот же расчёт на периодах разной длины, обе базы, отдельные процессы."""
    week = resolve_week(args)
    data_last = date(2026, 8, 30)                    # последний день в prime.payments
    periods = {f"{n} дн.": (week.first, week.first + timedelta(days=n - 1)) for n in args.days}
    periods["все данные"] = (date(2025, 1, 6), data_last)

    rows, raw = [], []
    for name, (first, last) in periods.items():
        checked = _reconcile_or_exit(first, last)
        results = [bench.run_isolated(db, first, last, args.repeats) for db in ("postgres", "clickhouse")]
        raw.append({"period": name, "first": first.isoformat(), "last": last.isoformat(), "results": results})
        pg, ch = results
        rows.append(bench.volume_row(name, first, last, checked, pg, ch))
    measured_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    text = (f"## Объём данных: PostgreSQL и ClickHouse\n\n"
            f"Прогрев — один запрос, затем повторов: {args.repeats}; каждая база — в отдельном процессе. "
            f"Время — медиана, в скобках — разброс повторов (мин–макс), мс.\n\n"
            + bench.volume_header() + "\n" + "\n".join(rows) + f"\n\nЗамер: {measured_at} UTC.")
    print(text)
    if args.save:
        _save("volume.json", json.dumps({"measured_at": measured_at, "periods": raw}, ensure_ascii=False, indent=1))
        log.info("замер сохранён: %s", _save("volume.md", text))


def cmd_bench_one(args) -> None:
    """Служебная: замер одной базы в этом процессе; печатает JSON последней строкой."""
    print(json.dumps(bench.measure(args.db, args.first, args.last, args.repeats), ensure_ascii=False))


def cmd_check_cbr(args) -> None:
    from prime import checks

    week = resolve_week(args)
    day = args.day or week.days[3]
    if day not in week.days:
        raise SystemExit(f"{day} не входит в неделю {week.first} – {week.last}")
    pay = _revenue_or_exit(args.db, week)
    results = checks.run_all(week, pay, day, Path("data/checks"))
    text = (f"## Четыре проверки курсов: {_title(week)}, выбранный день {day}\n\n"
            f"{checks.to_markdown(results)}")
    print(text)
    if args.save:
        log.info("проверки сохранены: %s", _save(f"checks_{week.first}_{week.currency}.md", text))


def cmd_refresh_rate(args) -> None:
    """ЦБ исправил курс: перезагрузить один день и обновить запись (ключ тот же — дубля нет)."""
    connection = rates_db.connect(args.rates_db)
    content = args.xml.read_bytes() if args.xml else None
    report.refresh_day(connection, args.day, args.currency.upper(), content)
    connection.close()


def cmd_correction_demo(args) -> None:
    """Исследование: исправленный курс за один день — отчёт до и после обновления."""
    import shutil

    from prime import cbr

    week = resolve_week(args)
    day = args.day or week.days[5]
    folder = Path("data/checks")
    folder.mkdir(parents=True, exist_ok=True)

    # Тестовая копия базы курсов: исходную базу отчёта не трогаем
    source = rates_db.default_path()
    copy = folder / "correction.sqlite"
    copy.unlink(missing_ok=True)
    if source.exists():
        shutil.copy(source, copy)
    pay = _revenue_or_exit(args.db, week)
    connection = rates_db.connect(copy)
    before = report.build(pay, week, report.ensure_rates(week.days, week.currency, connection))
    rows_before = rates_db.count(connection)

    # Тестовая копия ответа ЦБ: курс за день меняем, Value и VunitRate согласованы с Nominal
    from prime.fetch import get

    original = get(cbr.url(), {"date_req": day.strftime("%d/%m/%Y")})
    old = cbr.parse(original, day, week.currency)
    new_unit = round(old.rate * (1 + args.shift / 100), 6)
    text = original.decode("windows-1251")
    block_start = text.index(f"<CharCode>{week.currency}</CharCode>")
    block_end = text.index("</Valute>", block_start)
    block = text[block_start:block_end]
    fixed = (block.replace(f"<Value>{_cbr_number(old.value, 4)}</Value>",
                           f"<Value>{_cbr_number(new_unit * old.nominal, 4)}</Value>")
                  .replace(f"<VunitRate>{_cbr_number(old.rate, 6)}</VunitRate>",
                           f"<VunitRate>{_cbr_number(new_unit, 6)}</VunitRate>"))
    if fixed == block:
        raise SystemExit("не нашёл Value/VunitRate в ответе ЦБ — формат изменился")
    xml_path = folder / f"cbr_{day}_corrected.xml"
    xml_path.write_bytes((text[:block_start] + fixed + text[block_end:]).encode("windows-1251"))

    report.refresh_day(connection, day, week.currency, xml_path.read_bytes())
    after = report.build(pay, week, report.ensure_rates(week.days, week.currency, connection))
    rows_after = rates_db.count(connection)
    same_day = connection.execute("select count(*) from fx_rates where on_date = ? and currency = ?",
                                  (day.isoformat(), week.currency)).fetchone()[0]
    connection.close()

    others_same = before[before["day"] != day].equals(after[after["day"] != day])
    rub_same = before["revenue_rub"].equals(after["revenue_rub"])
    b, a = before[before["day"] == day].iloc[0], after[after["day"] == day].iloc[0]
    text_out = (
        f"## Исправленный курс ЦБ: {_title(week)}, день {day}\n\n"
        f"Тестовая копия XML: `{xml_path.as_posix()}` — курс {week.currency} изменён на {args.shift:+.1f} %, "
        f"Value = VunitRate × Nominal ({old.nominal}).\n\n"
        "| | Курс, руб. за единицу | Дата курса | Выручка, руб. | Выручка в валюте |\n|---|---:|---|---:|---:|\n"
        f"| до обновления | {b['rub_per_unit']:.6f} | {b['cbr_date']} | {b['revenue_rub']} | {b['revenue_currency']:.2f} |\n"
        f"| после обновления | {a['rub_per_unit']:.6f} | {a['cbr_date']} | {a['revenue_rub']} | {a['revenue_currency']:.2f} |\n\n"
        f"Записей за {day} {week.currency}: {same_day}. Всего записей в базе курсов: до {rows_before}, после {rows_after}. "
        f"Остальные шесть дней не изменились: {'да' if others_same else 'НЕТ'}. "
        f"Рублёвая выручка за все дни прежняя: {'да' if rub_same else 'НЕТ'}.")
    print(text_out)
    if args.save:
        log.info("сохранено: %s", _save(f"correction_{week.first}_{week.currency}.md", text_out))


def _cbr_number(x: float, digits: int) -> str:
    """Число в записи ЦБ: дробная часть через запятую."""
    return f"{x:.{digits}f}".replace(".", ",")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="prime", description="Мониторинг ПРАЙМ: выручка и курсы ЦБ")
    commands = parser.add_subparsers(dest="command", required=True)

    def week_args(p):
        p.add_argument("--variant", type=int, help="номер варианта; без него — из prime.hw3_variants по логину")
        p.add_argument("--first", type=date.fromisoformat, help="первый день недели вместо варианта")
        p.add_argument("--currency", help="USD, CNY или JPY вместо валюты варианта")

    p = commands.add_parser("report", help="отчёт за неделю: выручка и курс ЦБ")
    week_args(p)
    p.add_argument("--db", choices=list(revenue.SOURCES), default="clickhouse")
    p.add_argument("--rates-db", type=Path, help="файл SQLite с курсами (по умолчанию data/rates.sqlite)")
    p.add_argument("--save", action="store_true", help="сохранить отчёт в reports/")
    p.set_defaults(func=cmd_report)

    p = commands.add_parser("compare", help="PostgreSQL против ClickHouse: сверка, время, память")
    week_args(p)
    p.add_argument("--last", type=date.fromisoformat, help="последний день периода (с --first)")
    p.add_argument("--repeats", type=int, default=5)
    p.add_argument("--save", action="store_true", help="сохранить таблицу в reports/")
    p.set_defaults(func=cmd_compare)

    p = commands.add_parser("volume", help="исследование: периоды разной длины, обе базы")
    week_args(p)
    p.add_argument("--days", type=lambda s: [int(x) for x in s.split(",")], default=[1, 7, 30, 91, 365],
                   help="длины периодов в днях от начала недели, через запятую")
    p.add_argument("--repeats", type=int, default=5)
    p.add_argument("--save", action="store_true", help="сохранить таблицу в reports/")
    p.set_defaults(func=cmd_volume)

    p = commands.add_parser("bench-one", help="служебная: замер одной базы в этом процессе (её вызывает compare)")
    p.add_argument("--db", choices=list(revenue.SOURCES), required=True)
    p.add_argument("--first", type=date.fromisoformat, required=True)
    p.add_argument("--last", type=date.fromisoformat, required=True)
    p.add_argument("--repeats", type=int, default=5)
    p.set_defaults(func=cmd_bench_one)

    p = commands.add_parser("check-cbr", help="четыре проверки: 503, повтор, ещё повтор, 403")
    week_args(p)
    p.add_argument("--day", type=date.fromisoformat, help="день недели для подмены (по умолчанию четвёртый)")
    p.add_argument("--db", choices=list(revenue.SOURCES), default="clickhouse")
    p.add_argument("--save", action="store_true", help="сохранить таблицу в reports/")
    p.set_defaults(func=cmd_check_cbr)

    p = commands.add_parser("refresh-rate", help="перезагрузить курс за день, если ЦБ его исправил")
    p.add_argument("--day", type=date.fromisoformat, required=True)
    p.add_argument("--currency", required=True)
    p.add_argument("--rates-db", type=Path)
    p.add_argument("--xml", type=Path, help="взять ответ ЦБ из файла (тестовая копия) вместо сети")
    p.set_defaults(func=cmd_refresh_rate)

    p = commands.add_parser("correction-demo", help="исследование: курс исправлен — отчёт до и после")
    week_args(p)
    p.add_argument("--day", type=date.fromisoformat, help="день для исправления (по умолчанию шестой день недели)")
    p.add_argument("--shift", type=float, default=2.0, help="на сколько процентов изменить курс в копии XML")
    p.add_argument("--db", choices=list(revenue.SOURCES), default="clickhouse")
    p.add_argument("--save", action="store_true", help="сохранить таблицу в reports/")
    p.set_defaults(func=cmd_correction_demo)

    args = parser.parse_args(argv)
    load_settings()
    if args.command != "bench-one":
        setup_logging()
    args.func(args)


if __name__ == "__main__":
    sys.exit(main())
