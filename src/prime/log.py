"""Журнал: подробно в файл logs/prime.log, коротко на экран.

Пароли баз в журнал не попадают: фильтр заменяет их на *** в любом сообщении,
включая текст исключения драйвера.
"""

import logging
from pathlib import Path

from prime.config import secrets


class HideSecrets(logging.Filter):
    """Заменить известные секреты на *** в тексте записи журнала."""

    def __init__(self, values: list[str]) -> None:
        super().__init__()
        self.values = values

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if record.exc_info:
            message += "\n" + logging.Formatter().formatException(record.exc_info)
            record.exc_info = None
        for value in self.values:
            message = message.replace(value, "***")
        record.msg, record.args = message, None
        return True


def setup_logging(level: int = logging.INFO, path: str = "logs/prime.log") -> None:
    Path(path).parent.mkdir(exist_ok=True)

    to_file = logging.FileHandler(path, encoding="utf-8")
    to_file.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))

    to_screen = logging.StreamHandler()
    to_screen.setFormatter(logging.Formatter("%(levelname)s %(message)s"))

    hide = HideSecrets(secrets())
    for handler in (to_file, to_screen):
        handler.addFilter(hide)

    logging.basicConfig(level=level, handlers=[to_file, to_screen], force=True)

    # urllib3 (на нём стоит requests) на уровне DEBUG пишет адрес каждого запроса,
    # драйвер ClickHouse — тоже. Держим их на WARNING.
    for noisy in ("urllib3", "clickhouse_connect"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
