"""Замер времени и памяти: одна база — один процесс Python.

measure() работает внутри дочернего процесса: открывает соединение, прогревает его
одним запросом и делает N повторов. Время — от отправки SQL до получения всех строк
в Python. Пик памяти — максимальный RSS процесса вместе с драйвером (сервер он не видит).
run_isolated() запускает measure() для каждой базы в отдельном процессе.
"""

import json
import statistics
import subprocess
import sys
import time
from datetime import date

LABELS = {"postgres": "PostgreSQL", "clickhouse": "ClickHouse"}


def peak_mib() -> float:
    """Пик резидентной памяти текущего процесса за всё время его работы, МиБ."""
    if sys.platform == "win32":
        import psutil

        return psutil.Process().memory_info().peak_wset / 2**20

    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (2**20 if sys.platform == "darwin" else 2**10)


def measure(db: str, first: date, last: date, repeats: int) -> dict:
    """Замер в текущем процессе. Возвращает словарь — его печатает дочерний процесс."""
    from prime import revenue

    if db == "postgres":
        from sqlalchemy import text

        from prime.config import get_engine

        engine = get_engine()
        connection = engine.connect()
        run = lambda: revenue.pg_rows(connection, first, last)  # noqa: E731
        ping = lambda: connection.execute(text("select 1")).fetchall()  # noqa: E731
        close = lambda: (connection.close(), engine.dispose())  # noqa: E731
    elif db == "clickhouse":
        from prime.config import get_clickhouse

        client = get_clickhouse()
        run = lambda: revenue.ch_rows(client, first, last)  # noqa: E731
        ping = lambda: client.query("SELECT 1").result_rows  # noqa: E731
        close = client.close
    else:
        raise ValueError(f"неизвестная база {db}")

    def timed(call) -> tuple[float, object]:
        started = time.perf_counter()
        result = call()                     # SQL ушёл -> все строки в Python
        return (time.perf_counter() - started) * 1000, result

    try:
        warmup = run()                      # прогрев: соединение, план, кэш
        times_ms = []
        for _ in range(repeats):
            elapsed, rows = timed(run)
            times_ms.append(elapsed)
        # Пустой запрос: сколько стоит сама дорога до сервера и обратно
        ping_ms = [timed(ping)[0] for _ in range(repeats)]
    finally:
        close()

    tidy = revenue._tidy(rows, first, last)
    return {
        "db": db,
        "first": first.isoformat(),
        "last": last.isoformat(),
        "repeats": repeats,
        "rows": len(rows),
        "warmup_rows": len(warmup),
        "times_ms": [round(t, 1) for t in times_ms],
        "median_ms": round(statistics.median(times_ms), 1),
        "ping_ms": [round(t, 1) for t in ping_ms],
        "ping_median_ms": round(statistics.median(ping_ms), 1),
        "peak_mib": round(peak_mib(), 1),
        "attempts_total": int(tidy["attempts"].sum()),
        "revenue_kopecks_total": int(tidy["revenue_kopecks"].sum()),
    }


def run_isolated(db: str, first: date, last: date, repeats: int) -> dict:
    """Запустить measure() в отдельном процессе Python и прочитать его JSON."""
    command = [sys.executable, "-m", "prime.cli", "bench-one", "--db", db,
               "--first", first.isoformat(), "--last", last.isoformat(), "--repeats", str(repeats)]
    done = subprocess.run(command, capture_output=True, text=True, encoding="utf-8")
    if done.returncode != 0:
        raise RuntimeError(f"замер {LABELS[db]} упал: {done.stderr.strip().splitlines()[-1:]}")
    return json.loads(done.stdout.strip().splitlines()[-1])


def table(results: list[dict]) -> str:
    lines = ["| Хранилище | Время каждого повтора, мс | Медиана, мс | Пик памяти клиента, МиБ |",
             "|---|---|---:|---:|"]
    for r in results:
        times = "; ".join(f"{t:.1f}".replace(".", ",") for t in r["times_ms"])
        lines.append(f"| {LABELS[r['db']]} | {times} | {r['median_ms']:.1f} | {r['peak_mib']:.1f} |".replace(".", ","))
    return "\n".join(lines)


def _ms(x: float) -> str:
    return f"{x:,.0f}".replace(",", " ")


def ping_line(results: list[dict]) -> str:
    """Пустой запрос SELECT 1 после замера: сколько из времени — просто дорога до сервера."""
    parts = [f"{LABELS[r['db']]} — {_ms(r['ping_median_ms'])} мс" for r in results]
    return "Медиана пустого запроса `SELECT 1` (сеть и протокол без работы базы): " + ", ".join(parts) + "."


def volume_header() -> str:
    return ("| Период | Дней | Попыток оплаты | PostgreSQL, мс | ClickHouse, мс | PG − CH, мс | "
            "SELECT 1: PG / CH, мс | Пик памяти PG / CH, МиБ |\n|---|---:|---:|---:|---:|---:|---:|---:|")


def volume_row(name: str, first: date, last: date, days: int, pg: dict, ch: dict) -> str:
    def cell(r: dict) -> str:
        return f"{_ms(r['median_ms'])} ({_ms(min(r['times_ms']))}–{_ms(max(r['times_ms']))})"

    return (f"| {name}: {first} – {last} | {days} | {pg['attempts_total']:,} | {cell(pg)} | {cell(ch)} | "
            f"{_ms(pg['median_ms'] - ch['median_ms'])} | {_ms(pg['ping_median_ms'])} / {_ms(ch['ping_median_ms'])} | "
            f"{pg['peak_mib']:.0f} / {ch['peak_mib']:.0f} |").replace(",", " ")
