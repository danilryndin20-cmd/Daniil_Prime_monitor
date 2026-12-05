"""Курс Банка России на дату: XML_daily.asp, одна валюта."""

import os
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime

from prime.fetch import FetchError, get

DEFAULT_URL = "https://www.cbr.ru/scripts/XML_daily.asp"


def url() -> str:
    """Адрес API. По умолчанию HTTPS; если сеть режет HTTPS к cbr.ru — CBR_URL в .env."""
    return os.environ.get("CBR_URL") or DEFAULT_URL


@dataclass(frozen=True)
class Rate:
    on_date: date      # день, о котором спрашивали: по нему соединяем с выручкой
    cbr_date: date     # дата курса из атрибута Date: для выходных — более ранняя
    currency: str
    nominal: int       # за сколько единиц валюты ЦБ публикует Value (у JPY — 100)
    value: float       # рублей за nominal единиц
    rate: float        # рублей за ОДНУ единицу: VunitRate = Value / Nominal


def _number(text: str | None) -> float:
    return float(text.strip().replace(",", "."))  # у ЦБ дробная часть через запятую


def parse(content: bytes, on_date: date, currency: str) -> Rate:
    """Разобрать ответ ЦБ. Некорректный ответ — FetchError: такой курс не сохраняем."""
    try:
        # Байты, а не текст: кодировку windows-1251 парсер прочитает из первой строки.
        root = ET.fromstring(content)
        cbr_date = datetime.strptime(root.get("Date", ""), "%d.%m.%Y").date()
    except (ET.ParseError, ValueError) as error:
        raise FetchError(f"ответ ЦБ не разобран: {error}", attempts=1) from None

    for valute in root.iter("Valute"):
        if valute.findtext("CharCode") != currency:
            continue
        nominal = int(valute.findtext("Nominal"))
        value = _number(valute.findtext("Value"))
        per_unit = value / nominal
        vunit = valute.findtext("VunitRate")
        rate = _number(vunit) if vunit else per_unit
        if abs(rate - per_unit) > 1e-4 * max(per_unit, 1e-9):
            raise FetchError(f"VunitRate {rate} не равен Value/Nominal {per_unit}", attempts=1)
        if rate <= 0:
            raise FetchError(f"курс {currency} не положительный: {rate}", attempts=1)
        return Rate(on_date, cbr_date, currency, nominal, value, rate)
    raise FetchError(f"в ответе ЦБ на {cbr_date} нет валюты {currency}", attempts=1)


def rate_on(day: date, currency: str) -> Rate:
    """Курс валюты на день day: запрос с повторами и разбор."""
    content = get(url(), {"date_req": day.strftime("%d/%m/%Y")})
    return parse(content, day, currency)
