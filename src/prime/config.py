"""Подключение к учебным базам ПРАЙМ: PostgreSQL и ClickHouse.

Строки подключения и пароли живут в файле .env, а не в коде. Причина простая:
ноутбук вы покажете преподавателю, выложите на GitHub, отправите
однокурснику — и пароль поедет вместе с ним. Файл .env закрыт
в .gitignore и не уедет никуда.
"""

import os
from urllib.parse import unquote, urlsplit

from dotenv import find_dotenv, load_dotenv
from sqlalchemy import Engine, create_engine


def load_settings() -> None:
    """Прочитать .env: файл ищется вверх по дереву от текущей папки."""
    load_dotenv(find_dotenv(usecwd=True))


def _require(name: str, hint: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Не найдена настройка {name}. {hint}")
    return value


def get_engine() -> Engine:
    """Вернуть движок SQLAlchemy к PostgreSQL ПРАЙМ."""
    load_settings()
    dsn = _require(
        "PRIME_DSN",
        "Скопируйте .env.example в .env и впишите строку, которую выдал бот курса по команде /db.",
    )
    return create_engine(dsn)


def get_clickhouse():
    """Вернуть клиент ClickHouse ПРАЙМ: порт числом, TLS включён."""
    import clickhouse_connect

    load_settings()
    hint = "Добавьте в .env блок CH_… из ответа бота курса на /db."
    return clickhouse_connect.get_client(
        host=_require("CH_HOST", hint),
        port=int(_require("CH_PORT", hint)),
        username=_require("CH_USER", hint),
        password=_require("CH_PASSWORD", hint),
        database=os.environ.get("CH_DATABASE") or "prime",
        secure=os.environ.get("CH_SECURE", "1") != "0",
        connect_timeout=10,
        send_receive_timeout=60,
    )


def secrets() -> list[str]:
    """Значения, которые нельзя показывать: пароли обеих баз.

    Нужны журналу: он заменяет их на *** в любом сообщении, даже в тексте ошибки драйвера.
    """
    load_settings()
    found = []
    dsn = os.environ.get("PRIME_DSN", "")
    if dsn:
        password = urlsplit(dsn.replace("postgresql+psycopg", "postgresql", 1)).password
        if password:
            found += [password, unquote(password)]
    if os.environ.get("CH_PASSWORD"):
        found.append(os.environ["CH_PASSWORD"])
    return [s for s in found if len(s) >= 4]
